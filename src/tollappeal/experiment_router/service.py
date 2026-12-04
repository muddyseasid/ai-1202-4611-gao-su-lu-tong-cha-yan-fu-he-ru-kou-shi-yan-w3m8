import json
import sqlite3
from typing import Any, Dict, Optional, Sequence

from tollappeal.lane_catalog.contracts import AppealLaneCatalogItem
from tollappeal.entry_recall.contracts import AppealLaneRecallResult
from tollappeal.srm_telemetry.contracts import AppealLaneSignalBundle
from tollappeal.experiment_router.contracts import AppealLaneRankingPlan
from tollappeal.experiment_router.mutex_bucketer import tol_select_entries
from tollappeal.experiment_router.layer_contracts import (
    AppealLaneLayerRatioVersion,
    tol_canonical_layer_id,
    tol_resolve_layer_assignment,
)
from tollappeal.experiment_router.layer_service import AppealLaneExperimentLayerService


class AppealLaneRankerService:
    def __init__(self, tol_conn: Optional[sqlite3.Connection] = None) -> None:
        self._tol_conn = tol_conn

    def _tol_breaker_keys(self, tol_layer: str = "") -> list[str]:
        """命名层使用独立熔断键；非空层同时受全局熔断总开关约束。"""
        tol_cid = tol_canonical_layer_id(tol_layer) if tol_layer else ""
        if not tol_cid:
            return ["tol_experiment_breaker"]
        return [f"tol_experiment_breaker:{tol_cid}", "tol_experiment_breaker"]

    def is_tol_breaker_tripped(self, tol_layer: str = "") -> bool:
        if self._tol_conn is None:
            return False
        for tol_key in self._tol_breaker_keys(tol_layer):
            tol_row = self._tol_conn.execute(
                "SELECT tol_state_json FROM tol_runtime_state WHERE tol_state_key = ?",
                (tol_key,),
            ).fetchone()
            if tol_row and bool(json.loads(tol_row[0]).get("tripped", False)):
                return True
        return False

    def trip_tol_breaker(self, tol_rsn: str, tol_at: str, tol_layer: str = "") -> Dict[str, Any]:
        tol_cid = tol_canonical_layer_id(tol_layer) if tol_layer else ""
        tol_key = f"tol_experiment_breaker:{tol_cid}" if tol_cid else "tol_experiment_breaker"
        if self._tol_conn is None:
            return {"tripped": True, "reason": tol_rsn, "layer_id": tol_cid}
        tol_doc = json.dumps(
            {"tripped": True, "reason": tol_rsn, "layer_id": tol_cid, "tripped_at": tol_at},
            ensure_ascii=False,
        )
        with self._tol_conn:
            self._tol_conn.execute(
                "INSERT INTO tol_runtime_state (tol_state_key, tol_state_json, tol_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tol_state_key) DO UPDATE SET tol_state_json=excluded.tol_state_json, tol_updated_at=excluded.tol_updated_at",
                (tol_key, tol_doc, tol_at),
            )
            if not tol_cid:
                # 全局熔断沿用历史语义：推进 restriction 世代位（既有回执漂移契约）。
                self._tol_conn.execute(
                    "UPDATE tol_edition_ledger SET tol_generation = tol_generation + 1, tol_updated_at = ? WHERE tol_domain_slot = ?",
                    (tol_at, "restriction"),
                )
        return {"tripped": True, "reason": tol_rsn, "layer_id": tol_cid, "state_key": tol_key}

    def reset_tol_breaker(self, tol_at: str, tol_layer: str = "") -> Dict[str, Any]:
        tol_cid = tol_canonical_layer_id(tol_layer) if tol_layer else ""
        tol_key = f"tol_experiment_breaker:{tol_cid}" if tol_cid else "tol_experiment_breaker"
        if self._tol_conn is None:
            return {"tripped": False, "layer_id": tol_cid}
        tol_doc = json.dumps({"tripped": False, "reason": "", "layer_id": tol_cid}, ensure_ascii=False)
        with self._tol_conn:
            self._tol_conn.execute(
                "INSERT INTO tol_runtime_state (tol_state_key, tol_state_json, tol_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tol_state_key) DO UPDATE SET tol_state_json=excluded.tol_state_json, tol_updated_at=excluded.tol_updated_at",
                (tol_key, tol_doc, tol_at),
            )
        return {"tripped": False, "layer_id": tol_cid, "state_key": tol_key}

    def list_tol_layer_breakers(self) -> Dict[str, Dict[str, Any]]:
        if self._tol_conn is None:
            return {}
        tol_rows = self._tol_conn.execute(
            "SELECT tol_state_key, tol_state_json FROM tol_runtime_state WHERE tol_state_key LIKE 'tol_experiment_breaker%'"
        ).fetchall()
        tol_out: Dict[str, Dict[str, Any]] = {}
        for tol_key, tol_blob in tol_rows:
            tol_doc = json.loads(tol_blob)
            if tol_key == "tol_experiment_breaker":
                tol_out["_global"] = tol_doc
            else:
                tol_out[tol_key.removeprefix("tol_experiment_breaker:")] = tol_doc
        return tol_out

    def rank_tol_candidates(
        self,
        tol_rec: AppealLaneRecallResult,
        lane_entries: Sequence[AppealLaneCatalogItem],
        tol_bundle: AppealLaneSignalBundle,
        tol_limit: int = 5,
        tol_subj: str = "",
        tol_layer: str = "",
        tol_at: str = "2026-12-02T10:00:00Z",
        tol_layer_id: str = "",
        tol_layer_spec: Optional[AppealLaneLayerRatioVersion] = None,
    ) -> AppealLaneRankingPlan:
        if not tol_rec.tol_hits:
            tol_ref = "TOL_REFUSED_NO_AUTHORIZED_EVIDENCE" if "experiment" == "dialog_rag" else ""
            return AppealLaneRankingPlan(tol_outcome_code=tol_rec.tol_status, tol_entries=(), tol_answer=tol_ref)
        # 直接以层名调用 ranker（不经 pipeline）时，按台账解析该层当时配比版本；
        # 未登记层保持 M6 历史 50% 哈希环行为。
        if tol_layer_spec is None and self._tol_conn is not None:
            tol_spec_raw = tol_layer_id or tol_layer
            tol_spec_cid = tol_canonical_layer_id(tol_spec_raw) if tol_spec_raw else ""
            if tol_spec_cid:
                tol_layer_spec = AppealLaneExperimentLayerService(self._tol_conn).resolve_layer_spec(
                    tol_spec_cid, tol_at
                )
        tol_imap = {it.lane_id: it for it in lane_entries}
        tol_breaker_layer = tol_layer_id or tol_layer or (tol_layer_spec.tol_layer_id if tol_layer_spec is not None else "")
        tol_ptrip = self.is_tol_breaker_tripped(tol_breaker_layer)
        tol_trip = tol_ptrip or tol_bundle.tol_guardrail.tol_breached
        tol_rmsg = tol_bundle.tol_guardrail.tol_breach_msg or ("TOL_PERSISTED_BREAKER" if tol_ptrip else "")
        if tol_bundle.tol_guardrail.tol_breached and not tol_ptrip and self._tol_conn is not None:
            self.trip_tol_breaker(tol_rmsg, tol_at=tol_at, tol_layer=tol_breaker_layer)
        tol_ents, tol_arm = tol_select_entries(
            tol_rec.tol_hits, tol_imap, tol_bundle.tol_signals, tol_limit=tol_limit,
            tol_subj=tol_subj or "anon", tol_layer=tol_layer or "tol_primary", tol_tripped=tol_trip,
            tol_spec=tol_layer_spec,
        )
        tol_layer_meta: Dict[str, Any] = {}
        if tol_layer_spec is not None:
            tol_assign = tol_resolve_layer_assignment(tol_subj or "anon", tol_layer_spec, tol_tripped=tol_trip)
            tol_layer_meta = {
                "tol_layer_id": tol_layer_spec.tol_layer_id,
                "tol_ratio_version": tol_layer_spec.tol_version,
                "tol_treatment_ratio": tol_layer_spec.tol_ratio,
                "tol_bucket_slot": tol_assign.tol_bucket_slot,
                "tol_raw_arm": tol_assign.tol_raw_arm,
                "tol_sticky_key": tol_assign.tol_sticky_key,
            }
        return AppealLaneRankingPlan(
            tol_outcome_code="TOL_BREAKER_FALLBACK" if tol_trip else tol_rec.tol_status,
            tol_entries=tuple(tol_ents),
            tol_exp_arm=tol_arm,
            tol_tripped=tol_trip,
            tol_trip_msg=tol_rmsg,
            **tol_layer_meta,
        )
