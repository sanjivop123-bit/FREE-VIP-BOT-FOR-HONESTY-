"""ENGINE 4 - Time with movement (raw OHLC + timestamps).

Speed and acceleration are derived from close-to-close price change divided by the
real seconds between candle timestamps. Time only gates validity (setup age); it is
never a reason to signal on its own.
"""
from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime
from statistics import median
from typing import Any, Dict, List, Optional, Sequence

from .common import Candle, EngineResult, combine_directional, mirror, typical_span

ENGINE_NAME = "time"


@dataclass
class TimeMovementConfig:
    min_candles: int = 25
    expiry_seconds: int = 120
    max_setup_age_seconds: float = 90.0
    window: int = 5                       # candles for consistency/efficiency
    min_consistency: float = 0.6          # share of window candles in signal direction
    min_efficiency: float = 0.5           # net move / path length
    min_expected_move_span_mult: float = 0.8  # projected move over expiry vs typical span
    compression_ratio: float = 0.6        # recent median span / earlier median span
    expansion_mult: float = 1.6           # last span vs compression median span
    exhaustion_span_mult: float = 6.0     # net move over 8 candles beyond this = overextended


def _tf_seconds(c: Sequence[Candle]) -> float:
    return (c[-1].ts - c[-2].ts).total_seconds()


def _analyze_up(c: List[Candle], cfg: TimeMovementConfig, now: Optional[datetime], sign: int) -> Dict[str, Any]:
    ev: Dict[str, Any] = {}
    rej: List[str] = []
    span = typical_span(c, 30)
    tf = _tf_seconds(c)
    if tf <= 0:
        return {"ok": False, "rejections": ["invalid timestamps"], "evidence": ev}

    # speed (price/sec) between consecutive candle timestamps, and acceleration
    speeds = []
    for a, b in zip(c[-9:-1], c[-8:]):
        dt = (b.ts - a.ts).total_seconds()
        speeds.append((b.close - a.close) / dt)
    dt_last = (c[-1].ts - c[-2].ts).total_seconds()
    accel = (speeds[-1] - speeds[-2]) / dt_last
    ev.update(speed_last=round(sign * speeds[-1], 6), speed_prev=round(sign * speeds[-2], 6),
              acceleration=round(sign * accel, 8))

    w = c[-cfg.window:]
    ups = sum(1 for x in w if x.is_bull)
    consistency = ups / len(w)
    closes = [x.close for x in c[-(cfg.window + 1):]]
    path = sum(abs(b - a) for a, b in zip(closes, closes[1:]))
    net = closes[-1] - closes[0]
    efficiency = net / path if path > 0 and net > 0 else 0.0
    ev.update(consistency=round(consistency, 2), efficiency=round(efficiency, 2))

    net3 = c[-1].close - c[-4].close
    dt3 = (c[-1].ts - c[-4].ts).total_seconds()
    expected = (net3 / dt3) * cfg.expiry_seconds
    ev["projected_move_over_expiry_spans"] = round(expected / span, 2)

    # compression -> expansion
    comp = c[-8:-1]
    earlier = c[-30:-8] if len(c) >= 30 else c[:-8]
    comp_med = median(x.span for x in comp[-5:])
    earlier_med = median(x.span for x in earlier) if earlier else comp_med
    compressed = comp_med < cfg.compression_ratio * earlier_med
    last = c[-1]
    expansion = (compressed and last.span >= cfg.expansion_mult * comp_med and last.is_bull
                 and last.body_ratio >= 0.6 and last.close > max(x.high for x in comp[-5:]))
    ev.update(compressed=compressed, expansion_breakout=expansion)

    # exhaustion
    net8 = c[-1].close - c[-9].close
    s3 = speeds[-3:]
    decelerating = all(v > 0 for v in s3) and s3[0] > s3[1] > s3[2]
    exhausted = (net8 > cfg.exhaustion_span_mult * span) or (
        decelerating and (last.upper_wick_ratio >= 0.4 or last.body < 0.5 * c[-2].body))
    ev["exhausted"] = exhausted

    # validity at the time of analysis (gate only)
    age = None
    if now is not None:
        age = (now - (last.ts + (last.ts - c[-2].ts))).total_seconds()
        ev["setup_age_seconds"] = round(age, 1)
        if age > cfg.max_setup_age_seconds:
            rej.append(f"setup too old ({age:.0f}s since last candle closed)")
        if age < -1:
            rej.append("last candle has not closed yet")

    steady = consistency >= cfg.min_consistency and efficiency >= cfg.min_efficiency and last.is_bull and accel >= -1e-9 * 0 - 1e-4 * span / tf / tf
    if not (steady or expansion):
        if consistency < cfg.min_consistency:
            rej.append(f"directional consistency too low ({consistency:.2f})")
        if efficiency < cfg.min_efficiency:
            rej.append(f"choppy/inefficient movement (efficiency {efficiency:.2f})")
        if not last.is_bull:
            rej.append("last candle not in signal direction")
        if accel < 0:
            rej.append("movement decelerating")
        if not rej:
            rej.append("no steady directional movement or compression-expansion")
    if expected < cfg.min_expected_move_span_mult * span:
        rej.append("projected movement over 2-minute expiry is insufficient")
    if exhausted:
        rej.append("movement exhaustion (over-extended or decelerating with rejection)")
    if rej:
        return {"ok": False, "rejections": rej, "evidence": ev}

    rea = []
    pts = 20 * min(1.0, consistency / 0.8)
    pts += 20 * min(1.0, efficiency / 0.8)
    rea.append(f"{ups}/{len(w)} recent candles in direction, path efficiency {efficiency:.2f}")
    if expansion:
        pts += 20
        rea.append("short-term compression followed by sudden range expansion with a closing break")
    else:
        pts += 20 if accel >= 0 else 10
        rea.append("speed steady or accelerating across candle timestamps")
    pts += 20 * min(1.0, (expected / span) / 2.0)
    rea.append(f"projected move over expiry ~{expected / span:.1f} typical candle spans")
    pts += 10 if compressed else 5
    pts += 10 if age is None or age <= cfg.max_setup_age_seconds / 2 else 5
    return {"ok": True, "strength": min(100.0, pts), "reasons": rea, "rejections": [], "evidence": ev}


def analyze(candles: Sequence[Candle], cfg: Optional[TimeMovementConfig] = None,
            now: Optional[datetime] = None) -> EngineResult:
    cfg = cfg or TimeMovementConfig()
    c = list(candles)
    if len(c) < cfg.min_candles:
        return EngineResult(ENGINE_NAME, rejections=[f"need >= {cfg.min_candles} candles, got {len(c)}"])
    return combine_directional(ENGINE_NAME, _analyze_up(c, cfg, now, 1), _analyze_up(mirror(c), cfg, now, -1))
