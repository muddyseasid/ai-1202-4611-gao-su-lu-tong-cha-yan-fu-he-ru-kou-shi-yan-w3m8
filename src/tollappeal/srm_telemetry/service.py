import sqlite3
from typing import Any, Dict, List, Optional, Sequence

from tollappeal.lane_catalog.contracts import AppealLaneCatalogItem
from tollappeal.srm_telemetry.contracts import AppealLaneSignalBundle, AppealLaneTelemetryPoint
from tollappeal.srm_telemetry.guardrail_stats import (
    tol_compute_srm_guardrail,
    tol_convert_to_canonical_unit,
    tol_resolve_point_in_time_signals,
)
from tollappeal.experiment_router.layer_contracts import (
    AppealLaneLayerRatioVersion,
    tol_canonical_layer_id,
    tol_parse_treatment_ratio,
)


class AppealLaneTelemetryService:
    def __init__(self, tol_conn: sqlite3.Connection) -> None:
        self._tol_conn = tol_conn

    def current_tol_tel_gen(self) -> int:
        tol_row = self._tol_conn.execute(
            "SELECT tol_generation FROM tol_edition_ledger WHERE tol_domain_slot = ?",
            ("telemetry",),
        ).fetchone()
        return int(tol_row[0]) if tol_row else 1

    def active_tol_schema(self) -> str:
        tol_row = self._tol_conn.execute(
            "SELECT tol_state_json FROM tol_runtime_state WHERE tol_state_key = ?",
            ("tol_telemetry_schema",),
        ).fetchone()
        return str(tol_row[0]) if tol_row else "v2"

    def list_tol_points(self) -> List[AppealLaneTelemetryPoint]:
        tol_rows = self._tol_conn.execute(
            "SELECT lane_id, tol_obs_val, tol_obs_unit, tol_schema_ver, tol_sampled_at, tol_arrived_at, "
            "tol_exp_arm, tol_arm_impr, tol_arm_fail, tol_layer, tol_ratio_version, tol_expected_ratio "
            "FROM tol_telemetry_feed ORDER BY tol_sampled_at ASC, tol_arrived_at ASC"
        ).fetchall()
        return [
            AppealLaneTelemetryPoint(
                lane_id=r[0],
                tol_obs_val=float(r[1]),
                tol_obs_unit=r[2],
                tol_schema_ver=r[3],
                tol_sampled_at=r[4],
                tol_arrived_at=r[5],
                tol_exp_arm=r[6],
                tol_arm_impr=int(r[7]),
                tol_arm_fail=int(r[8]),
                tol_layer=str(r[9] or ""),
                tol_ratio_version=int(r[10]) if r[10] is not None else None,
                tol_expected_ratio=float(r[11]) if r[11] is not None else None,
            )
            for r in tol_rows
        ]

    def ingest_tol_point(self, tol_payload: Dict[str, Any], tol_at: str) -> Dict[str, Any]:
        tol_tid = str(tol_payload.get("lane_id", tol_payload.get("item_id", ""))).strip()
        tol_u = str(tol_payload.get("unit", "ms")).strip()
        tol_sv = str(tol_payload.get("schema_ver", "v2")).strip()
        tol_sa = str(tol_payload.get("sampled_at", tol_at)).strip()
        tol_ia = str(tol_payload.get("ingested_at", tol_at)).strip()
        tol_rv = float(tol_payload.get("value", tol_payload.get("raw_value", 0.0)))
        tol_cv, tol_cu = tol_convert_to_canonical_unit(tol_rv, tol_u)
        tol_arm = str(tol_payload.get("arm", "")).strip()
        tol_exp = int(tol_payload.get("exposures", 0))
        tol_fl = int(tol_payload.get("failures", 0))
        tol_layer = tol_canonical_layer_id(
            str(tol_payload.get(
                "layer",
                tol_payload.get("layer_id",
                tol_payload.get("experiment_layer",
                tol_payload.get("lane_layer", ""))))
            )
        )
        tol_rver_raw = tol_payload.get(
            "ratio_version",
            tol_payload.get("experiment_layer_version",
            tol_payload.get("config_version",
            tol_payload.get("experiment_version",
            tol_payload.get("layer_version")))),
        )
        tol_ratio_version = int(tol_rver_raw) if tol_rver_raw is not None and str(tol_rver_raw).strip() != "" else None
        tol_eraw = tol_payload.get("expected_ratio", tol_payload.get("ratio", tol_payload.get("treatment_ratio", tol_payload.get("pct"))))
        tol_expected_ratio = tol_parse_treatment_ratio(tol_eraw) if tol_eraw is not None and str(tol_eraw).strip() != "" else None
        if not tol_tid:
            raise ValueError("TOL_MISSING_TELEMETRY_ID")
        with self._tol_conn:
            self._tol_conn.execute(
                "INSERT INTO tol_telemetry_feed "
                "(lane_id, tol_obs_val, tol_obs_unit, tol_schema_ver, tol_sampled_at, tol_arrived_at, "
                "tol_exp_arm, tol_arm_impr, tol_arm_fail, tol_layer, tol_ratio_version, tol_expected_ratio) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (tol_tid, tol_rv, tol_u, tol_sv, tol_sa, tol_ia, tol_arm, tol_exp, tol_fl,
                 tol_layer, tol_ratio_version, tol_expected_ratio),
            )
            self._tol_conn.execute(
                "INSERT INTO tol_runtime_state (tol_state_key, tol_state_json, tol_updated_at) VALUES (?, ?, ?) "
                "ON CONFLICT(tol_state_key) DO UPDATE SET tol_state_json=excluded.tol_state_json, tol_updated_at=excluded.tol_updated_at",
                ("tol_telemetry_schema", tol_sv, tol_at),
            )
            self._tol_conn.execute(
                "UPDATE tol_edition_ledger SET tol_generation = tol_generation + 1, tol_updated_at = ? WHERE tol_domain_slot = ?",
                (tol_at, "telemetry"),
            )
        return {
            "lane_id": tol_tid,
            "canonical_value": tol_cv,
            "canonical_unit": tol_cu,
            "schema_ver": tol_sv,
            "telemetry_generation": self.current_tol_tel_gen(),
        }

    def resolve_tol_bundle(
        self,
        lane_entries: Sequence[AppealLaneCatalogItem],
        tol_at: str,
        tol_layer: str = "",
        tol_layer_service: Optional[Any] = None,
    ) -> AppealLaneSignalBundle:
        tol_readings = self.list_tol_points()
        tol_res = tol_resolve_point_in_time_signals(lane_entries, tol_readings, tol_at)
        tol_layer_cid = tol_canonical_layer_id(tol_layer)
        tol_versions: Sequence[AppealLaneLayerRatioVersion] = ()
        if tol_layer_cid and tol_layer_service is not None:
            tol_cfg = tol_layer_service.get_layer_config(tol_layer_cid)
            if tol_cfg is not None:
                tol_versions = tol_cfg.tol_versions
        if tol_layer_cid:
            # 命名实验层：按当时配比版本与观测窗口分层判偏斜。
            tol_grd = tol_compute_srm_guardrail(
                tol_readings,
                tol_at,
                tol_layer=tol_layer_cid,
                tol_versions=tol_versions,
            )
        else:
            # 全局/未分层查询：保持 M5 历史 50/50 池化 SRM 契约。
            tol_grd = tol_compute_srm_guardrail(tol_readings, tol_at)
        return AppealLaneSignalBundle(
            tol_tel_gen=self.current_tol_tel_gen(),
            tol_active_schema=self.active_tol_schema(),
            tol_signals=tol_res,
            tol_guardrail=tol_grd,
        )
