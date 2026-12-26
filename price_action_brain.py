"""PRICE ACTION BRAIN - pure Python, NO indicators (no EMA / RSI / MACD / ATR-smoothing tricks).
Reads only the candles: swing highs/lows, market structure (HH/HL, LH/LL), momentum (displacement, candle bodies),
support / resistance (previous highs & lows clustered into levels), liquidity sweeps and rejection / engulfing candles.

Two kinds of setups, both return the same dict the bot already uses:
  {"score": -5..+5 (+ = CALL), "direction": "CALL"/"PUT", "flat": bool, "analysis": "<sentence shown under the signal>"}
  1. MOMENTUM  : clean trend structure + strong displacement + free room before the next level.
  2. REVERSAL  : extended move into a strong level + sweep / rejection / engulfing candle (+ structure break = strongest).
Env knobs (all optional):  BRAIN_MIN_EXT (default 2.6 ranges for a reversal), BRAIN_MOM (default 1.8 ranges)."""
import os


def _f(name, default):
    try:
        return float(os.environ.get(name, default))
    except ValueError:
        return float(default)


MIN_EXT = _f("BRAIN_MIN_EXT", 2.6)      # how far price must run (in ranges) before a reversal is even considered
MIN_MOM = _f("BRAIN_MOM", 1.8)          # net move of the last 5 candles (in ranges) for a momentum signal
MAX_EXT = _f("BRAIN_MAX_EXT", 5.0)      # a momentum signal is skipped when the move is already this stretched


def _rng(c, n=20):
    r = [x["h"] - x["l"] for x in c[-n:]]
    return sum(r) / len(r) if r else 0.0


def _pivots(c, k=2):
    hi, lo = [], []
    for i in range(k, len(c) - k):
        h, l = c[i]["h"], c[i]["l"]
        if all(h > c[j]["h"] for j in range(i - k, i)) and all(h >= c[j]["h"] for j in range(i + 1, i + k + 1)):
            hi.append((i, h))
        if all(l < c[j]["l"] for j in range(i - k, i)) and all(l <= c[j]["l"] for j in range(i + 1, i + k + 1)):
            lo.append((i, l))
    return hi, lo


def _levels(hi, lo, tol, n_total):
    """Cluster old swing highs / lows into price levels. Returns [(price, touches, kind)] kind: 'R','S','B'(both)."""
    pts = sorted([(p, "R") for _, p in hi] + [(p, "S") for _, p in lo])
    out, grp = [], []
    for p, k in pts:
        if grp and p - grp[-1][0] > tol:
            out.append(grp)
            grp = []
        grp.append((p, k))
    if grp:
        out.append(grp)
    lv = []
    for g in out:
        price = sum(p for p, _ in g) / len(g)
        kinds = {k for _, k in g}
        lv.append((price, len(g), "B" if len(kinds) == 2 else kinds.pop()))
    return lv


def _candle(x, prev):
    rg = max(x["h"] - x["l"], 1e-12)
    body = abs(x["c"] - x["o"])
    up = x["h"] - max(x["c"], x["o"])
    dn = min(x["c"], x["o"]) - x["l"]
    green = x["c"] > x["o"]
    red = x["c"] < x["o"]
    pb = abs(prev["c"] - prev["o"])
    return {
        "rg": rg, "body": body, "green": green, "red": red,
        "bull_pin": dn >= 2 * body and dn >= 0.55 * rg and (x["c"] - x["l"]) / rg >= 0.62,
        "bear_pin": up >= 2 * body and up >= 0.55 * rg and (x["h"] - x["c"]) / rg >= 0.62,
        "bull_eng": green and prev["c"] < prev["o"] and body >= pb and x["c"] > prev["o"] and body >= 0.5 * rg,
        "bear_eng": red and prev["c"] > prev["o"] and body >= pb and x["c"] < prev["o"] and body >= 0.5 * rg,
        "strong": body >= 0.6 * rg,
    }


def _fmt(p):
    return f"{p:.5f}" if p < 20 else f"{p:.2f}"


def evaluate(candles, pair="?"):
    c = candles
    if len(c) < 60:
        return None
    price = c[-1]["c"]
    if not price:
        return None
    rg = _rng(c, 20)
    if rg <= 0:
        return None
    flat = rg / price < 2e-5 or (max(x["h"] for x in c[-30:]) - min(x["l"] for x in c[-30:])) < 2.5 * rg
    hi, lo = _pivots(c[:-1], 2)                          # pivots of the closed history only
    if len(hi) < 3 or len(lo) < 3:
        return None
    last, prev = c[-1], c[-2]
    cd = _candle(last, prev)

    # ---- market structure ----
    hh, hl = hi[-1][1] > hi[-2][1], lo[-1][1] > lo[-2][1]
    struct = 1 if (hh and hl) else -1 if (not hh and not hl) else 0
    if struct == 1 and not (hi[-2][1] > hi[-3][1] and lo[-2][1] > lo[-3][1]):
        strong_struct = False
    elif struct == -1 and not (hi[-2][1] < hi[-3][1] and lo[-2][1] < lo[-3][1]):
        strong_struct = False
    else:
        strong_struct = struct != 0

    # ---- momentum / extension (all measured in average candle ranges) ----
    d5 = (price - c[-6]["o"]) / rg                       # last 5 candles net move
    d8 = (c[-2]["c"] - c[-10]["o"]) / rg                 # the push BEFORE the last candle
    run = 0
    for x in reversed(c[-6:]):
        if (x["c"] > x["o"]) == (last["c"] > last["o"]) and x["c"] != x["o"]:
            run += 1
        else:
            break

    # ---- support / resistance from previous highs and lows ----
    lv = _levels(hi[-12:], lo[-12:], 0.3 * rg, len(c))
    ext_hi = max(x["h"] for x in c[-90:-1])
    ext_lo = min(x["l"] for x in c[-90:-1])
    lv += [(ext_hi, 2, "R"), (ext_lo, 2, "S")]
    res_above = sorted([l for l in lv if l[0] > price + 0.05 * rg], key=lambda l: l[0])
    sup_below = sorted([l for l in lv if l[0] < price - 0.05 * rg], key=lambda l: -l[0])
    room_up = (res_above[0][0] - price) / rg if res_above else 9.0
    room_dn = (price - sup_below[0][0]) / rg if sup_below else 9.0

    best = (0, 0, "")                                    # (|score|, direction, text)

    def offer(score, d, text):
        nonlocal best
        if score > best[0]:
            best = (score, d, text)
        elif score == best[0] and d != best[1]:
            best = (0, 0, "")                            # equal and opposite -> no trade

    # ============ 1) MOMENTUM ============
    for d in (1, -1):
        sw = hi[-1][1] if d == 1 else lo[-1][1]          # structure break: close beyond the latest swing in trend direction
        bos = (price > sw) if d == 1 else (price < sw)
        if struct != d and not bos:
            continue
        mom = d5 * d
        if mom < MIN_MOM or mom > MAX_EXT:
            continue
        if not ((cd["green"] if d == 1 else cd["red"]) and cd["body"] >= 0.5 * cd["rg"]):
            continue
        room = room_up if d == 1 else room_dn
        if room < 1.0:
            continue
        sc = (2 if strong_struct else 1) if struct == d else (1 if mom >= 2.5 else 0)   # trend, or a decisive breakout
        sc += 1                                          # displacement + strong candle
        sc += 1 if room >= 1.8 else 0
        sc += 1 if bos else 0
        if run >= 3:
            sc = min(5, sc)
        if sc >= 4:
            name = ("uptrend (higher highs, higher lows)" if d == 1 else "downtrend (lower highs, lower lows)") if struct == d else \
                   ("breakout above the last swing high" if d == 1 else "breakdown below the last swing low")
            nxt = (res_above[0][0] if res_above else None) if d == 1 else (sup_below[0][0] if sup_below else None)
            tail = f", next {'resistance' if d == 1 else 'support'} {_fmt(nxt)} is {room:.1f} candles away" if (nxt and room < 9) else ", no level blocking the move"
            offer(min(sc, 5), d, f"Momentum {name}: last 5 candles moved {mom:.1f}x the normal range with a strong "
                                 f"{'green' if d == 1 else 'red'} close{tail}.")

    # ============ 2) REVERSAL ============
    for d in (1, -1):                                    # d = direction of the NEW move
        push = -d8 * d                                   # how far price ran the other way before the last candle
        if push < MIN_EXT:
            continue
        lvls = sup_below if d == 1 else res_above        # reversal UP needs a support under us, DOWN a resistance above
        zone = [l for l in (sorted([l for l in lv if abs(l[0] - (last["l"] if d == 1 else last["h"])) <= 0.45 * rg],
                                   key=lambda l: -l[1]))]
        at_level = zone[0] if zone else None
        # sweep: wick took the previous extreme but the candle closed back inside
        recent_hi = max(x["h"] for x in c[-25:-2])
        recent_lo = min(x["l"] for x in c[-25:-2])
        sweep = (last["l"] < recent_lo and last["c"] > recent_lo) if d == 1 else (last["h"] > recent_hi and last["c"] < recent_hi)
        conf_pin = cd["bull_pin"] if d == 1 else cd["bear_pin"]
        conf_eng = cd["bull_eng"] if d == 1 else cd["bear_eng"]
        stretched = push >= 3.5                          # blow-off: far from everything, a rejection here is enough
        if not (at_level or sweep or stretched) or not (conf_pin or conf_eng or (sweep and cd["strong"])):
            continue
        sc = 2                                           # extension + location
        sc += 1 if (conf_pin or conf_eng) else 0
        sc += 1 if (sweep or (at_level and at_level[1] >= 3) or push >= 4.0) else 0
        # structure break against the old move = strongest sign
        minor = lo[-1][1] if d == -1 else hi[-1][1]
        if (price < minor) if d == -1 else (price > minor):
            sc += 1
        # do not fight a fresh strong push in the same direction as the last candle
        if (cd["green"] if d == -1 else cd["red"]):
            continue
        if sc >= 4:
            where = (f"{'support' if d == 1 else 'resistance'} {_fmt(at_level[0])} ({at_level[1]} touches)" if at_level
                     else f"previous {'low' if d == 1 else 'high'}" if sweep else "a stretched, over-extended price")
            how = ("long " + ("lower" if d == 1 else "upper") + " wick rejection") if conf_pin else \
                  ("bullish engulfing" if d == 1 else "bearish engulfing") if conf_eng else "strong reversal close"
            sw_txt = " after a liquidity sweep" if sweep else ""
            offer(min(sc, 5), d, f"Reversal: price {'fell' if d == 1 else 'rallied'} {push:.1f}x the normal range into {where}"
                                 f"{sw_txt}, then printed a {how} - {'buyers' if d == 1 else 'sellers'} are taking control.")

    if best[0] < 4:
        return {"score": 0, "direction": "CALL", "flat": flat,
                "analysis": "Price action is unclear: no clean structure, momentum or reversal setup."}
    return {"score": best[0] * best[1], "direction": "CALL" if best[1] == 1 else "PUT", "flat": flat, "analysis": best[2]}
