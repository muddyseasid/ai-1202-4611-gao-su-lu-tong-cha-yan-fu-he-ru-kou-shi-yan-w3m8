from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Tuple


@dataclass(frozen=True)
class AppealLaneTelemetryPoint:
    lane_id: str
    tol_obs_val: float
    tol_obs_unit: str
    tol_schema_ver: str
    tol_sampled_at: str
    tol_arrived_at: str
    tol_exp_arm: str = ""
    tol_arm_impr: int = 0
    tol_arm_fail: int = 0
    tol_layer: str = ""
    tol_ratio_version: Optional[int] = None
    tol_expected_ratio: Optional[float] = None

    def serialize_tol_point(self) -> Dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "raw_value": self.tol_obs_val,
            "unit": self.tol_obs_unit,
            "schema_ver": self.tol_schema_ver,
            "sampled_at": self.tol_sampled_at,
            "ingested_at": self.tol_arrived_at,
            "arm": self.tol_exp_arm,
            "exposures": self.tol_arm_impr,
            "failures": self.tol_arm_fail,
            "layer": self.tol_layer,
            "ratio_version": self.tol_ratio_version,
            "expected_ratio": self.tol_expected_ratio,
        }


@dataclass(frozen=True)
class AppealLaneResolvedSignal:
    lane_id: str
    tol_canon_val: float
    tol_obs_unit: str
    tol_zscore: float
    tol_src_kind: str
    tol_schema_ver: str
    tol_fb_reason: str = ""
    tol_decay: float = 1.0

    def serialize_tol_signal(self) -> Dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "canonical_value": round(self.tol_canon_val, 6),
            "unit": self.tol_obs_unit,
            "z_score": round(self.tol_zscore, 6),
            "source_kind": self.tol_src_kind,
            "schema_ver": self.tol_schema_ver,
            "fallback_reason": self.tol_fb_reason,
            "decay_factor": round(self.tol_decay, 6),
        }


@dataclass(frozen=True)
class AppealLaneGuardrailSummary:
    tol_ctrl_n: int = 0
    tol_trt_n: int = 0
    tol_trt_fail: int = 0
    tol_chi2: float = 0.0
    tol_fail_rate: float = 0.0
    tol_breached: bool = False
    tol_breach_msg: str = ""
    tol_expected_ratio: float = 0.5
    tol_window_hours: float = 0.0
    tol_versioned: bool = False
    tol_strata: Tuple[Dict[str, Any], ...] = field(default_factory=tuple)

    def serialize_tol_guardrail(self) -> Dict[str, Any]:
        return {
            "control_exposures": self.tol_ctrl_n,
            "treatment_exposures": self.tol_trt_n,
            "treatment_failures": self.tol_trt_fail,
            "srm_chi2": round(self.tol_chi2, 6),
            "failure_rate": round(self.tol_fail_rate, 6),
            "breached": self.tol_breached,
            "breach_reason": self.tol_breach_msg,
            "expected_treatment_ratio": round(self.tol_expected_ratio, 6),
            "observation_window_hours": self.tol_window_hours,
            "ratio_versioned": self.tol_versioned,
            "strata": [dict(s) for s in self.tol_strata],
        }


@dataclass(frozen=True)
class AppealLaneSignalBundle:
    tol_tel_gen: int
    tol_active_schema: str
    tol_signals: Dict[str, AppealLaneResolvedSignal] = field(default_factory=dict)
    tol_guardrail: AppealLaneGuardrailSummary = field(default_factory=AppealLaneGuardrailSummary)

    def serialize_tol_bundle(self) -> Dict[str, Any]:
        return {
            "telemetry_generation": self.tol_tel_gen,
            "active_schema": self.tol_active_schema,
            "signals": {k: v.serialize_tol_signal() for k, v in sorted(self.tol_signals.items())},
            "guardrail": self.tol_guardrail.serialize_tol_guardrail(),
        }
