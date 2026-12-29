"""MASTER SIGNAL ENGINE.

Combines the four independent price-action engines into CALL / PUT / NO TRADE.

IMPORTANT: `score` is an internal setup-quality score (0-100) built from the engines'
rule-based checks. It is NOT a win probability. A score of 80 does not mean an 80%
chance of winning. Signal generation only: no order execution, no martingale, no
recovery trading, no stake escalation.
"""
from __future__ import annotations

import json
import threading
import uuid
from dataclasses import dataclass, field, asdict
from datetime import datetime, timedelta, timezone
from typing import Any, Dict, List, Optional, Sequence

from engines import breakout_engine, reversal_engine, time_movement_engine, trend_engine
from engines.common import (CALL, NO_TRADE, PUT, Candle, EngineResult, classify_structure,
                            validate_candles)

STATUS_PENDING = "PENDING_ENTRY"        # advance notice sent, awaiting entry-time revalidation
STATUS_CONFIRMED = "CONFIRMED_AT_ENTRY"  # revalidated at planned entry time
STATUS_CANCELLED = "CANCELLED"           # conditions changed / invalid at entry
STATUS_REJECTED = "REJECTED"             # NO TRADE at analysis time

DISCLAIMER = ("Score is an internal setup-quality rating, not a probability of winning. "
              "No outcome is guaranteed.")


@dataclass
class MasterConfig:
    entry_tf_seconds: int = 60           # entry analysis timeframe: 1 minute
    htf_seconds: int = 300               # higher-timeframe context: 5 minutes
    expiry_seconds: int = 120            # intended expiry: 2 minutes
    advance_notice_seconds: int = 60     # notification lead; NOT the entry time
    entry_max_delay_seconds: int = 10    # revalidation allowed up to this long after planned entry
    entry_early_tolerance_seconds: int = 2
    max_entry_data_age_seconds: float = 20.0   # last completed 1m candle must be this fresh
    max_htf_data_age_seconds: float = 420.0
    min_entry_candles: int = 30
    min_htf_candles: int = 20
    engine_weights: Dict[str, float] = field(default_factory=lambda: {
        "trend": 1.0, "breakout": 1.0, "reversal": 1.0, "time": 0.8})
    min_engine_strength: float = 55.0    # an engine only "confirms" at/above this
    min_confirmations: int = 2
    required_any_of: Sequence[str] = ("trend", "breakout", "reversal")  # structure-based engine required
    min_score: float = 60.0
    # A breakout / reversal at or above this strength may signal on its own, also when 5m structure is
    # sideways/unclear (never when it opposes). 0 = off.
    strong_solo_strength: float = 0.0
    # score = weighted-mean strength of confirming engines * (coverage_floor + (1-coverage_floor) * agreeing_weight/total_weight)
    # An arbitrary, configurable heuristic: more independent engines agreeing -> higher rating. Not a probability.
    coverage_floor: float = 0.75
    sideways_efficiency_max: float = 0.12
    sideways_lookback: int = 20
    dedupe_window_seconds: int = 300
    log_path: Optional[str] = None       # JSONL decision log (optional)
    # Optional per-engine tuning objects (TrendConfig, BreakoutConfig, ReversalConfig, TimeMovementConfig).
    # Keys: "trend", "breakout", "reversal", "time". Missing keys use each engine's defaults.
    engine_configs: Dict[str, Any] = field(default_factory=dict)


class MasterSignalEngine:
    def __init__(self, config: Optional[MasterConfig] = None):
        self.cfg = config or MasterConfig()
        self.decision_log: List[Dict[str, Any]] = []
        self._recent: List[Dict[str, Any]] = []   # emitted (non-rejected) signals for dedupe
        self._lock = threading.Lock()

    # ------------------------------------------------------------------ helpers
    def _log(self, record: Dict[str, Any]) -> None:
        self.decision_log.append(record)
        if self.cfg.log_path:
            with open(self.cfg.log_path, "a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, default=str) + "\n")

    def planned_entry_time(self, now: datetime) -> datetime:
        """First 1-minute boundary at least `advance_notice_seconds` after now."""
        tf = self.cfg.entry_tf_seconds
        t = now + timedelta(seconds=self.cfg.advance_notice_seconds)
        epoch = t.timestamp()
        boundary = -(-epoch // tf) * tf  # ceil
        return datetime.fromtimestamp(boundary, tz=timezone.utc)

    def _sideways(self, c: Sequence[Candle]) -> Optional[Dict[str, Any]]:
        w = [x.close for x in c[-(self.cfg.sideways_lookback + 1):]]
        path = sum(abs(b - a) for a, b in zip(w, w[1:]))
        if path <= 0:
            return {"efficiency": 0.0}
        eff = abs(w[-1] - w[0]) / path
        return {"efficiency": round(eff, 3)} if eff < self.cfg.sideways_efficiency_max else None

    def _run_engines(self, c1: List[Candle], now: datetime) -> Dict[str, EngineResult]:
        ec = self.cfg.engine_configs
        return {
            "trend": trend_engine.analyze(c1, ec.get("trend"), now=now),
            "breakout": breakout_engine.analyze(c1, ec.get("breakout"), now=now),
            "reversal": reversal_engine.analyze(c1, ec.get("reversal"), now=now),
            "time": time_movement_engine.analyze(c1, ec.get("time"), now=now),
        }

    # ---------------------------------------------------------------- evaluation
    def evaluate(self, asset: str, candles_1m: Sequence[Candle], candles_5m: Sequence[Candle],
                 now: datetime) -> Dict[str, Any]:
        """Pure decision (no dedupe, no state). Returns decision, score, reasons, engines."""
        cfg = self.cfg
        out: Dict[str, Any] = {"decision": NO_TRADE, "score": 0.0, "reasons": [], "engines": {},
                               "data_timestamp": None, "checks": {}}
        c1, issues1 = validate_candles(candles_1m, cfg.entry_tf_seconds, now,
                                       cfg.max_entry_data_age_seconds, cfg.min_entry_candles)
        c5, issues5 = validate_candles(candles_5m, cfg.htf_seconds, now,
                                       cfg.max_htf_data_age_seconds, cfg.min_htf_candles)
        out["checks"]["entry_data_issues"] = issues1
        out["checks"]["htf_data_issues"] = issues5
        if c1:
            out["data_timestamp"] = (c1[-1].ts + timedelta(seconds=cfg.entry_tf_seconds)).isoformat()
        if issues1 or issues5:
            out["reasons"] = [f"DATA_QUALITY(1m): {i}" for i in issues1] + [f"DATA_QUALITY(5m): {i}" for i in issues5]
            return out

        results = self._run_engines(c1, now)
        out["engines"] = {k: v.to_dict() for k, v in results.items()}

        directional = {k: r for k, r in results.items() if r.decision in (CALL, PUT)}
        strong = {k: r for k, r in directional.items() if r.strength >= cfg.min_engine_strength}
        calls = {k for k, r in strong.items() if r.decision == CALL}
        puts = {k for k, r in strong.items() if r.decision == PUT}
        # any directional engine (even weak) pointing the other way is a conflict signal
        if calls and puts:
            out["reasons"].append(f"CONFLICT: CALL from {sorted(calls)} vs PUT from {sorted(puts)}")
            return out
        if not strong:
            out["reasons"].append("no engine produced a confirmed setup")
            for k, r in results.items():
                out["reasons"] += [f"{k}: {x}" for x in r.rejections[:2]]
            return out
        direction = CALL if calls else PUT
        agree = calls or puts
        opposed_weak = [k for k, r in directional.items() if r.decision != direction]
        if opposed_weak:
            out["reasons"].append(f"CONFLICT: weak opposing output from {opposed_weak}")
            return out

        solo = sorted(k for k in agree if k in ("breakout", "reversal")
                      and cfg.strong_solo_strength > 0 and results[k].strength >= cfg.strong_solo_strength)
        out["strong_solo"] = solo

        # higher-timeframe structure
        htf = classify_structure(c5)
        out["checks"]["htf_structure"] = htf
        want = "up" if direction == CALL else "down"
        if htf["structure"] in ("sideways", "unclear") and not solo:
            out["reasons"].append(f"HTF structure is {htf['structure']} - rejected")
            return out
        if htf["structure"] not in (want, "sideways", "unclear") and "reversal" not in agree:
            out["reasons"].append(f"HTF structure ({htf['structure']}) opposes {direction}")
            return out

        # entry-timeframe sideways market
        sw = self._sideways(c1)
        out["checks"]["sideways"] = sw
        if sw is not None and "breakout" not in agree and "reversal" not in agree:
            out["reasons"].append(f"sideways/unclear entry-timeframe market (efficiency {sw['efficiency']})")
            return out

        if len(agree) < cfg.min_confirmations and not solo:
            out["reasons"].append(f"only {len(agree)} confirming engine(s); need {cfg.min_confirmations}")
            return out
        if not (set(agree) & set(cfg.required_any_of)):
            out["reasons"].append("no structure-based engine (trend/breakout/reversal) confirmed")
            return out

        total_w = sum(cfg.engine_weights.values())
        agree_w = sum(cfg.engine_weights.get(k, 1.0) for k in agree)
        mean_strength = sum(cfg.engine_weights.get(k, 1.0) * results[k].strength for k in agree) / agree_w
        score = mean_strength * (cfg.coverage_floor + (1 - cfg.coverage_floor) * agree_w / total_w)
        out["score"] = round(score, 1)
        if score < cfg.min_score:
            out["reasons"].append(f"score {score:.1f} below minimum {cfg.min_score}")
            return out

        out["decision"] = direction
        out["confirming_engines"] = sorted(agree)
        out["reasons"] = [f"{k}: {r}" for k in sorted(agree) for r in results[k].reasons]
        out["reasons"].append(f"HTF 5m structure {'aligned' if htf['structure'] == want else 'not opposing'} ({htf['structure']})")
        return out

    # -------------------------------------------------------------------- signals
    def generate_signal(self, asset: str, candles_1m: Sequence[Candle], candles_5m: Sequence[Candle],
                        now: datetime) -> Dict[str, Any]:
        with self._lock:
            ev = self.evaluate(asset, candles_1m, candles_5m, now)
            decision = ev["decision"]
            planned = self.planned_entry_time(now) if decision != NO_TRADE else None
            status = STATUS_PENDING if decision != NO_TRADE else STATUS_REJECTED
            explanation = "; ".join(ev["reasons"][:8])

            if decision != NO_TRADE:
                dup = self._duplicate(asset, decision, ev["data_timestamp"], now)
                if dup:
                    decision, status, planned = NO_TRADE, STATUS_REJECTED, None
                    explanation = f"DUPLICATE signal suppressed (existing {dup})"
                    ev["decision"] = NO_TRADE

            engines = ev.get("confirming_engines", [])
            signal = {
                "signal_id": uuid.uuid4().hex,
                "asset": asset,
                "decision": decision,
                "planned_entry_time": planned.isoformat() if planned else None,
                "expiry_seconds": self.cfg.expiry_seconds,
                "expiry": "2 minutes",
                "strategy_name": ("Price Action Confluence (" + "+".join(engines) + ")") if engines
                                 else "Price Action Confluence",
                "engine_confirmations": engines,
                "strong_solo": ev.get("strong_solo", []),
                "score": ev["score"],
                "score_note": DISCLAIMER,
                "explanation": explanation,
                "data_timestamp": ev["data_timestamp"],
                "status": status,
                "generated_at": now.isoformat(),
                "advance_notice_seconds": self.cfg.advance_notice_seconds,
                "engine_decisions": ev["engines"],
                "checks": ev["checks"],
                "all_reasons": ev["reasons"],
            }
            if status == STATUS_PENDING:
                self._recent.append({"signal_id": signal["signal_id"], "asset": asset, "decision": decision,
                                     "data_timestamp": ev["data_timestamp"], "at": now})
            self._log({"event": "generate", "at": now.isoformat(), **signal})
            return signal

    def _duplicate(self, asset: str, decision: str, data_ts: Optional[str], now: datetime) -> Optional[str]:
        win = timedelta(seconds=self.cfg.dedupe_window_seconds)
        self._recent = [r for r in self._recent if now - r["at"] <= win]
        for r in self._recent:
            if r["asset"] == asset and (r["data_timestamp"] == data_ts or r["decision"] == decision):
                return r["signal_id"]
        return None

    def revalidate_at_entry(self, signal: Dict[str, Any], candles_1m: Sequence[Candle],
                            candles_5m: Sequence[Candle], now: datetime) -> Dict[str, Any]:
        """Run at the planned entry time. Cancels the signal if anything changed."""
        cfg = self.cfg
        with self._lock:
            sig = dict(signal)
            reasons: List[str] = []
            if sig["status"] != STATUS_PENDING or not sig.get("planned_entry_time"):
                reasons.append(f"signal not pending (status {sig['status']})")
            else:
                planned = datetime.fromisoformat(sig["planned_entry_time"])
                delta = (now - planned).total_seconds()
                if delta < -cfg.entry_early_tolerance_seconds:
                    reasons.append(f"revalidation attempted {-delta:.0f}s before planned entry")
                elif delta > cfg.entry_max_delay_seconds:
                    reasons.append(f"entry window missed by {delta:.0f}s - signal expired")
                else:
                    ev = self.evaluate(sig["asset"], candles_1m, candles_5m, now)
                    sig["entry_revalidation"] = {"decision": ev["decision"], "score": ev["score"],
                                                 "reasons": ev["reasons"], "checks": ev["checks"]}
                    if ev["decision"] != sig["decision"]:
                        reasons.append(f"setup changed: now {ev['decision']} ({'; '.join(ev['reasons'][:3])})")
                    else:
                        sig["data_timestamp"] = ev["data_timestamp"]
                        sig["score"] = ev["score"]
            if reasons:
                sig["status"] = STATUS_CANCELLED
                sig["cancel_reasons"] = reasons
            else:
                sig["status"] = STATUS_CONFIRMED
            self._log({"event": "revalidate", "at": now.isoformat(), "signal_id": sig["signal_id"],
                       "status": sig["status"], "reasons": reasons})
            return sig
