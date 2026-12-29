"""Shared raw-OHLC price-action helpers for the Part 3 engines.

No indicators (RSI/MACD/EMA/SMA/Bollinger/Stochastic/ADX/ATR/MA crossovers) are
used anywhere in this package. `typical_span` is simply the median high-low of
recent candles and is used only to size thresholds relative to the instrument's
current candle scale.
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from statistics import median
from typing import Any, Dict, List, Optional, Sequence, Tuple

CALL = "CALL"
PUT = "PUT"
NO_TRADE = "NO TRADE"

EPS = 1e-12


@dataclass(frozen=True)
class Candle:
    """One OHLC candle. `ts` is the candle OPEN time (timezone-aware, UTC)."""

    ts: datetime
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0

    @property
    def body(self) -> float:
        return abs(self.close - self.open)

    @property
    def span(self) -> float:
        return self.high - self.low

    @property
    def upper_wick(self) -> float:
        return self.high - max(self.open, self.close)

    @property
    def lower_wick(self) -> float:
        return min(self.open, self.close) - self.low

    @property
    def is_bull(self) -> bool:
        return self.close > self.open

    @property
    def is_bear(self) -> bool:
        return self.close < self.open

    @property
    def body_ratio(self) -> float:
        return self.body / self.span if self.span > EPS else 0.0

    @property
    def upper_wick_ratio(self) -> float:
        return self.upper_wick / self.span if self.span > EPS else 0.0

    @property
    def lower_wick_ratio(self) -> float:
        return self.lower_wick / self.span if self.span > EPS else 0.0


def candles_from_dicts(rows: Sequence[Dict[str, Any]]) -> List[Candle]:
    """Adapter: list of dicts with datetime/open/high/low/close -> Candle list.

    Accepts keys `ts`/`datetime`/`time` (datetime or ISO string, or epoch seconds).
    """
    out: List[Candle] = []
    for r in rows:
        raw = r.get("ts", r.get("datetime", r.get("time")))
        if isinstance(raw, (int, float)):
            ts = datetime.fromtimestamp(raw, tz=timezone.utc)
        elif isinstance(raw, str):
            ts = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        else:
            ts = raw
        out.append(Candle(ts, float(r["open"]), float(r["high"]), float(r["low"]),
                          float(r["close"]), float(r.get("volume", 0.0) or 0.0)))
    return out


def mirror(candles: Sequence[Candle]) -> List[Candle]:
    """Price-negated copy so one 'bullish' analysis serves both directions."""
    return [Candle(c.ts, -c.open, -c.low, -c.high, -c.close, c.volume) for c in candles]


@dataclass
class EngineResult:
    engine: str
    decision: str = NO_TRADE
    strength: float = 0.0  # internal 0-100 setup-quality score. NOT a probability.
    reasons: List[str] = field(default_factory=list)
    rejections: List[str] = field(default_factory=list)
    evidence: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "engine": self.engine,
            "decision": self.decision,
            "strength": round(self.strength, 2),
            "reasons": list(self.reasons),
            "rejections": list(self.rejections),
            "evidence": self.evidence,
        }


_FLIP = {"higher": "lower", "lower": "higher", "above": "below", "below": "above",
         "bullish": "bearish", "bearish": "bullish", "resistance": "support", "support": "resistance",
         "upper": "lower", "high": "low", "low": "high", "highs": "lows", "lows": "highs",
         "up": "down", "down": "up", "upward": "downward", "downward": "upward"}


def _flip_word(m: "re.Match[str]") -> str:
    w = m.group(0)
    if w.lower() in ("low", "high") and m.string[max(0, m.start() - 4):m.start()] == "too ":
        return w  # magnitude word ("too low"), not a price direction
    f = _FLIP.get(w.lower())
    if f is None:
        return w
    return f.capitalize() if w[0].isupper() else f


def flip_text(text: str) -> str:
    """Translate mirrored-space wording (bullish analysis of negated prices) back to
    real-direction wording, e.g. 'higher highs' -> 'lower lows'."""
    return re.sub(r"[A-Za-z]+", _flip_word, text)


def _flip_keys(ev: Dict[str, Any]) -> Dict[str, Any]:
    out: Dict[str, Any] = {}
    for k, v in ev.items():
        nk = "_".join(_FLIP.get(part, part) for part in k.split("_"))
        out[nk] = _flip_keys(v) if isinstance(v, dict) else v
    return out


def combine_directional(engine: str, up: Dict[str, Any], down: Dict[str, Any]) -> EngineResult:
    """Merge the bullish-space result and the mirrored (bearish) result.

    `down` was computed on price-negated candles, so its wording/evidence keys are
    flipped back to real-direction terms here."""
    d_rea = [flip_text(x) for x in down.get("reasons", [])]
    d_rej = [flip_text(x) for x in down.get("rejections", [])]
    d_ev = _flip_keys(down.get("evidence", {}))
    if up["ok"] and down["ok"]:
        return EngineResult(engine, NO_TRADE, 0.0, [],
                            ["both directions qualified simultaneously - ambiguous"],
                            {"up": up["evidence"], "down": d_ev})
    if up["ok"]:
        return EngineResult(engine, CALL, up["strength"], up["reasons"], [], up["evidence"])
    if down["ok"]:
        return EngineResult(engine, PUT, down["strength"], d_rea, [], d_ev)
    return EngineResult(engine, NO_TRADE, 0.0, [],
                        [f"CALL side: {r}" for r in up["rejections"]]
                        + [f"PUT side: {r}" for r in d_rej],
                        {"up": up["evidence"], "down": d_ev})


# ----------------------------------------------------------------- measurements
def typical_span(candles: Sequence[Candle], n: int = 20) -> float:
    vals = [c.span for c in candles[-n:] if c.span > 0]
    return max(median(vals), 1e-9) if vals else 1e-9


def typical_body(candles: Sequence[Candle], n: int = 20) -> float:
    vals = [c.body for c in candles[-n:]]
    return max(median(vals), 1e-9) if vals else 1e-9


@dataclass(frozen=True)
class Swing:
    idx: int
    price: float
    kind: str  # "H" or "L"


def find_swings(candles: Sequence[Candle], n: int = 2) -> List[Swing]:
    """Fractal swings. A swing at i needs n candles on EACH side, so a swing is
    only reported once it is confirmed by n later completed candles (no look-ahead)."""
    out: List[Swing] = []
    for i in range(n, len(candles) - n):
        left = candles[i - n:i]
        right = candles[i + 1:i + n + 1]
        h = candles[i].high
        if h > max(c.high for c in left) and h >= max(c.high for c in right):
            out.append(Swing(i, h, "H"))
        l = candles[i].low
        if l < min(c.low for c in left) and l <= min(c.low for c in right):
            out.append(Swing(i, l, "L"))
    return out


def classify_structure(candles: Sequence[Candle], n: int = 2) -> Dict[str, Any]:
    """'up' (HH+HL), 'down' (LH+LL) or 'sideways'/'unclear' from raw swings."""
    swings = find_swings(candles, n)
    highs = [s for s in swings if s.kind == "H"]
    lows = [s for s in swings if s.kind == "L"]
    info: Dict[str, Any] = {"structure": "sideways", "swing_highs": len(highs), "swing_lows": len(lows)}
    if len(highs) < 2 or len(lows) < 2 or not candles:
        info["structure"] = "unclear"
        info["note"] = "not enough confirmed swings"
        return info
    h1, h2, l1, l2 = highs[-2], highs[-1], lows[-2], lows[-1]
    last_close = candles[-1].close
    info.update(last_highs=[h1.price, h2.price], last_lows=[l1.price, l2.price])
    if h2.price > h1.price and l2.price > l1.price:
        info["structure"] = "up" if last_close >= l2.price else "sideways"
    elif h2.price < h1.price and l2.price < l1.price:
        info["structure"] = "down" if last_close <= h2.price else "sideways"
    return info


# ------------------------------------------------------------------ data quality
def validate_candles(
    candles: Sequence[Candle],
    tf_seconds: int,
    now: datetime,
    max_age_seconds: float,
    min_count: int,
    check_window: int = 40,
) -> Tuple[List[Candle], List[str]]:
    """Return (completed candles, issues). Any issue means the data is unusable.

    * Trailing candles that have not closed yet (ts + tf > now) are dropped and
      never used as confirmation (info only, not an issue).
    * Duplicates, out-of-order stamps, gaps, invalid OHLC and stale data are issues.
    """
    issues: List[str] = []
    if now.tzinfo is None:
        return [], ["NAIVE_NOW: 'now' must be timezone-aware"]
    usable = list(candles)
    if any(c.ts.tzinfo is None for c in usable):
        return [], ["NAIVE_TIMESTAMP: candle timestamps must be timezone-aware"]

    tf = timedelta(seconds=tf_seconds)
    while usable and usable[-1].ts + tf > now:
        usable.pop()  # incomplete (or future) candle: never confirmation

    for i, c in enumerate(usable):
        if not (c.high >= max(c.open, c.close) and c.low <= min(c.open, c.close) and c.high >= c.low):
            issues.append(f"INVALID_OHLC at {c.ts.isoformat()}")
            break

    window = usable[-check_window:]
    for a, b in zip(window, window[1:]):
        if b.ts == a.ts:
            issues.append(f"DUPLICATE_CANDLE at {b.ts.isoformat()}")
        elif b.ts < a.ts:
            issues.append(f"OUT_OF_ORDER at {b.ts.isoformat()}")
        elif b.ts - a.ts > tf:
            missing = int((b.ts - a.ts) / tf) - 1
            issues.append(f"MISSING_CANDLES: {missing} missing before {b.ts.isoformat()}")
        elif b.ts - a.ts < tf:
            issues.append(f"IRREGULAR_INTERVAL at {b.ts.isoformat()}")

    if len(usable) < min_count:
        issues.append(f"INSUFFICIENT_DATA: {len(usable)} completed candles, need {min_count}")
    if usable:
        age = (now - (usable[-1].ts + tf)).total_seconds()
        if age > max_age_seconds:
            issues.append(f"STALE_DATA: last completed candle closed {age:.0f}s ago (max {max_age_seconds:.0f}s)")
    else:
        issues.append("NO_COMPLETED_CANDLES")
    return usable, issues
