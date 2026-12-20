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
import json
import logging
import os
import re
import time
from datetime import datetime, timezone

from telegram.error import BadRequest, RetryAfter, TelegramError

try:
    from telegram import ReplyParameters
except ImportError:  # noqa: BLE001 - older python-telegram-bot
    ReplyParameters = None

log = logging.getLogger("status_monitor")
POOL_FN = None                      # master_v2 sets this to run._pool
RENDER = None                       # master_v2 sets this to run.render_chart (candlestick PNG)
TZ_OFFSET = 0                       # minutes, for the chart time labels
_CHARTS = {}                        # signal key -> chart PNG, waiting to be posted with its result
REFS = {}                           # signal key -> (chat_id, message_id) of the signal post: its result is posted as a reply UNDER it
TARGETS = {}                        # signal key -> (caption, [(chat_id, message_id, is_private_chat)]): the result is written INTO these posts
KB = None                           # master_v2 sets this to the 'Stop signals' keyboard that private signal posts carry
PX = {}                             # signal key -> (entry price, close price) used for the result
_CH_ID = {}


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


def _hhmm(s):
    try:
        h, m = (s or "").strip().split(":")
        return int(h), int(m)
    except ValueError:
        return None


DAILY_AT = _hhmm(os.getenv("SM_DAILY_UTC") or "17:05")      # 24-hour result post (UTC); SM_DAILY_UTC=off disables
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
    await pool.execute("CREATE TABLE IF NOT EXISTS sm_refs (k TEXT PRIMARY KEY, chat BIGINT NOT NULL, mid BIGINT NOT NULL, ts BIGINT NOT NULL)")
    await pool.execute("CREATE TABLE IF NOT EXISTS sm_targets (k TEXT PRIMARY KEY, caption TEXT NOT NULL, msgs TEXT NOT NULL, ts BIGINT NOT NULL)")
    await pool.execute("UPDATE sm_signals SET result='DRAW', note='closed at the entry price (refund)' "
                       "WHERE result='UNKNOWN' AND note LIKE 'closed at the entry price%'")
    _READY = True


def _key(sig):
    return f"{sig['pair']}|{sig['t0']}|{sig['dir']}"


async def _upsert(pool, sig):
    await pool.execute(
        "INSERT INTO sm_signals (k, pair, tf, direction, entry_ts, exp_min, created) "
        "VALUES ($1, $2, $3, $4, $5, $6, $7) ON CONFLICT (k) DO NOTHING",
        _key(sig), str(sig["pair"]), sig.get("tf"), str(sig["dir"]), int(sig["t0"]),
        int(sig.get("exp") or 2), int(sig.get("born") or time.time()))


def _fmt_px(x):
    try:
        return f"{float(x):.6g}"
    except (TypeError, ValueError):
        return "-"


async def save_ref(app, key, chat_id, message_id):
    """master_v2 calls this right after a signal was posted to the channel, so its result can be attached under it."""
    REFS[key] = (int(chat_id), int(message_id))
    while len(REFS) > 500:
        REFS.pop(next(iter(REFS)))
    pool = POOL_FN(app) if POOL_FN else None
    if pool is None:
        return
    try:
        await _ensure(pool)
        await pool.execute("INSERT INTO sm_refs (k, chat, mid, ts) VALUES ($1, $2, $3, $4) "
                           "ON CONFLICT (k) DO UPDATE SET chat=EXCLUDED.chat, mid=EXCLUDED.mid",
                           key, int(chat_id), int(message_id), int(time.time()))
    except Exception as exc:  # noqa: BLE001
        log.warning("signal reference not saved: %s", type(exc).__name__)


async def _get_ref(pool, key):
    if key in REFS:
        return REFS[key]
    try:
        r = await pool.fetchrow("SELECT chat, mid FROM sm_refs WHERE k=$1", key)
    except Exception:  # noqa: BLE001
        return None
    return (int(r["chat"]), int(r["mid"])) if r else None


async def _channel_id(app):
    if not CHANNEL:
        return None
    if "id" not in _CH_ID:
        try:
            _CH_ID["id"] = (await app.bot.get_chat(CHANNEL)).id
        except TelegramError:
            return None
    return _CH_ID["id"]


async def save_targets(app, key, caption, msgs):
    """master_v2 calls this after a signal was sent. msgs = [(chat_id, message_id, is_private_chat)].
    When the result is known it is written INTO these posts (the caption gets a Result line)."""
    clean = [(int(c), int(m), bool(d)) for c, m, d in msgs]
    TARGETS[key] = (caption, clean)
    while len(TARGETS) > 300:
        TARGETS.pop(next(iter(TARGETS)))
    pool = POOL_FN(app) if POOL_FN else None
    if pool is None:
        return
    try:
        await _ensure(pool)
        await pool.execute("INSERT INTO sm_targets (k, caption, msgs, ts) VALUES ($1, $2, $3, $4) "
                           "ON CONFLICT (k) DO UPDATE SET caption=EXCLUDED.caption, msgs=EXCLUDED.msgs",
                           key, caption, json.dumps(clean), int(time.time()))
    except Exception as exc:  # noqa: BLE001
        log.warning("signal targets not saved: %s", type(exc).__name__)


async def _get_targets(pool, key):
    if key in TARGETS:
        return TARGETS[key]
    try:
        r = await pool.fetchrow("SELECT caption, msgs FROM sm_targets WHERE k=$1", key)
        return (r["caption"], [(int(c), int(m), bool(d)) for c, m, d in json.loads(r["msgs"])]) if r else None
    except Exception:  # noqa: BLE001
        return None


def result_line(row):
    head = {"WIN": "✅ WIN", "LOSS": "❌ LOSS", "DRAW": "🤝 DRAW (refund)"}.get(row["result"], "⚠️ Result unavailable")
    return "<b>━━━━━━━━━━━━━━\n📌 Result: " + head + "</b>"


async def _edit_targets(app, pool, row):
    """Writes 'Result: WIN/LOSS' into the signal posts themselves. True only when the channel post (if any) was edited too."""
    t = await _get_targets(pool, row["k"])
    if not t:
        return False
    caption, msgs = t
    new = caption + "\n\n" + result_line(row)
    if len(html.unescape(re.sub(r"<[^>]+>", "", new))) > 1024:                 # Telegram caption limit: fall back to a reply
        return False
    any_ok, ch_ok, ch_seen = False, True, False
    for chat, mid, private in msgs:
        done = False
        for _ in range(2):
            try:
                await app.bot.edit_message_caption(chat_id=chat, message_id=mid, caption=new, parse_mode="HTML",
                                                   reply_markup=KB if private else None)
                done = True
                break
            except RetryAfter as exc:
                ra = exc.retry_after
                await asyncio.sleep(min((ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)) + 1, 60))
            except BadRequest as exc:
                if "not modified" in str(exc).lower():
                    done = True
                else:
                    log.warning("result edit failed: %s", str(exc)[:80])
                break
            except TelegramError as exc:
                log.warning("result edit failed: %s", type(exc).__name__)
                break
        any_ok = any_ok or done
        if not private:
            ch_seen, ch_ok = True, (ch_ok if ch_seen else True) and done
        await asyncio.sleep(0.05)
    return any_ok and ch_ok


def reply_text(row):
    """Short result that is posted as a reply directly under its own signal."""
    head = {"WIN": "✅ WIN", "LOSS": "❌ LOSS", "DRAW": "🤝 DRAW (stake refunded)"}.get(row["result"], "⚠️ Result unavailable")
    dot = "🟢" if row["direction"] == "CALL" else "🔴"
    lines = [head, f"{dot} {row['direction']} · {row['pair']}"]
    px = PX.get(row["k"])
    if px:
        lines.append(f"📈 Entry {_fmt_px(px[0])} → Close {_fmt_px(px[1])}")
    lines.append("ℹ️ Estimated from market candles")
    return "\n".join(lines)


async def _post_reply(app, ref, row, png):
    chat, mid = ref
    kw = {"reply_parameters": ReplyParameters(message_id=mid, allow_sending_without_reply=True)} if ReplyParameters \
        else {"reply_to_message_id": mid, "allow_sending_without_reply": True}
    text = html.escape(reply_text(row))
    try:
        if png:
            await app.bot.send_photo(chat, png, caption=text, parse_mode="HTML", **kw)
        else:
            await app.bot.send_message(chat, text, parse_mode="HTML", **kw)
        return True
    except RetryAfter as exc:
        ra = exc.retry_after
        ra = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
        await asyncio.sleep(min(ra + 1, 60))
    except TelegramError as exc:
        log.warning("result reply failed: %s", type(exc).__name__)
    return False


async def record_result(app, sig, res, candles=None, z=None):
    """res: W (win) / L (loss) / D (closed at entry price) / X (market data never arrived)."""
    if POOL_FN is None:
        return
    pool = POOL_FN(app)
    if pool is None:
        return
    await _ensure(pool)
    await _upsert(pool, sig)
    if sig.get("entry_px") is not None:
        PX[_key(sig)] = (sig["entry_px"], sig.get("close_px"))
        while len(PX) > 300:
            PX.pop(next(iter(PX)))
    result, note = {"W": ("WIN", None), "L": ("LOSS", None),
                    "D": ("DRAW", "closed at the entry price (refund)"),
                    "X": ("UNKNOWN", "no result received")}[res]
    now = int(time.time())
    # a late result may also correct an earlier "no result received" (and is announced again if still fresh)
    await pool.execute(
        "UPDATE sm_signals SET result=$2, note=$3, resolved=$4, "
        "announced=CASE WHEN result='PENDING' THEN announced ELSE (created < $5) END "
        "WHERE k=$1 AND (result='PENDING' OR (result='UNKNOWN' AND note='no result received'))",
        _key(sig), result, note, now, now - MAX_AGE_MIN * 60)
    if candles and RENDER and result in ("WIN", "LOSS", "DRAW"):      # chart that ends at the result candle
        try:
            idx = next((i for i, c in enumerate(candles) if c is z), None)
            cs = candles[: idx + 1] if idx is not None else candles
            title = f"{sig['pair']} {str(sig.get('tf') or '1min').replace('min', 'M')}"
            _CHARTS[_key(sig)] = await asyncio.to_thread(RENDER, cs, str(sig["dir"]), title, TZ_OFFSET)
            while len(_CHARTS) > 40:
                _CHARTS.pop(next(iter(_CHARTS)))
        except Exception as exc:  # noqa: BLE001
            log.warning("result chart failed: %s", type(exc).__name__)


async def _window(pool):
    since = int(time.time() - SESSION_HOURS * 3600)
    return [dict(r) for r in await pool.fetch(
        "SELECT k, pair, tf, direction, entry_ts, result, note, resolved FROM sm_signals "
        "WHERE entry_ts >= $1 ORDER BY entry_ts DESC", since)]


# ----------------------------------------------------------------------------- text
def _counts(rows):
    c = {"WIN": 0, "LOSS": 0, "DRAW": 0, "PENDING": 0, "UNKNOWN": 0}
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
        out.append(f"Status: Partial results ({total - c['PENDING'] - c['UNKNOWN']} of {total} confirmed)")
    return out


FOOT = "ℹ️ Estimated from market candles · not financial advice"
LINE = "━" * 16


def _bold(s):
    out = []
    for ch in str(s):
        if "A" <= ch <= "Z":
            out.append(chr(0x1D5D4 + ord(ch) - 65))
        elif "a" <= ch <= "z":
            out.append(chr(0x1D5EE + ord(ch) - 97))
        elif "0" <= ch <= "9":
            out.append(chr(0x1D7EC + ord(ch) - 48))
        else:
            out.append(ch)
    return "".join(out)


def _upto(rows, row):
    return [row] + [r for r in rows if r["k"] != row["k"] and r["entry_ts"] <= row["entry_ts"]]


def _stat_lines(c):
    return [f"✅ Wins {c['WIN']}  |  ❌ Losses {c['LOSS']}" + (f"  |  🤝 Draws {c['DRAW']}" if c["DRAW"] else ""),
            f"⏳ Pending {c['PENDING']}  |  ⚠️ Unknown {c['UNKNOWN']}",
            f"🎯 Win rate {_rate(c)}"]


def result_text(rows, row):
    """One message for one finished signal. rows = session rows (newest first)."""
    upto = _upto(rows, row)
    streak = _streak(upto, False)
    res = row["result"]
    tf = TF_LABEL.get(row["tf"], row["tf"] or "-")
    when = datetime.fromtimestamp(row["entry_ts"], timezone.utc).strftime("%H:%M UTC")
    if res == "WIN":
        verdict = "✅ WIN"
    elif res == "LOSS":
        verdict = "❌ LOSS"
    elif res == "DRAW":
        verdict = "🤝 DRAW (closed at the entry price, stake refunded)"
    else:
        verdict = "⚠️ Result unavailable" + (f" ({row['note']})" if row.get("note") else "")
    c = _counts(rows)
    dot = "🟢" if row["direction"] == "CALL" else "🔴"
    lines = [f"📊 {_bold('LIVE SIGNAL UPDATE')}", LINE, f"💱 {row['pair']}",
             f"{dot} {row['direction']}  ·  ⏱ {tf}  ·  🕐 {when}", f"🏁 Result: {verdict}",
             f"🔗 Recent: {_recent(upto)}", LINE, f"📈 {_bold('SESSION')} (last {SESSION_HOURS:g}h)",
             f"🧾 Total signals {len(rows)}"] + _stat_lines(c)
    lines += _partial_lines(c, len(rows))
    if res == "LOSS":
        lines.append("Status: Last signal ended in a loss (win streak reset)")
    elif res == "DRAW":
        lines.append("Status: Draw - not a win or a loss (win streak reset)")
    elif res == "WIN" and streak >= STREAK_TARGET:
        lines.append(f"Status: {streak} wins in a row (no guarantee for future signals)")
    elif res == "WIN":
        lines.append("Status: Last signal won")
    else:
        lines.append("Status: Result could not be confirmed")
    lines += [LINE, FOOT]
    return "\n".join(lines)


def streak_card(rows, row):
    """Short, shareable card. Only for a WIN that reaches the streak target."""
    if row["result"] != "WIN":
        return None
    n = _streak(_upto(rows, row), False)
    if n < STREAK_TARGET:
        return None
    shown = min(n, 10)
    ticks = " ".join(["✅"] * shown) + (f"  +{n - shown}" if n > shown else "")
    c = _counts(rows)
    return "\n".join([f"🔥 {_bold('CONSISTENCY')}: {_bold(n)} {_bold('WINS')} 🔥", LINE, ticks, "",
                      f"🏆 {n} wins in a row",
                      f"📊 Session: ✅ {c['WIN']} | ❌ {c['LOSS']}" + (f" | 🤝 {c['DRAW']}" if c["DRAW"] else "") + f" | ⏳ {c['PENDING']} | ⚠️ {c['UNKNOWN']}",
                      f"🎯 Win rate {_rate(c)}", LINE, "ℹ️ Estimated results · no guarantee"])


def summary_text(rows):
    c = _counts(rows)
    lines = [f"📊 {_bold('SESSION SUMMARY')} · last {SESSION_HOURS:g}h", LINE,
             f"🧾 Total signals {len(rows)}"] + _stat_lines(c)
    lines += [f"🔥 Win streak {_streak(rows, True)}", f"🔗 Recent: {_recent(rows)}"]
    extra = _partial_lines(c, len(rows))
    lines += extra if extra else ["Status: All results confirmed"]
    lines += [LINE, FOOT]
    return "\n".join(lines)


def _verdict(w, l):
    return "Profit ✅" if w > l else ("Loss ❌" if l > w else "Even ➖")


def photo_caption(row, w, l):
    """Chart caption: the pair's 24h tally in the channel style + this signal's own result."""
    tf = TF_LABEL.get(row["tf"], row["tf"] or "-")
    when = datetime.fromtimestamp(row["entry_ts"], timezone.utc).strftime("%H:%M UTC")
    dot = "🟢" if row["direction"] == "CALL" else "🔴"
    res = {"WIN": "✅ WIN", "LOSS": "❌ LOSS"}.get(row["result"], "🤝 DRAW (stake refunded)")
    return "\n".join([f"📅 {row['pair']} {_verdict(w, l)}", "", f"Win: {w}  |  Loss: {l}", "",
                      f"🏁 This signal: {res}  ·  {dot} {row['direction']}  ·  ⏱ {tf}  ·  🕐 {when}"])


def daily_text(rows):
    """rows: (pair, result, n). Same layout as the bot's /result 24 command."""
    per = {}
    for pair, result, n in rows:
        per.setdefault(pair, {"WIN": 0, "LOSS": 0, "DRAW": 0})[result] = n
    w = sum(v["WIN"] for v in per.values())
    l = sum(v["LOSS"] for v in per.values())
    d = sum(v["DRAW"] for v in per.values())
    lines = [f"📅 LAST 24 HOURS {_verdict(w, l)}", "", f"Win: {w}  |  Loss: {l}", ""]
    for pair, v in sorted(per.items(), key=lambda kv: -(kv[1]["WIN"] + kv[1]["LOSS"])):
        if v["WIN"] + v["LOSS"]:
            lines.append(f"{pair} {_verdict(v['WIN'], v['LOSS'])}  Win: {v['WIN']} | Loss: {v['LOSS']}")
    if d:
        lines += ["", f"🤝 Draws (refunded): {d}"]
    lines += ["", "(estimated from market candles; your broker's price can differ slightly)"]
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
    if not CHANNEL:                       # no separate channel: results are shown only under each signal
        return True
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


async def _post_photo(app, png, caption):
    if not CHANNEL:
        return True
    try:
        await app.bot.send_photo(CHANNEL, png, caption=html.escape(caption), parse_mode="HTML")
        return True
    except RetryAfter as exc:
        ra = exc.retry_after
        ra = ra.total_seconds() if hasattr(ra, "total_seconds") else float(ra)
        await asyncio.sleep(min(ra + 1, 60))
    except TelegramError as exc:
        log.warning("channel photo failed: %s", type(exc).__name__)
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


async def _expire_stale(pool, pending):
    """PENDING -> UNKNOWN only when the bot is no longer tracking the signal (it is not in its live list)."""
    now = int(time.time())
    live = {_key(s) for s in pending}
    rows = await pool.fetch("SELECT k FROM sm_signals WHERE result='PENDING' AND entry_ts + COALESCE(exp_min, 2) * 60 + $1 < $2",
                            UNKNOWN_AFTER_MIN * 60, now)
    for r in rows:
        if r["k"] not in live:
            await pool.execute("UPDATE sm_signals SET result='UNKNOWN', note='no result received', resolved=$2 "
                               "WHERE k=$1 AND result='PENDING'", r["k"], now)


async def _reconcile(pool):
    """The bot's own settlement table (master_outcomes) is the source of truth for WIN/LOSS."""
    now = int(time.time())
    await pool.execute(
        "UPDATE sm_signals s SET result = CASE o.r WHEN 'W' THEN 'WIN' ELSE 'LOSS' END, note=NULL, resolved=$1, "
        "announced=(s.created < $2) FROM master_outcomes o "
        "WHERE o.k = s.k AND s.result IN ('PENDING', 'UNKNOWN')", now, now - MAX_AGE_MIN * 60)


_REHYDRATED = False


async def _rehydrate(pool, pending):
    """After a restart, hand recent unsettled signals back to the bot so its own settlement can finish them."""
    global _REHYDRATED
    if _REHYDRATED:
        return
    _REHYDRATED = True
    now = int(time.time())
    live = {_key(s) for s in pending}
    rows = await pool.fetch(
        "SELECT k, pair, tf, direction, entry_ts, exp_min FROM sm_signals WHERE entry_ts > $1 AND "
        "(result='PENDING' OR (result='UNKNOWN' AND note='no result received'))", now - 3 * 3600)
    for r in rows:
        if r["k"] in live:
            continue
        pending.append({"pair": r["pair"], "dir": r["direction"], "t0": int(r["entry_ts"]),
                        "exp": int(r["exp_min"] or 2), "tf": r["tf"], "born": time.time()})
        await pool.execute("UPDATE sm_signals SET result='PENDING', note=NULL, resolved=NULL, announced=FALSE "
                           "WHERE k=$1 AND result='UNKNOWN'", r["k"])
        _KNOWN.add(r["k"])
    if rows:
        log.info("status monitor restored %d unsettled signal(s)", len(rows))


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
        win = await _window(pool)
        row = dict(r)
        png = _CHARTS.get(row["k"])
        ok, replied = False, False
        edited = False
        try:                                                                    # result goes INTO the signal post itself
            edited = await _edit_targets(app, pool, row)
        except Exception as exc:  # noqa: BLE001
            log.warning("result edit crashed: %s", type(exc).__name__)
        if edited:
            ok = True
            _CHARTS.pop(row["k"], None)
        ref = None if edited else await _get_ref(pool, row["k"])
        if ref:                                                                 # result goes right UNDER its own signal
            replied = await _post_reply(app, ref, row, png)
            cid = await _channel_id(app)
            ok = replied and (cid is None or cid == ref[0])                     # same channel: nothing more to post
        if not ok:
            if png:                                                                 # chart + result (channel style)
                since = int(time.time()) - 86400
                t = {x["result"]: x["n"] for x in await pool.fetch(
                    "SELECT result, count(*) AS n FROM sm_signals WHERE pair=$1 AND entry_ts >= $2 "
                    "AND result IN ('WIN', 'LOSS') GROUP BY result", row["pair"], since)}
                ok = await _post_photo(app, png, photo_caption(row, t.get("WIN", 0), t.get("LOSS", 0)))
                if ok:
                    _CHARTS.pop(row["k"], None)
            else:                                                                   # no chart (e.g. after a restart): text
                ok = await _post(app, result_text(win, row))
        if replied:
            ok = True
            _CHARTS.pop(row["k"], None)
        if not ok:
            await pool.execute("UPDATE sm_signals SET announced=FALSE, tries=tries+1 WHERE k=$1", r["k"])
            return                                                              # retry on the next cycle
        card = streak_card(win, dict(r))
        if card:                                                                # separate, shareable streak card
            await asyncio.sleep(1.5)
            if not await _post(app, card):
                await asyncio.sleep(5)
                await _post(app, card)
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


async def _daily(app, pool):
    if not DAILY_AT:
        return
    n = datetime.now(timezone.utc)
    if (n.hour, n.minute) < DAILY_AT:
        return
    key = f"daily:{n.date().isoformat()}"
    if await pool.fetchval("SELECT 1 FROM sm_posted WHERE k=$1", key):
        return
    rows = await pool.fetch(
        "SELECT pair, result, count(*) AS n FROM sm_signals WHERE entry_ts >= $1 "
        "AND result IN ('WIN', 'LOSS', 'DRAW') GROUP BY pair, result", int(time.time()) - 86400)
    if not rows:
        return
    if not await pool.fetchrow("INSERT INTO sm_posted (k, ts) VALUES ($1, $2) ON CONFLICT DO NOTHING RETURNING k", key, int(time.time())):
        return
    if not await _post(app, daily_text([(r["pair"], r["result"], r["n"]) for r in rows])):
        await pool.execute("DELETE FROM sm_posted WHERE k=$1", key)


async def _cycle(app, pending, st):
    pool = POOL_FN(app) if POOL_FN else None
    if pool is None:
        return
    await _ensure(pool)
    await _register(pool, pending)
    await _reconcile(pool)
    await _rehydrate(pool, pending)
    await _expire_stale(pool, pending)
    now = time.time()
    if not CHANNEL:
        st.update(ok=True, at=now)
    elif st["ok"] is None or now - st["at"] >= (1800 if st["ok"] else 60):
        ok, msg = await check_channel(app)
        if ok != st["ok"]:
            log.warning("status monitor channel check: %s", msg)
        st.update(ok=ok, at=now)
    if not st["ok"]:
        return
    await _announce(app, pool)
    await _summary(app, pool)
    await _daily(app, pool)


async def monitor_loop(app, pending):
    if not CHANNEL:
        log.info("status monitor: no separate channel - WIN/LOSS result goes under each signal")
    st = {"ok": None, "at": 0.0}
    while True:
        try:
            await _cycle(app, pending, st)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001  - the signal bot must never be affected
            log.warning("status monitor cycle failed: %s", type(exc).__name__)
        await asyncio.sleep(5)


async def status_text(app, test=False):
    if not CHANNEL:
        pool = POOL_FN(app) if POOL_FN else None
        lines = ["📡 Result monitor: ON", "WIN/LOSS result is written under each signal after the expiry (no separate channel)."]
        if pool is not None:
            await _ensure(pool)
            c = _counts(await _window(pool))
            lines.append(f"Session: ✅ {c['WIN']} | ❌ {c['LOSS']} | ⏳ {c['PENDING']} | ⚠️ {c['UNKNOWN']}")
        return "\n".join(lines)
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
