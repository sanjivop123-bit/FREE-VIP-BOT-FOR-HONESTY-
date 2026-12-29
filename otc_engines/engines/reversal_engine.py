"""ENGINE 3 - Reversal (raw price action only).

A reversal needs: liquidity sweep of a swing extreme + rejection, failed
continuation, CHOCH (close beyond the last opposing swing) with displacement, and
a completed candle after the CHOCH that holds. A big move alone is never enough.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from .common import (Candle, EngineResult, combine_directional, find_swings, mirror,
                     typical_body, typical_span)

ENGINE_NAME = "reversal"


@dataclass
class ReversalConfig:
    swing_n: int = 2
    min_candles: int = 25
    sweep_lookback: int = 10             # sweep candle must be within this many candles
    min_prior_leg_span_mult: float = 2.5 # prior down-leg size (swing high -> sweep low)
    min_sweep_wick_ratio: float = 0.40
    choch_min_body_ratio: float = 0.55
    choch_displacement_mult: float = 1.2
    min_candles_after_choch: int = 1     # need a completed holding candle after CHOCH
    max_candles_after_choch: int = 3
    max_extension_span_mult: float = 3.0
    zone_tol_span_mult: float = 0.40


def _bull_engulf(prev: Candle, cur: Candle) -> bool:
    return prev.is_bear and cur.is_bull and cur.open <= prev.close and cur.close >= prev.open


def _analyze_up(c: List[Candle], cfg: ReversalConfig, sign: int) -> Dict[str, Any]:
    ev: Dict[str, Any] = {}
    span = typical_span(c)
    swings = find_swings(c, cfg.swing_n)
    highs = [s for s in swings if s.kind == "H"]
    lows = [s for s in swings if s.kind == "L"]
    if not highs or len(lows) < 1:
        return {"ok": False, "rejections": ["not enough swing structure"], "evidence": ev}
    last_i = len(c) - 1
    fails: List[str] = []
    # most recent qualifying sweep first
    for s in range(last_i - 1, max(cfg.swing_n, last_i - cfg.sweep_lookback) - 1, -1):
        prior_lows = [l for l in lows if l.idx < s]
        prior_highs = [h for h in highs if h.idx < s]
        if not prior_lows or not prior_highs:
            continue
        ref = prior_lows[-1]
        sc = c[s]
        if not (sc.low < ref.price and sc.close > ref.price):
            continue
        H1 = prior_highs[-1]
        leg = H1.price - sc.low
        if leg < cfg.min_prior_leg_span_mult * span:
            fails.append("prior down-move too small - no real leg to reverse")
            continue
        engulf = _bull_engulf(c[s - 1], sc) or (s + 1 <= last_i and _bull_engulf(sc, c[s + 1]))
        if sc.lower_wick_ratio < cfg.min_sweep_wick_ratio and not engulf:
            fails.append("sweep lacks rejection wick or engulfing candle")
            continue
        if min(x.low for x in c[s + 1:]) < sc.low:
            fails.append("price made a new low after the sweep - continuation did not fail")
            continue
        j = next((i for i in range(s + 1, len(c)) if c[i].close > H1.price), None)
        if j is None:
            fails.append("sweep found but no CHOCH (no close above last lower-high)")
            continue
        cc = c[j]
        disp = cc.body / typical_body(c[:j])
        if cc.body_ratio < cfg.choch_min_body_ratio or not cc.is_bull or disp < cfg.choch_displacement_mult:
            fails.append("CHOCH candle lacks displacement")
            continue
        after = last_i - j
        if after < cfg.min_candles_after_choch:
            fails.append("CHOCH just printed - awaiting a completed holding candle")
            continue
        if after > cfg.max_candles_after_choch:
            fails.append("reversal setup is stale")
            continue
        if any(x.close <= H1.price for x in c[j + 1:]):
            fails.append("price closed back below the CHOCH level - reversal failed")
            continue
        ext = (c[-1].close - H1.price) / span
        if ext > cfg.max_extension_span_mult:
            fails.append("reversal already extended - not chasing")
            continue
        if c[-1].is_bear and c[-1].body_ratio > 0.6:
            fails.append("strong bearish candle after CHOCH")
            continue

        tests = [l for l in lows if abs(l.price - ref.price) <= cfg.zone_tol_span_mult * span]
        ev.update(swept_level=round(sign * ref.price, 5), sweep_low=round(sign * sc.low, 5),
                  sweep_lower_wick_ratio=round(sc.lower_wick_ratio, 2), engulfing=engulf,
                  choch_level=round(sign * H1.price, 5), choch_displacement_x=round(disp, 2),
                  candles_after_choch=after, prior_leg_spans=round(leg / span, 2),
                  level_tests=len(tests), extension_spans=round(ext, 2))
        rea = [f"liquidity sweep below swing low {sign * ref.price:.5f} closed back above it",
               "failed continuation: no new low after the sweep",
               f"CHOCH: close above last lower-high with {disp:.1f}x displacement",
               f"{after} completed candle(s) held above the CHOCH level"]
        pts = 20 + 10 * min(1.0, sc.lower_wick_ratio / 0.6)
        if engulf:
            pts += 10
            rea.append("bullish engulfing structure at the sweep")
        pts += 20 * min(1.0, disp / 2.0)
        pts += 15 + 10
        if len(tests) >= 2:
            pts += 10
            rea.append("swept level had been respected before (support reaction)")
        pts += 5 if ext <= 1.5 else 2
        return {"ok": True, "strength": min(100.0, pts), "reasons": rea, "rejections": [], "evidence": ev}
    if not fails:
        fails.append("no liquidity sweep of a swing low in the recent window")
    return {"ok": False, "rejections": sorted(set(fails)), "evidence": ev}


def analyze(candles: Sequence[Candle], cfg: Optional[ReversalConfig] = None,
            now: Optional[datetime] = None) -> EngineResult:
    cfg = cfg or ReversalConfig()
    c = list(candles)
    if len(c) < cfg.min_candles:
        return EngineResult(ENGINE_NAME, rejections=[f"need >= {cfg.min_candles} candles, got {len(c)}"])
    return combine_directional(ENGINE_NAME, _analyze_up(c, cfg, 1), _analyze_up(mirror(c), cfg, -1))
