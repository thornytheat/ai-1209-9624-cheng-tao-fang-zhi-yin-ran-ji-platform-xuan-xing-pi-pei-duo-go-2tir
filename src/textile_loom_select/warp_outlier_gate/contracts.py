"""经纱张力离群门控与工艺规则版本围栏契约。"""

from __future__ import annotations

from dataclasses import dataclass

from textile_loom_select.idle_spindle_mask.contracts import MaskedCraftFeature


class WarpGateError(ValueError):
    """张力门控参数或状态异常。"""


class StaleRuleEpochError(WarpGateError):
    """拦截到与当前激活选型规则版本不一致的过期工艺分片。"""


@dataclass(frozen=True, slots=True)
class WarpGateConfig:
    """张力离群检测阈值与规则版本围栏配置。"""

    active_rule_epoch: int = 1
    tension_mad_threshold: float = 3.5
    outlier_damping_floor: float = 0.15
    mad_floor: float = 1e-6
    strict_epoch_fence: bool = True

    def __post_init__(self) -> None:
        if self.active_rule_epoch <= 0:
            raise WarpGateError("active_rule_epoch 必须为正整数")
        if self.tension_mad_threshold <= 0.0:
            raise WarpGateError("tension_mad_threshold 必须大于 0")
        if not (0.0 < self.outlier_damping_floor <= 1.0):
            raise WarpGateError("outlier_damping_floor 必须位于 (0, 1]")


@dataclass(frozen=True, slots=True)
class WarpBaselineStats:
    """活跃工艺样本上的经纱张力中位数与中位绝对偏差基准。"""

    rule_epoch: int
    active_sample_count: int
    median_tension_cn: float
    mad_tension_cn: float


@dataclass(frozen=True, slots=True)
class GatedCraftFeature:
    """经过张力离群阻尼与版本围栏过滤后的工艺特征条目。"""

    feature: MaskedCraftFeature
    is_active: bool
    damping_factor: float
    outlier_flagged: bool
    stale_fenced: bool
    gated_score: float
    effective_weight: float
    rule_epoch: int


@dataclass(frozen=True, slots=True)
class GateAuditReport:
    """单次门控流水线的拦截与阻尼统计审计摘要。"""

    rule_epoch: int
    total_seen: int
    active_passed: int
    damped_count: int
    stale_fenced_count: int
    idle_zeroed_count: int
