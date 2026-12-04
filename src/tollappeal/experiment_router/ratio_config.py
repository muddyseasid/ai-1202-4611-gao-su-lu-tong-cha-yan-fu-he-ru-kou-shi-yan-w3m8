"""实验层配比配置兼容入口。

规范实现位于：

- ``tollappeal.experiment_router.layer_contracts``：配比版本契约、层名归一、
  同层同版粘性哈希分流与载荷解析；
- ``tollappeal.experiment_router.layer_service``：配比版本台账持久化、签发与
  当时版本解析。

本模块仅做名称再导出，方便按 ``ratio_config`` / ``RatioConfig`` 约定导入。
"""

from __future__ import annotations

from tollappeal.experiment_router.layer_contracts import (
    TOL_DEFAULT_LAYER_SALT,
    TOL_EXPERIMENT_EDITION_SLOT,
    TOL_PHOTO_QUICK_REVIEW_LAYER,
    AppealLaneLayerAssignment,
    AppealLaneLayerConfig,
    AppealLaneLayerRatioVersion,
    tol_build_version_payload,
    tol_canonical_layer_id,
    tol_layer_bucket_slot,
    tol_parse_treatment_ratio,
    tol_pick_payload,
    tol_resolve_layer_assignment,
)
from tollappeal.experiment_router.layer_service import (
    AppealLaneExperimentLayerService,
    AppealLaneLayerConfigService,
    AppealLanePhotoReviewLayerService,
    AppealLaneRatioConfigService,
    AppealLaneRatioLayerService,
    tol_seed_experiment_layers,
)

#: 更贴近"配比配置服务"语义的别名。
TolRatioConfigService = AppealLaneExperimentLayerService
TolLayerConfigService = AppealLaneExperimentLayerService

__all__ = [
    "TOL_DEFAULT_LAYER_SALT",
    "TOL_EXPERIMENT_EDITION_SLOT",
    "TOL_PHOTO_QUICK_REVIEW_LAYER",
    "AppealLaneLayerAssignment",
    "AppealLaneLayerConfig",
    "AppealLaneLayerRatioVersion",
    "AppealLaneExperimentLayerService",
    "AppealLaneLayerConfigService",
    "AppealLaneRatioConfigService",
    "AppealLaneRatioLayerService",
    "AppealLanePhotoReviewLayerService",
    "TolRatioConfigService",
    "TolLayerConfigService",
    "tol_build_version_payload",
    "tol_canonical_layer_id",
    "tol_layer_bucket_slot",
    "tol_parse_treatment_ratio",
    "tol_pick_payload",
    "tol_resolve_layer_assignment",
    "tol_seed_experiment_layers",
]
