"""Swarm voting, SHADOW mode only. ~2500 cheap rule-agents (every pair of 70 indicator signals, plus each signal alone)
vote CALL or PUT on the last 1M candles. Nothing is sent to users and no order is placed: each vote is settled after
2 minutes and stored in the Neon table swarm_shadow so its real win rate can be measured. Env SWARM=0 turns it off,
SWARM_MIN (default 0.85) is the share of votes one side needs."""
import asyncio
import logging
import os
import queue
import re
import threading
import time

log = logging.getLogger("honesty-bot")
ON = os.environ.get("SWARM", "1").strip().lower() not in {"0", "false", "no", "off"}
try:
    MIN_RATIO = min(0.99, max(0.55, float(os.environ.get("SWARM_MIN", "0.85") or 0.85)))
except ValueError:
    MIN_RATIO = 0.85
EXPIRY = 120
_PEND, _SEEN, _Q, _STAT = {}, {}, queue.Queue(), {"n": 0, "w": 0, "l": 0}
_LOCK = threading.Lock()
_STARTED = [False]


def _ema(v, n):
    k, e, out = 2.0 / (n + 1), v[0], []
    for x in v:
        e = x * k + e * (1 - k)
        out.append(e)
    return out


def _sgn(x, t=0.0):
    return 1 if x > t else (-1 if x < -t else 0)


def _rsi(v, n):
    d = [b - a for a, b in zip(v[-n - 1:-1], v[-n:])]
    up, dn = sum(x for x in d if x > 0), -sum(x for x in d if x < 0)
    return 50.0 if up + dn == 0 else 100.0 * up / (up + dn)


def _signals(c):
    """70 directional signals, each +1 (CALL), -1 (PUT) or 0 (no opinion)."""
    cl = [x["c"] for x in c]
    last, s = cl[-1], []
    emas = {}

    def E(n):
        if n not in emas:
            emas[n] = _ema(cl, n)
        return emas[n]

    for f, sl in [(3, 13), (5, 13), (5, 21), (8, 21), (8, 34), (12, 26), (12, 34), (16, 45), (20, 55), (5, 34), (3, 21), (10, 30)]:
        s.append(_sgn(E(f)[-1] - E(sl)[-1]))
    for n in (1, 2, 3, 4, 5, 8, 10, 15, 20, 30):
        s.append(_sgn(last - cl[-1 - n]))
    for n in (5, 7, 9, 14, 21):
        s.append(_sgn(_rsi(cl, n) - 50))
    for n in (5, 7, 14):
        r = _rsi(cl, n)
        s.append(-1 if r > 70 else (1 if r < 30 else 0))
    for f, sl in [(5, 20), (8, 21), (12, 26), (6, 19), (10, 30)]:
        m = [a - b for a, b in zip(E(f), E(sl))]
        s.append(_sgn(m[-1] - _ema(m, 9)[-1]))
    for n in (10, 14, 20, 30):
        w = cl[-n:]
        mu = sum(w) / n
        sd = (sum((x - mu) ** 2 for x in w) / n) ** 0.5
        s.append(_sgn(last - mu))
        z = (last - mu) / sd if sd > 0 else 0
        s.append(-1 if z > 2 else (1 if z < -2 else 0))
    for n in (5, 9, 14):
        hh, ll = max(x["h"] for x in c[-n:]), min(x["l"] for x in c[-n:])
        k = 100.0 * (last - ll) / (hh - ll) if hh > ll else 50.0
        s.append(_sgn(k - 50))
        s.append(-1 if k > 80 else (1 if k < 20 else 0))
    for m in (1, 2, 3, 4, 5, 6):
        s.append(_sgn(sum(x["c"] - x["o"] for x in c[-m:])))
    for n in (5, 10, 20, 30):
        hi, lo = max(x["h"] for x in c[-n - 1:-1]), min(x["l"] for x in c[-n - 1:-1])
        s.append(1 if last > hi else (-1 if last < lo else 0))
    for n in (5, 8, 12, 20, 30):
        w = cl[-n:]
        xm, ym = (n - 1) / 2.0, sum(w) / n
        den = sum((i - xm) ** 2 for i in range(n))
        s.append(_sgn(sum((i - xm) * (y - ym) for i, y in enumerate(w)) / den))
    for n in (5, 8, 13, 21, 34, 55):
        s.append(_sgn(last - sum(cl[-n:]) / n))
    return s


def vote(c):
    """Fight: an agent is any pair of signals (or one signal alone); it votes only when its signals agree.
    Returns (up_votes, down_votes). Counted in closed form: C(p,2)+p vs C(m,2)+m."""
    s = _signals(c)
    p, m = sum(1 for x in s if x > 0), sum(1 for x in s if x < 0)
    return p * (p - 1) // 2 + p, m * (m - 1) // 2 + m


def _clean(dsn):
    dsn = re.sub(r"([?&])channel_binding=[^&]*&?", r"\1", dsn)
    return dsn.rstrip("?&")


def _writer():
    import asyncpg
    dsn = _clean(os.environ.get("DATABASE_URL", ""))

    async def main():
        conn, loop = None, asyncio.get_running_loop()
        while True:
            row = await loop.run_in_executor(None, _Q.get)
            try:
                if conn is None:
                    conn = await asyncpg.connect(dsn)
                    await conn.execute("CREATE TABLE IF NOT EXISTS swarm_shadow (ts BIGINT, pair TEXT, side TEXT, up_votes INT, "
                                       "down_votes INT, ratio REAL, entry DOUBLE PRECISION, exit_px DOUBLE PRECISION, result TEXT)")
                await conn.execute("INSERT INTO swarm_shadow VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)", *row)
            except Exception as exc:  # noqa: BLE001 - shadow data only, never affects the bot
                log.warning("swarm: db write failed (%s)", type(exc).__name__)
                conn = None
                await asyncio.sleep(20)

    asyncio.run(main())


def shadow(candles, pair):
    """Called on every scan; records votes and settles old ones. Never changes the real signal."""
    try:
        shadow5(candles, pair)
    except Exception:  # noqa: BLE001 - 5M shadow must never touch the live bot
        pass
    if not ON or not candles or len(candles) < 60 or not os.environ.get("DATABASE_URL"):
        return
    now, px = time.time(), candles[-1]["c"]
    with _LOCK:
        if not _STARTED[0]:
            _STARTED[0] = True
            threading.Thread(target=_writer, daemon=True, name="swarm-writer").start()
        p = _PEND.get(pair)
        if p and now - p["t"] >= EXPIRY:
            del _PEND[pair]
            res = "D" if px == p["px"] else ("W" if (px > p["px"]) == (p["side"] == "CALL") else "L")
            _Q.put((int(p["t"]), pair, p["side"], p["up"], p["dn"], p["ratio"], p["px"], px, res))
            _STAT["n"] += 1
            _STAT["w"] += res == "W"
            _STAT["l"] += res == "L"
            if _STAT["n"] % 25 == 0:
                log.info("swarm shadow: %d settled, %d win, %d loss", _STAT["n"], _STAT["w"], _STAT["l"])
        if pair in _PEND or now - _SEEN.get(pair, 0) < 30:
            return
        _SEEN[pair] = now
    up, dn = vote(candles)
    if up + dn == 0:
        return
    ratio = up / (up + dn)
    if ratio >= MIN_RATIO or ratio <= 1 - MIN_RATIO:
        with _LOCK:
            _PEND[pair] = {"t": now, "px": px, "side": "CALL" if ratio >= 0.5 else "PUT", "up": up, "dn": dn, "ratio": ratio}


# ---- 5-minute trend shadow test: same swarm vote, but only WITH the 20/55 EMA trend, settled after 5 min -> table swarm_shadow_5m
EXPIRY5 = 300
_PEND5, _SEEN5, _Q5, _STAT5, _STARTED5 = {}, {}, queue.Queue(), {"n": 0, "w": 0, "l": 0}, [False]


def _writer5():
    import asyncpg
    dsn = _clean(os.environ.get("DATABASE_URL", ""))

    async def main():
        conn, loop = None, asyncio.get_running_loop()
        while True:
            row = await loop.run_in_executor(None, _Q5.get)
            try:
                if conn is None:
                    conn = await asyncpg.connect(dsn)
                    await conn.execute("CREATE TABLE IF NOT EXISTS swarm_shadow_5m (ts BIGINT, pair TEXT, side TEXT, up_votes INT, "
                                       "down_votes INT, ratio REAL, entry DOUBLE PRECISION, exit_px DOUBLE PRECISION, result TEXT)")
                await conn.execute("INSERT INTO swarm_shadow_5m VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9)", *row)
            except Exception as exc:  # noqa: BLE001 - shadow data only
                log.warning("swarm5m: db write failed (%s)", type(exc).__name__)
                conn = None
                await asyncio.sleep(20)

    asyncio.run(main())


def shadow5(candles, pair):
    if not ON or not candles or len(candles) < 60 or not os.environ.get("DATABASE_URL"):
        return
    now, px = time.time(), candles[-1]["c"]
    with _LOCK:
        if not _STARTED5[0]:
            _STARTED5[0] = True
            threading.Thread(target=_writer5, daemon=True, name="swarm5-writer").start()
        p = _PEND5.get(pair)
        if p and now - p["t"] >= EXPIRY5:
            del _PEND5[pair]
            res = "D" if px == p["px"] else ("W" if (px > p["px"]) == (p["side"] == "CALL") else "L")
            _Q5.put((int(p["t"]), pair, p["side"], p["up"], p["dn"], p["ratio"], p["px"], px, res))
            _STAT5["n"] += 1
            _STAT5["w"] += res == "W"
            _STAT5["l"] += res == "L"
            if _STAT5["n"] % 25 == 0:
                log.info("swarm5m shadow: %d settled, %d win, %d loss", _STAT5["n"], _STAT5["w"], _STAT5["l"])
        if pair in _PEND5 or now - _SEEN5.get(pair, 0) < 30:
            return
        _SEEN5[pair] = now
    cl = [x["c"] for x in candles]
    trend = _sgn(_ema(cl, 20)[-1] - _ema(cl, 55)[-1])
    if trend == 0:
        return
    up, dn = vote(candles)
    if up + dn == 0:
        return
    ratio = up / (up + dn)
    side = "CALL" if ratio >= MIN_RATIO else ("PUT" if ratio <= 1 - MIN_RATIO else None)
    if side and (trend > 0) == (side == "CALL"):
        with _LOCK:
            _PEND5[pair] = {"t": now, "px": px, "side": side, "up": up, "dn": dn, "ratio": ratio}
