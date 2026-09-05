"""Deterministic single-position engine; call tick under common.state_lock."""
import time
import uuid

from common import digest, timestamp, utcnow
from market import quote
from okx import ExchangeError
from risk_gate import dec, floor_lot, size_order, evaluate


class Engine:
    def __init__(self, store, exchange, config):
        self.store, self.exchange, self.config = store, exchange, config

    def save(self, execution):
        self.store.put("execution", execution["id"], execution)

    def active(self):
        active = [e for e in self.store.all("execution") if e["state"] != "closed"]
        if len(active) > 1:
            raise ValueError("multiple active executions; manual reconciliation required")
        return active[0] if active else None

    def halt(self, reason):
        self.store.put("runtime", "halt", {"at": utcnow(), "reason": reason})
        self.store.event("halt", {"reason": reason})

    def drawdown(self, account):
        day = utcnow()[:10]
        baseline = self.store.get("equity", day)
        if baseline is None:
            baseline = {"equity": account["equity"]}
            self.store.put("equity", day, baseline, immutable=True)
        breached = account["equity"] <= baseline["equity"]*(1-self.config["daily_drawdown_pct"])
        if breached:
            self.halt("daily equity drawdown limit reached")
        return breached

    def start(self, record, snapshot):
        p = record["proposal"]
        if self.active() or self.store.get("runtime", "halt"):
            raise ValueError("active execution or circuit breaker")
        if record["state"] != "approved" or record["hash"] != digest(p):
            raise ValueError("invalid approval")
        if time.time()-record["approved_at"] >= self.config["approval_ttl_seconds"]:
            raise ValueError("approval expired")
        if record["policy_hash"] != digest(self.config):
            raise ValueError("configuration changed since approval")
        if self.exchange.positions() or self.exchange.pending_orders() or self.exchange.algos():
            raise ValueError("dedicated account must be flat and free of existing orders")
        account = self.exchange.account()
        if self.drawdown(account):
            raise ValueError("daily drawdown halt")
        ticker = self.exchange.ticker(p["symbol"])
        gate = evaluate(p, float(ticker["last"]), self.config, snapshot)
        if not gate["ok"]:
            raise ValueError("pre-entry gate: " + ",".join(gate["errors"]))
        instrument = next(i for i in self.exchange.instruments() if i["instId"] == p["symbol"])
        plan = size_order(p, ticker, instrument, account, self.config)
        self.exchange.set_leverage(p["symbol"], p["leverage"])
        e = {"id": uuid.uuid4().hex, "proposal_id": p["proposal_id"], "proposal": p,
             "state": "entry_requested", "mode": self.config["mode"], "plan": plan,
             "created_at": time.time(), "entry_id": uuid.uuid4().hex,
             "stop_id": uuid.uuid4().hex, "orders": [], "tp1_done": False, "time_reduced": False}
        # Persist intent BEFORE the network request; a crash never permits a second entry.
        self.save(e)
        record["state"] = "executing"
        self.store.put("proposal", p["proposal_id"], record)
        body = {"instId": p["symbol"], "tdMode": "isolated", "posSide": "net",
                "side": "buy" if p["direction"] == "long" else "sell", "ordType": "ioc",
                "px": plan["limit_price"], "sz": plan["quantity"], "clOrdId": e["entry_id"]}
        self.store.event("entry_intent", body)
        try:
            self.store.event("entry_response", self.exchange.place_order(body))
        except ExchangeError:
            self.halt("entry result unresolved; reconcile stored client ID, never resubmit")
            raise
        return e

    def _position(self, e):
        positions = self.exchange.positions()
        matching = [r for r in positions if r["instId"] == e["proposal"]["symbol"]]
        if len(matching) > 1 or any(r["instId"] != e["proposal"]["symbol"] for r in positions):
            self.halt("unexpected positions in dedicated account")
            raise ValueError("unexpected positions")
        if not matching:
            return dec(0)
        row = matching[0]
        expected_sign = 1 if e["proposal"]["direction"] == "long" else -1
        size = dec(row["pos"])
        if size*expected_sign < 0 or row["mgnMode"] != "isolated" or row["posSide"] != "net":
            self.halt("position direction or margin mode mismatch")
            raise ValueError("position mismatch")
        return abs(size)

    def _finish(self, e, reason):
        # Do not release the slot until every strategy-owned stop is cancelled.
        for algo in self.exchange.algos(e["proposal"]["symbol"]):
            if algo.get("algoClOrdId") == e["stop_id"]:
                self.exchange.cancel_stop(e["proposal"]["symbol"], algo["algoId"])
        e.update(state="closed", closed_at=time.time(), close_reason=reason)
        self.save(e)
        record = self.store.get("proposal", e["proposal_id"])
        record["state"] = "closed"
        self.store.put("proposal", e["proposal_id"], record)
        self.store.event("closed", e)

    def _stop(self, e, size):
        stops = [a for a in self.exchange.algos(e["proposal"]["symbol"]) if a.get("algoClOrdId") == e["stop_id"]]
        expected_side = "sell" if e["proposal"]["direction"] == "long" else "buy"
        for stop in stops:
            reduce_only = stop.get("reduceOnly")
            # OKX has returned this field as true, "true", 1, or omitted it on
            # older algo-order responses. The strategy client ID is the primary
            # ownership proof; price, side and size remain mandatory.
            reduce_ok = reduce_only is None or str(reduce_only).lower() in {"true", "1"}
            if (dec(stop.get("slTriggerPx") or 0) == dec(e["plan"]["stop_price"])
                    and dec(stop.get("sz") or 0) >= size and stop.get("side") == expected_side
                    and reduce_ok):
                e["protected"] = True
                self.save(e)
                return True
        if e.get("protected") or e.get("stop_requested"):
            # Missing/invalid protection is an exit trigger, not a reason to improvise a new stop.
            return False
        e["stop_requested"] = True
        self.save(e)
        body = {"instId": e["proposal"]["symbol"], "tdMode": "isolated", "posSide": "net",
                "side": expected_side, "ordType": "conditional", "sz": str(size),
                "slTriggerPx": e["plan"]["stop_price"], "slOrdPx": "-1", "slTriggerPxType": "mark",
                "reduceOnly": "true", "algoClOrdId": e["stop_id"]}
        self.store.event("stop_intent", body)
        try:
            self.store.event("stop_response", self.exchange.place_stop(body))
        except ExchangeError:
            self.halt("stop attachment failed or unresolved; close position")
            return False
        # Do not recurse or close in the same tick: the exchange is eventually consistent.
        # The next poll verifies the native stop independently before managing the position.
        return True

    def _close(self, e, size, reason):
        client_id = uuid.uuid4().hex
        action = {"client_id": client_id, "reason": reason, "quantity": str(size), "at": time.time()}
        e["pending_close"] = action
        e["orders"].append(action)
        self.save(e)
        body = {"instId": e["proposal"]["symbol"], "tdMode": "isolated", "posSide": "net",
                "side": "sell" if e["proposal"]["direction"] == "long" else "buy", "ordType": "market",
                "sz": str(size), "reduceOnly": "true", "clOrdId": client_id}
        self.store.event("close_intent", body)
        self.store.event("close_response", self.exchange.place_order(body))

    def tick(self):
        e = self.active()
        if not e:
            return {"state": "idle", "halt": self.store.get("runtime", "halt")}
        if e["mode"] != self.config["mode"]:
            raise ValueError("cannot switch demo/live while an execution is active")
        p, symbol = e["proposal"], e["proposal"]["symbol"]
        if e["state"] == "entry_requested":
            order = self.exchange.order(symbol, e["entry_id"])
            if order is None:
                self.halt("entry client ID unresolved; manual exchange reconciliation required")
                return e
            if order["state"] not in ("filled", "canceled"):
                if time.time()-e["created_at"] > 30:
                    self.exchange.cancel_order(symbol, e["entry_id"])
                return e
            e["entry_order"] = order
            filled = dec(order["accFillSz"])
            if filled == 0:
                if self._position(e) != 0:
                    raise ValueError("zero fill but nonzero position")
                self._finish(e, "entry_unfilled")
                return e
            e.update(state="active", initial_size=str(filled), entry_price=order["avgPx"],
                     entry_at=int(order["uTime"])/1000)
            self.save(e)
        size = self._position(e)
        if size > dec(e["initial_size"]):
            self.halt("position increased outside execution")
            raise ValueError("unexpected position growth")
        if e.get("pending_close"):
            action = e["pending_close"]
            order = self.exchange.order(symbol, action["client_id"])
            if order is None or order["state"] not in ("filled", "canceled"):
                if time.time()-action["at"] > 30:
                    self.halt("close result unresolved; do not duplicate close")
                return e
            action["exchange_order"] = order
            reason = action["reason"]
            del e["pending_close"]
            # Partial close fills are reconciled against actual residual size on the next tick.
            if dec(order["accFillSz"]) >= dec(action["quantity"]):
                if reason == "tp1":
                    e["tp1_done"] = True
                if reason == "time_reduce":
                    e["time_reduced"] = True
            self.save(e)
            size = self._position(e)
        if size == 0:
            self._finish(e, "exchange_flat")
            return e
        if not self._stop(e, size):
            self.halt("position has no verified native stop")
            # A missing stop is fail-closed: halt and alert. Do not blindly submit a
            # second close while the first protective request may still be pending.
            if not e.get("pending_close"):
                self._close(e, size, "unprotected")
            return e
        # Quote errors must not block time stops or the kill switch.
        held = time.time()-e["entry_at"]
        if self.store.get("runtime", "halt"):
            self._close(e, size, "circuit_breaker")
            return e
        if not e["tp1_done"] and held >= self.config["close_at_hours"]*3600:
            self._close(e, size, "time_close")
            return e
        if self.drawdown(self.exchange.account()):
            self._close(e, size, "daily_drawdown")
            return e
        ticker = self.exchange.ticker(symbol)
        bid, ask, last = quote(ticker, self.config)
        price = bid if p["direction"] == "long" else ask
        sign = 1 if p["direction"] == "long" else -1
        samples = [s for s in e.get("samples", []) if time.time()-s[0] <= 60]
        emergency = any(sign*(last-s[1])/s[1] <= -self.config["emergency_move_pct"] for s in samples)
        samples.append([time.time(), last])
        e["samples"] = samples
        self.save(e)
        if emergency or sign*(price-p["stop_loss"]) <= 0:
            self._close(e, size, "emergency" if emergency else "stop_loss")
        elif sign*(price-p["tp2"]) >= 0:
            self._close(e, size, "tp2")
        elif not e["tp1_done"] and sign*(price-p["tp1"]) >= 0:
            target = floor_lot(dec(e["initial_size"])/2, e["plan"]["lot"])
            close = min(size, max(dec(0), size-target))
            if close >= dec(e["plan"]["min_size"]):
                self._close(e, close, "tp1")
            else:
                e["tp1_done"] = True
                self.save(e)
        elif not e["tp1_done"] and not e["time_reduced"] and held >= self.config["reduce_at_hours"]*3600:
            target = floor_lot(dec(e["initial_size"])/2, e["plan"]["lot"])
            close = max(dec(0), size-target)
            if close >= dec(e["plan"]["min_size"]):
                self._close(e, close, "time_reduce")
            else:
                e["time_reduced"] = True
                self.save(e)
        return e
