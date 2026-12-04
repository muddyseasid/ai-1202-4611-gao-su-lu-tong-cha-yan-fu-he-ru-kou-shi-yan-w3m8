"""绿通拍照快审实验层：配比版本契约、层名归一化与同层同版粘性分流。

业务背景：

- ``photo_quick_review``（绿通拍照快审）是在既有复核入口之上新增的互斥实验层，
  放量节奏为配比 v1=10%（一成）扩到 v2=50%（五成）。
- 同一司机（subject_id）在同一层、同一配比版本下反复查询，salted-hash 分桶必须
  给出完全一致的分组；配比升版只改阈值（保留稳定哈希环上的既有档位），不重掷。
- 护栏按"样本采样当时生效的配比版本"与观测窗口核算 SRM，旧版本样本绝不套用
  新版本配比；晚到样本在到达时刻之前不泄漏、到达后按其采样世代归因。
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, Optional, Sequence, Tuple

#: 全局限流盐的历史默认值，保持与 M6 ``tol_hash_bucket_arm`` 完全一致的哈希环。
TOL_DEFAULT_LAYER_SALT = "tol-exp-v1"

#: 绿通拍照快审实验层的规范层名。
TOL_PHOTO_QUICK_REVIEW_LAYER = "photo_quick_review"

#: 配比世代台账槽位（目录 catalog 之外新增的第五维：实验层配比世代）。
TOL_EXPERIMENT_EDITION_SLOT = "experiment"

#: 层名别名表：业务中文名与常见英文命名归一到规范层名，保证 HTTP/CLI/遥测
#: 多入口写法一致；未登记的历史层名（如 seed 目录条目上的 ``green_entry``）原样保留。
_TOL_LAYER_ALIASES: Dict[str, str] = {
    TOL_PHOTO_QUICK_REVIEW_LAYER: TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo-quick-review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo_quick": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo-quick": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photoquickreview": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo_fast_review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo-fast-review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo_fast": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo_review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo-review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "quick_review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "quick-review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "quick": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "green_photo": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "green-photo": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "green_photo_quick_review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "tol_photo_quick_review": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "photo_kuaishen": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "kuaishen": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "拍照快审": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "绿通拍照快审": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "绿通拍照快审实验层": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "拍照快审实验层": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "拍照快审入口": TOL_PHOTO_QUICK_REVIEW_LAYER,
    "绿通拍照": TOL_PHOTO_QUICK_REVIEW_LAYER,
}


def tol_canonical_layer_id(tol_raw: Optional[str]) -> str:
    """把任意入口传入的层名归一为规范层名；未知层原样返回（保留哈希兼容性）。"""
    tol_text = str(tol_raw or "").strip()
    if not tol_text:
        return ""
    if tol_text in _TOL_LAYER_ALIASES:
        return _TOL_LAYER_ALIASES[tol_text]
    tol_key = tol_text.lower().replace("-", "_").replace(" ", "_")
    if tol_key in _TOL_LAYER_ALIASES:
        return _TOL_LAYER_ALIASES[tol_key]
    return tol_text


def tol_parse_treatment_ratio(tol_raw: Any) -> float:
    """解析实验组配比，接受 0.10 / 10 / "10%" / "0.5" 等写法并归一到 [0,1]。"""
    if isinstance(tol_raw, str):
        tol_text = tol_raw.strip()
        if tol_text.endswith("%"):
            tol_value = float(tol_text[:-1].strip()) / 100.0
        else:
            tol_value = float(tol_text)
    else:
        tol_value = float(tol_raw)
    if tol_value > 1.0:  # 百分比写法，例如 10 -> 0.10、50 -> 0.50
        tol_value = tol_value / 100.0
    return min(1.0, max(0.0, tol_value))


def tol_layer_bucket_slot(tol_subject: str, tol_layer_id: str, tol_salt: str = TOL_DEFAULT_LAYER_SALT) -> int:
    """与 M6 相同的 sha256 前 8 位 mod 100 稳定档位（0..99）。"""
    tol_dig = hashlib.sha256(f"{tol_layer_id}:{tol_salt}:{tol_subject}".encode("utf-8")).hexdigest()
    return int(tol_dig[:8], 16) % 100


@dataclass(frozen=True)
class AppealLaneLayerRatioVersion:
    """单个实验层的一个配比版本（一次配比改版一条不可变记录）。"""

    tol_layer_id: str
    tol_version: int
    tol_ratio: float  # 实验组（treatment）目标占比，[0,1]；10% -> 0.10，50% -> 0.50
    tol_salt: str = TOL_DEFAULT_LAYER_SALT
    tol_effective_from: str = "2026-01-01T00:00:00Z"
    #: 该版本护栏观测窗口（小时，滚动回看）；0 表示不按时间裁剪，只做双时点可见性过滤。
    tol_window_hours: float = 0.0
    tol_srm_lim: float = 6.635  # chi2(1) 99% 临界值，与 M5 默认一致
    tol_err_lim: float = 0.05
    tol_label: str = ""
    tol_published_at: str = ""
    tol_persisted: bool = True

    @property
    def tol_ratio_pct(self) -> float:
        return round(self.tol_ratio * 100.0, 6)

    def serialize_tol_version(self) -> Dict[str, Any]:
        return {
            "layer_id": self.tol_layer_id,
            "layer": self.tol_layer_id,
            "version": self.tol_version,
            "ratio_version": self.tol_version,
            "treatment_ratio": round(self.tol_ratio, 6),
            "ratio": round(self.tol_ratio, 6),
            "traffic_ratio": round(self.tol_ratio, 6),
            "treatment_pct": self.tol_ratio_pct,
            "control_ratio": round(1.0 - self.tol_ratio, 6),
            "salt": self.tol_salt,
            "effective_from": self.tol_effective_from,
            "effective_at": self.tol_effective_from,
            "window_hours": self.tol_window_hours,
            "observation_window_hours": self.tol_window_hours,
            "srm_limit": self.tol_srm_lim,
            "error_rate_limit": self.tol_err_lim,
            "label": self.tol_label,
            "published_at": self.tol_published_at or self.tol_effective_from,
            "persisted": self.tol_persisted,
        }


@dataclass(frozen=True)
class AppealLaneLayerConfig:
    """一个实验层的全部配比版本与当前版本指针。"""

    tol_layer_id: str
    tol_display_name: str = ""
    tol_versions: Tuple[AppealLaneLayerRatioVersion, ...] = field(default_factory=tuple)

    def tol_version_numbers(self) -> Tuple[int, ...]:
        return tuple(v.tol_version for v in self.tol_versions)

    def tol_current_version(self) -> AppealLaneLayerRatioVersion:
        return max(self.tol_versions, key=lambda v: v.tol_version)

    def tol_get_version(self, tol_version: int) -> Optional[AppealLaneLayerRatioVersion]:
        for tol_v in self.tol_versions:
            if tol_v.tol_version == int(tol_version):
                return tol_v
        return None

    def tol_active_version(self, tol_at: str) -> AppealLaneLayerRatioVersion:
        """按评估时刻选取"当时生效"的配比版本：effective_from <= at 的最高版本。

        早于所有生效时间时回退到最早版本（基线配比），保证历史会话可归因。
        """
        if not self.tol_versions:
            raise ValueError(f"TOL_EMPTY_LAYER_CONFIG:{self.tol_layer_id}")
        tol_qualified = [v for v in self.tol_versions if v.tol_effective_from <= tol_at]
        if tol_qualified:
            return max(tol_qualified, key=lambda v: (v.tol_effective_from, v.tol_version))
        return min(self.tol_versions, key=lambda v: (v.tol_effective_from, v.tol_version))

    def serialize_tol_config(self, tol_at: str = "") -> Dict[str, Any]:
        tol_active = self.tol_active_version(tol_at) if tol_at and self.tol_versions else self.tol_current_version() if self.tol_versions else None
        return {
            "layer_id": self.tol_layer_id,
            "layer": self.tol_layer_id,
            "display_name": self.tol_display_name,
            "current_version": self.tol_current_version().tol_version if self.tol_versions else 0,
            "active_version": tol_active.tol_version if tol_active else 0,
            "active_ratio": tol_active.tol_ratio if tol_active else 0.5,
            "versions": [v.serialize_tol_version() for v in sorted(self.tol_versions, key=lambda x: x.tol_version)],
        }


@dataclass(frozen=True)
class AppealLaneLayerAssignment:
    """司机在某层某版下的确定性分流结果（同层同版反复查询完全一致）。"""

    tol_subject_id: str
    tol_layer_id: str
    tol_version: int
    tol_ratio: float
    tol_salt: str
    tol_bucket_slot: int
    tol_raw_arm: str  # 哈希环原始分组（不受熔断影响）
    tol_arm: str  # 实际生效分组（熔断时为 control）
    tol_sticky_key: str
    tol_digest: str

    def serialize_tol_assignment(self) -> Dict[str, Any]:
        return {
            "subject_id": self.tol_subject_id,
            "driver_id": self.tol_subject_id,
            "layer_id": self.tol_layer_id,
            "layer": self.tol_layer_id,
            "ratio_version": self.tol_version,
            "version": self.tol_version,
            "treatment_ratio": round(self.tol_ratio, 6),
            "ratio": round(self.tol_ratio, 6),
            "bucket_slot": self.tol_bucket_slot,
            "slot": self.tol_bucket_slot,
            "raw_arm": self.tol_raw_arm,
            "arm": self.tol_arm,
            "experiment_arm": self.tol_arm,
            "sticky_key": self.tol_sticky_key,
            "digest": self.tol_digest,
        }


def tol_resolve_layer_assignment(
    tol_subject: str,
    tol_spec: AppealLaneLayerRatioVersion,
    tol_tripped: bool = False,
) -> AppealLaneLayerAssignment:
    """按层+盐+主体计算稳定档位并按当时配比阈值分桶；熔断时生效臂切回对照。"""
    tol_subj = str(tol_subject or "anon").strip() or "anon"
    tol_slot = tol_layer_bucket_slot(tol_subj, tol_spec.tol_layer_id, tol_spec.tol_salt)
    tol_raw_arm = "treatment" if tol_slot < tol_spec.tol_ratio * 100.0 else "control"
    tol_eff_arm = "control" if tol_tripped else tol_raw_arm
    tol_digest = hashlib.sha256(
        f"{tol_spec.tol_layer_id}:{tol_spec.tol_salt}:{tol_subj}".encode("utf-8")
    ).hexdigest()[:16]
    tol_sticky = f"{tol_spec.tol_layer_id}:v{tol_spec.tol_version}:{tol_subj}"
    return AppealLaneLayerAssignment(
        tol_subject_id=tol_subj,
        tol_layer_id=tol_spec.tol_layer_id,
        tol_version=tol_spec.tol_version,
        tol_ratio=tol_spec.tol_ratio,
        tol_salt=tol_spec.tol_salt,
        tol_bucket_slot=tol_slot,
        tol_raw_arm=tol_raw_arm,
        tol_arm=tol_eff_arm,
        tol_sticky_key=tol_sticky,
        tol_digest=tol_digest,
    )


def tol_pick_payload(tol_payload: Dict[str, Any], tol_keys: Sequence[str], tol_default: Any = None) -> Any:
    """按候选字段名顺序取第一个非空值，兼容不同调用方的命名差异。"""
    for tol_key in tol_keys:
        if tol_key in tol_payload and tol_payload[tol_key] is not None:
            tol_val = tol_payload[tol_key]
            if isinstance(tol_val, str) and tol_val.strip() == "":
                continue
            return tol_val
    return tol_default


def tol_build_version_payload(
    tol_layer_id: str,
    tol_payload: Dict[str, Any],
    tol_next_version: int,
    tol_publish_at: str,
) -> AppealLaneLayerRatioVersion:
    """从 HTTP/CLI/服务载荷解析一条配比版本，兼容多种字段命名。"""
    tol_ratio_raw = tol_pick_payload(
        tol_payload,
        ("ratio", "treatment_ratio", "traffic_ratio", "treatment_pct", "pct", "percent"),
        0.5,
    )
    tol_ratio = tol_parse_treatment_ratio(tol_ratio_raw)
    tol_version = int(
        tol_pick_payload(tol_payload, ("version", "ratio_version", "layer_version", "config_version"), tol_next_version)
        or tol_next_version
    )
    tol_eff_from = str(
        tol_pick_payload(
            tol_payload,
            ("effective_from", "effective_at", "valid_from", "start_at", "at", "published_at"),
            tol_publish_at,
        )
    ).strip() or tol_publish_at
    tol_window = float(
        tol_pick_payload(
            tol_payload,
            ("window_hours", "observation_window_hours", "window_hour", "window"),
            0.0,
        )
        or 0.0
    )
    tol_srm_lim = float(tol_pick_payload(tol_payload, ("srm_limit", "chi2_limit"), 6.635) or 6.635)
    tol_err_lim = float(
        tol_pick_payload(tol_payload, ("err_limit", "error_rate_limit", "error_limit"), 0.05) or 0.05
    )
    tol_salt = str(tol_pick_payload(tol_payload, ("salt",), TOL_DEFAULT_LAYER_SALT) or TOL_DEFAULT_LAYER_SALT).strip()
    tol_label = str(tol_pick_payload(tol_payload, ("label", "note"), "") or "").strip()
    tol_published_at = str(
        tol_pick_payload(tol_payload, ("published_at", "publishedAt"), tol_publish_at) or tol_publish_at
    )
    return AppealLaneLayerRatioVersion(
        tol_layer_id=tol_layer_id,
        tol_version=tol_version,
        tol_ratio=tol_ratio,
        tol_salt=tol_salt,
        tol_effective_from=tol_eff_from,
        tol_window_hours=max(0.0, tol_window),
        tol_srm_lim=tol_srm_lim,
        tol_err_lim=tol_err_lim,
        tol_label=tol_label,
        tol_published_at=tol_published_at,
        tol_persisted=True,
    )
