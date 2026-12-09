"""纱支/克重/浴比缩放与基线平移统计量的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass

from textile_loom_select.dye_vat_ingest.contracts import IngestedLot


class ScalingError(ValueError):
    """特征缩放或统计量合并异常。"""


@dataclass(frozen=True, slots=True)
class ScalingConfig:
    """特征校准与停机零贡献控制参数。"""

    calibration_cutoff_ts: int = 1750000000
    yarn_weight: float = 0.42
    gsm_weight: float = 0.33
    liquor_weight: float = 0.25
    liquor_ratio_target: float = 8.0
    std_floor: float = 1e-9
    max_z_abs: float = 20.0

    def __post_init__(self) -> None:
        if self.std_floor <= 0.0:
            raise ScalingError("std_floor 必须大于 0")
        if self.max_z_abs <= 0.0:
            raise ScalingError("max_z_abs 必须大于 0")


@dataclass(frozen=True, slots=True)
class ShiftedAxisMoment:
    """基于首样本基准锚点平移的单轴一阶与二阶统计量。"""

    count: int
    anchor: float
    shifted_sum: float
    shifted_sq_sum: float

    @property
    def mean(self) -> float:
        """还原原始尺度均值；空桶返回 0.0。"""
        if self.count <= 0:
            return 0.0
        return self.anchor + (self.shifted_sum / self.count)

    @property
    def variance(self) -> float:
        """计算平移残差域无负偏二阶中心矩；样本不足时返回 0.0。"""
        if self.count <= 1:
            return 0.0
        mean_shift = self.shifted_sum / self.count
        var = (self.shifted_sq_sum / self.count) - (mean_shift * mean_shift)
        return max(0.0, var)


@dataclass(frozen=True, slots=True)
class FeatureScaleSnapshot:
    """三个工艺轴向的联合校准统计快照。"""

    active_count: int
    idle_skipped_count: int
    future_skipped_count: int
    yarn_moment: ShiftedAxisMoment
    gsm_moment: ShiftedAxisMoment
    liquor_moment: ShiftedAxisMoment


@dataclass(frozen=True, slots=True)
class MaskedCraftFeature:
    """经过缩放与停机零贡献隔离的单条工艺特征向量。"""

    lot: IngestedLot
    is_active: bool
    z_yarn: float
    z_gsm: float
    z_liquor: float
    composite_affinity: float
    effective_weight: float
