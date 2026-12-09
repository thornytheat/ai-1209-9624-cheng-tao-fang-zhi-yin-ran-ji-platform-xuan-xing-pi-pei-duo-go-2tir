"""纱支/克重/浴比特征缩放、大偏置消除与空锭零贡献服务。"""

from __future__ import annotations

from decimal import Decimal, localcontext
import math
from typing import Iterable, Sequence

from textile_loom_select.dye_vat_ingest.contracts import CraftBatchSlice, IngestedLot
from textile_loom_select.idle_spindle_mask.contracts import (
    FeatureScaleSnapshot,
    MaskedCraftFeature,
    ScalingConfig,
    ScalingError,
    ShiftedAxisMoment,
)

_HIGH_PREC = 50


def _build_axis_moment(values: Sequence[float]) -> ShiftedAxisMoment:
    """使用最小样本基准锚点平移与高精度十进制残差累计单轴统计量。"""
    if not values:
        return ShiftedAxisMoment(count=0, anchor=0.0, shifted_sum=0.0, shifted_sq_sum=0.0)
    with localcontext() as ctx:
        ctx.prec = _HIGH_PREC
        anchor_val = min(values)
        anchor_dec = Decimal(str(anchor_val))
        shifted_sum = Decimal(0)
        shifted_sq_sum = Decimal(0)
        for val in sorted(values):
            diff = Decimal(str(val)) - anchor_dec
            shifted_sum += diff
            shifted_sq_sum += diff * diff
        return ShiftedAxisMoment(
            count=len(values),
            anchor=anchor_val,
            shifted_sum=float(shifted_sum),
            shifted_sq_sum=float(shifted_sq_sum),
        )


def _merge_axis_moments(left: ShiftedAxisMoment, right: ShiftedAxisMoment) -> ShiftedAxisMoment:
    """在高精度十进制下按规范最小锚点精确合并两个分片轴统计量。"""
    if left.count == 0:
        return right
    if right.count == 0:
        return left
    if right.anchor < left.anchor:
        left, right = right, left
    with localcontext() as ctx:
        ctx.prec = _HIGH_PREC
        a1 = Decimal(str(left.anchor))
        a2 = Decimal(str(right.anchor))
        shift = a2 - a1
        n2 = Decimal(right.count)
        s1 = Decimal(str(left.shifted_sum))
        s2 = Decimal(str(right.shifted_sum))
        q1 = Decimal(str(left.shifted_sq_sum))
        q2 = Decimal(str(right.shifted_sq_sum))
        # sum((x - a1)^2) = sum((x - a2 + shift)^2) = q2 + 2*shift*s2 + n2*shift^2
        merged_s2 = s2 + n2 * shift
        merged_q2 = q2 + (Decimal(2) * shift * s2) + (n2 * shift * shift)
        return ShiftedAxisMoment(
            count=left.count + right.count,
            anchor=left.anchor,
            shifted_sum=float(s1 + merged_s2),
            shifted_sq_sum=float(q1 + merged_q2),
        )


class SpindleMaskScaler:
    """对活跃锭位拟合缩放统计量并严格屏蔽停机空锭与未来样本。"""

    def __init__(self, config: ScalingConfig | None = None) -> None:
        self.config = config or ScalingConfig()

    def fit_snapshot(self, batches: Iterable[CraftBatchSlice] | Sequence[IngestedLot]) -> FeatureScaleSnapshot:
        """仅使用截止时间线之前的活跃样本计算三轴基线平移统计量。"""
        yarn_vals: list[float] = []
        gsm_vals: list[float] = []
        liquor_vals: list[float] = []
        idle_skipped = 0
        future_skipped = 0

        for item in self._iter_lots(batches):
            if not item.is_active:
                idle_skipped += 1
                continue
            if item.record.cut_ts > self.config.calibration_cutoff_ts:
                future_skipped += 1
                continue
            yarn_vals.append(item.sanitized_yarn_ne)
            gsm_vals.append(item.sanitized_gsm)
            liquor_vals.append(self._effective_liquor(item))

        return FeatureScaleSnapshot(
            active_count=len(yarn_vals),
            idle_skipped_count=idle_skipped,
            future_skipped_count=future_skipped,
            yarn_moment=_build_axis_moment(yarn_vals),
            gsm_moment=_build_axis_moment(gsm_vals),
            liquor_moment=_build_axis_moment(liquor_vals),
        )

    def merge_snapshots(self, snapshots: Sequence[FeatureScaleSnapshot]) -> FeatureScaleSnapshot:
        """合并多个独立分片拟合的缩放统计快照，结果与切分顺序无关。"""
        if not snapshots:
            empty = ShiftedAxisMoment(count=0, anchor=0.0, shifted_sum=0.0, shifted_sq_sum=0.0)
            return FeatureScaleSnapshot(0, 0, 0, empty, empty, empty)

        acc_yarn = snapshots[0].yarn_moment
        acc_gsm = snapshots[0].gsm_moment
        acc_liquor = snapshots[0].liquor_moment
        active = snapshots[0].active_count
        idle = snapshots[0].idle_skipped_count
        future = snapshots[0].future_skipped_count

        for snap in snapshots[1:]:
            acc_yarn = _merge_axis_moments(acc_yarn, snap.yarn_moment)
            acc_gsm = _merge_axis_moments(acc_gsm, snap.gsm_moment)
            acc_liquor = _merge_axis_moments(acc_liquor, snap.liquor_moment)
            active += snap.active_count
            idle += snap.idle_skipped_count
            future += snap.future_skipped_count

        return FeatureScaleSnapshot(
            active_count=active,
            idle_skipped_count=idle,
            future_skipped_count=future,
            yarn_moment=acc_yarn,
            gsm_moment=acc_gsm,
            liquor_moment=acc_liquor,
        )

    def transform_lot(self, lot: IngestedLot, snapshot: FeatureScaleSnapshot) -> MaskedCraftFeature:
        """将单条工艺记录映射为标准化选型特征；停机空锭强制归零。"""
        if not lot.is_active or lot.effective_weight <= 0.0:
            return MaskedCraftFeature(
                lot=lot,
                is_active=False,
                z_yarn=0.0,
                z_gsm=0.0,
                z_liquor=0.0,
                composite_affinity=0.0,
                effective_weight=0.0,
            )

        if snapshot.active_count <= 0:
            return MaskedCraftFeature(
                lot=lot,
                is_active=True,
                z_yarn=0.0,
                z_gsm=0.0,
                z_liquor=0.0,
                composite_affinity=lot.sanitized_match_score,
                effective_weight=lot.effective_weight,
            )

        z_yarn = self._normalize_axis(lot.sanitized_yarn_ne, snapshot.yarn_moment)
        z_gsm = self._normalize_axis(lot.sanitized_gsm, snapshot.gsm_moment)
        z_liquor = self._normalize_axis(self._effective_liquor(lot), snapshot.liquor_moment)

        weighted_z = (
            self.config.yarn_weight * z_yarn
            + self.config.gsm_weight * z_gsm
            - self.config.liquor_weight * abs(z_liquor)
        )
        affinity = lot.sanitized_match_score + weighted_z
        return MaskedCraftFeature(
            lot=lot,
            is_active=True,
            z_yarn=z_yarn,
            z_gsm=z_gsm,
            z_liquor=z_liquor,
            composite_affinity=affinity,
            effective_weight=lot.effective_weight,
        )

    def transform_batch(
        self,
        batches: Iterable[CraftBatchSlice] | Sequence[IngestedLot],
        snapshot: FeatureScaleSnapshot,
    ) -> list[MaskedCraftFeature]:
        """批量执行特征缩放与空锭零贡献隔离。"""
        return [self.transform_lot(lot, snapshot) for lot in self._iter_lots(batches)]

    def _effective_liquor(self, lot: IngestedLot) -> float:
        """织造工序沿用标称浴比目标值以避免无浴比读数拉偏染缸统计。"""
        if lot.record.craft_stage == "WEAVING" and lot.sanitized_liquor <= 0.0:
            return self.config.liquor_ratio_target
        return lot.sanitized_liquor

    def _normalize_axis(self, value: float, moment: ShiftedAxisMoment) -> float:
        """零方差退化时返回 0.0，在基准锚点残差域计算 z 值并执行饱和裁剪。"""
        if not math.isfinite(value) or moment.count <= 0:
            return 0.0
        var = moment.variance
        if var <= self.config.std_floor * self.config.std_floor:
            return 0.0
        std = math.sqrt(var)
        if std <= self.config.std_floor:
            return 0.0
        with localcontext() as ctx:
            ctx.prec = _HIGH_PREC
            centered = (Decimal(str(value)) - Decimal(str(moment.anchor))) - (
                Decimal(str(moment.shifted_sum)) / Decimal(moment.count)
            )
            z = float(centered / Decimal(str(std)))
        limit = self.config.max_z_abs
        if z > limit:
            return limit
        if z < -limit:
            return -limit
        return z

    @staticmethod
    def _iter_lots(batches: Iterable[CraftBatchSlice] | Sequence[IngestedLot]) -> Iterable[IngestedLot]:
        for item in batches:
            if isinstance(item, CraftBatchSlice):
                yield from item.lots
            elif isinstance(item, IngestedLot):
                yield item
            else:
                raise ScalingError(f"不支持的输入条目类型: {type(item).__name__}")
