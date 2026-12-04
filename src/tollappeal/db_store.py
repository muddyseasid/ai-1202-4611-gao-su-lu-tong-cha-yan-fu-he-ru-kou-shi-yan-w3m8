"""高速绿通查验复核入口实验 SQLite WAL 持久化存储层。"""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path
from typing import Dict, Optional, Tuple

DEFAULT_TOL_DB_REL = Path("data/tollappeal_ledger.sqlite3")
TOL_EDITION_SLOTS: Tuple[str, ...] = ("lexicon", "catalog", "restriction", "telemetry", "experiment")


def resolve_tol_db_path(explicit_path: Optional[str] = None) -> Path:
    """按参数与环境变量 TOLLAPPEAL_DB_PATH 解析 SQLite 数据库文件路径。"""
    raw_path = explicit_path or os.environ.get("TOLLAPPEAL_DB_PATH", "").strip()
    if raw_path:
        return Path(raw_path).expanduser()
    return DEFAULT_TOL_DB_REL


def _build_tol_schema_statements() -> Tuple[str, ...]:
    """构造高速绿通查验复核入口实验所需的业务与版本台账表 DDL（含实验层配比版本表）。"""
    return (
        """
        CREATE TABLE IF NOT EXISTS tol_edition_ledger (
            tol_domain_slot TEXT PRIMARY KEY,
            tol_generation INTEGER NOT NULL,
            tol_updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_lexicon_rules (
            tol_rule_id TEXT PRIMARY KEY,
            tol_alias_src TEXT NOT NULL,
            tol_canon_dst TEXT NOT NULL,
            tol_rule_prio INTEGER NOT NULL,
            tol_equiv_grp TEXT NOT NULL,
            tol_eff_start TEXT NOT NULL,
            tol_eff_end TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_active_appeals (
            lane_id TEXT PRIMARY KEY,
            appeal_title TEXT NOT NULL,
            plaza_region TEXT NOT NULL,
            appeal_code TEXT NOT NULL,
            appeal_tags_json TEXT NOT NULL,
            pass_latency_ms REAL NOT NULL,
            tol_base_score REAL NOT NULL,
            appeal_exp_pos INTEGER NOT NULL,
            appeal_is_new INTEGER NOT NULL,
            tol_win_start TEXT NOT NULL,
            tol_win_end TEXT NOT NULL,
            appeal_meta_json TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_staged_appeals (
            tol_batch_id TEXT NOT NULL,
            lane_id TEXT NOT NULL,
            tol_snapshot_json TEXT NOT NULL,
            tol_updated_at TEXT NOT NULL,
            PRIMARY KEY (tol_batch_id, lane_id)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_catalog_snapshots (
            tol_generation INTEGER PRIMARY KEY,
            tol_source_action TEXT NOT NULL,
            tol_updated_at TEXT NOT NULL,
            tol_snapshot_json TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_restriction_rules (
            lane_id TEXT NOT NULL,
            tol_block_reason TEXT NOT NULL,
            tol_win_start TEXT NOT NULL,
            tol_win_end TEXT NOT NULL,
            tol_is_blocked INTEGER NOT NULL,
            PRIMARY KEY (lane_id, tol_win_start)
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_telemetry_feed (
            lane_id TEXT NOT NULL,
            tol_obs_val REAL NOT NULL,
            tol_obs_unit TEXT NOT NULL,
            tol_schema_ver TEXT NOT NULL,
            tol_sampled_at TEXT NOT NULL,
            tol_arrived_at TEXT NOT NULL,
            tol_exp_arm TEXT NOT NULL,
            tol_arm_impr INTEGER NOT NULL,
            tol_arm_fail INTEGER NOT NULL,
            tol_layer TEXT NOT NULL DEFAULT '',
            tol_ratio_version INTEGER,
            tol_expected_ratio REAL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_issued_receipts (
            tol_receipt_id TEXT PRIMARY KEY,
            tol_issued_at TEXT NOT NULL,
            tol_query_text TEXT NOT NULL,
            tol_outcome_code TEXT NOT NULL,
            tol_editions_json TEXT NOT NULL,
            tol_edition_digest TEXT NOT NULL,
            tol_result_ids_json TEXT NOT NULL,
            tol_feedback_cnt INTEGER NOT NULL DEFAULT 0,
            tol_layer_versions_json TEXT NOT NULL DEFAULT '{}'
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_runtime_state (
            tol_state_key TEXT PRIMARY KEY,
            tol_state_json TEXT NOT NULL,
            tol_updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_experiment_layer_state (
            tol_layer_id TEXT PRIMARY KEY,
            tol_display_name TEXT NOT NULL DEFAULT '',
            tol_current_version INTEGER NOT NULL DEFAULT 1,
            tol_updated_at TEXT NOT NULL
        )
        """,
        """
        CREATE TABLE IF NOT EXISTS tol_experiment_layer_versions (
            tol_layer_id TEXT NOT NULL,
            tol_version INTEGER NOT NULL,
            tol_ratio REAL NOT NULL,
            tol_salt TEXT NOT NULL,
            tol_effective_from TEXT NOT NULL,
            tol_window_hours REAL NOT NULL DEFAULT 0.0,
            tol_srm_limit REAL NOT NULL DEFAULT 6.635,
            tol_err_limit REAL NOT NULL DEFAULT 0.05,
            tol_label TEXT NOT NULL DEFAULT '',
            tol_config_json TEXT NOT NULL,
            tol_published_at TEXT NOT NULL,
            PRIMARY KEY (tol_layer_id, tol_version)
        )
        """,
        "CREATE INDEX IF NOT EXISTS idx_tol_tel_item ON tol_telemetry_feed (lane_id, tol_sampled_at)",
        "CREATE INDEX IF NOT EXISTS idx_tol_tel_layer ON tol_telemetry_feed (tol_layer, tol_sampled_at)",
        "CREATE INDEX IF NOT EXISTS idx_tol_rest_item ON tol_restriction_rules (lane_id, tol_is_blocked)",
    )


def _tol_column_names(conn: sqlite3.Connection, table: str) -> set[str]:
    return {str(row[1]) for row in conn.execute(f"PRAGMA table_info({table})").fetchall()}


def _tol_migrate_schema(conn: sqlite3.Connection) -> None:
    """对早期快照数据库做 additive 列迁移（新表已由 CREATE IF NOT EXISTS 建立）。"""
    tol_tel_cols = _tol_column_names(conn, "tol_telemetry_feed")
    if tol_tel_cols and "tol_layer" not in tol_tel_cols:
        conn.execute("ALTER TABLE tol_telemetry_feed ADD COLUMN tol_layer TEXT NOT NULL DEFAULT ''")
    if tol_tel_cols and "tol_ratio_version" not in tol_tel_cols:
        conn.execute("ALTER TABLE tol_telemetry_feed ADD COLUMN tol_ratio_version INTEGER")
    if tol_tel_cols and "tol_expected_ratio" not in tol_tel_cols:
        conn.execute("ALTER TABLE tol_telemetry_feed ADD COLUMN tol_expected_ratio REAL")
    tol_rcp_cols = _tol_column_names(conn, "tol_issued_receipts")
    if tol_rcp_cols and "tol_layer_versions_json" not in tol_rcp_cols:
        conn.execute(
            "ALTER TABLE tol_issued_receipts ADD COLUMN tol_layer_versions_json TEXT NOT NULL DEFAULT '{}'"
        )


class TollAuditLedger:
    """管理高速绿通查验复核入口实验的 SQLite WAL 连接、表结构初始化与状态统计。"""

    def __init__(self, db_path: Path) -> None:
        self.tol_db_path = Path(db_path)
        self.tol_db_path.parent.mkdir(parents=True, exist_ok=True)
        self._tol_conn: sqlite3.Connection = sqlite3.connect(
            str(self.tol_db_path),
            check_same_thread=False,
            timeout=15.0,
        )
        self._tol_conn.execute("PRAGMA journal_mode=WAL")
        self._tol_conn.execute("PRAGMA synchronous=NORMAL")
        self._tol_conn.execute("PRAGMA foreign_keys=ON")
        self._tol_conn.execute("PRAGMA busy_timeout=5000")
        self.initialize_tol_schema()

    @property
    def connection(self) -> sqlite3.Connection:
        return self._tol_conn

    def initialize_tol_schema(self, init_at: str = "2026-12-01T00:00:00Z") -> None:
        with self._tol_conn:
            tol_ddl = _build_tol_schema_statements()
            # 先建表（CREATE TABLE IF NOT EXISTS 对旧库不补列），再做 additive 迁移，
            # 最后建索引——否则引用新列的索引会在 ALTER 之前失败。
            for ddl_sql in tol_ddl:
                if ddl_sql.lstrip().upper().startswith("CREATE INDEX"):
                    continue
                self._tol_conn.execute(ddl_sql)
            _tol_migrate_schema(self._tol_conn)
            for ddl_sql in tol_ddl:
                if ddl_sql.lstrip().upper().startswith("CREATE INDEX"):
                    self._tol_conn.execute(ddl_sql)
            for slot_name in TOL_EDITION_SLOTS:
                self._tol_conn.execute(
                    "INSERT OR IGNORE INTO tol_edition_ledger (tol_domain_slot, tol_generation, tol_updated_at) VALUES (?, ?, ?)",
                    (slot_name, 1, init_at),
                )

    def fetch_tol_counts(self) -> Dict[str, int]:
        """返回关键表当前记录数，用于健康检查与运维巡检。"""
        table_map = {
            "lexicon_rules": "tol_lexicon_rules",
            "appeals": "tol_active_appeals",
            "staged_rows": "tol_staged_appeals",
            "snapshots": "tol_catalog_snapshots",
            "restrictions": "tol_restriction_rules",
            "telemetry_points": "tol_telemetry_feed",
            "receipts": "tol_issued_receipts",
        }
        counts: Dict[str, int] = {}
        for label, tbl_name in table_map.items():
            row = self._tol_conn.execute(f"SELECT COUNT(1) FROM {tbl_name}").fetchone()
            counts[label] = int(row[0]) if row else 0
        return counts

    def read_tol_journal_mode(self) -> str:
        row = self._tol_conn.execute("PRAGMA journal_mode").fetchone()
        return str(row[0]).lower() if row else "unknown"

    def close(self) -> None:
        if self._tol_conn is not None:
            self._tol_conn.close()
