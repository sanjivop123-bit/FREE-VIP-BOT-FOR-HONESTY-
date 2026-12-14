"""Live tick -> 1M candle layer (same idea as OTC-SIGNALS otcbot/tickfeed.py).
Asking Quotex for history one pair at a time is slow and often returns old candles ("stale").
This follows the pairs once, builds candles from the live quote stream and serves them from memory.
When a pair has no live data, get() returns None and the old request path is used. LIVE_CANDLES=0 turns it off."""
import asyncio
import logging
import os
import time
from datetime import datetime, timezone

log = logging.getLogger("honesty-bot")
ENABLED = os.environ.get("LIVE_CANDLES", "1") != "0"
MIN_BARS, KEEP, LIVE_SEC = 150, 400, 20      # strong_evaluate needs at least 120 candles
_ticks, _hist, _born, _last = {}, {}, {}, {}


def fix_row(o, h, l, c):
    """API-Quotex reads history candles with close and low swapped; close < low shows that case."""
    if c < l:
        l, c = c, l
    return [o, h, l, c]


def add_tick(sym, ts, price, now):
    if not price > 0:
        return
    if abs(ts - now) > 5:
        ts = now
    t = int(ts) // 60 * 60
    if now - _last.get(sym, 0) > LIVE_SEC:
        _born[sym] = t                       # first candle after a gap is partial: never used
    _last[sym] = now
    d = _ticks.setdefault(sym, {})
    b = d.get(t)
    if b is None:
        d[t] = [price, price, price, price]
        for k in sorted(d)[:-KEEP]:
            del d[k]
    else:
        b[1], b[2], b[3] = max(b[1], price), min(b[2], price), price


def merge(sym, candles, now):
    d = _hist.setdefault(sym, {})
    for c in candles or []:
        t = int(c.timestamp.timestamp())
        if t + 60 <= now:
            d[t] = fix_row(float(c.open), float(c.high), float(c.low), float(c.close))
    for k in sorted(d)[:-KEEP]:
        del d[k]


def _closed(sym, now):
    cut = int(now) // 60 * 60
    born = _born.get(sym)
    m = {t: v for t, v in _ticks.get(sym, {}).items() if born is not None and born < t < cut}
    m.update({t: v for t, v in _hist.get(sym, {}).items() if t < cut})
    run = []
    for t in sorted(m, reverse=True):
        if run and run[-1] - t != 60:
            break
        run.append(t)
    return [(t, m[t]) for t in reversed(run)]


def get(sym, count, now=None):
    now = time.time() if now is None else now
    if not ENABLED or now - _last.get(sym, 0) > LIVE_SEC:
        return None
    rows = _closed(sym, now)
    if len(rows) < MIN_BARS or rows[-1][0] < int(now) // 60 * 60 - 120:
        return None
    return [{"t": datetime.fromtimestamp(t, tz=timezone.utc), "o": v[0], "h": v[1], "l": v[2], "c": v[3]}
            for t, v in rows[-count:]]


def patch(client_class):
    """Listen to the quote stream. Must run before the client object is created."""
    if not ENABLED or getattr(client_class, "_live_patched", False) or not hasattr(client_class, "_on_quote_stream"):
        return
    original = client_class._on_quote_stream

    async def on_quote(self, data):
        try:
            if isinstance(data, (list, tuple)):
                now = time.time()
                for q in data:
                    if isinstance(q, (list, tuple)) and len(q) >= 3 and isinstance(q[0], str):
                        ts = float(q[1])
                        add_tick(q[0].replace("_OTC", "_otc"), ts / 1000.0 if ts > 1e11 else ts, float(q[2]), now)
        except Exception:  # noqa: BLE001
            pass
        return await original(self, data)

    client_class._on_quote_stream = on_quote
    client_class._live_patched = True


async def _send(client, msg):
    km = getattr(client, "_keep_alive_manager", None)
    if getattr(client, "_is_persistent", False) and km:
        await km.send_message(msg)
    else:
        await client._websocket.send_message(msg)


async def maintain(qx, symbols):
    """Every 3 s: follow the scan-list pairs and fill missing history (3 at a time)."""
    followed, retry, client_id, last_log = {}, {}, None, 0.0
    while ENABLED:
        try:
            client = qx.client
            if client is not None and qx._connected():
                if id(client) != client_id:
                    client_id = id(client)
                    followed.clear()
                syms = symbols()
                for s in syms:
                    if time.time() - followed.get(s, 0) > 90:
                        await _send(client, '42["instruments/follow","%s"]' % s)
                        followed[s] = time.time()
                        await asyncio.sleep(0.05)
                need = [s for s in syms if get(s, 1) is None and retry.get(s, 0) < time.time()][:3]

                async def warm(s):
                    retry[s] = time.time() + 30
                    merge(s, await asyncio.wait_for(client._request_candles(s, 60, 200, None), 20), time.time())

                await asyncio.gather(*(warm(s) for s in need), return_exceptions=True)
                if time.time() - last_log > 120:
                    last_log = time.time()
                    log.info("live candles: ready %d/%d pairs", sum(get(s, 1) is not None for s in syms), len(syms))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001
            log.warning("live candles error: %s", type(exc).__name__)
        await asyncio.sleep(3)
