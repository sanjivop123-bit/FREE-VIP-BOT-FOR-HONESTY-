"""ENGINE 2 - Breakout (raw price action only).

A breakout is only accepted when a candle CLOSES beyond a clearly tested zone with
a strong, displacing body, and later completed candles confirm it (follow-through
and/or a successful retest). A brief cross of a level never produces a signal.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Any, Dict, List, Optional, Sequence

from .common import (Candle, EngineResult, combine_directional, find_swings, mirror,
                     typical_span)

ENGINE_NAME = "breakout"


@dataclass
class BreakoutConfig:
    swing_n: int = 2
    min_candles: int = 25
    zone_tol_span_mult: float = 0.40     # swing highs within this of each other form one zone
    min_touches: int = 2
    min_touch_separation: int = 3        # candles between distinct tests
    min_body_ratio: float = 0.60
    max_breakout_wick_ratio: float = 0.25
    displacement_mult: float = 1.3       # breakout body vs median of prior 10 bodies
    max_candles_after_break: int = 6
    max_extension_span_mult: float = 4.0 # do not chase far beyond the zone
    min_close_buffer_span_mult: float = 0.10


def _find_zone(c: List[Candle], cfg: BreakoutConfig, span: float) -> Optional[Dict[str, Any]]:
    highs = [s for s in find_swings(c, cfg.swing_n) if s.kind == "H"]
    tol = cfg.zone_tol_span_mult * span
    best = None
    for anchor in reversed(highs):
        cluster = [s for s in highs if abs(s.price - anchor.price) <= tol]
        # keep only tests separated enough in time
        cluster.sort(key=lambda s: s.idx)
        kept = [cluster[0]]
        for s in cluster[1:]:
            if s.idx - kept[-1].idx >= cfg.min_touch_separation:
                kept.append(s)
        if len(kept) >= cfg.min_touches:
            cand = {"touches": len(kept), "last_idx": kept[-1].idx,
                    "top": max(s.price for s in kept), "bottom": min(s.price for s in kept)}
            if best is None or (cand["touches"], cand["last_idx"]) > (best["touches"], best["last_idx"]):
                best = cand
    return best


def _analyze_up(c: List[Candle], cfg: BreakoutConfig, sign: int) -> Dict[str, Any]:
    ev: Dict[str, Any] = {}
    span = typical_span(c)
    zone = _find_zone(c, cfg, span)
    if zone is None:
        return {"ok": False, "rejections": ["no clearly tested resistance zone (need repeated level tests)"], "evidence": ev}
    top, bottom = zone["top"], zone["bottom"]
    ev.update(zone_top=round(sign * top, 5), zone_bottom=round(sign * bottom, 5), touches=zone["touches"])
    buf = cfg.min_close_buffer_span_mult * span

    b_idx = next((i for i in range(zone["last_idx"] + 1, len(c)) if c[i].close > top + buf), None)
    if b_idx is None:
        pierced = any(x.high > top for x in c[zone["last_idx"] + 1:])
        msg = ("price wicked through the zone but never closed beyond it (sweep/rejection) - not a breakout"
               if pierced else "no candle has closed beyond the zone")
        return {"ok": False, "rejections": [msg], "evidence": ev}

    bc = c[b_idx]
    k = len(c) - 1 - b_idx
    ev["candles_after_break"] = k
    if k == 0:
        return {"ok": False, "rejections": ["breakout candle is the latest candle - awaiting follow-through/retest"], "evidence": ev}
    if k > cfg.max_candles_after_break:
        return {"ok": False, "rejections": ["breakout is stale (too many candles ago)"], "evidence": ev}

    rej: List[str] = []
    prior_bodies = [x.body for x in c[max(0, b_idx - 10):b_idx]]
    ref_body = median(prior_bodies) if prior_bodies else span * 0.3
    disp = bc.body / ref_body if ref_body > 0 else 0.0
    ev.update(breakout_body_ratio=round(bc.body_ratio, 2), breakout_upper_wick_ratio=round(bc.upper_wick_ratio, 2),
              displacement_x=round(disp, 2))
    if not bc.is_bull or bc.body_ratio < cfg.min_body_ratio:
        rej.append(f"weak breakout candle body ({bc.body_ratio:.2f})")
    if bc.upper_wick_ratio > cfg.max_breakout_wick_ratio:
        rej.append(f"breakout candle shows upper-wick rejection ({bc.upper_wick_ratio:.2f})")
    if disp < cfg.displacement_mult:
        rej.append(f"insufficient breakout displacement ({disp:.2f}x recent body)")

    post = c[b_idx + 1:]
    back_inside = [x for x in post if x.close <= top]
    if back_inside:
        rej.append("false breakout: a later candle closed back inside/below the zone")
    last = c[-1]
    retest_held = any(x.low <= top + cfg.zone_tol_span_mult * span and x.close > top for x in post)
    continuation = last.close > bc.close and last.is_bull
    ev.update(retest_held=retest_held, continuation=continuation)
    if not (retest_held or continuation):
        rej.append("no follow-through or successful retest after breakout")
    if not last.is_bull or last.close <= c[-2].close:
        rej.append("last candle does not confirm (not bullish continuation)")
    if last.upper_wick_ratio > 0.4:
        rej.append("last candle shows rejection wick above")
    ext = (last.close - top) / span
    ev["extension_spans"] = round(ext, 2)
    if ext > cfg.max_extension_span_mult:
        rej.append("price already extended far beyond the zone - not chasing")
    # a sweep right before the breakout: spike above, close below zone, within 3 candles before b
    sweeps = [x for x in c[max(0, b_idx - 3):b_idx] if x.high > top and x.close <= top and x.upper_wick_ratio >= 0.5]
    if sweeps:
        rej.append("liquidity-sweep style rejection just before breakout - suspicious")

    if rej:
        return {"ok": False, "rejections": rej, "evidence": ev}

    rea = [f"resistance zone tested {zone['touches']} times",
           f"breakout candle closed beyond zone with {bc.body_ratio:.2f} body ratio and {disp:.1f}x displacement"]
    pts = 10 + 5 * min(3, zone["touches"] - 1)
    pts += 10 if (top - bottom) <= cfg.zone_tol_span_mult * span else 5
    pts += 15 * min(1.0, bc.body_ratio / 0.8)
    pts += 15 * min(1.0, disp / 2.0)
    pts += 15
    rea.append("follow-through: no candle closed back inside the zone")
    if retest_held:
        pts += 15
        rea.append("retest of the zone held")
    elif continuation:
        pts += 10
        rea.append("continuation beyond breakout close")
    pts += 10 if ext <= 2.0 else 5
    pts += 5
    return {"ok": True, "strength": min(100.0, pts), "reasons": rea, "rejections": [], "evidence": ev}


def analyze(candles: Sequence[Candle], cfg: Optional[BreakoutConfig] = None,
            now: Optional[datetime] = None) -> EngineResult:
    cfg = cfg or BreakoutConfig()
    c = list(candles)
    if len(c) < cfg.min_candles:
        return EngineResult(ENGINE_NAME, rejections=[f"need >= {cfg.min_candles} candles, got {len(c)}"])
    return combine_directional(ENGINE_NAME, _analyze_up(c, cfg, 1), _analyze_up(mirror(c), cfg, -1))
