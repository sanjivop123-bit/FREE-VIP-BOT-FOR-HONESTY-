"""OTC-SIGNALS strategy, ported 1:1 as the Honesty bot's own brain (no AI, no indicators).
Same two engines as the OTC bot: TREND WITH MOMENTUM and TREND REVERSAL (sweep + CHoCH + holding candle),
each may signal alone, 5M structure must agree (a reversal may go against it), engine strength >= 55, setup score >= 60.
Input  : closed 1M candles [{"t": datetime(UTC, open time), "o","h","l","c"}], oldest first.
Output : the dict the bot already uses {"score": +-4/5, "direction", "flat", "analysis"}  (None = nothing to say).
Env (same names as the OTC bot): PA_MIN_SCORE (60), PA_ENGINE_STRENGTH (55), PA_STRONG_SOLO (80), PA_RELAX=1 (looser patterns)."""
import os
import sys
from datetime import datetime, timedelta, timezone
from typing import Dict, List

_SE = os.path.join(os.path.dirname(os.path.abspath(__file__)), "otc_engines")
if _SE not in sys.path:
    sys.path.insert(0, _SE)

from engines.common import CALL, PUT, Candle  # noqa: E402
from master_signal_engine import MasterConfig, MasterSignalEngine  # noqa: E402

_MASTER = None
HTF_SEC = 300
HTF_MIN_BARS = 20


def _master():
    global _MASTER
    if _MASTER is None:
        kw = dict(min_score=float(os.getenv("PA_MIN_SCORE", "60")),
                  min_engine_strength=float(os.getenv("PA_ENGINE_STRENGTH", "55")),
                  min_confirmations=1, strong_solo_strength=float(os.getenv("PA_STRONG_SOLO", "80")))
        if os.getenv("PA_RELAX", "0") == "1":
            from engines.reversal_engine import ReversalConfig
            from engines.trend_engine import TrendConfig
            kw["engine_configs"] = {
                "trend": TrendConfig(min_leg_span_mult=1.5, min_body_ratio=0.45, max_signal_wick_ratio=0.45,
                                     pullback_min=0.15, pullback_max=0.75, displacement_mult=1.1),
                "reversal": ReversalConfig(min_prior_leg_span_mult=1.8, min_sweep_wick_ratio=0.30,
                                           choch_min_body_ratio=0.45, choch_displacement_mult=1.0)}
        m = MasterSignalEngine(MasterConfig(**kw))
        m.cfg.engine_weights = {"trend": 1.0, "reversal": 1.0}
        m.cfg.required_any_of = ("trend", "reversal")
        full = m._run_engines
        m._run_engines = lambda c1, now: {k: v for k, v in full(c1, now).items() if k in ("trend", "reversal")}
        _MASTER = m
    return _MASTER


def _utc(t):
    if isinstance(t, datetime):
        return t if t.tzinfo else t.replace(tzinfo=timezone.utc)
    return datetime.fromtimestamp(int(t), tz=timezone.utc)


def _to_candles(rows) -> List[Candle]:
    by_t: Dict[int, Candle] = {}
    for r in rows:
        ts = _utc(r["t"])
        by_t[int(ts.timestamp())] = Candle(ts, float(r["o"]), float(r["h"]), float(r["l"]), float(r["c"]))
    return [by_t[k] for k in sorted(by_t)]


def _htf(c1: List[Candle]) -> List[Candle]:
    """Newest unbroken run of complete 5M candles built from the 1M candles."""
    buckets: Dict[int, List[Candle]] = {}
    for c in c1:
        buckets.setdefault(int(c.ts.timestamp()) // HTF_SEC * HTF_SEC, []).append(c)
    out: List[Candle] = []
    last_t = None
    for t in sorted(buckets, reverse=True):
        m = sorted(buckets[t], key=lambda x: x.ts)
        if len(m) != 5 or (last_t is not None and last_t - t != HTF_SEC):
            if out:
                break
            continue
        out.append(Candle(datetime.fromtimestamp(t, tz=timezone.utc), m[0].open, max(x.high for x in m),
                          min(x.low for x in m), m[-1].close))
        last_t = t
    return out[::-1]


def evaluate(candles, pair="?"):
    c1 = _to_candles(candles)
    if len(c1) < 40:
        return None
    c5 = _htf(c1)
    if len(c5) < HTF_MIN_BARS:
        return None
    now = c1[-1].ts + timedelta(seconds=63)          # just after the last 1M candle closed
    out = _master().evaluate(str(pair), c1, c5, now)
    if out.get("decision") not in (CALL, PUT):
        why = [r for r in out.get("reasons", []) if not r.startswith("DATA_QUALITY")]
        return {"score": 0, "direction": "CALL", "flat": False,
                "analysis": ("OTC strategy: no setup - " + why[0]) if why else "OTC strategy: no setup"}
    sc100 = float(out.get("score", 0))
    score = 5 if sc100 >= 80 else 4
    engines = "+".join(out.get("confirming_engines", []))
    reasons = [r.split(": ", 1)[-1] for r in out.get("reasons", [])][:4]
    text = f"OTC strategy ({engines}, setup {sc100:.0f}/100): " + "; ".join(reasons)
    return {"score": score if out["decision"] == CALL else -score,
            "direction": "CALL" if out["decision"] == CALL else "PUT", "flat": False, "analysis": text[:380]}
