"""实验层配比版本台账服务：配比改版签发、当时版本解析与粘性分流预览。

配比改版与目录发布一样是单调版本事件：每次签发新配比版本都会推进
``tol_edition_ledger`` 的 ``experiment`` 世代位，回执核验时据此拒收旧会话凭据。
"""

from __future__ import annotations

import json
import sqlite3
from typing import Any, Dict, List, Optional

from tollappeal.experiment_router.layer_contracts import (
    TOL_EXPERIMENT_EDITION_SLOT,
    AppealLaneLayerAssignment,
    AppealLaneLayerConfig,
    AppealLaneLayerRatioVersion,
    tol_build_version_payload,
    tol_canonical_layer_id,
    tol_resolve_layer_assignment,
)


class AppealLaneExperimentLayerService:
    """管理实验层（如绿通拍照快审 ``photo_quick_review``）的配比版本与分流预览。"""

    def __init__(self, tol_conn: sqlite3.Connection) -> None:
        self._tol_conn = tol_conn

    # ------------------------------------------------------------------ 世代
    def current_experiment_gen(self) -> int:
        tol_row = self._tol_conn.execute(
            "SELECT tol_generation FROM tol_edition_ledger WHERE tol_domain_slot = ?",
            (TOL_EXPERIMENT_EDITION_SLOT,),
        ).fetchone()
        return int(tol_row[0]) if tol_row else 1

    def _bump_experiment_gen(self, tol_at: str) -> int:
        self._tol_conn.execute(
            "INSERT OR IGNORE INTO tol_edition_ledger (tol_domain_slot, tol_generation, tol_updated_at) "
            "VALUES (?, 1, ?)",
            (TOL_EXPERIMENT_EDITION_SLOT, tol_at),
        )
        self._tol_conn.execute(
            "UPDATE tol_edition_ledger SET tol_generation = tol_generation + 1, tol_updated_at = ? "
            "WHERE tol_domain_slot = ?",
            (tol_at, TOL_EXPERIMENT_EDITION_SLOT),
        )
        return self.current_experiment_gen()

    # ------------------------------------------------------------------ 读取
    def _load_config(self, tol_layer_id: str) -> Optional[AppealLaneLayerConfig]:
        tol_state = self._tol_conn.execute(
            "SELECT tol_display_name, tol_current_version FROM tol_experiment_layer_state WHERE tol_layer_id = ?",
            (tol_layer_id,),
        ).fetchone()
        tol_rows = self._tol_conn.execute(
            "SELECT tol_version, tol_ratio, tol_salt, tol_effective_from, tol_window_hours, "
            "tol_srm_limit, tol_err_limit, tol_label, tol_config_json, tol_published_at "
            "FROM tol_experiment_layer_versions WHERE tol_layer_id = ? ORDER BY tol_version ASC",
            (tol_layer_id,),
        ).fetchall()
        if not tol_rows:
            return None
        tol_versions: List[AppealLaneLayerRatioVersion] = []
        for r in tol_rows:
            tol_cfg = json.loads(r[8]) if r[8] else {}
            tol_versions.append(
                AppealLaneLayerRatioVersion(
                    tol_layer_id=tol_layer_id,
                    tol_version=int(r[0]),
                    tol_ratio=float(r[1]),
                    tol_salt=str(r[2]),
                    tol_effective_from=str(r[3]),
                    tol_window_hours=float(r[4] or 0.0),
                    tol_srm_lim=float(r[5] or 6.635),
                    tol_err_lim=float(r[6] or 0.05),
                    tol_label=str(r[7] or ""),
                    tol_published_at=str(r[9] or tol_cfg.get("published_at", "")),
                    tol_persisted=True,
                )
            )
        return AppealLaneLayerConfig(
            tol_layer_id=tol_layer_id,
            tol_display_name=str(tol_state[0]) if tol_state else "",
            tol_versions=tuple(tol_versions),
        )

    def list_layer_configs(self) -> List[AppealLaneLayerConfig]:
        tol_ids = [
            str(r[0])
            for r in self._tol_conn.execute(
                "SELECT tol_layer_id FROM tol_experiment_layer_state ORDER BY tol_layer_id ASC"
            ).fetchall()
        ]
        return [cfg for lid in tol_ids if (cfg := self._load_config(lid)) is not None]

    def list_layers_payload(self, tol_at: str = "") -> List[Dict[str, Any]]:
        return [cfg.serialize_tol_config(tol_at) for cfg in self.list_layer_configs()]

    def get_layer_config(self, tol_layer: str) -> Optional[AppealLaneLayerConfig]:
        tol_cid = tol_canonical_layer_id(tol_layer)
        if not tol_cid:
            return None
        tol_cfg = self._load_config(tol_cid)
        if tol_cfg is not None:
            return tol_cfg
        # 别名可能指向尚未在 state 表登记、但版本表存在的层。
        tol_row = self._tol_conn.execute(
            "SELECT 1 FROM tol_experiment_layer_versions WHERE tol_layer_id = ? LIMIT 1",
            (tol_cid,),
        ).fetchone()
        return self._load_config(tol_cid) if tol_row else None

    def resolve_layer_spec(self, tol_layer: str, tol_at: str) -> Optional[AppealLaneLayerRatioVersion]:
        tol_cfg = self.get_layer_config(tol_layer)
        return tol_cfg.tol_active_version(tol_at) if tol_cfg is not None else None

    def current_version_map(self) -> Dict[str, int]:
        """返回 {规范层名: 当前最新版本号}，供回执绑定配比版本摘要。"""
        return {
            cfg.tol_layer_id: cfg.tol_current_version().tol_version
            for cfg in self.list_layer_configs()
        }

    def preview_assignment(
        self,
        tol_subject: str,
        tol_layer: str,
        tol_at: str,
        tol_tripped: bool = False,
    ) -> Optional[AppealLaneLayerAssignment]:
        tol_spec = self.resolve_layer_spec(tol_layer, tol_at)
        if tol_spec is None:
            return None
        return tol_resolve_layer_assignment(tol_subject, tol_spec, tol_tripped=tol_tripped)

    # ------------------------------------------------------------------ 签发
    def publish_ratio_version(
        self,
        tol_payload: Dict[str, Any],
        tol_at: str,
    ) -> Dict[str, Any]:
        """签发一个新的配比版本并推进 experiment 世代；返回可序列化结果。"""
        tol_raw_layer = str(
            tol_payload.get("layer_id",
            tol_payload.get("layer",
            tol_payload.get("experiment_layer",
            tol_payload.get("name", ""))))
        ).strip()
        if not tol_raw_layer:
            raise ValueError("TOL_MISSING_LAYER_ID")
        tol_layer_id = tol_canonical_layer_id(tol_raw_layer)
        tol_cfg = self._load_config(tol_layer_id)
        tol_next = (tol_cfg.tol_current_version().tol_version + 1) if tol_cfg is not None else 1
        tol_version = int(tol_payload.get("version", tol_payload.get("ratio_version", tol_next)) or tol_next)
        if tol_cfg is not None and tol_cfg.tol_get_version(tol_version) is not None:
            raise ValueError(f"TOL_DUPLICATE_LAYER_VERSION:{tol_layer_id}:v{tol_version}")
        tol_spec = tol_build_version_payload(tol_layer_id, tol_payload, tol_next, tol_at)
        tol_display = str(
            tol_payload.get("display_name",
            tol_payload.get("title",
            tol_cfg.tol_display_name if tol_cfg else "绿通拍照快审实验层" if tol_layer_id == "photo_quick_review" else tol_layer_id))
        )
        tol_blob = json.dumps(tol_spec.serialize_tol_version(), ensure_ascii=False, sort_keys=True)
        with self._tol_conn:
            self._tol_conn.execute(
                "INSERT INTO tol_experiment_layer_versions "
                "(tol_layer_id, tol_version, tol_ratio, tol_salt, tol_effective_from, tol_window_hours, "
                "tol_srm_limit, tol_err_limit, tol_label, tol_config_json, tol_published_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) "
                "ON CONFLICT(tol_layer_id, tol_version) DO UPDATE SET "
                "tol_ratio=excluded.tol_ratio, tol_salt=excluded.tol_salt, "
                "tol_effective_from=excluded.tol_effective_from, tol_window_hours=excluded.tol_window_hours, "
                "tol_srm_limit=excluded.tol_srm_limit, tol_err_limit=excluded.tol_err_limit, "
                "tol_label=excluded.tol_label, tol_config_json=excluded.tol_config_json, "
                "tol_published_at=excluded.tol_published_at",
                (
                    tol_layer_id, tol_spec.tol_version, tol_spec.tol_ratio, tol_spec.tol_salt,
                    tol_spec.tol_effective_from, tol_spec.tol_window_hours, tol_spec.tol_srm_lim,
                    tol_spec.tol_err_lim, tol_spec.tol_label, tol_blob, tol_spec.tol_published_at,
                ),
            )
            self._tol_conn.execute(
                "INSERT INTO tol_experiment_layer_state (tol_layer_id, tol_display_name, tol_current_version, tol_updated_at) "
                "VALUES (?, ?, ?, ?) "
                "ON CONFLICT(tol_layer_id) DO UPDATE SET tol_display_name=excluded.tol_display_name, "
                "tol_current_version=excluded.tol_current_version, tol_updated_at=excluded.tol_updated_at",
                (tol_layer_id, tol_display, tol_spec.tol_version, tol_at),
            )
            tol_exp_g = self._bump_experiment_gen(tol_at)
        return {
            "layer_id": tol_layer_id,
            "display_name": tol_display,
            "version": tol_spec.tol_version,
            "ratio": round(tol_spec.tol_ratio, 6),
            "treatment_pct": tol_spec.tol_ratio_pct,
            "effective_from": tol_spec.tol_effective_from,
            "window_hours": tol_spec.tol_window_hours,
            "experiment_generation": tol_exp_g,
            "published_at": tol_spec.tol_published_at,
        }

    # 语义别名：部分调用方按"调比/配比配置"命名。
    update_tol_ratio = publish_ratio_version
    set_tol_ratio = publish_ratio_version
    upsert_tol_layer_config = publish_ratio_version


# 常见参考命名别名，便于按不同模块约定导入同一服务。
AppealLaneLayerConfigService = AppealLaneExperimentLayerService
AppealLaneRatioConfigService = AppealLaneExperimentLayerService
AppealLaneRatioLayerService = AppealLaneExperimentLayerService
AppealLanePhotoReviewLayerService = AppealLaneExperimentLayerService


def tol_seed_experiment_layers(conn: sqlite3.Connection, seed_layers: List[Dict[str, Any]], init_at: str) -> int:
    """装载种子中的实验层配比版本（幂等：同层同版 INSERT OR REPLACE）。"""
    tol_count = 0
    for tol_layer in seed_layers or []:
        if not isinstance(tol_layer, dict):
            continue
        tol_layer_id = tol_canonical_layer_id(str(tol_layer.get("layer_id", tol_layer.get("layer", ""))))
        if not tol_layer_id:
            continue
        tol_display = str(tol_layer.get("display_name", tol_layer.get("title", tol_layer_id)))
        tol_versions = tol_layer.get("versions", [])
        if not tol_versions and tol_layer.get("ratio") is not None:
            tol_versions = [tol_layer]
        for tol_v in tol_versions:
            tol_payload = dict(tol_v)
            tol_payload.setdefault("layer_id", tol_layer_id)
            tol_payload.setdefault("display_name", tol_display)
            tol_payload.setdefault("at", init_at)
            # 种子装载不走世代自增，直接写版本表；版本号缺省按顺序补齐。
            tol_version = int(tol_payload.get("version", tol_payload.get("ratio_version", tol_count + 1)) or (tol_count + 1))
            tol_spec = tol_build_version_payload(tol_layer_id, tol_payload, tol_version, str(tol_payload.get("published_at", init_at)))
            tol_blob = json.dumps(tol_spec.serialize_tol_version(), ensure_ascii=False, sort_keys=True)
            conn.execute(
                "INSERT OR REPLACE INTO tol_experiment_layer_versions "
                "(tol_layer_id, tol_version, tol_ratio, tol_salt, tol_effective_from, tol_window_hours, "
                "tol_srm_limit, tol_err_limit, tol_label, tol_config_json, tol_published_at) "
                "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
                (
                    tol_layer_id, tol_spec.tol_version, tol_spec.tol_ratio, tol_spec.tol_salt,
                    tol_spec.tol_effective_from, tol_spec.tol_window_hours, tol_spec.tol_srm_lim,
                    tol_spec.tol_err_lim, tol_spec.tol_label, tol_blob, tol_spec.tol_published_at,
                ),
            )
            tol_count += 1
        tol_current = max(
            [int(v.get("version", v.get("ratio_version", 1)) or 1) for v in tol_versions if isinstance(v, dict)] or [1]
        )
        conn.execute(
            "INSERT OR REPLACE INTO tol_experiment_layer_state (tol_layer_id, tol_display_name, tol_current_version, tol_updated_at) "
            "VALUES (?, ?, ?, ?)",
            (tol_layer_id, tol_display, tol_current, init_at),
        )
    return tol_count
