"""strict_v2 - extra STRICT gates for the 2-minute signal engine.
Only ever REMOVES signals (never creates one). Switch off any time with env STRICT_V2=0.
Tunables (env, optional): STRICT_ADX=20, STRICT_COOLDOWN=600 (sec per pair), STRICT_MAX_AGE=300 (sec)."""
import os
import time
from datetime import datetime  # noqa: F401

ENABLED = os.getenv("STRICT_V2", "1").strip().lower() not in {"0", "false", "off", "no"}


def _f(name, default):
    try:
        return float(os.getenv(name, default))
    except ValueError:
        return float(default)


MIN_ADX = _f("STRICT_ADX", 20)
COOLDOWN = _f("STRICT_COOLDOWN", 600)
MAX_AGE = _f("STRICT_MAX_AGE", 300)
STREAK_N, STREAK_WINDOW = 4, 1200

_LAST = {}          # pair -> time of last passed signal
_RECENT = []        # (time, side) of recent passed signals
REJECTS = {}        # reason -> count (diagnostics)
PASSED = [0]


def _ema(v, n):
    k, e, out = 2 / (n + 1), v[0], [v[0]]
    for x in v[1:]:
        e = x * k + e * (1 - k)
        out.append(e)
    return out


def _rsi(c, n=14):
    if len(c) < n + 2:
        return None
    g = [max(b - a, 0) for a, b in zip(c, c[1:])]
    l = [max(a - b, 0) for a, b in zip(c, c[1:])]
    ag, al = sum(g[:n]) / n, sum(l[:n]) / n
    for i in range(n, len(g)):
        ag, al = (ag * (n - 1) + g[i]) / n, (al * (n - 1) + l[i]) / n
    return 100.0 if al == 0 else 100 - 100 / (1 + ag / al)


def _trs(c):
    return [max(x["h"] - x["l"], abs(x["h"] - p["c"]), abs(x["l"] - p["c"])) for p, x in zip(c, c[1:])]


def _atr(trs, n=14):
    if len(trs) < n:
        return None
    a = sum(trs[:n]) / n
    for t in trs[n:]:
        a = (a * (n - 1) + t) / n
    return a


def _adx(c, n=14):
    if len(c) < 2 * n + 2:
        return None
    tr, pdm, ndm = [], [], []
    for p, x in zip(c, c[1:]):
        up, dn = x["h"] - p["h"], p["l"] - x["l"]
        pdm.append(up if up > dn and up > 0 else 0.0)
        ndm.append(dn if dn > up and dn > 0 else 0.0)
        tr.append(max(x["h"] - x["l"], abs(x["h"] - p["c"]), abs(x["l"] - p["c"])))
    a, pd, nd, dxs = sum(tr[:n]), sum(pdm[:n]), sum(ndm[:n]), []
    for i in range(n, len(tr)):
        a, pd, nd = a - a / n + tr[i], pd - pd / n + pdm[i], nd - nd / n + ndm[i]
        pdi, ndi = (100 * pd / a, 100 * nd / a) if a else (0.0, 0.0)
        dxs.append((100 * abs(pdi - ndi) / (pdi + ndi) if pdi + ndi else 0.0, pdi, ndi))
    if len(dxs) < n:
        return None
    adx = sum(d[0] for d in dxs[:n]) / n
    for d in dxs[n:]:
        adx = (adx * (n - 1) + d[0]) / n
    return adx, dxs[-1][1], dxs[-1][2]


def _resample(c, minutes):
    out, cur, key, sec = [], None, None, minutes * 60
    for x in c:
        k = int(x["t"].timestamp() // sec)
        if k != key:
            if cur and cur["n"] == minutes:
                out.append(cur)
            cur, key = {"o": x["o"], "h": x["h"], "l": x["l"], "c": x["c"], "n": 1}, k
        else:
            cur["h"], cur["l"], cur["c"] = max(cur["h"], x["h"]), min(cur["l"], x["l"]), x["c"]
            cur["n"] += 1
    if cur and cur["n"] == minutes:
        out.append(cur)
    return out


def _sr_room(c):
    last, look, res, sup = c[-1]["c"], c[-90:-2], [], []
    for i in range(2, len(look) - 2):
        w = look[i - 2:i + 3]
        if look[i]["h"] >= max(x["h"] for x in w):
            res.append(look[i]["h"])
        if look[i]["l"] <= min(x["l"] for x in w):
            sup.append(look[i]["l"])
    above, below = [r for r in res if r > last], [x for x in sup if x < last]
    return (min(above) - last if above else None), (last - max(below) if below else None)


def check(candles, side, pair="?", now=None):
    """side: +1 CALL / -1 PUT. Returns (ok, reason)."""
    now = now or time.time()
    if len(candles) < 120:
        return False, "short data"
    ts = [x["t"].timestamp() for x in candles[-30:]]
    if any(b - a <= 0 for a, b in zip(ts, ts[1:])):
        return False, "duplicate/unordered candles"
    if sum(1 for a, b in zip(ts, ts[1:]) if b - a > 90) > 3:
        return False, "missing candles"
    if now - ts[-1] > MAX_AGE:
        return False, "stale data"
    closes = [x["c"] for x in candles]
    price = closes[-1]
    trs = _trs(candles)
    atr = _atr(trs)
    ad = _adx(candles)
    r = _rsi(closes)
    if not atr or atr <= 0 or ad is None or r is None:
        return False, "indicators unavailable"
    # 15M-equivalent bias (1M EMA45 vs EMA105 = 15M EMA3/EMA7) - must not oppose the trade
    e45, e105 = _ema(closes, 45)[-1], _ema(closes, 105)[-1]
    bias = 1 if (e45 > e105 and price > e105) else -1 if (e45 < e105 and price < e105) else 0
    if bias * side < 0:
        return False, "against 15M bias"
    # 5M trend must agree (strict: no exceptions)
    c5 = _resample(candles, 5)
    if len(c5) >= 25:
        k5 = [x["c"] for x in c5]
        a9, a21 = _ema(k5, 9)[-1], _ema(k5, 21)[-1]
        v5 = 1 if (a9 > a21 and k5[-1] > a21) else -1 if (a9 < a21 and k5[-1] < a21) else 0
        if v5 * side <= 0:
            return False, "5M not aligned"
    adx, pdi, ndi = ad
    if adx < MIN_ADX:
        return False, "weak trend (ADX)"
    if (pdi - ndi) * side <= 0:
        return False, "DI against direction"
    # momentum: RSI side + not extreme, MACD histogram direction and growth
    if (side == 1 and not 50 < r <= 72) or (side == -1 and not 28 <= r < 50):
        return False, "RSI momentum"
    m = [a - b for a, b in zip(_ema(closes, 12), _ema(closes, 26))]
    sg = _ema(m, 9)
    h, hp = m[-1] - sg[-1], m[-2] - sg[-2]
    if h * side <= 0 or (h - hp) * side < 0:
        return False, "MACD not confirming"
    # volatility
    if trs[-1] > 2.5 * atr or (sum(trs[-5:]) / 5) > 1.8 * atr:
        return False, "volatility spike"
    hi, lo = max(x["h"] for x in candles[-20:]), min(x["l"] for x in candles[-20:])
    if hi - lo < 3 * atr:
        return False, "narrow range"
    # candle structure
    last = candles[-1]
    rng = last["h"] - last["l"]
    if rng <= 0:
        return False, "flat candle"
    body = abs(last["c"] - last["o"])
    if body / rng < 0.35 or (last["c"] > last["o"]) != (side == 1):
        return False, "weak candle"
    wick = (last["h"] - max(last["o"], last["c"])) if side == 1 else (min(last["o"], last["c"]) - last["l"])
    if wick / rng > 0.45:
        return False, "rejection wick"
    if (price - closes[-4]) * side > 1.5 * atr:
        return False, "late entry"
    up, dn = _sr_room(candles)
    room = up if side == 1 else dn
    if room is not None and room < 0.8 * atr:
        return False, "near support/resistance"
    # quality control: cooldown + same-direction streak
    if now - _LAST.get(pair, 0) < COOLDOWN:
        return False, "cooldown"
    rec = [(t, s) for t, s in _RECENT if now - t < STREAK_WINDOW]
    if len(rec) >= STREAK_N and all(s == side for _, s in rec[-STREAK_N:]):
        return False, "same-direction streak"
    return True, "ok"


def filter_result(candles, res, pair="?"):
    """Wrap a strong_evaluate() result. Returns it unchanged if OFF/neutral, else the same dict with score 0 when rejected."""
    if not ENABLED or not res or not res.get("score"):
        return res
    side = 1 if res["score"] > 0 else -1
    try:
        ok, why = check(candles, side, pair)
    except Exception as e:  # noqa: BLE001 - fail open: old behaviour, never break the bot
        why, ok = f"error {type(e).__name__}", True
    if ok:
        now = time.time()
        _LAST[pair] = now
        _RECENT.append((now, side))
        del _RECENT[:-50]
        PASSED[0] += 1
        return res
    REJECTS[why] = REJECTS.get(why, 0) + 1
    n = sum(REJECTS.values())
    if n % 25 == 0:
        print(f"[strict_v2] passed={PASSED[0]} rejected={n} reasons={REJECTS}", flush=True)
    out = dict(res)
    out["score"] = 0
    return out
