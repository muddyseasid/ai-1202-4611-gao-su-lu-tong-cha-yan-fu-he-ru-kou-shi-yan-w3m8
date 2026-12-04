from datetime import datetime
from decimal import Decimal, ROUND_HALF_UP
import math
from typing import Any, Dict, List, Optional, Sequence, Tuple

from tollappeal.lane_catalog.contracts import AppealLaneCatalogItem
from tollappeal.srm_telemetry.contracts import (
    AppealLaneGuardrailSummary,
    AppealLaneResolvedSignal,
    AppealLaneTelemetryPoint,
)
from tollappeal.experiment_router.layer_contracts import (
    AppealLaneLayerRatioVersion,
    tol_canonical_layer_id,
)

_TOL_PRI_UNIT = "ms"
_TOL_ALT_UNIT = "sec"
_TOL_ALT_SCALE = Decimal("1000.0000000000")


def tol_convert_to_canonical_unit(tol_val: float, tol_unit: str) -> Tuple[float, str]:
    tol_cu = tol_unit.strip()
    tol_dv = Decimal(str(tol_val))
    if tol_cu == _TOL_PRI_UNIT:
        tol_q = tol_dv.quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return float(tol_q), _TOL_PRI_UNIT
    if tol_cu == _TOL_ALT_UNIT:
        tol_c = (tol_dv * _TOL_ALT_SCALE).quantize(Decimal("0.000001"), rounding=ROUND_HALF_UP)
        return float(tol_c), _TOL_PRI_UNIT
    raise ValueError(f"TOL_UNSUPPORTED_UNIT: {tol_cu}")


def tol_welford_standardize(tol_vals: Dict[str, float], tol_eps: float = 1e-9) -> Dict[str, float]:
    if not tol_vals:
        return {}
    tol_keys = sorted(tol_vals)
    tol_n = 0
    tol_mu = 0.0
    tol_m2 = 0.0
    for tol_k in tol_keys:
        tol_x = float(tol_vals[tol_k])
        tol_n += 1
        tol_d1 = tol_x - tol_mu
        tol_mu += tol_d1 / tol_n
        tol_d2 = tol_x - tol_mu
        tol_m2 += tol_d1 * tol_d2
    tol_var = max(0.0, tol_m2 / tol_n)
    tol_den = math.sqrt(tol_var + tol_eps)
    return {tol_k: (float(tol_vals[tol_k]) - tol_mu) / tol_den for tol_k in tol_keys}


def tol_time_decay(tol_samp_iso: str, tol_at: str, tol_hl_h: float = 24.0) -> float:
    tol_t0 = datetime.fromisoformat(tol_samp_iso.replace("Z", "+00:00"))
    tol_t1 = datetime.fromisoformat(tol_at.replace("Z", "+00:00"))
    tol_age = max(0.0, (tol_t1 - tol_t0).total_seconds() / 3600.0)
    return math.exp(-math.log(2.0) * tol_age / max(1.0, tol_hl_h))


def tol_compute_srm_guardrail(
    tol_readings: Sequence[AppealLaneTelemetryPoint],
    tol_at: str,
    tol_srm_lim: float = 6.635,
    tol_err_lim: float = 0.05,
    tol_layer: str = "",
    tol_versions: Sequence[AppealLaneLayerRatioVersion] = (),
    tol_window_hours: Optional[float] = None,
) -> AppealLaneGuardrailSummary:
    # 传入实验层配比调度/窗口参数时，走"按当时配比版本分层"的新护栏；
    # 不传任何新参数时保持 M5 历史的 50/50 池化卡方行为，保证旧契约不变。
    if tol_layer or tol_versions or tol_window_hours is not None:
        return tol_compute_layer_guardrail(
            tol_readings,
            tol_at,
            tol_layer=tol_layer,
            tol_versions=tol_versions,
            tol_srm_lim=tol_srm_lim,
            tol_err_lim=tol_err_lim,
            tol_window_hours=tol_window_hours,
        )
    tol_cn = 0
    tol_tn = 0
    tol_tf = 0
    for tol_obs in tol_readings:
        if tol_obs.tol_sampled_at <= tol_at and tol_obs.tol_arrived_at <= tol_at:
            if tol_obs.tol_exp_arm == "control":
                tol_cn += max(0, tol_obs.tol_arm_impr)
            elif tol_obs.tol_exp_arm == "treatment":
                tol_tn += max(0, tol_obs.tol_arm_impr)
                tol_tf += max(0, tol_obs.tol_arm_fail)
    tol_tot = tol_cn + tol_tn
    if tol_tot == 0:
        return AppealLaneGuardrailSummary()
    tol_exp = tol_tot / 2.0
    tol_chi2 = ((tol_cn - tol_exp) ** 2) / tol_exp + ((tol_tn - tol_exp) ** 2) / tol_exp
    tol_fr = (tol_tf / float(tol_tn)) if tol_tn > 0 else 0.0
    tol_rs: List[str] = []
    if tol_chi2 > tol_srm_lim:
        tol_rs.append("TOL_SRM_IMBALANCE")
    if tol_fr > tol_err_lim:
        tol_rs.append("TOL_ERROR_RATE_BREACH")
    return AppealLaneGuardrailSummary(
        tol_ctrl_n=tol_cn,
        tol_trt_n=tol_tn,
        tol_trt_fail=tol_tf,
        tol_chi2=tol_chi2,
        tol_fail_rate=tol_fr,
        tol_breached=bool(tol_rs),
        tol_breach_msg=",".join(tol_rs),
    )


def _tol_parse_iso_dt(tol_iso: str) -> datetime:
    return datetime.fromisoformat(str(tol_iso).replace("Z", "+00:00"))


def tol_compute_layer_guardrail(
    tol_readings: Sequence[AppealLaneTelemetryPoint],
    tol_at: str,
    tol_layer: str = "",
    tol_versions: Sequence[AppealLaneLayerRatioVersion] = (),
    tol_srm_lim: Optional[float] = None,
    tol_err_lim: Optional[float] = None,
    tol_window_hours: Optional[float] = None,
) -> AppealLaneGuardrailSummary:
    """按"样本采样当时生效的配比版本 + 观测窗口"分层核算 SRM 与错误率。

    关键防误熔断语义：

    1. 双时点门控不变：``sampled_at <= at`` 且 ``arrived_at <= at`` 才计入，
       晚到样本在到达前不泄漏；到达后按其 ``sampled_at`` 归因到旧配比版本。
    2. 每个样本优先用显式 ``ratio_version`` / ``expected_ratio``，否则按采样时刻
       在配比调度表中解析当时版本的目标配比（一成时代样本用 0.10，五成时代用 0.50），
       杜绝"旧样本照新版配比算"的虚假偏斜。
    3. 各版本队列分别做卡方拟合后求和；正常调比（各队列贴合各自配比）不越界，
       任一队列真实偏斜足够大仍会被捕获（短窗口小样本同样生效）。
    4. ``window_hours>0`` 的版本队列只回看采样时间在窗口内的样本；0 表示不裁剪。
    """
    tol_layer_cid = tol_canonical_layer_id(tol_layer)
    tol_version_map = {v.tol_version: v for v in tol_versions}

    tol_active_spec: Optional[AppealLaneLayerRatioVersion] = None
    if tol_versions:
        tol_qualified = [v for v in tol_versions if v.tol_effective_from <= tol_at]
        if tol_qualified:
            tol_active_spec = max(tol_qualified, key=lambda v: (v.tol_effective_from, v.tol_version))
        else:
            tol_active_spec = min(tol_versions, key=lambda v: (v.tol_effective_from, v.tol_version))
    tol_srm_limit = float(tol_srm_lim if tol_srm_lim is not None else (tol_active_spec.tol_srm_lim if tol_active_spec else 6.635))
    tol_err_limit = float(tol_err_lim if tol_err_lim is not None else (tol_active_spec.tol_err_lim if tol_active_spec else 0.05))
    tol_default_window = float(tol_window_hours if tol_window_hours is not None else (tol_active_spec.tol_window_hours if tol_active_spec else 0.0))
    tol_at_dt = _tol_parse_iso_dt(tol_at)

    tol_strata: Dict[str, Dict[str, Any]] = {}
    tol_cn = 0
    tol_tn = 0
    tol_tf = 0
    tol_versioned = bool(tol_versions) or any(
        o.tol_ratio_version is not None or o.tol_expected_ratio is not None for o in tol_readings
    )

    for tol_obs in tol_readings:
        # 双时点可见性：晚到样本（到达时间晚于评估时刻）本轮不计。
        if not (tol_obs.tol_sampled_at <= tol_at and tol_obs.tol_arrived_at <= tol_at):
            continue
        tol_obs_layer = tol_canonical_layer_id(tol_obs.tol_layer)
        # 命名层护栏只统计显式打标到本层的样本，避免历史全局样本串层。
        if tol_layer_cid and tol_obs_layer != tol_layer_cid:
            continue

        tol_spec: Optional[AppealLaneLayerRatioVersion] = None
        if tol_obs.tol_ratio_version is not None and tol_obs.tol_ratio_version in tol_version_map:
            tol_spec = tol_version_map[tol_obs.tol_ratio_version]
        elif tol_obs.tol_ratio_version is None:
            # 未显式带版本：按采样当时生效的配比版本归因（"按当时配比"）。
            tol_sampled_qualified = [v for v in tol_versions if v.tol_effective_from <= tol_obs.tol_sampled_at]
            if tol_sampled_qualified:
                tol_spec = max(tol_sampled_qualified, key=lambda v: (v.tol_effective_from, v.tol_version))
            elif tol_versions:
                tol_spec = min(tol_versions, key=lambda v: (v.tol_effective_from, v.tol_version))

        if tol_obs.tol_expected_ratio is not None:
            tol_p = float(tol_obs.tol_expected_ratio)
            tol_vkey = f"point-ratio-{tol_p:.4f}"
            tol_ver_no = int(tol_obs.tol_ratio_version or 0)
            tol_win = float(tol_spec.tol_window_hours if tol_spec is not None else tol_default_window)
        elif tol_spec is not None:
            tol_p = tol_spec.tol_ratio
            tol_vkey = f"v{tol_spec.tol_version}"
            tol_ver_no = tol_spec.tol_version
            tol_win = float(tol_spec.tol_window_hours)
        else:
            # 无任何配比调度信息时退回历史 50/50 期望，保持旧数据可监测。
            tol_p = 0.5
            tol_vkey = "legacy-equal-split"
            tol_ver_no = int(tol_obs.tol_ratio_version or 0)
            tol_win = tol_default_window
        tol_p = min(0.999999, max(0.000001, tol_p))

        # 观测窗口裁剪（按该样本所属版本队列的窗口长度）。
        if tol_win > 0.0:
            tol_age_h = (tol_at_dt - _tol_parse_iso_dt(tol_obs.tol_sampled_at)).total_seconds() / 3600.0
            if tol_age_h > tol_win:
                continue

        if tol_obs.tol_exp_arm == "control":
            tol_c = max(0, tol_obs.tol_arm_impr)
            tol_t = 0
            tol_f = 0
        elif tol_obs.tol_exp_arm == "treatment":
            tol_c = 0
            tol_t = max(0, tol_obs.tol_arm_impr)
            tol_f = max(0, tol_obs.tol_arm_fail)
        else:
            continue
        if tol_c == 0 and tol_t == 0:
            continue

        tol_cn += tol_c
        tol_tn += tol_t
        tol_tf += tol_f
        tol_st = tol_strata.setdefault(
            tol_vkey,
            {
                "layer_id": tol_layer_cid or tol_obs_layer or "global",
                "ratio_version": tol_ver_no,
                "expected_treatment_ratio": round(tol_p, 6),
                "control_exposures": 0,
                "treatment_exposures": 0,
                "treatment_failures": 0,
                "window_hours": tol_win,
                "chi2": 0.0,
            },
        )
        tol_st["control_exposures"] += tol_c
        tol_st["treatment_exposures"] += tol_t
        tol_st["treatment_failures"] += tol_f

    tol_total = tol_cn + tol_tn
    if tol_total == 0:
        return AppealLaneGuardrailSummary(
            tol_expected_ratio=(tol_active_spec.tol_ratio if tol_active_spec else 0.5),
            tol_window_hours=tol_default_window,
            tol_versioned=tol_versioned,
            tol_strata=tuple(sorted(tol_strata.values(), key=lambda s: str(s["ratio_version"]))),
        )

    tol_chi2_sum = 0.0
    tol_weighted_p_num = 0.0
    for tol_st in tol_strata.values():
        tol_c = int(tol_st["control_exposures"])
        tol_t = int(tol_st["treatment_exposures"])
        tol_n = tol_c + tol_t
        tol_p = min(0.999999, max(0.000001, float(tol_st["expected_treatment_ratio"])))
        tol_exp_c = tol_n * (1.0 - tol_p)
        tol_exp_t = tol_n * tol_p
        tol_contrib = 0.0
        if tol_exp_c > 0.0:
            tol_contrib += ((tol_c - tol_exp_c) ** 2) / tol_exp_c
        if tol_exp_t > 0.0:
            tol_contrib += ((tol_t - tol_exp_t) ** 2) / tol_exp_t
        tol_st["chi2"] = round(tol_contrib, 6)
        tol_chi2_sum += tol_contrib
        tol_weighted_p_num += tol_n * tol_p

    tol_expected_ratio = tol_weighted_p_num / float(tol_total)
    tol_fail_rate = (tol_tf / float(tol_tn)) if tol_tn > 0 else 0.0
    tol_reasons: List[str] = []
    if tol_chi2_sum > tol_srm_limit:
        tol_reasons.append("TOL_SRM_IMBALANCE")
    if tol_fail_rate > tol_err_limit:
        tol_reasons.append("TOL_ERROR_RATE_BREACH")
    return AppealLaneGuardrailSummary(
        tol_ctrl_n=tol_cn,
        tol_trt_n=tol_tn,
        tol_trt_fail=tol_tf,
        tol_chi2=tol_chi2_sum,
        tol_fail_rate=tol_fail_rate,
        tol_breached=bool(tol_reasons),
        tol_breach_msg=",".join(tol_reasons),
        tol_expected_ratio=tol_expected_ratio,
        tol_window_hours=tol_default_window,
        tol_versioned=tol_versioned,
        tol_strata=tuple(sorted(tol_strata.values(), key=lambda s: (str(s["ratio_version"]), s["expected_treatment_ratio"]))),
    )


# 命名别名：版本化/配比感知护栏的不同约定名称指向同一实现。
tol_compute_versioned_srm_guardrail = tol_compute_layer_guardrail
tol_compute_ratio_aware_srm_guardrail = tol_compute_layer_guardrail
tol_compute_layer_srm = tol_compute_layer_guardrail


def tol_resolve_point_in_time_signals(
    lane_entries: Sequence[AppealLaneCatalogItem],
    tol_readings: Sequence[AppealLaneTelemetryPoint],
    tol_at: str,
) -> Dict[str, AppealLaneResolvedSignal]:
    tol_latest: Dict[str, AppealLaneTelemetryPoint] = {}
    tol_late = set()
    for tol_obs in tol_readings:
        if tol_obs.tol_sampled_at <= tol_at and tol_obs.tol_arrived_at <= tol_at:
            tol_prev = tol_latest.get(tol_obs.lane_id)
            if tol_prev is None or (tol_obs.tol_sampled_at, tol_obs.tol_arrived_at) >= (tol_prev.tol_sampled_at, tol_prev.tol_arrived_at):
                tol_latest[tol_obs.lane_id] = tol_obs
        else:
            tol_late.add(tol_obs.lane_id)

    tol_nums: Dict[str, float] = {}
    tol_st: Dict[str, Tuple[str, str, str, float]] = {}
    for lane_entry in sorted(lane_entries, key=lambda x: x.lane_id):
        tol_obs = tol_latest.get(lane_entry.lane_id)
        if tol_obs is not None:
            try:
                tol_cv, _ = tol_convert_to_canonical_unit(tol_obs.tol_obs_val, tol_obs.tol_obs_unit)
                tol_dc = tol_time_decay(tol_obs.tol_sampled_at, tol_at)
                tol_nums[lane_entry.lane_id] = tol_cv
                tol_st[lane_entry.lane_id] = ("telemetry_live", tol_obs.tol_schema_ver, "", tol_dc)
                continue
            except ValueError:
                pass
        tol_fbr = "TOL_TELEMETRY_LATE_FALLBACK" if lane_entry.lane_id in tol_late else "TOL_CATALOG_NOMINAL_FALLBACK"
        tol_nums[lane_entry.lane_id] = float(lane_entry.pass_latency_ms)
        tol_st[lane_entry.lane_id] = ("catalog_fallback", "nominal", tol_fbr, 1.0)

    tol_zmap = tol_welford_standardize(tol_nums)
    tol_res: Dict[str, AppealLaneResolvedSignal] = {}
    for tol_iid in sorted(tol_nums):
        tol_sk, tol_sv, tol_fb, tol_dc = tol_st[tol_iid]
        tol_res[tol_iid] = AppealLaneResolvedSignal(
            lane_id=tol_iid,
            tol_canon_val=tol_nums[tol_iid],
            tol_obs_unit=_TOL_PRI_UNIT,
            tol_zscore=tol_zmap.get(tol_iid, 0.0),
            tol_src_kind=tol_sk,
            tol_schema_ver=tol_sv,
            tol_fb_reason=tol_fb,
            tol_decay=tol_dc,
        )
    return tol_res
