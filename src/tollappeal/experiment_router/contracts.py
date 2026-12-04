from dataclasses import dataclass, field
from typing import Any, Dict, Tuple


@dataclass(frozen=True)
class AppealLaneRankedEntry:
    lane_id: str
    appeal_title: str
    plaza_region: str
    tol_score: float
    tol_prob: float
    tol_sig_val: float
    tol_sig_src: str
    tol_fb_reason: str
    tol_dec_reason: str
    tol_ood: bool = False
    tol_exp_arm: str = ""
    tol_quote: str = ""
    tol_qstart: int = -1
    tol_qend: int = -1
    tol_members: Tuple[str, ...] = field(default_factory=tuple)

    def serialize_tol_entry(self) -> Dict[str, Any]:
        tol_out: Dict[str, Any] = {
            "lane_id": self.lane_id,
            "title": self.appeal_title,
            "plaza_region": self.plaza_region,
            "final_score": round(self.tol_score, 6),
            "calibrated_prob": round(self.tol_prob, 6),
            "signal": {
                "value": round(self.tol_sig_val, 6),
                "unit": "ms",
                "source": self.tol_sig_src,
                "fallback_reason": self.tol_fb_reason,
            },
            "decision_reason": self.tol_dec_reason,
            "ood_rejected": self.tol_ood,
        }
        if self.tol_exp_arm:
            tol_out["assigned_arm"] = self.tol_exp_arm
        if self.tol_quote:
            tol_out["citation"] = {
                "quote": self.tol_quote,
                "start": self.tol_qstart,
                "end": self.tol_qend,
            }
        if self.tol_members:
            tol_out["cluster_members"] = list(self.tol_members)
        return tol_out


@dataclass(frozen=True)
class AppealLaneRankingPlan:
    tol_outcome_code: str
    tol_entries: Tuple[AppealLaneRankedEntry, ...] = field(default_factory=tuple)
    tol_quotas: Dict[str, int] = field(default_factory=dict)
    tol_exp_arm: str = ""
    tol_tripped: bool = False
    tol_trip_msg: str = ""
    tol_answer: str = ""
    tol_layer_id: str = ""
    tol_ratio_version: int = 0
    tol_treatment_ratio: float = 0.0
    tol_bucket_slot: int = -1
    tol_raw_arm: str = ""
    tol_sticky_key: str = ""

    def serialize_tol_plan(self) -> Dict[str, Any]:
        tol_data: Dict[str, Any] = {
            "outcome_code": self.tol_outcome_code,
            "routed_entries": [e.serialize_tol_entry() for e in self.tol_entries],
            "quota_allocation": dict(self.tol_quotas),
            "experiment_arm": self.tol_exp_arm,
            "breaker_tripped": self.tol_tripped,
            "breaker_reason": self.tol_trip_msg,
            "grounded_answer": self.tol_answer,
        }
        if self.tol_layer_id:
            tol_data["experiment_layer"] = {
                "layer_id": self.tol_layer_id,
                "version": self.tol_ratio_version,
                "ratio_version": self.tol_ratio_version,
                "treatment_ratio": round(self.tol_treatment_ratio, 6),
                "bucket_slot": self.tol_bucket_slot,
                "raw_arm": self.tol_raw_arm,
                "arm": self.tol_exp_arm,
                "sticky_key": self.tol_sticky_key,
            }
            tol_data["layer_id"] = self.tol_layer_id
            tol_data["ratio_version"] = self.tol_ratio_version
            tol_data["treatment_ratio"] = round(self.tol_treatment_ratio, 6)
        return tol_data
