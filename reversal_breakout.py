"""Reversal + breakout signals, and a guard against chasing an exhausted trend. Env RB=0 turns it off."""
import os
import time

_LAST = {}


def _atr(c, n=14):
    return sum(max(x["h"] - x["l"], abs(x["h"] - p["c"]), abs(x["l"] - p["c"])) for p, x in zip(c[-n - 1:-1], c[-n:])) / n


def _rsi(v, n=14):
    d = [b - a for a, b in zip(v[-n - 1:-1], v[-n:])]
    up, dn = sum(x for x in d if x > 0), -sum(x for x in d if x < 0)
    return 50.0 if up + dn == 0 else 100 * up / (up + dn)


def detect(c):
    """(side, kind) or None."""
    a = _atr(c)
    if a <= 0:
        return None
    last, prev, closes = c[-1], c[-2], [x["c"] for x in c]
    rng = last["h"] - last["l"]
    if rng <= 0 or rng > 2.5 * a:
        return None
    body = (last["c"] - last["o"]) / rng
    box = c[-31:-1]
    hi, lo = max(x["h"] for x in box), min(x["l"] for x in box)
    if hi - lo <= 8 * a:
        if body >= 0.6 and last["c"] > hi + 0.2 * a:
            return 1, "Breakout"
        if body <= -0.6 and last["c"] < lo - 0.2 * a:
            return -1, "Breakout"
    move = closes[-3] - closes[-33]
    rsis = [_rsi(closes[:len(closes) - i]) for i in range(1, 6)]
    if move <= -4 * a and min(rsis) < 30 and body >= 0.5 and last["c"] > prev["h"] and min(x["l"] for x in c[-4:]) <= lo:
        return 1, "Reversal"
    if move >= 4 * a and max(rsis) > 70 and body <= -0.5 and last["c"] < prev["l"] and max(x["h"] for x in c[-4:]) >= hi:
        return -1, "Reversal"
    return None


def apply(candles, res, pair="?"):
    if os.getenv("RB", "1") == "0" or len(candles) < 120:
        return res
    a, closes = _atr(candles), [x["c"] for x in candles]
    hit = detect(candles)
    if hit:
        if time.time() - _LAST.get(pair, 0) < 600:
            return None
        _LAST[pair] = time.time()
        side, kind = hit
        return {"score": 5 * side, "direction": "CALL" if side > 0 else "PUT", "flat": False,
                "analysis": "SHORT: " + kind + (" up" if side > 0 else " down"), "strength": 80}
    if res and res.get("score"):
        side = 1 if res["score"] > 0 else -1
        r = _rsi(closes)
        if (closes[-1] - closes[-31]) * side > 5 * a or (side == 1 and r > 68) or (side == -1 and r < 32):
            return dict(res, score=0)   # trend already stretched: do not chase it
    return res
