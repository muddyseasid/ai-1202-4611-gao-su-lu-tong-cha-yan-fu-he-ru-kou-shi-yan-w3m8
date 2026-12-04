"""高速绿通查验复核入口实验后端服务包。"""

from tollappeal.db_store import TollAuditLedger, resolve_tol_db_path
from tollappeal.pipeline import AppealRouterPipeline
from tollappeal.seed_loader import load_tol_baseline_seed, load_tol_dirty_bundle
from tollappeal.experiment_router.layer_contracts import (
    TOL_PHOTO_QUICK_REVIEW_LAYER,
    AppealLaneLayerAssignment,
    AppealLaneLayerConfig,
    AppealLaneLayerRatioVersion,
    tol_canonical_layer_id,
    tol_parse_treatment_ratio,
    tol_resolve_layer_assignment,
)
from tollappeal.experiment_router.layer_service import (
    AppealLaneExperimentLayerService,
    AppealLaneRatioConfigService,
)
from tollappeal.srm_telemetry.guardrail_stats import (
    tol_compute_layer_guardrail,
    tol_compute_versioned_srm_guardrail,
)

PACKAGE_NAME = "tollappeal"
SERVICE_TITLE = "高速绿通查验复核入口实验"
DEFAULT_PORT = 18250
DEFAULT_ENDPOINT = "/api/v1/appeals"
METRIC_FIELD = "pass_latency_ms"
METRIC_UNIT = "ms"
ALT_METRIC_UNIT = "sec"
ZONE_FIELD = "plaza_region"
ARCHETYPE_MODE = "experiment"
RESULT_COLLECTION_KEY = "routed_entries"


def describe_tol_package() -> dict[str, object]:
    """返回服务包元信息，便于自检与路由清单核对。"""
    return {
        "package": PACKAGE_NAME,
        "title": SERVICE_TITLE,
        "port": DEFAULT_PORT,
        "endpoint": DEFAULT_ENDPOINT,
        "metric": METRIC_FIELD,
        "unit": METRIC_UNIT,
        "zone_field": ZONE_FIELD,
        "mode": ARCHETYPE_MODE,
    }


__all__ = [
    "ARCHETYPE_MODE",
    "DEFAULT_ENDPOINT",
    "DEFAULT_PORT",
    "METRIC_FIELD",
    "METRIC_UNIT",
    "PACKAGE_NAME",
    "RESULT_COLLECTION_KEY",
    "SERVICE_TITLE",
    "TOL_PHOTO_QUICK_REVIEW_LAYER",
    "ZONE_FIELD",
    "AppealLaneExperimentLayerService",
    "AppealLaneLayerAssignment",
    "AppealLaneLayerConfig",
    "AppealLaneLayerRatioVersion",
    "AppealLaneRatioConfigService",
    "AppealRouterPipeline",
    "TollAuditLedger",
    "describe_tol_package",
    "load_tol_baseline_seed",
    "load_tol_dirty_bundle",
    "resolve_tol_db_path",
    "tol_canonical_layer_id",
    "tol_compute_layer_guardrail",
    "tol_compute_versioned_srm_guardrail",
    "tol_parse_treatment_ratio",
    "tol_resolve_layer_assignment",
]
