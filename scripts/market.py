"""Confirmed-candle indicators and symbol-specific, sealed evidence snapshots."""
import math
import time
import uuid

from common import utcnow


def candles_sorted(rows, seconds, now=None):
    now = time.time() if now is None else now
    rows = sorted({int(r[0]): r for r in rows if r[8] == "1"}.values(), key=lambda r: int(r[0]))
    if not rows or now * 1000 - int(rows[-1][0]) > (seconds * 2 + 60) * 1000:
        raise ValueError("stale candles")
    if int(rows[-1][0]) + seconds * 1000 > now * 1000 + 1000:
        raise ValueError("future/incomplete candle")
    for i, row in enumerate(rows):
        values = list(map(float, row[1:6]))
        if not all(math.isfinite(v) for v in values) or min(values[:4]) <= 0 or values[4] < 0:
            raise ValueError("invalid OHLCV")
        o, h, low, c, _ = values
        if not low <= min(o, c) <= max(o, c) <= h:
            raise ValueError("inconsistent OHLC")
        if i and int(row[0]) - int(rows[i - 1][0]) != seconds * 1000:
            raise ValueError("candle gap")
    return rows


def atr_series(rows, period=14):
    rows = sorted(rows, key=lambda r: int(r[0]))
    tr = [max(float(r[2]) - float(r[3]), abs(float(r[2]) - float(rows[i-1][4])),
              abs(float(r[3]) - float(rows[i-1][4]))) for i, r in enumerate(rows) if i]
    if len(tr) < period + 1:
        raise ValueError("insufficient ATR history")
    return [sum(tr[i-period:i]) / period for i in range(period, len(tr) + 1)]


def rsi(values, period=14):
    differences = [b-a for a, b in zip(values, values[1:])]
    if len(differences) < period:
        raise ValueError("insufficient RSI history")
    up = sum(max(0, d) for d in differences[:period]) / period
    down = sum(max(0, -d) for d in differences[:period]) / period
    for d in differences[period:]:
        up = (up * (period-1) + max(0, d)) / period
        down = (down * (period-1) + max(0, -d)) / period
    return 50.0 if up == down == 0 else 100.0 if down == 0 else 100 - 100 / (1 + up/down)


def ema(values, period):
    result = [values[0]]
    for value in values[1:]:
        result.append(value * 2/(period+1) + result[-1] * (1-2/(period+1)))
    return result


def features(h1, h4):
    closes = [float(r[4]) for r in h4]
    dif = [a-b for a, b in zip(ema(closes, 12), ema(closes, 26))]
    atrs = atr_series(h1)
    history = sorted(atrs[:-1][-720:])
    last = h1[-1]
    o, h, low, c = map(float, last[1:5])
    body = max(abs(c-o), c * 0.0001)
    return {
        "atr": atrs[-1], "atr_p95": history[math.ceil(len(history)*0.95)-1],
        "rsi_1h": rsi([float(r[4]) for r in h1]), "rsi_4h": rsi(closes),
        "macd_dif": dif[-1], "macd_dea": ema(dif, 9)[-1],
        "high_24h": max(float(r[2]) for r in h1[-24:]),
        "low_24h": min(float(r[3]) for r in h1[-24:]),
        "high_7d": max(float(r[2]) for r in h4[-43:-1]),
        "low_7d": min(float(r[3]) for r in h4[-43:-1]),
        "closed_4h": closes[-1], "closed_1h": c,
        "volume_4h_ratio": float(h4[-1][5]) / max(1e-12, sum(float(r[5]) for r in h4[-4:-1])/3),
        "lower_wick_ratio": (min(o,c)-low)/body, "upper_wick_ratio": (h-max(o,c))/body,
    }


def signal(snapshot, direction, condition):
    f, price = snapshot["features"], snapshot["price"]
    long = direction == "long"
    wick = f["lower_wick_ratio" if long else "upper_wick_ratio"] >= 1.5
    if condition == "A":
        checks = [(f["high_24h"]-price)/f["high_24h"] >= .02 if long else (price-f["low_24h"])/f["low_24h"] >= .02,
                  f["rsi_1h"] < 40 if long else f["rsi_1h"] > 60, wick,
                  f["macd_dif"] > 0 and f["macd_dea"] > 0 if long else f["macd_dif"] < 0 and f["macd_dea"] < 0]
    elif condition == "B":
        checks = [f["closed_4h"] > f["high_7d"] if long else f["closed_4h"] < f["low_7d"],
                  f["volume_4h_ratio"] >= 1.5,
                  50 <= f["rsi_4h"] <= 70 if long else 30 <= f["rsi_4h"] <= 50]
    else:
        level = f["low_7d" if long else "high_7d"]
        checks = [f["rsi_1h"] < 30 if long else f["rsi_1h"] > 70, abs(price-level)/level <= .01, wick]
    count = sum(checks)
    strength = "strong" if all(checks) else "medium" if count >= math.ceil(2*len(checks)/3) else "weak" if count else "none"
    return {"strength": strength, "checks": checks}


def quote(ticker, config, now=None):
    now = time.time() if now is None else now
    age = now - int(ticker["ts"])/1000
    bid, ask, last = [float(ticker[k]) for k in ("bidPx", "askPx", "last")]
    if not all(math.isfinite(v) and v > 0 for v in (bid, ask, last)) or bid > ask:
        raise ValueError("invalid quote")
    if age < -5 or age > 30 or (ask-bid)/last > config["max_spread_pct"]:
        raise ValueError("stale quote or excessive spread")
    return bid, ask, last


def snapshot(exchange, symbol, config):
    h1 = candles_sorted(exchange.candles(symbol, "1H", 735), 3600)
    h4 = candles_sorted(exchange.candles(symbol, "4H", 120), 14400)
    ticker, funding = exchange.ticker(symbol), exchange.funding(symbol)
    _, _, last = quote(ticker, config)
    rate = float(funding["fundingRate"])
    if not math.isfinite(rate) or abs(time.time()-int(funding["ts"])/1000) > 300:
        raise ValueError("stale funding")
    return {"snapshot_id": uuid.uuid4().hex, "created_at": utcnow(), "symbol": symbol,
            "price": last, "ticker": ticker, "funding": rate,
            "features": features(h1, h4), "candles_1h": h1[-168:], "candles_4h": h4[-43:]}
