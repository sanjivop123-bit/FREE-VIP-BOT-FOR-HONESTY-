"""ENGINE 1 - Trend with momentum (raw price action only)."""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from statistics import mean
from typing import Any, Dict, List, Optional, Sequence

from .common import (Candle, EngineResult, combine_directional, find_swings, mirror,
                     typical_body, typical_span)

ENGINE_NAME = "trend"


@dataclass
class TrendConfig:
    swing_n: int = 2
    min_candles: int = 25
    min_leg_span_mult: float = 2.0       # impulse leg must be >= this many typical candle spans
    min_body_ratio: float = 0.55         # signal candle body / range
    max_signal_wick_ratio: float = 0.35  # rejection wick on the signal candle
    pullback_min: float = 0.20           # retracement of last impulse leg
    pullback_max: float = 0.65
    displacement_mult: float = 1.3       # body vs typical body for continuation breaks
    sr_conflict_span_mult: float = 1.0   # opposing swing level closer than this -> conflict
    max_consecutive: int = 6             # do not chase over-extended runs
    weakening_ratio: float = 0.55        # later-half body / earlier-half body below this = weakening


def _weakening(seg: Sequence[Candle]) -> Optional[float]:
    if len(seg) < 6:
        return None
    half = len(seg) // 2
    first = mean(c.body for c in seg[:half])
    second = mean(c.body for c in seg[-half:])
    return second / first if first > 0 else None


def _analyze_up(c: List[Candle], cfg: TrendConfig, sign: int) -> Dict[str, Any]:
    rej: List[str] = []
    rea: List[str] = []
    ev: Dict[str, Any] = {}
    span = typical_span(c)
    swings = find_swings(c, cfg.swing_n)
    highs = [s for s in swings if s.kind == "H"]
    lows = [s for s in swings if s.kind == "L"]
    if len(highs) < 2 or len(lows) < 2:
        return {"ok": False, "rejections": ["not enough confirmed swing points"], "evidence": ev}
    h1, h2, l1, l2 = highs[-2], highs[-1], lows[-2], lows[-1]
    ev["swing_highs"] = [round(sign * h1.price, 5), round(sign * h2.price, 5)]
    ev["swing_lows"] = [round(sign * l1.price, 5), round(sign * l2.price, 5)]
    if not (h2.price > h1.price and l2.price > l1.price):
        return {"ok": False, "rejections": ["no clean higher-high/higher-low structure"], "evidence": ev}
    last = c[-1]
    if last.close < l2.price:
        return {"ok": False, "rejections": ["structure broken: close below last higher-low"], "evidence": ev}

    # most recent impulse leg: last swing low before last swing high -> that swing high
    H = h2
    legs_lows = [s for s in lows if s.idx < H.idx]
    if not legs_lows:
        return {"ok": False, "rejections": ["no impulse leg origin found"], "evidence": ev}
    L = legs_lows[-1]
    leg = H.price - L.price
    ev["impulse_leg_spans"] = round(leg / span, 2)
    if leg < cfg.min_leg_span_mult * span:
        return {"ok": False, "rejections": ["impulse leg too small to be a meaningful trend"], "evidence": ev}

    after = c[H.idx + 1:]
    min_low_after = min(x.low for x in after)
    depth = (H.price - min_low_after) / leg
    ev["pullback_depth"] = round(depth, 3)
    prev = c[-2]

    case_a = (cfg.pullback_min <= depth <= cfg.pullback_max and min_low_after > L.price
              and last.close > prev.high and last.close < H.price)
    case_b = last.close > H.price and last.body >= cfg.displacement_mult * typical_body(c[:-1])
    ev["setup"] = "pullback_resumption" if case_a else ("displacement_continuation" if case_b else "none")
    if not (case_a or case_b):
        rej.append("no pullback-resumption and no displacement continuation on last candle")

    # candle quality
    if not last.is_bull or last.body_ratio < cfg.min_body_ratio:
        rej.append(f"signal candle body weak (ratio {last.body_ratio:.2f})")
    if last.upper_wick_ratio > cfg.max_signal_wick_ratio:
        rej.append(f"upper-wick rejection on signal candle ({last.upper_wick_ratio:.2f})")
    ev["last_body_ratio"] = round(last.body_ratio, 2)
    ev["last_upper_wick_ratio"] = round(last.upper_wick_ratio, 2)

    # consecutive movement / overextension
    consec = 0
    for x in reversed(c):
        if x.is_bull:
            consec += 1
        else:
            break
    ev["consecutive_bullish"] = consec
    if consec > cfg.max_consecutive:
        rej.append(f"move over-extended ({consec} consecutive candles) - not chasing")

    # momentum weakening on the impulse (or the run into a continuation break)
    seg = c[L.idx:H.idx + 1] if case_a else c[-7:-1]
    wk = _weakening(seg)
    ev["momentum_ratio"] = None if wk is None else round(wk, 2)
    weak = wk is not None and wk < cfg.weakening_ratio
    if weak:
        rej.append(f"momentum weakening (later bodies {wk:.2f}x earlier)")

    # conflicting resistance just above price
    near_res = [s for s in highs if s.price > last.close and (s.price - last.close) < cfg.sr_conflict_span_mult * span]
    if near_res:
        rej.append("conflicting resistance within one candle span above price")
    ev["nearest_resistance_gap_spans"] = (
        round(min((s.price - last.close) for s in highs if s.price > last.close) / span, 2)
        if any(s.price > last.close for s in highs) else None)

    if rej:
        return {"ok": False, "rejections": rej, "evidence": ev}

    # points (internal setup quality, 0-100)
    pts = 20
    rea.append("higher highs and higher lows confirmed")
    if len(highs) >= 3 and len(lows) >= 3 and highs[-3].price < h1.price and lows[-3].price < l1.price:
        pts += 5
        rea.append("third consecutive higher swing on both sides")
    if case_a:
        pts += 20
        rea.append(f"pullback {depth:.0%} of impulse held above prior higher-low, then resumed")
    else:
        pts += 20
        rea.append("close beyond last swing high with displacement body")
    pts += 15 * min(1.0, last.body_ratio / 0.8)
    rea.append(f"strong body ({last.body_ratio:.2f} of range)")
    pts += 10 * max(0.0, 1 - last.upper_wick_ratio / cfg.max_signal_wick_ratio)
    if consec >= 2:
        pts += 10
        rea.append(f"{consec} consecutive bullish candles")
    pts += 10 if (wk is None or wk >= 0.9) else 5
    pts += 10
    rea.append("no conflicting resistance nearby")
    return {"ok": True, "strength": min(100.0, pts), "reasons": rea, "rejections": [], "evidence": ev}


def analyze(candles: Sequence[Candle], cfg: Optional[TrendConfig] = None,
            now: Optional[datetime] = None) -> EngineResult:
    cfg = cfg or TrendConfig()
    c = list(candles)
    if len(c) < cfg.min_candles:
        return EngineResult(ENGINE_NAME, rejections=[f"need >= {cfg.min_candles} candles, got {len(c)}"])
    up = _analyze_up(c, cfg, 1)
    down = _analyze_up(mirror(c), cfg, -1)
    return combine_directional(ENGINE_NAME, up, down)
