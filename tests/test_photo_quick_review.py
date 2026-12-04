"""绿通拍照快审实验层（一成 -> 五成）验收测试。

覆盖需求六条主线：

1. 新增 ``photo_quick_review`` 互斥实验层，配比从 10%（一成）扩到 50%（五成）；
2. 司机仍从复核入口 ``/api/v1/appeals`` 拿 ``routed_entries`` 引导清单；
3. 晚到样本双时点门控，新版短窗口下真实偏斜仍可被检出；
4. 旧版本样本按采样当时配比归因，绝不照新版配比误熔断；
5. 同一司机在同层同版反复查询分组恒定（salted-hash + 版本绑定）；
6. 护栏按当时配比与观测窗口判偏斜：正常调比继续实验排序，越界切回对照；
   目录或配比改版后旧会话回执验真拒收（409）。
"""

from __future__ import annotations

import io
import json
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any, Dict, List, Tuple

from tollappeal.db_store import TollAuditLedger
from tollappeal.seed_loader import load_tol_baseline_seed
from tollappeal.pipeline import AppealRouterPipeline
from tollappeal.cli import run_tol_cli
from tollappeal.http_app import create_tol_http_server
from tollappeal.guardrail_ledger.service import AppealLaneStaleReceiptError
from tollappeal.srm_telemetry.contracts import AppealLaneTelemetryPoint
from tollappeal.srm_telemetry.guardrail_stats import (
    tol_compute_layer_guardrail,
    tol_compute_srm_guardrail,
)
from tollappeal.experiment_router.layer_contracts import (
    TOL_PHOTO_QUICK_REVIEW_LAYER,
    AppealLaneLayerConfig,
    AppealLaneLayerRatioVersion,
    tol_canonical_layer_id,
    tol_parse_treatment_ratio,
    tol_resolve_layer_assignment,
)

PHOTO_LAYER = TOL_PHOTO_QUICK_REVIEW_LAYER
AT_BASE = "2026-12-02T09:00:00Z"
AT_RAMP = "2026-12-02T12:00:00Z"


def _point(
    arm: str,
    impr: int,
    sampled_at: str,
    arrived_at: str | None = None,
    *,
    layer: str = PHOTO_LAYER,
    version: int | None = 1,
    expected_ratio: float | None = None,
    fails: int = 0,
    lane_id: str = "TOL-1101",
) -> AppealLaneTelemetryPoint:
    return AppealLaneTelemetryPoint(
        lane_id=lane_id,
        tol_obs_val=180.0,
        tol_obs_unit="ms",
        tol_schema_ver="v2",
        tol_sampled_at=sampled_at,
        tol_arrived_at=arrived_at or sampled_at,
        tol_exp_arm=arm,
        tol_arm_impr=impr,
        tol_arm_fail=fails,
        tol_layer=layer,
        tol_ratio_version=version,
        tol_expected_ratio=expected_ratio,
    )


def _photo_schedule() -> AppealLaneLayerConfig:
    return AppealLaneLayerConfig(
        tol_layer_id=PHOTO_LAYER,
        tol_display_name="绿通拍照快审实验层",
        tol_versions=(
            AppealLaneLayerRatioVersion(
                tol_layer_id=PHOTO_LAYER, tol_version=1, tol_ratio=0.10,
                tol_effective_from="2026-12-01T00:00:00Z", tol_window_hours=0.0,
                tol_label="一成",
            ),
            AppealLaneLayerRatioVersion(
                tol_layer_id=PHOTO_LAYER, tol_version=2, tol_ratio=0.50,
                tol_effective_from="2026-12-02T10:00:00Z", tol_window_hours=6.0,
                tol_label="五成短窗口",
            ),
        ),
    )


class TestPhotoLayerContracts(unittest.TestCase):
    def test_ratio_parsing_ten_to_fifty(self) -> None:
        """一成/五成的多种载荷写法都归一到 [0,1] 配比。"""
        self.assertAlmostEqual(tol_parse_treatment_ratio(0.10), 0.10, places=9)
        self.assertAlmostEqual(tol_parse_treatment_ratio(10), 0.10, places=9)
        self.assertAlmostEqual(tol_parse_treatment_ratio("10%"), 0.10, places=9)
        self.assertAlmostEqual(tol_parse_treatment_ratio(0.50), 0.50, places=9)
        self.assertAlmostEqual(tol_parse_treatment_ratio(50), 0.50, places=9)
        self.assertAlmostEqual(tol_parse_treatment_ratio("50%"), 0.50, places=9)

    def test_layer_alias_canonicalization(self) -> None:
        for raw in ("photo_quick_review", "photo", "photo_quick", "photo_fast_review",
                    "green_photo", "拍照快审", "绿通拍照快审", "拍照快审入口"):
            self.assertEqual(tol_canonical_layer_id(raw), PHOTO_LAYER, raw)
        self.assertEqual(tol_canonical_layer_id("layer_primary"), "layer_primary")
        self.assertEqual(tol_canonical_layer_id(""), "")

    def test_same_driver_same_layer_same_version_sticky(self) -> None:
        """同层同版反复查询：档位、原始臂、生效臂与粘性键完全一致。"""
        spec_v1 = _photo_schedule().tol_get_version(1)  # type: ignore[union-attr]
        first = tol_resolve_layer_assignment("driver-sticky-01", spec_v1)
        second = tol_resolve_layer_assignment("driver-sticky-01", spec_v1)
        self.assertEqual(first.tol_bucket_slot, second.tol_bucket_slot)
        self.assertEqual(first.tol_raw_arm, second.tol_raw_arm)
        self.assertEqual(first.tol_arm, second.tol_arm)
        self.assertEqual(first.tol_sticky_key, second.tol_sticky_key)
        self.assertEqual(first.tol_digest, second.tol_digest)
        # 分桶阈值严格按当时配比：slot < ratio*100 才进 treatment。
        self.assertEqual(
            first.tol_raw_arm,
            "treatment" if first.tol_bucket_slot < 10 else "control",
        )
        # 熔断时生效臂切对照，但原始哈希分组保留以便观测。
        tripped = tol_resolve_layer_assignment("driver-sticky-01", spec_v1, tol_tripped=True)
        self.assertEqual(tripped.tol_arm, "control")
        self.assertEqual(tripped.tol_raw_arm, first.tol_raw_arm)

    def test_active_version_follows_effective_time(self) -> None:
        cfg = _photo_schedule()
        self.assertEqual(cfg.tol_active_version("2026-12-02T09:59:59Z").tol_version, 1)
        self.assertEqual(cfg.tol_active_version("2026-12-02T10:00:00Z").tol_version, 2)
        self.assertEqual(cfg.tol_active_version("2026-12-01T00:00:00Z").tol_version, 1)
        self.assertAlmostEqual(cfg.tol_active_version("2026-12-02T11:00:00Z").tol_ratio, 0.50)


class TestVersionedGuardrail(unittest.TestCase):
    def test_old_cohort_scored_with_old_ratio_no_false_trip(self) -> None:
        """旧样本贴合一成配比时，按当时配比核算不熔断；照新版 50% 池化则误熔断。"""
        readings = [
            _point("control", 900, "2026-12-01T08:00:00Z", version=1),
            _point("treatment", 100, "2026-12-01T08:10:00Z", version=1, fails=1),
        ]
        schedule = _photo_schedule()
        correct = tol_compute_layer_guardrail(
            readings, "2026-12-02T10:00:00Z", tol_layer=PHOTO_LAYER, tol_versions=schedule.tol_versions
        )
        self.assertFalse(correct.tol_breached, correct.tol_breach_msg)
        self.assertAlmostEqual(correct.tol_chi2, 0.0, places=6)
        self.assertEqual(len(correct.tol_strata), 1)
        # 反证：旧口径（50/50 池化）必然误熔断。
        naive = tol_compute_srm_guardrail(readings, "2026-12-02T10:00:00Z")
        self.assertTrue(naive.tol_breached)
        self.assertGreater(naive.tol_chi2, 6.635)

    def test_normal_ratio_ramp_two_cohorts_continue(self) -> None:
        """正常调比：v1 队列贴合 10%、v2 短窗口队列贴合 50%，分层卡方不越界。"""
        readings = [
            _point("control", 900, "2026-12-01T08:00:00Z", version=1),
            _point("treatment", 100, "2026-12-01T08:10:00Z", version=1, fails=1),
            _point("control", 30, "2026-12-02T11:00:00Z", version=2),
            _point("treatment", 30, "2026-12-02T11:10:00Z", version=2),
        ]
        summary = tol_compute_layer_guardrail(
            readings, AT_RAMP, tol_layer=PHOTO_LAYER, tol_versions=_photo_schedule().tol_versions
        )
        self.assertFalse(summary.tol_breached, summary.tol_breach_msg)
        self.assertAlmostEqual(summary.tol_chi2, 0.0, places=6)
        self.assertEqual({s["ratio_version"] for s in summary.tol_strata}, {1, 2})

    def test_short_new_window_real_skew_still_detected(self) -> None:
        """新版窗口短、样本少，但 40/10 相对 50% 期望的真实偏斜卡方 18 仍越界。"""
        readings = [
            _point("control", 40, "2026-12-02T11:30:00Z", "2026-12-02T11:31:00Z", version=2),
            _point("treatment", 10, "2026-12-02T11:30:00Z", "2026-12-02T11:31:00Z", version=2),
        ]
        summary = tol_compute_layer_guardrail(
            readings, "2026-12-02T12:00:00Z", tol_layer=PHOTO_LAYER, tol_versions=_photo_schedule().tol_versions
        )
        self.assertTrue(summary.tol_breached)
        self.assertIn("TOL_SRM_IMBALANCE", summary.tol_breach_msg)
        self.assertAlmostEqual(summary.tol_chi2, 18.0, places=4)

    def test_late_sample_gated_by_arrival_then_attributed(self) -> None:
        """晚到样本到达前不泄漏；到达后按采样时刻归入 v2 队列参与判断。"""
        readings = [
            _point("control", 40, "2026-12-02T11:30:00Z", "2026-12-02T11:31:00Z", version=2),
            _point("treatment", 10, "2026-12-02T11:30:00Z", "2026-12-02T11:31:00Z", version=2),
            _point("treatment", 20, "2026-12-02T11:45:00Z", "2026-12-02T13:30:00Z", version=2, fails=2),
        ]
        early = tol_compute_layer_guardrail(
            readings, "2026-12-02T12:00:00Z", tol_layer=PHOTO_LAYER, tol_versions=_photo_schedule().tol_versions
        )
        self.assertEqual(early.tol_trt_n, 10)  # 晚到的 20 未计入
        late = tol_compute_layer_guardrail(
            readings, "2026-12-02T13:40:00Z", tol_layer=PHOTO_LAYER, tol_versions=_photo_schedule().tol_versions
        )
        self.assertEqual(late.tol_trt_n, 30)  # 到达后计入
        self.assertTrue(late.tol_breached)  # 错误率 2/30 > 5% 兜底

    def test_observation_window_cuts_old_samples(self) -> None:
        """配置了短观测窗口的版本队列，窗外采样不进入统计。"""
        short = AppealLaneLayerRatioVersion(
            tol_layer_id=PHOTO_LAYER, tol_version=2, tol_ratio=0.5,
            tol_effective_from="2026-12-02T10:00:00Z", tol_window_hours=1.0,
        )
        readings = [
            _point("control", 100, "2026-12-02T08:00:00Z", version=2),  # 4h 前，窗外
            _point("treatment", 100, "2026-12-02T11:40:00Z", version=2),  # 20min 前，窗内
        ]
        summary = tol_compute_layer_guardrail(
            readings, "2026-12-02T12:00:00Z", tol_layer=PHOTO_LAYER, tol_versions=(short,)
        )
        self.assertEqual(summary.tol_ctrl_n, 0)
        self.assertEqual(summary.tol_trt_n, 100)

    def test_named_layer_excludes_untagged_legacy_points(self) -> None:
        """命名层护栏只统计本层打标样本，种子里的无层标签全局遥测不串层。"""
        readings = [
            _point("control", 500, "2026-12-01T08:00:00Z", layer="", version=None),
            _point("treatment", 1395, "2026-12-02T17:00:00Z", layer="", version=None, fails=120),
            _point("control", 10, "2026-12-02T11:00:00Z", version=2),
            _point("treatment", 10, "2026-12-02T11:00:00Z", version=2),
        ]
        summary = tol_compute_layer_guardrail(
            readings, "2026-12-02T12:00:00Z", tol_layer=PHOTO_LAYER, tol_versions=_photo_schedule().tol_versions
        )
        self.assertEqual(summary.tol_ctrl_n, 10)
        self.assertEqual(summary.tol_trt_n, 10)
        self.assertFalse(summary.tol_breached)


class TestPhotoLayerPipeline(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "photo.sqlite3"
        self.store = TollAuditLedger(self.db_path)
        load_tol_baseline_seed(self.store.connection)
        self.pipe = AppealRouterPipeline(self.store)

    def tearDown(self) -> None:
        self.store.close()
        self._tmp.cleanup()

    def _ingest(self, payload: Dict[str, Any], at: str = AT_RAMP) -> None:
        self.pipe.ingest_tol_telemetry(payload, at=at)

    def _balanced_ramp_telemetry(self) -> None:
        self._ingest({"item_id": "TOL-1101", "value": 180.0, "unit": "ms",
                      "sampled_at": "2026-12-01T08:00:00Z", "ingested_at": "2026-12-01T08:02:00Z",
                      "arm": "control", "exposures": 900, "failures": 0,
                      "layer": PHOTO_LAYER, "ratio_version": 1}, "2026-12-01T08:02:00Z")
        self._ingest({"item_id": "TOL-1102", "value": 210.0, "unit": "ms",
                      "sampled_at": "2026-12-01T08:10:00Z", "ingested_at": "2026-12-01T08:12:00Z",
                      "arm": "treatment", "exposures": 100, "failures": 1,
                      "layer": PHOTO_LAYER, "ratio_version": 1}, "2026-12-01T08:12:00Z")
        self._ingest({"item_id": "TOL-1101", "value": 182.0, "unit": "ms",
                      "sampled_at": "2026-12-02T11:00:00Z", "ingested_at": "2026-12-02T11:02:00Z",
                      "arm": "control", "exposures": 30, "failures": 0,
                      "layer": PHOTO_LAYER, "ratio_version": 2}, "2026-12-02T11:02:00Z")
        self._ingest({"item_id": "TOL-1102", "value": 208.0, "unit": "ms",
                      "sampled_at": "2026-12-02T11:10:00Z", "ingested_at": "2026-12-02T11:12:00Z",
                      "arm": "treatment", "exposures": 30, "failures": 0,
                      "layer": PHOTO_LAYER, "ratio_version": 2}, "2026-12-02T11:12:00Z")

    def _publish_v2(self, ratio: float = 0.50, at: str = "2026-12-02T09:30:00Z",
                    effective_from: str = "2026-12-02T10:00:00Z", window_hours: float = 6.0) -> Dict[str, Any]:
        return self.pipe.publish_experiment_ratio(
            {"layer_id": PHOTO_LAYER, "ratio": ratio, "version": 2,
             "effective_from": effective_from, "window_hours": window_hours,
             "label": "拍照快审扩至五成"},
            at,
        )

    def test_seed_layer_starts_at_ten_percent(self) -> None:
        layers = self.pipe.list_experiment_layers(AT_BASE)
        photo = [l for l in layers if l["layer_id"] == PHOTO_LAYER][0]
        self.assertEqual(photo["current_version"], 1)
        self.assertEqual(photo["active_version"], 1)
        self.assertAlmostEqual(photo["active_ratio"], 0.10, places=6)
        self.assertEqual(photo["versions"][0]["treatment_pct"], 10.0)
        # 第五维世代台账已就位。
        self.assertEqual(self.pipe.read_tol_status()["editions"]["experiment"], 1)

    def test_repeated_queries_same_driver_layer_version_sticky(self) -> None:
        payload = dict(query_text="活鱼水车申诉 水产", at=AT_BASE, zone="华东主线",
                       subject_id="driver-sticky-01", layer="拍照快审")
        r1 = self.pipe.execute_tol_query(**payload)
        r2 = self.pipe.execute_tol_query(**payload)
        self.assertEqual(r1["experiment_layer"], r2["experiment_layer"])
        self.assertEqual(r1["experiment_arm"], r2["experiment_arm"])
        self.assertEqual(r1["ratio_version"], 1)
        self.assertAlmostEqual(r1["treatment_ratio"], 0.10, places=6)
        # 预览接口与在线查询一致。
        preview = self.pipe.preview_experiment_assignment("driver-sticky-01", PHOTO_LAYER, AT_BASE)
        self.assertEqual(preview["sticky_key"], r1["experiment_layer"]["sticky_key"])
        self.assertEqual(preview["arm"], r1["experiment_arm"])

    def test_driver_still_gets_guidance_checklist_from_review_entry(self) -> None:
        res = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at=AT_BASE, zone="华东主线",
            subject_id="driver-checklist-01", layer=PHOTO_LAYER,
        )
        self.assertGreaterEqual(len(res["routed_entries"]), 1)
        self.assertEqual(res["guidance_checklist"], res["routed_entries"])
        self.assertTrue(bool(res["receipt"]["receipt_id"]))
        self.assertTrue(all("lane_id" in e for e in res["routed_entries"]))

    def test_normal_ratio_adjustment_continues_experiment_ranking(self) -> None:
        self._balanced_ramp_telemetry()
        pub = self._publish_v2()
        self.assertEqual(pub["experiment_generation"], 2)
        res = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at=AT_RAMP, zone="华东主线",
            subject_id="driver-normal-01", layer=PHOTO_LAYER,
        )
        self.assertFalse(res["breaker_tripped"], res["breaker_reason"])
        self.assertNotEqual(res["outcome_code"], "TOL_BREAKER_FALLBACK")
        self.assertEqual(res["experiment_layer"]["version"], 2)
        self.assertAlmostEqual(res["experiment_layer"]["treatment_ratio"], 0.50, places=6)
        # 护栏摘要为分层版本化结果且不越界。
        self.assertFalse(res["telemetry"]["guardrail"]["breached"])
        self.assertTrue(res["telemetry"]["guardrail"]["ratio_versioned"])
        self.assertEqual(len(res["telemetry"]["guardrail"]["strata"]), 2)
        # 新会话回执在配比改版后仍与当前世代一致、验真通过。
        self.assertTrue(self.pipe.verify_tol_receipt(res["receipt"]["receipt_id"])["valid"])

    def test_ratio_revision_invalidates_old_receipt_and_feedback_rejected(self) -> None:
        old = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at=AT_BASE, zone="华东主线",
            subject_id="driver-receipt-01", layer=PHOTO_LAYER,
        )
        rid = old["receipt"]["receipt_id"]
        chk0 = self.pipe.verify_tol_receipt(rid)
        self.assertTrue(chk0["valid"])
        self.assertEqual(chk0["bound_layer_versions"], {PHOTO_LAYER: 1})

        self._publish_v2()

        chk1 = self.pipe.verify_tol_receipt(rid)
        self.assertFalse(chk1["valid"])
        self.assertIn("experiment", chk1["mismatched_slots"])
        self.assertIn(PHOTO_LAYER, chk1["ratio_mismatched_layers"])
        with self.assertRaises(AppealLaneStaleReceiptError):
            self.pipe.submit_tol_feedback(rid, "old-session-feedback", "2026-12-02T09:31:00Z")

        # 改版后新会话签发的回执可正常验真与反馈。
        new = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at=AT_RAMP, zone="华东主线",
            subject_id="driver-receipt-01", layer=PHOTO_LAYER,
        )
        new_rid = new["receipt"]["receipt_id"]
        self.assertNotEqual(new_rid, rid)
        self.assertTrue(self.pipe.verify_tol_receipt(new_rid)["valid"])
        fb = self.pipe.submit_tol_feedback(new_rid, "new-session-ok", AT_RAMP)
        self.assertTrue(fb["accepted"])

    def test_skew_breach_switches_layer_back_to_control_and_persists(self) -> None:
        self._publish_v2()
        # 短窗口内真实偏斜：对照 40 / 实验 10（期望 25/25，chi2=18）。
        self._ingest({"item_id": "TOL-1101", "value": 180.0, "unit": "ms",
                      "sampled_at": "2026-12-02T11:30:00Z", "ingested_at": "2026-12-02T11:31:00Z",
                      "arm": "control", "exposures": 40, "failures": 0,
                      "layer": PHOTO_LAYER, "ratio_version": 2}, "2026-12-02T11:31:00Z")
        self._ingest({"item_id": "TOL-1102", "value": 210.0, "unit": "ms",
                      "sampled_at": "2026-12-02T11:30:00Z", "ingested_at": "2026-12-02T11:31:00Z",
                      "arm": "treatment", "exposures": 10, "failures": 0,
                      "layer": PHOTO_LAYER, "ratio_version": 2}, "2026-12-02T11:31:00Z")

        res = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at="2026-12-02T12:00:00Z", zone="华东主线",
            subject_id="driver-skew-01", layer=PHOTO_LAYER,
        )
        self.assertTrue(res["breaker_tripped"])
        self.assertEqual(res["experiment_arm"], "control")
        self.assertEqual(res["outcome_code"], "TOL_BREAKER_FALLBACK")
        self.assertIn("TOL_SRM_IMBALANCE", res["breaker_reason"])

        # 同一司机同层反复查询：分层熔断持久化，持续切回对照。
        again = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at="2026-12-02T12:05:00Z", zone="华东主线",
            subject_id="driver-skew-01", layer=PHOTO_LAYER,
        )
        self.assertTrue(again["breaker_tripped"])
        self.assertEqual(again["experiment_arm"], "control")
        # 熔断是层隔离的：全局总开关与其他层不受影响。
        self.assertFalse(self.pipe.tol_ranker.is_tol_breaker_tripped(""))
        self.assertTrue(self.pipe.tol_ranker.is_tol_breaker_tripped(PHOTO_LAYER))

        # 重置本层熔断键后状态清除（数据仍偏斜时下次查询会再次触发，符合护栏语义）。
        self.pipe.reset_tol_breaker("2026-12-02T14:00:00Z", layer=PHOTO_LAYER)
        self.assertFalse(self.pipe.tol_ranker.is_tol_breaker_tripped(PHOTO_LAYER))

    def test_catalog_revision_also_invalidates_photo_receipt(self) -> None:
        """目录改版同样使旧会话回执失效（配比维度之外的既有契约不回归）。"""
        old = self.pipe.execute_tol_query(
            query_text="活鱼水车申诉 水产", at=AT_BASE, zone="华东主线",
            subject_id="driver-cat-01", layer=PHOTO_LAYER,
        )
        rid = old["receipt"]["receipt_id"]
        self.pipe.stage_tol_catalog_batch(
            "photo-cat-batch",
            [{"item_id": "TOL-1106", "title": "鲜活水产绿通查验复核 拍照快审补证入口",
              "zone": "华东主线", "code": "GRN-AQUA-E", "tags": ["鲜活水产绿通查验复核", "快审", "水产"],
              "base_metric": 170.0, "base_score": 0.9, "exposure_pos": 2, "is_new": True,
              "arm": "control", "layer": PHOTO_LAYER}],
            "2026-12-02T10:30:00Z",
        )
        self.pipe.publish_tol_catalog_batch("photo-cat-batch", 1, "2026-12-02T10:31:00Z")
        chk = self.pipe.verify_tol_receipt(rid)
        self.assertFalse(chk["valid"])
        self.assertIn("catalog", chk["mismatched_slots"])


class TestPhotoLayerHttpAndCli(unittest.TestCase):
    def setUp(self) -> None:
        self._tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self._tmp.name) / "photo_http.sqlite3"
        self.store = TollAuditLedger(self.db_path)
        load_tol_baseline_seed(self.store.connection)
        self.pipe = AppealRouterPipeline(self.store)
        self.server = create_tol_http_server("127.0.0.1", 0, self.pipe)
        self.port = int(self.server.server_address[1])
        self._thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)
        self._thread.start()

    def tearDown(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self._thread.join(timeout=2.0)
        self.store.close()
        self._tmp.cleanup()

    def _http(self, method: str, path: str, body: Dict[str, Any] | None = None) -> Tuple[int, Dict[str, Any]]:
        url = f"http://127.0.0.1:{self.port}{path}"
        data = json.dumps(body, ensure_ascii=False).encode("utf-8") if body is not None else None
        headers = {"Content-Type": "application/json"} if data is not None else {}
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=5.0) as resp:
                return int(resp.status), json.loads(resp.read().decode("utf-8"))
        except urllib.error.HTTPError as err:
            return int(err.code), json.loads(err.read().decode("utf-8"))

    def test_http_layer_api_assignment_stickiness_and_receipt_rejection(self) -> None:
        st, layers = self._http("GET", "/api/v1/experiment/layers?at=2026-12-02T09:00:00Z")
        self.assertEqual(st, 200)
        photo = [l for l in layers["layers"] if l["layer_id"] == PHOTO_LAYER][0]
        self.assertAlmostEqual(photo["active_ratio"], 0.10, places=6)

        # 分配预览同层同版稳定。
        p1 = self._http("GET", f"/api/v1/experiment/assignment?subject_id=driver-http-01&layer={PHOTO_LAYER}&at={AT_BASE}")[1]
        p2 = self._http("GET", f"/api/v1/experiment/assignment?subject_id=driver-http-01&layer=%E6%8B%8D%E7%85%A7%E5%BF%AB%E5%AE%A1&at={AT_BASE}")[1]
        self.assertEqual(p1["sticky_key"], p2["sticky_key"])
        self.assertEqual(p1["arm"], p2["arm"])

        # 复核入口查询仍返回引导清单与回执。
        st, qr = self._http("POST", "/api/v1/appeals", {
            "query": "活鱼水车申诉 水产", "at": AT_BASE, "zone": "华东主线",
            "subject_id": "driver-http-01", "layer": PHOTO_LAYER,
        })
        self.assertEqual(st, 200)
        self.assertGreaterEqual(len(qr["routed_entries"]), 1)
        self.assertEqual(qr["guidance_checklist"], qr["routed_entries"])
        rid = qr["receipt"]["receipt_id"]
        st, v = self._http("GET", f"/api/v1/receipts/{rid}")
        self.assertEqual(st, 200)
        self.assertTrue(v["valid"])

        # 配比改版一成 -> 五成。
        st, pub = self._http("POST", "/api/v1/experiment/ratio", {
            "layer": "拍照快审", "ratio": "50%", "version": 2,
            "effective_from": "2026-12-02T10:00:00Z", "window_hours": 6,
            "at": "2026-12-02T09:30:00Z",
        })
        self.assertEqual(st, 200, pub)
        self.assertEqual(pub["version"], 2)
        self.assertAlmostEqual(pub["ratio"], 0.50, places=6)

        # 旧回执验真 409 拒收，反馈同样 409。
        st, chk = self._http("GET", f"/api/v1/receipts/{rid}")
        self.assertEqual(st, 409)
        self.assertFalse(chk["valid"])
        self.assertIn("experiment", chk["mismatched_slots"])
        st, fb = self._http("POST", f"/api/v1/receipts/{rid}/feedback", {"note": "stale", "at": "2026-12-02T09:31:00Z"})
        self.assertEqual(st, 409)
        self.assertFalse(fb["check"]["valid"])

        # 改版后新查询的回执有效，且同司机同层同版分组保持。
        st, qr2 = self._http("POST", "/api/v1/appeals", {
            "query": "活鱼水车申诉 水产", "at": AT_RAMP, "zone": "华东主线",
            "subject_id": "driver-http-01", "layer": PHOTO_LAYER,
        })
        self.assertEqual(st, 200)
        self.assertEqual(qr2["experiment_layer"]["version"], 2)
        st, v2 = self._http("GET", f"/api/v1/receipts/{qr2['receipt']['receipt_id']}")
        self.assertEqual(st, 200, v2)

    def test_http_layer_scoped_breaker_endpoint(self) -> None:
        st, res = self._http("POST", "/api/v1/breaker/trip",
                             {"reason": "TOL_PHOTO_TEST", "layer": PHOTO_LAYER, "at": AT_RAMP})
        self.assertEqual(st, 200)
        self.assertEqual(res["layer_id"], PHOTO_LAYER)
        st, qr = self._http("POST", "/api/v1/appeals", {
            "query": "活鱼水车申诉 水产", "at": AT_RAMP, "zone": "华东主线",
            "subject_id": "driver-http-breaker", "layer": PHOTO_LAYER,
        })
        self.assertEqual(st, 200)
        self.assertTrue(qr["breaker_tripped"])
        self.assertEqual(qr["experiment_arm"], "control")
        # 全局熔断未被本层操作触发。
        st, hz = self._http("GET", "/healthz")
        self.assertEqual(st, 200)
        self.assertFalse(hz["breaker_tripped"])
        st, reset = self._http("POST", "/api/v1/breaker/reset", {"layer": PHOTO_LAYER, "at": "2026-12-02T13:00:00Z"})
        self.assertEqual(st, 200)
        self.assertFalse(reset["tripped"])

    def test_http_layer_guardrail_endpoint_versioned(self) -> None:
        st, pub = self._http("POST", "/api/v1/experiment/layers", {
            "layer_id": PHOTO_LAYER, "ratio": 0.5, "version": 2,
            "effective_from": "2026-12-02T10:00:00Z", "window_hours": 6,
            "at": "2026-12-02T09:30:00Z",
        })
        self.assertEqual(st, 200, pub)
        for arm, impr in (("control", 40), ("treatment", 10)):
            st, _ = self._http("POST", "/api/v1/telemetry", {
                "item_id": "TOL-1101" if arm == "control" else "TOL-1102",
                "value": 180.0, "unit": "ms",
                "sampled_at": "2026-12-02T11:30:00Z", "ingested_at": "2026-12-02T11:31:00Z",
                "arm": arm, "exposures": impr, "failures": 0,
                "layer": PHOTO_LAYER, "ratio_version": 2, "at": "2026-12-02T11:31:00Z",
            })
            self.assertEqual(st, 200)
        st, grd = self._http("GET", f"/api/v1/experiment/guardrail?layer={PHOTO_LAYER}&at=2026-12-02T12:00:00Z")
        self.assertEqual(st, 200)
        g = grd["guardrail"]
        self.assertTrue(g["breached"])
        self.assertTrue(g["ratio_versioned"])
        self.assertAlmostEqual(g["srm_chi2"], 18.0, places=4)
        self.assertEqual(g["strata"][0]["ratio_version"], 2)
        # 缺 layer 参数 -> 400。
        st_bad, _ = self._http("GET", "/api/v1/experiment/guardrail?at=2026-12-02T12:00:00Z")
        self.assertEqual(st_bad, 400)

    def test_cli_layers_and_set_ratio(self) -> None:
        cli_db = str(Path(self._tmp.name) / "cli_photo.sqlite3")
        buf = io.StringIO()
        with redirect_stdout(buf):
            rc = run_tol_cli(["--db", cli_db, "layers", "--at", AT_BASE])
        self.assertEqual(rc, 0)
        data = json.loads(buf.getvalue())
        photo = [l for l in data["layers"] if l["layer_id"] == PHOTO_LAYER][0]
        self.assertAlmostEqual(photo["active_ratio"], 0.10, places=6)

        buf2 = io.StringIO()
        with redirect_stdout(buf2):
            rc2 = run_tol_cli([
                "--db", cli_db, "set-ratio", "--layer", "拍照快审", "--ratio", "50",
                "--version", "2", "--effective-from", "2026-12-02T10:00:00Z",
                "--window-hours", "6", "--at", "2026-12-02T09:30:00Z",
            ])
        self.assertEqual(rc2, 0, buf2.getvalue())
        pub = json.loads(buf2.getvalue())
        self.assertEqual(pub["version"], 2)
        self.assertAlmostEqual(pub["ratio"], 0.50, places=6)

        buf3 = io.StringIO()
        with redirect_stdout(buf3):
            rc3 = run_tol_cli(["--db", cli_db, "layers", "--at", AT_RAMP])
        self.assertEqual(rc3, 0)
        layers_after = json.loads(buf3.getvalue())["layers"]
        photo_after = [l for l in layers_after if l["layer_id"] == PHOTO_LAYER][0]
        self.assertEqual(photo_after["active_version"], 2)
        self.assertAlmostEqual(photo_after["active_ratio"], 0.50, places=6)


if __name__ == "__main__":
    unittest.main()
