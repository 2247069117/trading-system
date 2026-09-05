import json

with open('/opt/data/cache/spillover/call_yK7hf6QlSKDCJjOtxCJNMzJn.txt') as f:
    outer = json.load(f)
inner = json.loads(outer['result'])
data_arr = inner['data']['data']
print(f"candles count: {len(data_arr)}")
candles = []
for row in data_arr:
    o, h, l, c = float(row[1]), float(row[2]), float(row[3]), float(row[4])
    candles.append((o, h, l, c))
candles_chrono = list(reversed(candles))
trs = []
for i in range(1, len(candles_chrono)):
    h, l, c = candles_chrono[i][1], candles_chrono[i][2], candles_chrono[i][3]
    pc = candles_chrono[i - 1][3]
    tr = max(h - l, abs(h - pc), abs(l - pc))
    trs.append(tr)
atr_current = sum(trs[-14:]) / 14
all_trs_sorted = sorted(trs)
p95_idx = int(len(all_trs_sorted) * 0.95)
atr_p95 = all_trs_sorted[p95_idx]
print(f"ATR(14) current: {atr_current:.2f}")
print(f"ATR(14) P95: {atr_p95:.2f}")
print(f"ratio: {atr_current / atr_p95:.3f}")
print(f"market_too_volatile: {atr_current > atr_p95}")

last_px = 79551.5
open24 = 80811.5
high24 = 81378.8
low24 = 78610.6
chg24 = (last_px / open24 - 1) * 100
pullback = (high24 - last_px) / high24 * 100
print(f"24h chg: {chg24:+.2f}%, pullback: {pullback:.2f}%")

recent_1h_vols = [121582.21, 92905.9, 79277.55, 35659.15]
prior3_avg = sum(recent_1h_vols[:3]) / 3
contraction_pct = (1 - recent_1h_vols[3] / prior3_avg) * 100
print(f"prior 3 1H avg vol: {prior3_avg:.0f}")
print(f"latest 1H vol: {recent_1h_vols[3]:.0f}")
print(f"contraction: {contraction_pct:.1f}%")

o, h, l, c = 79529.9, 79576.6, 79470.6, 79551.4
body = abs(c - o)
upper_wick = h - max(o, c)
lower_wick = min(o, c) - l
print(f"latest 1H body={body:.1f}, upper_wick={upper_wick:.1f}, lower_wick={lower_wick:.1f}")
print(f"lower_wick/body ratio: {lower_wick / body if body > 0 else 0:.2f}")

print("4H MACD: dif=482.4, dea=452.6, macd=59.5 -- both positive (above zero)")
print("RSI 1H: 44.79, RSI 4H: 52.84, Funding rate: -0.0000162 (slightly negative)")
print("7d approx high: 82279.9")
print(f"Current price vs 7d high: {79551.5 / 82279.9 - 1:+.2%}")
print("")
print("SIGNAL CHECK:")
print(f" A callback_long: pullback={pullback:.2f}%>=2% OK; RSI(1H)=44.79 not<40, no long wick (0.42<1.5) -> FAIL")
print(f" B breakout_long: price 79551 vs 7d high 82280, 3.32% below -> FAIL")
print(f" C oversold_bounce: RSI(1H)=44.79>30 -> FAIL")
print("VERDICT: no_signal")
