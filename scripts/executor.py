"""Deterministic single-position engine; call tick under common.state_lock."""
import math
import os
import time
import uuid

import ratchet
from alert import emit
from common import digest, timestamp, utcnow
from market import quote
from okx import ExchangeError
from risk_gate import dec, floor_lot, size_order, evaluate
from strategy_registry import strategy_identity, strategy_key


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

    def halt(self, reason, kind="generic"):
        """Fail closed, but record the cause so recovery can tell them apart.

        kind="heartbeat" marks a halt raised because the supervisor heartbeat was
        missing or late: the position then stays behind its exchange-native stop
        instead of being flattened (issue #24). Every other kind flattens.
        """
        self.store.put("runtime", "halt", {"at": utcnow(), "reason": reason, "kind": kind})
        self.store.event("halt", {"reason": reason, "kind": kind})

    def _strategy_metadata(self, execution):
        proposal = execution["proposal"]
        strategy_id = execution.get("strategy_id") or self.config.get("strategy_id")
        version = execution.get("strategy_version") or proposal.get("strategy_version")
        if strategy_id and version:
            strategy = self.store.get("strategy", strategy_key(strategy_id, version))
            if strategy:
                return strategy_id, version, strategy_identity(strategy)
        # Legacy executions may predate the strategy registry binding.
        return strategy_id, version, execution.get("strategy_hash") or digest(proposal)

    def reconcile_account(self):
        """Fail closed when the exchange contains state this process did not claim."""
        execution = self.active()
        positions = self.exchange.positions()
        pending = self.exchange.pending_orders()
        algos = self.exchange.algos()
        if execution is None:
            if positions or pending or algos:
                self.halt("orphan exchange state without a local execution")
                return False
            return True
        symbol = execution["proposal"]["symbol"]
        if any(row.get("instId") != symbol for row in positions):
            self.halt("position for an unexpected symbol")
            return False
        known_orders = {execution.get("entry_id")}
        known_orders.update(a.get("client_id") for a in execution.get("orders", []))
        if execution.get("pending_close"):
            known_orders.add(execution["pending_close"].get("client_id"))
        unknown_orders = [row for row in pending
                          if row.get("instId") != symbol or row.get("clOrdId") not in known_orders]
        # Ownership is the whole set of stop ids this execution has ever owned, not
        # only the current one: a superseded stop whose cancel failed is still ours
        # and still protective, so treating it as foreign would halt on a benign
        # condition. A genuinely unknown algo is still an orphan.
        owned = set(execution.get("stop_ids") or [])
        owned.add(execution.get("stop_id"))
        unknown_algos = [row for row in algos
                         if row.get("instId") != symbol or row.get("algoClOrdId") not in owned]
        if unknown_orders or unknown_algos:
            self.halt("orphan exchange order or algo order")
            return False
        return True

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
        strategy_id, strategy_version, strategy_hash = self._strategy_metadata({"proposal": p})
        if not strategy_id or not strategy_version or not self.store.get(
                "strategy", strategy_key(strategy_id, strategy_version)):
            raise ValueError("approved proposal strategy is not registered")
        if self.exchange.positions() or self.exchange.pending_orders() or self.exchange.algos():
            raise ValueError("dedicated account must be flat and free of existing orders")
        account = self.exchange.account()
        if self.drawdown(account):
            raise ValueError("daily drawdown halt")
        ticker = self.exchange.ticker(p["symbol"])
        regime = self.store.get("regime", "latest")
        gate = evaluate(p, float(ticker["last"]), self.config, snapshot, regime=regime)
        if not gate["ok"]:
            raise ValueError("pre-entry gate: " + ",".join(gate["errors"]))
        instrument = next(i for i in self.exchange.instruments() if i["instId"] == p["symbol"])
        plan = size_order(p, ticker, instrument, account, self.config, regime=regime)
        self.exchange.set_leverage(p["symbol"], p["leverage"])
        # `stop_ids` records every stop id this execution has ever owned, from the
        # first one onward, so `_finish` can cancel a superseded stop whose cancel
        # failed mid-ratchet instead of leaking it past the position's life.
        initial_stop_id = uuid.uuid4().hex
        e = {"id": uuid.uuid4().hex, "proposal_id": p["proposal_id"], "proposal": p,
             "state": "entry_requested", "mode": self.config["mode"], "plan": plan,
             "strategy_id": strategy_id, "strategy_version": strategy_version,
             "strategy_hash": strategy_hash,
             "account_equity": float(account["equity"]),
             "created_at": time.time(), "entry_id": uuid.uuid4().hex,
             "stop_id": initial_stop_id, "stop_ids": [initial_stop_id], "orders": [],
             "tp1_done": False, "time_reduced": False,
             # Frozen per execution, like `mode`: flipping the config mid-trade must
             # never change how an existing position is protected.
             "ratchet_enabled": bool(self.config.get("profit_ratchet"))}
        # Persist intent BEFORE the network request; a crash never permits a second entry.
        self.save(e)
        record["state"] = "executing"
        self.store.put("proposal", p["proposal_id"], record)
        body = {"instId": p["symbol"], "tdMode": "isolated", "posSide": "net",
                "side": "buy" if p["direction"] == "long" else "sell", "ordType": "ioc",
                "px": plan["limit_price"], "sz": plan["quantity"], "clOrdId": e["entry_id"]}
        self.store.event("entry_intent", body)
        try:
            response = self.exchange.place_order(body)
            e["entry_response"] = response
            self.save(e)
            self.store.event("entry_response", response)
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
        # Every id this execution ever owned is cleaned up, not just the current one:
        # a superseded stop whose cancel failed during a ratchet raise is still live
        # on the exchange and must not outlive the position it protects.
        owned = set(e.get("stop_ids") or [])
        owned.add(e["stop_id"])
        for algo in self.exchange.algos(e["proposal"]["symbol"]):
            if algo.get("algoClOrdId") in owned:
                self.exchange.cancel_stop(e["proposal"]["symbol"], algo["algoId"])
        e["exit_reason"] = e.get("exit_reason") or reason
        e["settlement"] = self._settle(e)
        e.update(state="closed", closed_at=time.time(), close_reason=e["exit_reason"])
        self.save(e)
        record = self.store.get("proposal", e["proposal_id"])
        record["state"] = "closed"
        self.store.put("proposal", e["proposal_id"], record)
        self.store.event("closed", e)

    def stop_is_verified(self, e, size, algos=None, expected=None):
        """Validate exchange-native protection without creating or modifying it.

        The stop must sit at the execution's *effective* level, which is the plan
        stop until the profit ratchet has raised it. Accepting only the plan stop
        would treat a correctly ratcheted position as unprotected, and
        `close_unprotected()` (watchdog) would then halt and close it - converting
        a winning trade into an emergency exit. Accepting any level at all would
        let a stop that had been widened out be read as protection, so the check is
        exact equality against the level we believe we placed.
        """
        algos = self.exchange.algos(e["proposal"]["symbol"]) if algos is None else algos
        stops = [a for a in algos if a.get("algoClOrdId") == e["stop_id"]]
        expected_side = "sell" if e["proposal"]["direction"] == "long" else "buy"
        # `expected` lets a caller judge a level it is about to adopt (the ratchet
        # verifies its replacement before recording it as achieved). Default is the
        # level we believe we already hold.
        expected = dec(self.effective_stop(e) if expected is None else expected)
        for stop in stops:
            reduce_only = stop.get("reduceOnly")
            # OKX has returned this field as true, "true", 1, or omitted it on
            # older algo-order responses. The strategy client ID is the primary
            # ownership proof; price, side and size remain mandatory.
            reduce_ok = reduce_only is None or str(reduce_only).lower() in {"true", "1"}
            if (dec(stop.get("slTriggerPx") or 0) == expected
                    and dec(stop.get("sz") or 0) >= size and stop.get("side") == expected_side
                    and reduce_ok):
                return True
        return False

    def effective_stop(self, e):
        """The stop level this execution is actually protected by right now.

        Reads the level the ratchet has *achieved and verified*, not the level the
        ladder currently aspires to: after a failed replace the exchange still holds
        the previous stop, and reporting the unplaced target would make
        `stop_is_verified` fail and hand a winning position to `close_unprotected()`.

        Never looser than the plan: the risk gate sized the position from
        `plan["stop_price"]`, so anything that lowered protection after the fact
        would silently invalidate that sizing.
        """
        base = e["plan"]["stop_price"]
        achieved = e.get("ratchet_stop")
        if not achieved:
            return base
        return ratchet.effective_stop(e["proposal"]["direction"], base, achieved)

    def _plan_risk(self, e):
        """Per-unit distance from entry to the plan stop - the R the plan was sized against."""
        return abs(dec(e["entry_price"]) - dec(e["plan"]["stop_price"]))

    def _peak_r(self, e):
        """Favorable excursion so far in R, from the MFE the tick loop already tracks.

        `mfe_pct` is stored as a favorable move (`max` against a sign-corrected
        move), so it is already direction-independent and must NOT be re-signed:
        multiplying a short's +3R excursion by -1 would report -3R and the ladder
        would never fire for it.
        """
        risk = self._plan_risk(e)
        if risk <= 0:
            return 0.0
        return float(dec(e["entry_price"]) * dec(e.get("mfe_pct") or 0) / risk)

    def ratchet_raise(self, e, size):
        """Move the native stop to the ladder level. Returns the new level, or None.

        Ordering rule, and the reason this is not a two-line cancel+place: the
        replacement is placed BEFORE the superseded stop is cancelled. OKX accepts
        several conditional orders on one position; the opposite order leaves a
        window with no stop at all, which is the single state this system exists to
        prevent. Two live reduce-only stops cannot over-close the position, so the
        price of place-first is one redundant order rather than an exposure window.

        Only ever toward profit, and only from a verified state: a tightening
        amendment is skipped while protection is missing, because the next tick's
        `_stop()` owns that recovery and must not race a cancel.
        """
        if not e.get("ratchet_enabled"):
            return None
        direction = e["proposal"]["direction"]
        current = dec(self.effective_stop(e))
        if not self.stop_is_verified(e, dec(size)):
            return None
        locked = ratchet.locked_level(direction, e["entry_price"], self._plan_risk(e),
                                     self._peak_r(e), self.config)
        target = ratchet.effective_stop(direction, current, locked)
        if not ratchet.is_tighter(direction, target, current):
            return None
        stop_id = uuid.uuid4().hex
        body = {"instId": e["proposal"]["symbol"], "tdMode": "isolated", "posSide": "net",
                "side": "sell" if direction == "long" else "buy", "ordType": "conditional",
                "sz": str(size), "slTriggerPx": str(target), "slOrdPx": "-1",
                "slTriggerPxType": "mark", "reduceOnly": "true", "algoClOrdId": stop_id}
        previous_id, previous_level = e["stop_id"], current
        self.store.event("stop_raise_intent", {**body, "from": str(previous_level)})
        try:
            self.store.event("stop_raise_response", self.exchange.place_stop(body))
        except ExchangeError as error:
            # Nothing was cancelled, so the previous stop is still the live
            # protection and the execution needs no repair.
            self.store.event("stop_raise_failed", {"from": str(previous_level), "to": str(target),
                                                   "kept": previous_id, "error": str(error)})
            return None
        e["stop_id"] = stop_id
        # Every id this execution has owned stays listed so `_finish` can clean up an
        # orphan whose cancel failed; the execution must never outlive its own stops.
        e.setdefault("stop_ids", []).append(stop_id)
        self.save(e)
        # Verify BEFORE recording the level as achieved and before cancelling: a
        # level the exchange never accepted must not become the one `effective_stop`
        # reports, or the next check would compare against a phantom.
        if not self.stop_is_verified(e, dec(size), expected=target):
            e["stop_id"] = previous_id
            self.save(e)
            self.store.event("stop_raise_unverified", {"stop_id": stop_id, "level": str(target),
                                                       "kept": previous_id})
            return None
        e["ratchet_stop"] = float(target)
        self.save(e)
        self._retire_superseded(e)
        self.store.event("stop_raised", {"execution_id": e["id"], "from": str(previous_level),
                                         "to": str(target), "stop_id": stop_id,
                                         "stage": ratchet.stage_for(self._peak_r(e), self.config)})
        return float(target)

    def _retire_superseded(self, e):
        """Cancel every owned stop that is no longer the current one.

        Called after each successful raise, so an orphan left by an earlier failed
        cancel is retried on the next amendment instead of lingering until the
        position closes. A failure here is not an emergency: the extra stop is
        reduce-only and therefore protective, so it is recorded, not escalated.
        """
        current = e["stop_id"]
        for stop_id in list(e.get("stop_ids") or []):
            if stop_id != current:
                self._cancel_stop_id(e, stop_id)

    def _cancel_stop_id(self, e, stop_id):
        """Cancel one owned stop, tolerating failure: a stray stop is not an emergency.

        A cancel that does not go through leaves the position *more* protected than
        intended, never less, so it is recorded and retried on the next amendment
        rather than escalating to a halt.
        """
        try:
            for algo in self.exchange.algos(e["proposal"]["symbol"]):
                if algo.get("algoClOrdId") == stop_id:
                    self.exchange.cancel_stop(e["proposal"]["symbol"], algo["algoId"])
                    return True
        except ExchangeError as error:
            self.store.event("stop_cancel_failed", {"execution_id": e["id"], "stop_id": stop_id,
                                                    "error": str(error)})
            return False
        return False  # already gone: the exchange-native stop fired or was cancelled

    def _stop(self, e, size):
        if self.stop_is_verified(e, size):
            e["protected"] = True
            self.save(e)
            return True
        if e.get("protected") or e.get("stop_requested"):
            # Missing/invalid protection is an exit trigger, not a reason to improvise a new stop.
            return False
        e["stop_requested"] = True
        self.save(e)
        expected_side = "sell" if e["proposal"]["direction"] == "long" else "buy"
        body = {"instId": e["proposal"]["symbol"], "tdMode": "isolated", "posSide": "net",
                "side": expected_side, "ordType": "conditional", "sz": str(size),
                # Re-place at the effective level, not the plan level: after a ratchet
                # raise, restoring the original stop would silently give back the
                # protection the ladder had already earned.
                "slTriggerPx": str(self.effective_stop(e)), "slOrdPx": "-1", "slTriggerPxType": "mark",
                "reduceOnly": "true", "algoClOrdId": e["stop_id"]}
        self.store.event("stop_intent", body)
        try:
            response = self.exchange.place_stop(body)
            e["stop_response"] = response
            self.save(e)
            self.store.event("stop_response", response)
        except ExchangeError:
            self.halt("stop attachment failed or unresolved; close position")
            return False
        # Do not recurse or close in the same tick: the exchange is eventually consistent.
        # The next poll verifies the native stop independently before managing the position.
        return True

    def close_unprotected(self):
        """Close an exchange position only when its native stop is still absent."""
        e = self.active()
        if not e:
            return {"state": "idle"}
        size = self._position(e)
        if size == 0:
            return {"state": "flat", "execution_id": e["id"]}
        if self.stop_is_verified(e, size):
            if not e.get("protected"):
                e["protected"] = True
                self.save(e)
            return {"state": "protected", "execution_id": e["id"]}
        self.halt("active position has no verified native stop")
        if not e.get("pending_close"):
            self._close(e, size, "unprotected")
        return {"state": "closing", "execution_id": e["id"], "quantity": str(size)}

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
        try:
            response = self.exchange.place_order(body)
            action["request_response"] = response
            self.save(e)
            self.store.event("close_response", response)
        except ExchangeError:
            self.halt("close result unresolved; reconcile stored client ID, never resubmit")
            raise

    def _update_excursion(self, execution, price):
        entry = dec(execution["entry_price"])
        sign = dec(1 if execution["proposal"]["direction"] == "long" else -1)
        move = float(sign * (dec(price) - entry) / entry)
        execution["last_price"] = float(price)
        execution["mfe_pct"] = max(execution.get("mfe_pct", 0.0), move)
        execution["mae_pct"] = min(execution.get("mae_pct", 0.0), move)

    @staticmethod
    def _aggregate_fills(fills, execution, entry_ids, entry_ord_ids, exit_ids, exit_ord_ids, window=None):
        entry_side = "buy" if execution["proposal"]["direction"] == "long" else "sell"
        totals = {"entry_qty": 0.0, "entry_notional": 0.0, "exit_qty": 0.0,
                  "exit_notional": 0.0, "fees": 0.0, "matched": 0}
        for fill in fills:
            known = (fill.get("clOrdId") in entry_ids | exit_ids
                     or fill.get("ordId") in entry_ord_ids | exit_ord_ids)
            if not known:
                # Fallback for the exchange_flat branch (issue #17): the account is
                # dedicated to one position, so any fill of this symbol inside the
                # execution window belongs to it. This covers exchange-native stop
                # triggers and closes whose client ID was never persisted.
                if window is None or not window[0] <= int(fill.get("ts") or 0) <= window[1]:
                    continue
            qty, price = float(fill.get("fillSz") or 0), float(fill.get("fillPx") or 0)
            if qty <= 0 or price <= 0:
                continue
            totals["matched"] += 1
            totals["fees"] += float(fill.get("fee") or 0)
            if fill.get("side") == entry_side:
                totals["entry_qty"] += qty
                totals["entry_notional"] += qty * price
            else:
                totals["exit_qty"] += qty
                totals["exit_notional"] += qty * price
        return totals

    @staticmethod
    def _fills_complete(totals):
        return totals["entry_qty"] > 0 and math.isclose(
            totals["exit_qty"], totals["entry_qty"], rel_tol=1e-9, abs_tol=1e-12)

    def _fill_window(self, execution):
        """Millisecond window in which this execution owned the dedicated account."""
        start = int(float(execution.get("entry_at", execution["created_at"])) * 1000) - 1000
        end = int(float(execution.get("closed_at") or time.time()) * 1000) + 1000
        created = float(execution.get("created_at") or 0)
        symbol = execution.get("proposal", {}).get("symbol")
        later = [float(other.get("created_at") or 0) for other in self.store.all("execution")
                 if other.get("id") != execution.get("id")
                 and other.get("proposal", {}).get("symbol") == symbol
                 and float(other.get("created_at") or 0) > created]
        if later:
            end = min(end, int(min(later) * 1000) - 1000)
        return start, end

    def _settle(self, execution):
        """Build an immutable result record from exchange fills and funding bills."""
        proposal_id = execution["proposal_id"]
        existing = self.store.get("trade_result", proposal_id)
        if existing:
            return existing
        symbol = execution["proposal"]["symbol"]
        entry_ids = {execution.get("entry_id")}
        entry_order = execution.get("entry_order") or execution.get("entry_response") or {}
        entry_ord_ids = {entry_order.get("ordId")} - {None}
        exit_ids = {a.get("client_id") for a in execution.get("orders", [])}
        exit_ids.add(execution.get("stop_id"))
        exit_ord_ids = {a.get("exchange_order", {}).get("ordId") for a in execution.get("orders", [])}
        exit_ord_ids.discard(None)
        fill_error = None
        try:
            fills = self.exchange.fills(symbol, since=int(execution.get("entry_at", execution["created_at"])*1000)-1000)
        except Exception as exc:
            fills = []
            fill_error = str(exc)
            self.store.event("settlement_warning", {"proposal_id": proposal_id, "reason": fill_error})
        strict = self._aggregate_fills(fills, execution, entry_ids, entry_ord_ids, exit_ids, exit_ord_ids)
        if self._fills_complete(strict):
            totals, fill_match = strict, "client_ids"
        else:
            relaxed = self._aggregate_fills(fills, execution, entry_ids, entry_ord_ids,
                                            exit_ids, exit_ord_ids, self._fill_window(execution))
            if self._fills_complete(relaxed):
                totals, fill_match = relaxed, "symbol_window"
            else:
                totals = relaxed if relaxed["matched"] > strict["matched"] else strict
                fill_match = "unmatched"
        entry_qty, entry_notional = totals["entry_qty"], totals["entry_notional"]
        exit_qty, exit_notional = totals["exit_qty"], totals["exit_notional"]
        fees = totals["fees"]
        funding = 0.0
        try:
            entry_ms = int(float(execution.get("entry_at", execution["created_at"])) * 1000) - 1000
            closed_ms = int(time.time() * 1000)
            for bill in self.exchange.bills(symbol):
                # Bills come newest-first with no usable timestamp filter, so the
                # position's own window is applied here: only funding accrued while
                # this position was open counts (issue #25: a 16-minute BTC trade
                # absorbed -0.0182 USDT of funding from a position closed two days
                # earlier).
                if str(bill.get("type")) != "8":
                    continue
                stamp = int(bill.get("ts") or 0)
                if entry_ms <= stamp <= closed_ms:
                    funding += float(bill.get("pnl") or bill.get("balChg") or 0)
        except Exception as exc:
            self.store.event("settlement_warning", {"proposal_id": proposal_id, "reason": str(exc)})
        sign = 1 if execution["proposal"]["direction"] == "long" else -1
        avg_entry = entry_notional / entry_qty if entry_qty else float(execution.get("entry_price") or 0)
        # Fills are contract-denominated, so the price difference is scaled by the
        # contract value before it becomes a quote-currency amount (issue #23).
        ct_val, ct_val_assumed = self._contract_value(symbol)
        gross = sign * ct_val * (exit_notional - avg_entry * exit_qty)
        net = gross + fees + funding
        equity = float(execution.get("account_equity") or 0)
        strategy_id, strategy_version, strategy_hash = self._strategy_metadata(execution)
        complete = self._fills_complete(totals)
        if complete:
            settlement_status = "complete"
        elif entry_qty > 0:
            settlement_status = ("pending_exit_fills" if exit_qty < entry_qty
                                 else "exit_quantity_mismatch")
        elif exit_qty > 0:
            settlement_status = "pending_entry_fills"
        else:
            settlement_status = "pending_exchange_fills"
        result = {"schema_version": 3, "proposal_id": proposal_id, "execution_id": execution["id"],
                  "strategy_id": strategy_id, "strategy_version": strategy_version,
                  "strategy_hash": strategy_hash, "symbol": symbol,
                  "direction": execution["proposal"]["direction"], "entry_qty": entry_qty,
                  "exit_qty": exit_qty, "avg_entry_price": avg_entry,
                  # Quantities stay in exchange units (contracts); the PnL amounts
                  # below are quote currency and already scaled by ct_val.
                  "qty_unit": "contract", "ct_val": ct_val, "ct_val_assumed": ct_val_assumed,
                  "gross_pnl": gross, "fees": fees, "funding": funding, "net_pnl": net,
                  "net_pnl_pct": net/equity if equity else None, "mfe_pct": execution.get("mfe_pct", 0.0),
                  "mae_pct": execution.get("mae_pct", 0.0), "exit_reason": execution.get("exit_reason", "unknown"),
                  "closed_at": utcnow(), "settlement_status": settlement_status,
                  "settlement_error": fill_error, "fill_match": fill_match, "estimated": False}
        if complete:
            self.store.put("trade_result", proposal_id, result, immutable=True)
        return result

    def settlement_gap_seconds(self):
        raw = os.environ.get("TRADING_SETTLEMENT_GAP_SECONDS")
        if raw is None:
            value = float(self.config.get("settlement_gap_seconds", 3600))
        else:
            try:
                value = float(raw)
            except ValueError as exc:
                raise ValueError("TRADING_SETTLEMENT_GAP_SECONDS must be a number") from exc
        if not 60 <= value <= 86400:
            raise ValueError("TRADING_SETTLEMENT_GAP_SECONDS must be between 60 and 86400")
        return value

    def _contract_value(self, symbol):
        """Quote-currency multiplier for one contract of `symbol`.

        OKX reports `fillSz` in contracts, so a price difference only becomes a
        PnL amount after multiplying by `ctVal * ctMult`. Skipping that factor
        scaled results by the wrong factor in both directions (issue #23: -100x on
        BTC-USDT-SWAP, +100x on XRP-USDT-SWAP, exact only where ctVal happened to
        be 1). It is read from the exchange rather than assumed; a lookup failure
        is recorded instead of silently producing a plausible-looking number.
        """
        try:
            instrument = next((i for i in self.exchange.instruments()
                               if i.get("instId") == symbol), None)
            value = (float((instrument or {}).get("ctVal") or 0)
                     * float((instrument or {}).get("ctMult") or 1))
            if value > 0:
                return value, False
            reason = f"instrument {symbol} carries no usable ctVal"
        except Exception as exc:
            reason = f"instrument lookup failed: {exc}"
        self.store.event("settlement_warning",
                         {"symbol": symbol, "reason": str(reason)[:200],
                          "impact": "pnl assumed one base unit per contract"})
        return 1.0, True

    def _estimate_settlement(self, execution, pending):
        """Last-resort ledger entry from the flat account's equity delta (issue #17).

        The dedicated account holds at most this one position, so the equity change
        between entry and the first flat observation is the trade result. The record
        is flagged `estimated` so analytics can separate it from exchange-fill
        evidence; it never replaces a complete fill-based result. The estimate is
        refused when a later execution exists or the account is not flat, because
        the equity delta would then be attributable to another trade.
        """
        proposal_id = execution["proposal_id"]
        existing = self.store.get("trade_result", proposal_id)
        if existing:
            return existing
        later = [other for other in self.store.all("execution")
                 if other.get("id") != execution.get("id")
                 and float(other.get("created_at") or 0) > float(execution.get("created_at") or 0)]
        if later:
            # A later trade has already moved the account equity, so the delta no
            # longer belongs to this execution. Report the gap, never invent PnL.
            self.store.event("settlement_gap_unresolved",
                             {"proposal_id": proposal_id,
                              "reason": "later execution exists; equity delta is not attributable"})
            return None
        try:
            # The equity delta only equals the trade result while the dedicated
            # account is flat; an open position would fold unrealized PnL into it.
            if self.exchange.positions():
                self.store.event("settlement_gap_unresolved",
                                 {"proposal_id": proposal_id, "reason": "exchange position still open"})
                return None
            equity = float(self.exchange.account()["equity"])
        except Exception as exc:
            self.store.event("settlement_gap_unresolved",
                             {"proposal_id": proposal_id, "reason": str(exc)[:300]})
            return None
        base = float(execution.get("account_equity") or 0)
        if base <= 0 or not math.isfinite(equity) or equity <= 0:
            return None
        fees = float(pending.get("fees") or 0)
        funding = float(pending.get("funding") or 0)
        net = equity - base
        strategy_id, strategy_version, strategy_hash = self._strategy_metadata(execution)
        result = {"schema_version": 2, "proposal_id": proposal_id, "execution_id": execution["id"],
                  "strategy_id": strategy_id, "strategy_version": strategy_version,
                  "strategy_hash": strategy_hash, "symbol": execution["proposal"]["symbol"],
                  "direction": execution["proposal"]["direction"],
                  "entry_qty": pending.get("entry_qty"), "exit_qty": pending.get("exit_qty"),
                  "avg_entry_price": pending.get("avg_entry_price") or float(execution.get("entry_price") or 0),
                  "gross_pnl": net - fees - funding, "fees": fees, "funding": funding,
                  "net_pnl": net, "net_pnl_pct": net/base,
                  "mfe_pct": execution.get("mfe_pct", 0.0), "mae_pct": execution.get("mae_pct", 0.0),
                  "exit_reason": execution.get("exit_reason", "unknown"), "closed_at": utcnow(),
                  "settlement_status": "estimated_equity_delta", "settlement_method": "equity_delta",
                  "settlement_error": pending.get("settlement_error"),
                  "pending_settlement_status": pending.get("settlement_status"),
                  "fill_match": pending.get("fill_match"), "estimated": True,
                  "equity_at_entry": base, "equity_at_settlement": equity}
        self.store.put("trade_result", proposal_id, result, immutable=True)
        self.store.event("settlement_estimated", result)
        return result

    def settle_pending(self):
        """Retry fill/bill collection without reopening a closed position.

        A closed execution that still has no ledger entry after the grace period
        raises an alert and falls back to the equity-delta estimate (issue #17);
        the gap was previously silent.
        """
        results = []
        gap = self.settlement_gap_seconds()
        now = time.time()
        for execution in self.store.all("execution"):
            if execution.get("state") != "closed":
                continue
            proposal_id = execution["proposal_id"]
            if self.store.get("trade_result", proposal_id):
                continue
            result = self._settle(execution)
            if result["settlement_status"] == "complete":
                execution["settlement"] = result
                self.save(execution)
            else:
                age = now - float(execution.get("closed_at") or execution.get("created_at") or now)
                if age >= gap:
                    gap_details = {"proposal_id": proposal_id, "execution_id": execution["id"],
                                   "age_seconds": round(age, 1),
                                   "settlement_status": result["settlement_status"],
                                   "fill_match": result.get("fill_match"),
                                   "settlement_error": result.get("settlement_error")}
                    self.store.event("settlement_gap", gap_details)
                    emit(self.store, "critical", "settlement_gap",
                         "closed execution has no settled trade_result", gap_details)
                    estimated = self._estimate_settlement(execution, result)
                    if estimated:
                        execution["settlement"] = estimated
                        self.save(execution)
                        result = estimated
            results.append(result)
        return results

    def tick(self):
        # Reconciliation still fails closed first, but ledger retries are read-only
        # and must not be skipped when the tick halts: otherwise a closed execution
        # can stay unaccounted for as long as orphan state persists (issue #17).
        reconciled = self.reconcile_account()
        self.settle_pending()
        if not reconciled:
            return {"state": "halted", "halt": self.store.get("runtime", "halt")}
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
                e["exit_reason"] = reason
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
        # Profit ratchet: raise the stop once the trade has earned it. Runs only
        # after protection is verified, so a tightening cancel+replace can never be
        # the reason a position is uncovered. Exit decisions below use the raised
        # level, otherwise a ratcheted position would retrace to the original stop
        # and exit there - the ladder's whole point being that it would not.
        self.ratchet_raise(e, size)
        # Quote errors must not block time stops or the kill switch.
        held = time.time()-e["entry_at"]
        halt = self.store.get("runtime", "halt")
        if halt:
            if halt.get("kind") == "heartbeat":
                # A late heartbeat means the local runner is unreliable, not that the
                # market moved. The position already carries a verified exchange-native
                # stop that survives this process, so the halt blocks new entries
                # without paying the spread on a panic close (issue #24).
                if not e.get("heartbeat_halt_held"):
                    e["heartbeat_halt_held"] = utcnow()
                    self.save(e)
                    self.store.event("position_held_during_heartbeat_halt",
                                     {"execution_id": e["id"], "reason": halt.get("reason")})
            else:
                self._close(e, size, "circuit_breaker")
                return e
        if held >= self.config["close_at_hours"]*3600:
            self._close(e, size, "time_close")
            return e
        if self.drawdown(self.exchange.account()):
            self._close(e, size, "daily_drawdown")
            return e
        ticker = self.exchange.ticker(symbol)
        bid, ask, last = quote(ticker, self.config)
        price = bid if p["direction"] == "long" else ask
        self._update_excursion(e, price)
        sign = 1 if p["direction"] == "long" else -1
        samples = [s for s in e.get("samples", []) if time.time()-s[0] <= 60]
        emergency = any(sign*(last-s[1])/s[1] <= -self.config["emergency_move_pct"] for s in samples)
        samples.append([time.time(), last])
        e["samples"] = samples
        self.save(e)
        if emergency or sign*(dec(price)-dec(self.effective_stop(e))) <= 0:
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
