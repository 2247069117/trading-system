"""Small OKX v5 REST adapter. Writes are never automatically retried."""
import base64
import hashlib
import hmac
import os
import time
from datetime import datetime, timezone
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode
from urllib.request import Request, urlopen

from common import canonical, decode


class ExchangeError(RuntimeError):
    pass


class UnknownResult(ExchangeError):
    """A write may have reached the exchange; reconcile before any new write."""


class OKX:
    def __init__(self, config):
        self.config = config
        self.base = os.environ.get("OKX_BASE_URL", "https://www.okx.com").rstrip("/")
        if self.base not in {"https://www.okx.com", "https://us.okx.com", "https://eea.okx.com"}:
            raise ValueError("unrecognized OKX host")

    def request(self, method, path, params=None, body=None, private=False):
        if params:
            path += "?" + urlencode(params)
        payload = canonical(body) if body is not None else ""
        headers = {"Content-Type": "application/json", "User-Agent": "hermes-trading/2"}
        if self.config["mode"] == "demo":
            headers["x-simulated-trading"] = "1"
        if private:
            prefix = "OKX_DEMO_" if self.config["mode"] == "demo" else "OKX_LIVE_"
            key, secret, phrase = [os.environ.get(prefix + name) for name in ("API_KEY", "SECRET_KEY", "PASSPHRASE")]
            if not all((key, secret, phrase)):
                raise ExchangeError("missing " + prefix + "credentials")
            stamp = datetime.now(timezone.utc).isoformat(timespec="milliseconds").replace("+00:00", "Z")
            signature = base64.b64encode(hmac.new(secret.encode(), (stamp + method + path + payload).encode(), hashlib.sha256).digest()).decode()
            headers.update({"OK-ACCESS-KEY": key, "OK-ACCESS-SIGN": signature,
                            "OK-ACCESS-TIMESTAMP": stamp, "OK-ACCESS-PASSPHRASE": phrase})
        request = Request(self.base + path, data=payload.encode() if payload else None, headers=headers, method=method)
        try:
            with urlopen(request, timeout=10) as response:
                result = decode(response.read().decode())
        except (HTTPError, URLError, TimeoutError, OSError, ValueError) as exc:
            error = UnknownResult if method != "GET" else ExchangeError
            raise error("OKX transport failure; reconcile writes by client ID") from exc
        if str(result.get("code")) != "0":
            raise ExchangeError("OKX code " + str(result.get("code")) + ": " + str(result.get("msg")))
        data = result.get("data")
        if not isinstance(data, list):
            raise ExchangeError("malformed OKX data")
        for row in data:
            if isinstance(row, dict) and str(row.get("sCode", "0")) != "0":
                raise ExchangeError("OKX item " + str(row.get("sCode")) + ": " + str(row.get("sMsg")))
        return data

    def ticker(self, symbol):
        return self.request("GET", "/api/v5/market/ticker", {"instId": symbol})[0]

    def instruments(self, inst_type="SWAP"):
        return self.request("GET", "/api/v5/public/instruments", {"instType": inst_type})

    def tickers(self):
        return self.request("GET", "/api/v5/market/tickers", {"instType": "SWAP"})

    def candles(self, symbol, bar, count):
        rows = {}
        cursor = None
        for _ in range((count + 99) // 100 + 3):
            params = {"instId": symbol, "bar": bar, "limit": "100"}
            if cursor:
                params["after"] = cursor
            batch = self.request("GET", "/api/v5/market/history-candles", params)
            if not batch:
                break
            for row in batch:
                if row[8] == "1":
                    rows[int(row[0])] = row
            older = str(min(int(row[0]) for row in batch))
            if older == cursor or len(rows) >= count:
                break
            cursor = older
            time.sleep(0.12)
        if len(rows) < count:
            raise ExchangeError("insufficient confirmed candles: " + symbol + " " + bar)
        return sorted(rows.values(), key=lambda row: int(row[0]))[-count:]

    def funding(self, symbol):
        return self.request("GET", "/api/v5/public/funding-rate", {"instId": symbol})[0]

    def account(self):
        config = self.request("GET", "/api/v5/account/config", private=True)[0]
        # Only single-currency USDT margin, net position mode is supported.
        if config.get("posMode") != "net_mode" or config.get("acctLv") != "2":
            raise ExchangeError("requires OKX single-currency margin (acctLv=2), net_mode")
        balance = self.request("GET", "/api/v5/account/balance", {"ccy": "USDT"}, private=True)[0]
        item = next((d for d in balance["details"] if d["ccy"] == "USDT"), None)
        if item is None or float(item["eq"]) <= 0:
            raise ExchangeError("positive USDT equity required")
        return {"equity": float(item["eq"]), "available": float(item["availEq"])}

    def positions(self):
        return [r for r in self.request("GET", "/api/v5/account/positions", {"instType": "SWAP"}, private=True) if float(r["pos"]) != 0]

    def fills(self, symbol=None, since=None):
        params = {"instType": "SWAP", "limit": "100"}
        if symbol:
            params["instId"] = symbol
        if since:
            # OKX `after` returns records OLDER than ts (paging into the past).
            # For "records newer than ts" the correct parameter is `before`.
            params["before"] = str(since)
        return self.request("GET", "/api/v5/trade/fills", params, private=True)

    def _bills(self, path, symbol=None, limit=100, after=None):
        params = {"instType": "SWAP", "ccy": "USDT", "limit": str(limit)}
        if symbol:
            params["instId"] = symbol
        if after:
            params["after"] = str(after)
        return self.request("GET", path, params, private=True)

    def bills(self, symbol=None, limit=100, after=None):
        """Recent account bills, newest first — only about the last 7 days.

        This endpoint pages by `billId` (`after`/`before`), not by timestamp: a
        millisecond value passed there is not a filter and quietly returns an
        unfiltered page, which is how funding from an unrelated position leaked
        into settlement (issue #25). Callers filter by `ts` themselves.

        `after` walks into the past: it returns bills older than that billId, so a
        caller can page back until its own window start is covered. Rows older than
        roughly a week are dropped from this endpoint entirely — continue in
        `bills_archive()`, which shares the id space.
        """
        return self._bills("/api/v5/account/bills", symbol, limit, after)

    def bills_archive(self, symbol=None, limit=100, after=None):
        """Bills past the live endpoint's ~7-day window, same paging rules.

        The live endpoint drops rows after about a week, so a comparison window
        that reaches further back must read them here or its oldest rows silently
        vanish from the check and read as drift (they did on 2026-09-13).
        """
        return self._bills("/api/v5/account/bills-archive", symbol, limit, after)

    def pending_orders(self):
        return self.request("GET", "/api/v5/trade/orders-pending", {"instType": "SWAP"}, private=True)

    def algos(self, symbol=None):
        params = {"ordType": "conditional", "instType": "SWAP"}
        if symbol:
            params["instId"] = symbol
        return self.request("GET", "/api/v5/trade/orders-algo-pending", params, private=True)

    def set_leverage(self, symbol, leverage):
        return self.request("POST", "/api/v5/account/set-leverage", body={"instId": symbol, "lever": str(leverage), "mgnMode": "isolated"}, private=True)

    def place_order(self, body):
        return self.request("POST", "/api/v5/trade/order", body=body, private=True)[0]

    def order(self, symbol, client_id):
        try:
            return self.request("GET", "/api/v5/trade/order", {"instId": symbol, "clOrdId": client_id}, private=True)[0]
        except ExchangeError as exc:
            # Only an explicit exchange 'not found' is absence; outages are not.
            if "51603" in str(exc):
                return None
            raise

    def cancel_order(self, symbol, client_id):
        return self.request("POST", "/api/v5/trade/cancel-order", body={"instId": symbol, "clOrdId": client_id}, private=True)

    # --- isolated grid pilot (issue #18); never used by the v2 engine ---
    def grid_create(self, body):
        # Like place_order: the data list of a write is unwrapped, so callers can
        # read the algo id without knowing the envelope shape.
        return self.request("POST", "/api/v5/tradingBot/grid/order-algo", body=body, private=True)[0]

    def grid_pending(self, algo_ord_type, inst_id=None):
        params = {"algoOrdType": algo_ord_type}
        if inst_id:
            params["instId"] = inst_id
        return self.request("GET", "/api/v5/tradingBot/grid/orders-algo-pending", params, private=True)

    def grid_details(self, algo_ord_type, algo_id):
        return self.request("GET", "/api/v5/tradingBot/grid/orders-algo-details",
                            {"algoOrdType": algo_ord_type, "algoId": algo_id}, private=True)[0]

    def grid_history(self, algo_ord_type, algo_id):
        """Finished grid (after a stop or fill-out); []-safe, returns None if absent."""
        rows = self.request("GET", "/api/v5/tradingBot/grid/orders-algo-history",
                            {"algoOrdType": algo_ord_type, "algoId": algo_id}, private=True)
        return (rows or [None])[0]

    def grid_stop(self, body):
        return self.request("POST", "/api/v5/tradingBot/grid/stop-order-algo", body=[body], private=True)

    def place_stop(self, body):
        return self.request("POST", "/api/v5/trade/order-algo", body=body, private=True)[0]

    def cancel_stop(self, symbol, algo_id):
        return self.request("POST", "/api/v5/trade/cancel-algos", body=[{"instId": symbol, "algoId": algo_id}], private=True)
