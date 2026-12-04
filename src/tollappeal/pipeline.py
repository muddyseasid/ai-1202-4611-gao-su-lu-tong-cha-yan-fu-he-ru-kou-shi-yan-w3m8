"""高速绿通查验复核入口实验主业务编排管道：串联 7 个独立子包并维护四维版本同步。"""

from __future__ import annotations

import threading
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from tollappeal.db_store import TollAuditLedger
from tollappeal.appeal_parser.service import AppealLaneLexiconService
from tollappeal.lane_catalog.service import AppealLaneCatalogConflictError, AppealLaneCatalogService
from tollappeal.policy_freeze_gate.service import AppealLaneRestrictionService
from tollappeal.entry_recall.service import AppealLaneRecallService
from tollappeal.srm_telemetry.service import AppealLaneTelemetryService
from tollappeal.experiment_router.service import AppealLaneRankerService
from tollappeal.experiment_router.layer_service import AppealLaneExperimentLayerService
from tollappeal.experiment_router.layer_contracts import (
    AppealLaneLayerRatioVersion,
    tol_canonical_layer_id,
    tol_resolve_layer_assignment,
)
from tollappeal.guardrail_ledger.service import AppealLaneAuditService, AppealLaneStaleReceiptError


class AppealRouterPipeline:
    """负责高速绿通查验复核入口实验的在线检索、暂存发布、回滚、禁售更新与回执核验。"""

    def __init__(self, store: TollAuditLedger) -> None:
        self.tol_store = store
        self.tol_lock = threading.RLock()
        conn = store.connection
        self.tol_lexicon = AppealLaneLexiconService(conn)
        self.tol_catalog = AppealLaneCatalogService(conn)
        self.tol_restriction = AppealLaneRestrictionService(conn)
        self.tol_recall = AppealLaneRecallService()
        self.tol_telemetry = AppealLaneTelemetryService(conn)
        self.tol_ranker = AppealLaneRankerService(conn)
        self.tol_layers = AppealLaneExperimentLayerService(conn)
        self.tol_audit = AppealLaneAuditService(conn)

    def read_tol_status(self) -> Dict[str, Any]:
        """汇总数据库模式、表记录数、四维+配比世代、实验层配比与熔断状态。"""
        with self.tol_lock:
            editions = self.tol_audit.read_tol_editions()
            return {
                "service": "tollappeal",
                "title": "高速绿通查验复核入口实验",
                "mode": "experiment",
                "db_path": str(self.tol_store.tol_db_path),
                "journal_mode": self.tol_store.read_tol_journal_mode(),
                "editions": editions.serialize_tol_editions(),
                "active_schema": self.tol_telemetry.active_tol_schema(),
                "breaker_tripped": self.tol_ranker.is_tol_breaker_tripped(),
                "layer_breakers": self.tol_ranker.list_tol_layer_breakers(),
                "experiment_layers": self.tol_layers.list_layers_payload(),
                "counts": self.tol_store.fetch_tol_counts(),
            }

    def execute_tol_query(
        self,
        query_text: str,
        at: str = "2026-12-02T10:00:00Z",
        zone: str = "",
        limit: int = 5,
        user_id: Optional[str] = None,
        subject_id: str = "",
        layer: str = "",
        history: Optional[Sequence[str]] = None,
        export_receipt_path: Optional[Path] = None,
    ) -> Dict[str, Any]:
        """执行从词典解析、禁售过滤、双路召回、双时点遥测到重排与回执签发的完整链路。

        绿通拍照快审实验层通过 ``layer`` 入参选择（规范名 ``photo_quick_review``，
        亦接受"拍照快审"等别名）。司机始终从同一个复核入口拿到 ``routed_entries``
        引导清单；层配比版本决定哈希阈值与护栏期望配比，同层同版同主体分组恒定。
        """
        with self.tol_lock:
            parsed = self.tol_lexicon.parse_tol_request(
                query_text,
                at,
                history,
            )
            items = self.tol_catalog.list_tol_items()
            cat_gen = self.tol_catalog.current_tol_cat_gen()
            visibility = self.tol_restriction.evaluate_tol_items(
                items,
                at,
                user_id,
            )
            recall_res = self.tol_recall.retrieve_tol_candidates(
                parsed,
                items,
                visibility,
                zone,
            )

            # 解析实验层与"当时生效"的配比版本（一成 v1 / 五成 v2 …）。
            tol_layer_raw = str(layer or "").strip()
            tol_layer_id = tol_canonical_layer_id(tol_layer_raw) if tol_layer_raw else ""
            tol_layer_spec: Optional[AppealLaneLayerRatioVersion] = None
            tol_layer_versions: Dict[str, int] = {}
            if tol_layer_id:
                tol_layer_spec = self.tol_layers.resolve_layer_spec(tol_layer_id, at)
                if tol_layer_spec is None:
                    # 未登记配比的自定义层：沿用 M6 历史 50% 环参数（临时版本，不落账）。
                    tol_layer_spec = AppealLaneLayerRatioVersion(
                        tol_layer_id=tol_layer_id,
                        tol_version=1,
                        tol_ratio=0.5,
                        tol_persisted=False,
                    )
                tol_layer_versions = self.tol_layers.current_version_map()

            bundle = self.tol_telemetry.resolve_tol_bundle(
                items,
                at,
                tol_layer=tol_layer_id,
                tol_layer_service=self.tol_layers if tol_layer_id else None,
            )
            plan = self.tol_ranker.rank_tol_candidates(
                recall_res,
                items,
                bundle,
                limit,
                subject_id,
                tol_layer_raw,
                at,
                tol_layer_id=tol_layer_id,
                tol_layer_spec=tol_layer_spec,
            )
            slip = self.tol_audit.issue_tol_receipt(
                parsed,
                visibility,
                plan,
                cat_gen,
                bundle.tol_tel_gen,
                at,
                export_receipt_path,
                tol_layer_versions=tol_layer_versions,
            )
            plan_data = plan.serialize_tol_plan()
            return {
                "service": "tollappeal",
                "evaluated_at": at,
                "outcome_code": plan_data["outcome_code"],
                "routed_entries": plan_data["routed_entries"],
                # 业务语义别名：司机从复核入口拿到的引导清单即 routed_entries。
                "guidance_checklist": plan_data["routed_entries"],
                "quota_allocation": plan_data["quota_allocation"],
                "experiment_arm": plan_data["experiment_arm"],
                "experiment_layer": plan_data.get("experiment_layer"),
                "layer_id": plan_data.get("layer_id", tol_layer_id or ""),
                "ratio_version": plan_data.get("ratio_version", tol_layer_spec.tol_version if tol_layer_spec else 0),
                "treatment_ratio": plan_data.get("treatment_ratio", tol_layer_spec.tol_ratio if tol_layer_spec else 0.0),
                "breaker_tripped": plan_data["breaker_tripped"],
                "breaker_reason": plan_data["breaker_reason"],
                "grounded_answer": plan_data["grounded_answer"],
                "query_analysis": parsed.serialize_tol_query(),
                "visibility": visibility.serialize_tol_visibility(),
                "recall": recall_res.serialize_tol_recall(),
                "telemetry": bundle.serialize_tol_bundle(),
                "receipt": slip.serialize_tol_receipt(),
            }

    def upsert_tol_lexicon_rule(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_lexicon.upsert_tol_rule(payload, at)

    def list_tol_lexicon_rules(self) -> List[Dict[str, Any]]:
        with self.tol_lock:
            return [r.serialize_tol_rule() for r in self.tol_lexicon.list_tol_rules()]

    def stage_tol_catalog_batch(
        self,
        batch_id: str,
        rows: Sequence[Dict[str, Any]],
        at: str,
    ) -> Dict[str, Any]:
        with self.tol_lock:
            summary = self.tol_catalog.stage_tol_batch(batch_id, rows, at)
            return summary.serialize_tol_stage()

    def publish_tol_catalog_batch(
        self,
        batch_id: str,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.tol_lock:
            edition = self.tol_catalog.publish_tol_batch(batch_id, expected_generation, at)
            return edition.serialize_tol_edition()

    def restore_tol_catalog_generation(
        self,
        target_generation: int,
        expected_generation: int,
        at: str,
    ) -> Dict[str, Any]:
        with self.tol_lock:
            edition = self.tol_catalog.restore_tol_generation(target_generation, expected_generation, at)
            return edition.serialize_tol_edition()

    def list_tol_catalog_items(self) -> List[Dict[str, Any]]:
        with self.tol_lock:
            return [it.serialize_tol_item() for it in self.tol_catalog.list_tol_items()]

    def set_tol_restriction(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_restriction.set_tol_restriction(payload, at)

    def upsert_tol_grant(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_restriction.upsert_tol_grant(payload, at)

    def ingest_tol_telemetry(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_telemetry.ingest_tol_point(payload, at)

    def list_experiment_layers(self, at: str = "") -> List[Dict[str, Any]]:
        with self.tol_lock:
            return self.tol_layers.list_layers_payload(at)

    def publish_experiment_ratio(self, payload: Dict[str, Any], at: str) -> Dict[str, Any]:
        """签发实验层配比新版本（如拍照快审 10% -> 50%），推进 experiment 世代并使旧回执失效。"""
        with self.tol_lock:
            return self.tol_layers.publish_ratio_version(payload, at)

    def preview_experiment_assignment(
        self,
        subject_id: str,
        layer: str,
        at: str,
        tripped: bool = False,
    ) -> Dict[str, Any]:
        with self.tol_lock:
            assignment = self.tol_layers.preview_assignment(subject_id, layer, at, tol_tripped=tripped)
            if assignment is None:
                # 未登记层：按历史 50% 环给出确定性预览。
                layer_id = tol_canonical_layer_id(layer)
                spec = AppealLaneLayerRatioVersion(tol_layer_id=layer_id, tol_version=1, tol_ratio=0.5)
                assignment = tol_resolve_layer_assignment(subject_id, spec, tripped=tripped)
            return assignment.serialize_tol_assignment()

    def read_layer_guardrail(self, layer: str, at: str) -> Dict[str, Any]:
        """返回指定实验层在某时刻按当时配比/窗口计算的版本化护栏摘要。"""
        with self.tol_lock:
            tol_layer_id = tol_canonical_layer_id(layer)
            items = self.tol_catalog.list_tol_items()
            bundle = self.tol_telemetry.resolve_tol_bundle(
                items,
                at,
                tol_layer=tol_layer_id,
                tol_layer_service=self.tol_layers if tol_layer_id else None,
            )
            payload = bundle.serialize_tol_bundle()
            payload["layer_id"] = tol_layer_id
            return payload

    def trip_tol_breaker(self, reason: str, at: str, layer: str = "") -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_ranker.trip_tol_breaker(reason, at, tol_layer=layer)

    def reset_tol_breaker(self, at: str, layer: str = "") -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_ranker.reset_tol_breaker(at, tol_layer=layer)

    def verify_tol_receipt(self, receipt_id: str) -> Dict[str, Any]:
        with self.tol_lock:
            chk = self.tol_audit.verify_tol_receipt(receipt_id)
            return chk.serialize_tol_check()

    def submit_tol_feedback(self, receipt_id: str, note: str, at: str) -> Dict[str, Any]:
        with self.tol_lock:
            return self.tol_audit.submit_tol_feedback(receipt_id, note, at)


AppealLanePipelineConflictError = AppealLaneCatalogConflictError
AppealLanePipelineStaleReceiptError = AppealLaneStaleReceiptError

# 配比改版入口的语义别名（同一签发实现，兼容不同调用约定）。
AppealRouterPipeline.publish_ratio = AppealRouterPipeline.publish_experiment_ratio
AppealRouterPipeline.set_experiment_ratio = AppealRouterPipeline.publish_experiment_ratio
AppealRouterPipeline.configure_experiment_layer = AppealRouterPipeline.publish_experiment_ratio
AppealRouterPipeline.update_layer_ratio = AppealRouterPipeline.publish_experiment_ratio
