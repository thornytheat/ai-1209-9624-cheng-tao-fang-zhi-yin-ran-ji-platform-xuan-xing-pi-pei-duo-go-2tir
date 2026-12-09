"""经纱张力异常阻尼门控与规则版本围栏服务。"""

from __future__ import annotations

import math
from typing import Sequence

from textile_loom_select.idle_spindle_mask.contracts import MaskedCraftFeature
from textile_loom_select.warp_outlier_gate.contracts import (
    GateAuditReport,
    GatedCraftFeature,
    StaleRuleEpochError,
    WarpBaselineStats,
    WarpGateConfig,
)

_MAD_NORMAL_SCALE = 1.4826


def _deterministic_median(sorted_vals: Sequence[float]) -> float:
    """在已排序序列上计算确定性中位数；空序列返回 0.0。"""
    n = len(sorted_vals)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2 == 1:
        return sorted_vals[mid]
    return 0.5 * (sorted_vals[mid - 1] + sorted_vals[mid])


class WarpOutlierGate:
    """执行经纱张力离群阻尼、空锭透传清零与规则版本围栏检查。"""

    def __init__(self, config: WarpGateConfig | None = None) -> None:
        self.config = config or WarpGateConfig()
        self._active_epoch = self.config.active_rule_epoch

    @property
    def active_rule_epoch(self) -> int:
        """当前生效的选型规则版本号。"""
        return self._active_epoch

    def switch_rule_epoch(self, target_epoch: int) -> None:
        """切换或回滚当前生效规则版本号，隔离非目标版本分片。"""
        if target_epoch <= 0:
            raise StaleRuleEpochError(f"非法目标规则版本: {target_epoch}")
        self._active_epoch = target_epoch

    def fit_baseline(self, features: Sequence[MaskedCraftFeature]) -> WarpBaselineStats:
        """仅基于活跃且匹配当前版本的样本计算张力中位数与 MAD 基准。"""
        tensions = sorted(
            feat.lot.sanitized_tension_cn
            for feat in features
            if feat.is_active and feat.lot.record.rule_epoch == self._active_epoch
        )
        if not tensions:
            return WarpBaselineStats(
                rule_epoch=self._active_epoch,
                active_sample_count=0,
                median_tension_cn=0.0,
                mad_tension_cn=0.0,
            )
        med = _deterministic_median(tensions)
        abs_devs = sorted(abs(val - med) for val in tensions)
        mad = _deterministic_median(abs_devs)
        return WarpBaselineStats(
            rule_epoch=self._active_epoch,
            active_sample_count=len(tensions),
            median_tension_cn=med,
            mad_tension_cn=mad,
        )

    def evaluate_feature(
        self,
        feat: MaskedCraftFeature,
        baseline: WarpBaselineStats,
    ) -> GatedCraftFeature:
        """对单条工艺特征执行版本围栏、停机空锭清零与张力异常阻尼。"""
        rec_epoch = feat.lot.record.rule_epoch
        if rec_epoch != self._active_epoch:
            if self.config.strict_epoch_fence:
                raise StaleRuleEpochError(
                    f"工单 {feat.lot.record.order_id} 携带过期规则版本 {rec_epoch}，"
                    f"当前激活版本为 {self._active_epoch}"
                )
            return GatedCraftFeature(
                feature=feat,
                is_active=False,
                damping_factor=0.0,
                outlier_flagged=False,
                stale_fenced=True,
                gated_score=0.0,
                effective_weight=0.0,
                rule_epoch=rec_epoch,
            )

        if not feat.is_active or feat.effective_weight <= 0.0:
            return GatedCraftFeature(
                feature=feat,
                is_active=False,
                damping_factor=0.0,
                outlier_flagged=False,
                stale_fenced=False,
                gated_score=0.0,
                effective_weight=0.0,
                rule_epoch=rec_epoch,
            )

        damping, outlier_flagged = self._compute_tension_damping(
            feat.lot.sanitized_tension_cn,
            baseline,
        )
        gated_score = feat.composite_affinity * damping
        gated_weight = feat.effective_weight * damping
        return GatedCraftFeature(
            feature=feat,
            is_active=True,
            damping_factor=damping,
            outlier_flagged=outlier_flagged,
            stale_fenced=False,
            gated_score=gated_score,
            effective_weight=gated_weight,
            rule_epoch=rec_epoch,
        )

    def gate_features(
        self,
        features: Sequence[MaskedCraftFeature],
        baseline: WarpBaselineStats | None = None,
    ) -> tuple[list[GatedCraftFeature], GateAuditReport]:
        """批量执行张力异常门控与规则版本检查，返回门控后特征与审计报告。"""
        active_baseline = baseline if baseline is not None else self.fit_baseline(features)
        if active_baseline.rule_epoch != self._active_epoch and self.config.strict_epoch_fence:
            raise StaleRuleEpochError(
                f"张力基准版本 {active_baseline.rule_epoch} 与当前规则版本 {self._active_epoch} 不匹配"
            )

        gated: list[GatedCraftFeature] = []
        active_passed = 0
        damped_count = 0
        stale_fenced_count = 0
        idle_zeroed_count = 0

        for feat in features:
            item = self.evaluate_feature(feat, active_baseline)
            gated.append(item)
            if item.stale_fenced:
                stale_fenced_count += 1
            elif not item.is_active:
                idle_zeroed_count += 1
            else:
                active_passed += 1
                if item.outlier_flagged:
                    damped_count += 1

        report = GateAuditReport(
            rule_epoch=self._active_epoch,
            total_seen=len(features),
            active_passed=active_passed,
            damped_count=damped_count,
            stale_fenced_count=stale_fenced_count,
            idle_zeroed_count=idle_zeroed_count,
        )
        return gated, report

    def _compute_tension_damping(
        self,
        tension_cn: float,
        baseline: WarpBaselineStats,
    ) -> tuple[float, bool]:
        """基于稳健中位绝对偏差计算平滑阻尼系数；基准不足时放行。"""
        if not math.isfinite(tension_cn):
            return 0.0, True
        if baseline.active_sample_count < 3:
            return 1.0, False
        robust_scale = baseline.mad_tension_cn * _MAD_NORMAL_SCALE
        if robust_scale <= self.config.mad_floor:
            # 正常样本张力高度一致时，按绝对偏差比例温和判定异常尖峰
            ref = max(abs(baseline.median_tension_cn), 1.0)
            rel_dev = abs(tension_cn - baseline.median_tension_cn) / ref
            if rel_dev <= 0.5:
                return 1.0, False
            damping = max(self.config.outlier_damping_floor, 0.5 / rel_dev)
            return min(1.0, damping), True

        z_mad = abs(tension_cn - baseline.median_tension_cn) / robust_scale
        if z_mad <= self.config.tension_mad_threshold:
            return 1.0, False
        damping = max(
            self.config.outlier_damping_floor,
            self.config.tension_mad_threshold / z_mad,
        )
        return min(1.0, damping), True
