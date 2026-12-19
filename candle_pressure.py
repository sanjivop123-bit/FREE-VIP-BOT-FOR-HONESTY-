"""Candle-pressure engine: 2 strong candles for continuation, wick rejection for reversal. Env CP=0 turns it off."""
import os
import time

_LAST = {}


def _f(n, d):
    try:
        return float(os.getenv(n, d))
    except ValueError:
        return float(d)


def _atr(c, n=14):
    return sum(max(x["h"] - x["l"], abs(x["h"] - p["c"]), abs(x["l"] - p["c"])) for p, x in zip(c[-n - 1:-1], c[-n:])) / n


def _parts(x):
    """(range, signed body share, upper wick share, lower wick share)"""
    r = x["h"] - x["l"]
    if r <= 0:
        return 0.0, 0.0, 0.0, 0.0
    top, bot = max(x["o"], x["c"]), min(x["o"], x["c"])
    return r, (x["c"] - x["o"]) / r, (x["h"] - top) / r, (bot - x["l"]) / r


def two_strong(c, side):
    """Last 2 closed candles are strong, in the trade direction, closing progressively, with a small opposite wick."""
    body_min, wick_max = _f("CP_BODY", "0.5"), _f("CP_OPP_WICK", "0.3")
    a, b = c[-2], c[-1]
    for x in (a, b):
        r, body, up, lo = _parts(x)
        if r <= 0 or body * side < body_min or (up if side > 0 else lo) > wick_max:
            return False
    return (b["c"] - a["c"]) * side > 0


def wick_pressure(c, side, n=3):
    """False when sellers (upper wicks) dominate a CALL, or buyers (lower wicks) dominate a PUT, over the last n candles."""
    up = sum(_parts(x)[2] for x in c[-n:])
    lo = sum(_parts(x)[3] for x in c[-n:])
    ratio = _f("CP_WICK_RATIO", "1.5")
    return not ((side > 0 and up > ratio * max(lo, 0.05)) or (side < 0 and lo > ratio * max(up, 0.05)))


def rejection(c):
    """(side, reason) when a long wick rejects an extreme after a move: sellers exhausted -> CALL, buyers exhausted -> PUT."""
    a = _atr(c)
    if a <= 0 or len(c) < 30:
        return None
    wick_min = _f("CP_REJ_WICK", "0.5")
    for k in (1, 2):                                   # the rejection candle is the last one, or the one before it (confirmed by the last)
        x = c[-k]
        r, body, up, lo = _parts(x)
        if r < 0.7 * a or r > 2.5 * a:
            continue
        look = c[-10 - k:-k]
        move = look[-1]["c"] - look[0]["c"]
        if k == 2:
            n = c[-1]
            nr, nb, _, _ = _parts(n)
            confirm_up, confirm_dn = nb >= 0.3 and n["c"] > x["c"], nb <= -0.3 and n["c"] < x["c"]
        else:
            confirm_up = confirm_dn = True
        if lo >= wick_min and up <= 0.25 and body >= -0.2 and move <= -1.5 * a and x["l"] <= min(y["l"] for y in look) + 0.2 * a and confirm_up:
            return 1, f"long lower wick ({lo:.0%} of the candle) after a {-move / a:.1f}x ATR fall: buyers took over"
        if up >= wick_min and lo <= 0.25 and body <= 0.2 and move >= 1.5 * a and x["h"] >= max(y["h"] for y in look) - 0.2 * a and confirm_dn:
            return -1, f"long upper wick ({up:.0%} of the candle) after a {move / a:.1f}x ATR rise: sellers took over"
    return None


def apply(candles, res, pair="?"):
    if os.getenv("CP", "1") == "0" or len(candles) < 40:
        return res
    try:
        if res and res.get("score"):
            side = 1 if res["score"] > 0 else -1
            if str(res.get("analysis", "")).startswith("SHORT: Breakout") or str(res.get("analysis", "")).startswith("SHORT: Reversal"):
                return res
            if two_strong(candles, side) and wick_pressure(candles, side):
                return dict(res, analysis=res.get("analysis", "") + ", 2 strong candles")
            return dict(res, score=0)
        hit = rejection(candles)
        if hit and time.time() - _LAST.get(pair, 0) >= 600:
            side, why = hit
            _LAST[pair] = time.time()
            return {"score": 5 * side, "direction": "CALL" if side > 0 else "PUT", "flat": False,
                    "analysis": "SHORT: Reversal - " + why, "strength": 80}
    except Exception:  # noqa: BLE001 - never break the bot
        return res
    return res
