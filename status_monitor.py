"""Signal Status Monitor - small add-on for the FREE VIP BOT.

Watches the signals the bot already creates and the results it already settles (master_v2.settle_pair),
stores them in the existing PostgreSQL database and posts plain-text status updates to a SEPARATE Telegram
channel. It never trades, never invents a WIN: a result is WIN/LOSS only when the bot's own market-candle
settlement produced it; otherwise it stays PENDING or becomes UNKNOWN.

Environment variables (all optional except SM_CHANNEL_ID):
  SM_CHANNEL_ID        channel id (-100...) or @username of the NEW channel. Not set = module is OFF.
  SM_SUMMARY_MIN       minutes between session summaries            (default 13)
  SM_SESSION_HOURS     hours covered by the "session" statistics     (default 12)
  SM_STREAK_TARGET     consecutive wins that trigger the streak post (default 4)
  SM_MAX_AGE_MIN       results older than this are not posted late   (default 120)
  SM_UNKNOWN_AFTER_MIN minutes after expiry before PENDING -> UNKNOWN (default 30)
"""
import asyncio
import html
import logging
import os
import time
from datetime import datetime, timezone

from telegram.error import RetryAfter, TelegramError

log = logging.getLogger("status_monitor")
POOL_FN = None                      # master_v2 sets this to run._pool


def _num(name, default, cast=int):
    try:
        return cast((os.getenv(name) or "").strip() or default)
    except ValueError:
        return default


_raw = (os.getenv("SM_CHANNEL_ID") or "").strip()
try:
    CHANNEL = int(_raw) if _raw else None
except ValueError:
    CHANNEL = _raw
SUMMARY_MIN = max(1, _num("SM_SUMMARY_MIN", 13))
SESSION_HOURS = max(1.0, _num("SM_SESSION_HOURS", 12, float))
STREAK_TARGET = max(2, _num("SM_STREAK_TARGET", 4))
MAX_AGE_MIN = max(5, _num("SM_MAX_AGE_MIN", 120))
UNKNOWN_AFTER_MIN = max(5, _num("SM_UNKNOWN_AFTER_MIN", 30))
TF_LABEL = {"1min": "1 Minute", "5min": "5 Minutes"}
_READY = False
_KNOWN = set()


# ----------------------------------------------------------------------------- storage
async def _ensure(pool):
    global _READY
    if _READY:
        return
    await pool.execute(
        "CREATE TABLE IF NOT EXISTS sm_signals (k TEXT PRIMARY KEY, pair TEXT NOT NULL, tf TEXT, "
        "direction TEXT NOT NULL, entry_ts BIGINT NOT NULL, exp_min INT, result TEXT NOT NULL DEFAULT 'PENDING', "
        "note TEXT, announced BOOLEAN NOT NULL DEFAULT FALSE, tries INT NOT NULL DEFAULT 0, "
        "created BIGINT NOT NULL, resolved BIGINT)")
    await pool.execute("CREATE TABLE IF NOT EXISTS sm_posted (k TEXT PRIMARY KEY, ts BIGINT NOT NULL)")
    _READY = True


def _key(sig):
    return f"{sig['pair']}|{sig['t0']}|{sig['dir']}"


async def _upsert(pool, sig):
    await pool.execute(
        "INSERT INTO sm_signals (k, pair, tf, direction, entry_ts, exp_min, created) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (k) DO NOTHING",
        _key(sig), str(sig["pair"]), sig.get("tf"), str(sig["dir"]), int(sig["t0"]),
        int(sig.get("exp") or 2), int(sig.get("born") or time.time()))


async def record_result(app, sig, res):
    """res: W (win) / L (loss) / D (closed at entry price) / X (market data never arrived)."""
    if not CHANNEL or POOL_FN is None:
        return
    pool = POOL_FN(app)
    if pool is None:
        return
    await _ensure(pool)
    await _upsert(pool, sig)
    result, note = {"W": ("WIN", None), "L": ("LOSS", None),
                    "D": ("UNKNOWN", "closed at the entry price (even)"),
                    "X": ("UNKNOWN", "market data unavailable")}[res]
    await pool.execute("UPDATE sm_signals SET result=$2, note=$3, resolved=$4 WHERE k=$1 AND result='PENDING'",
                       _key(sig), result, note, int(time.time()))


async def _window(pool):
    since = int(time.time() - SESSION_HOURS * 3600)
    return [dict(r) for r in await pool.fetch(
        "SELECT k, pair, tf, direction, entry_ts, result, note, resolved FROM sm_signals "
        "WHERE entry_ts >= $1 ORDER BY entry_ts DESC", since)]


# ----------------------------------------------------------------------------- text
def _counts(rows):
    c = {"WIN": 0, "LOSS": 0, "PENDING": 0, "UNKNOWN": 0}
    for r in rows:
        c[r["result"]] = c.get(r["result"], 0) + 1
    return c


def _rate(c):
    done = c["WIN"] + c["LOSS"]
    return f"{c['WIN'] * 100 / done:.1f}% ({done} completed)" if done else "N/A (no completed results yet)"


def _streak(rows_desc, skip_pending):
    i = 0
    if skip_pending:
        while i < len(rows_desc) and rows_desc[i]["result"] == "PENDING":
            i += 1
    n = 0
    while i < len(rows_desc) and rows_desc[i]["result"] == "WIN":
        n += 1
        i += 1
    return n


def _recent(rows_desc, n=5):
    return " → ".join(r["result"] for r in reversed(rows_desc[:n])) or "-"


def _block(rows):
    c = _counts(rows)
    lines = [f"Total Signals: {len(rows)}", f"Wins: {c['WIN']}", f"Losses: {c['LOSS']}",
             f"Pending: {c['PENDING']}", f"Unknown: {c['UNKNOWN']}", f"Win Rate: {_rate(c)}"]
    return c, lines


def _partial_lines(c, total):
    out = []
    if c["PENDING"]:
        out.append(f"⏳ Waiting for result: {c['PENDING']} signal(s)")
    if c["UNKNOWN"]:
        out.append(f"⚠️ Result unavailable: {c['UNKNOWN']} signal(s)")
    if c["PENDING"] or c["UNKNOWN"]:
        out.append(f"Status: Partial results ({c['WIN'] + c['LOSS']} of {total} confirmed)")
    return out


FOOT = "ℹ️ Estimated from market candles; the broker price can differ. Not financial advice."


def result_text(rows, row):
    """One message for one finished signal. rows = session rows (newest first)."""
    upto = [row] + [r for r in rows if r["k"] != row["k"] and r["entry_ts"] <= row["entry_ts"]]
    streak = _streak(upto, False)
    res = row["result"]
    tf = TF_LABEL.get(row["tf"], row["tf"] or "-")
    when = datetime.fromtimestamp(row["entry_ts"], timezone.utc).strftime("%H:%M UTC")
    if res == "WIN" and streak >= STREAK_TARGET:
        head = f"🔥 Consistency Update: {streak} Consecutive Wins"
    else:
        head = "📊 LIVE SIGNAL UPDATE"
    if res == "WIN":
        verdict = "✅ WIN"
    elif res == "LOSS":
        verdict = "❌ LOSS"
    else:
        verdict = "⚠️ Result unavailable" + (f" ({row['note']})" if row.get("note") else "")
    c, block = _block(rows)
    lines = [head, "", f"Pair: {row['pair']}", f"Direction: {row['direction']}", f"Timeframe: {tf}",
             f"Entry: {when}", f"Result: {verdict}", f"Recent Results: {_recent(upto)}"]
    if res == "WIN" and streak >= STREAK_TARGET:
        lines.append(f"🔥 Consistency: {streak} Consecutive Wins")
    lines += ["", f"Session Summary (last {SESSION_HOURS:g}h):"] + block
    lines += _partial_lines(c, len(rows))
    if res == "LOSS":
        lines.append("Status: Last signal ended in a loss (win streak reset)")
    elif res == "WIN" and streak >= STREAK_TARGET:
        lines.append(f"Status: {streak} wins in a row (no guarantee for future signals)")
    elif res == "WIN":
        lines.append("Status: Last signal won")
    else:
        lines.append("Status: Result could not be confirmed")
    lines += ["", FOOT]
    return "\n".join(lines)


def summary_text(rows):
    c, block = _block(rows)
    lines = [f"📊 SESSION SUMMARY (last {SESSION_HOURS:g}h)", ""] + block
    lines += [f"Current Win Streak: {_streak(rows, True)}", f"Recent Results: {_recent(rows)}"]
    extra = _partial_lines(c, len(rows))
    lines += extra if extra else ["Status: All results confirmed"]
    lines += ["", FOOT]
    return "\n".join(lines)


# ----------------------------------------------------------------------------- telegram
async def check_channel(app):
    try:
        me = await app.bot.get_chat_member(CHANNEL, app.bot.id)
    except TelegramError as exc:
        return False, f"cannot read the channel ({type(exc).__name__}) - add the bot as admin"
    st = getattr(me, "status", "")
    if st == "creator" or (st == "administrator" and getattr(me, "can_post_messages", True) is not False):
        return True, "ok"
    return False, "the bot needs admin rights with 'Post messages'"


async def _post(app, text):
    try:
        await app.bot.send_message(CHANNEL, html.escape(text), parse_mode="HTML")
        return True
    except RetryAfter as exc:
        ra = exc.retry_after
        ra = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
        await asyncio.sleep(min(ra + 1, 60))
    except TelegramError as exc:
        log.warning("channel post failed: %s", type(exc).__name__)
    return False


# ----------------------------------------------------------------------------- loop
async def _register(pool, pending):
    for sig in list(pending):
        k = _key(sig)
        if k not in _KNOWN:
            await _upsert(pool, sig)
            _KNOWN.add(k)
    if len(_KNOWN) > 5000:
        _KNOWN.clear()


async def _expire_stale(pool):
    now = int(time.time())
    await pool.execute(
        "UPDATE sm_signals SET result='UNKNOWN', note='no result received', resolved=$1 "
        "WHERE result='PENDING' AND entry_ts + COALESCE(exp_min, 2) * 60 + $2 < $1", now, UNKNOWN_AFTER_MIN * 60)


async def _announce(app, pool):
    cutoff = int(time.time()) - MAX_AGE_MIN * 60
    await pool.execute("UPDATE sm_signals SET announced=TRUE WHERE result<>'PENDING' AND NOT announced "
                       "AND COALESCE(resolved, created) < $1", cutoff)          # too old: never post late
    rows = await pool.fetch("SELECT * FROM sm_signals WHERE result<>'PENDING' AND NOT announced AND tries < 5 "
                            "ORDER BY COALESCE(resolved, created) LIMIT 5")
    for r in rows:
        got = await pool.fetchrow("UPDATE sm_signals SET announced=TRUE WHERE k=$1 AND NOT announced RETURNING k", r["k"])
        if not got:
            continue                                                            # already claimed: no duplicate
        ok = await _post(app, result_text(await _window(pool), dict(r)))
        if not ok:
            await pool.execute("UPDATE sm_signals SET announced=FALSE, tries=tries+1 WHERE k=$1", r["k"])
            return                                                              # retry on the next cycle
        await asyncio.sleep(1.5)


async def _summary(app, pool):
    now = int(time.time())
    key = f"summary:{now // (SUMMARY_MIN * 60)}"
    if await pool.fetchval("SELECT 1 FROM sm_posted WHERE k=$1", key):
        return
    rows = await _window(pool)
    if not rows:
        return
    last = await pool.fetchval("SELECT max(ts) FROM sm_posted WHERE k LIKE 'summary:%'") or 0
    if not await pool.fetchval("SELECT count(*) FROM sm_signals WHERE created > $1 OR COALESCE(resolved, 0) > $1", last):
        return                                                                  # nothing new since the last summary
    if not await pool.fetchrow("INSERT INTO sm_posted (k, ts) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING k", key, now):
        return
    if not await _post(app, summary_text(rows)):
        await pool.execute("DELETE FROM sm_posted WHERE k=$1", key)             # try again next cycle


async def _cycle(app, pending, st):
    pool = POOL_FN(app) if POOL_FN else None
    if pool is None:
        return
    await _ensure(pool)
    await _register(pool, pending)
    await _expire_stale(pool)
    now = time.time()
    if st["ok"] is None or now - st["at"] >= (1800 if st["ok"] else 60):
        ok, msg = await check_channel(app)
        if ok != st["ok"]:
            log.warning("status monitor channel check: %s", msg)
        st.update(ok=ok, at=now)
    if not st["ok"]:
        return
    await _announce(app, pool)
    await _summary(app, pool)


async def monitor_loop(app, pending):
    if not CHANNEL:
        log.info("status monitor is OFF (SM_CHANNEL_ID not set)")
        while True:
            await asyncio.sleep(3600)
    st = {"ok": None, "at": 0.0}
    while True:
        try:
            await _cycle(app, pending, st)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  - the signal bot must never be affected
            log.warning("status monitor cycle failed: %s", type(exc).__name__)
        await asyncio.sleep(20)


async def status_text(app, test=False):
    if not CHANNEL:
        return "📡 Status monitor: OFF\nAdd SM_CHANNEL_ID in Render (channel id or @username) and redeploy."
    ok, msg = await check_channel(app)
    pool = POOL_FN(app) if POOL_FN else None
    lines = ["📡 Status monitor: ON", f"Channel: {CHANNEL}",
             "Channel permission: " + ("✅ OK" if ok else "❌ " + msg), f"Summary every: {SUMMARY_MIN} min",
             f"Session window: {SESSION_HOURS:g}h", f"Streak message at: {STREAK_TARGET} wins"]
    if pool is None:
        lines.append("Database: ❌ not available (DATABASE_URL needed)")
    else:
        await _ensure(pool)
        c = _counts(await _window(pool))
        lines.append(f"Session: ✅ {c['WIN']} | ❌ {c['LOSS']} | ⏳ {c['PENDING']} | ⚠️ {c['UNKNOWN']}")
    if test:
        lines.append("Test post: " + ("✅ sent" if ok and await _post(app, "✅ Signal Status Monitor connected.") else "❌ not sent"))
    else:
        lines.append("Send /monitor test to post a test line in the channel.")
    return "\n".join(lines)
