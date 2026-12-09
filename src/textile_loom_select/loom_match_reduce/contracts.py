"""跨工艺选型分值归约与分片合并的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass


class ReductionError(ValueError):
    """选型分值归约或概率归一化异常。"""


@dataclass(frozen=True, slots=True)
class ReductionConfig:
    """跨工艺归约与温度缩放概率分布参数。"""

    softmax_temperature: float = 1.25
    min_weight_floor: float = 1e-12
    logit_clamp_span: float = 500.0

    def __post_init__(self) -> None:
        if self.softmax_temperature <= 0.0:
            raise ReductionError("softmax_temperature 必须大于 0")
        if self.min_weight_floor <= 0.0:
            raise ReductionError("min_weight_floor 必须大于 0")
        if self.logit_clamp_span <= 0.0:
            raise ReductionError("logit_clamp_span 必须大于 0")


@dataclass(frozen=True, slots=True)
class CraftPartialAccumulator:
    """单分片按机台汇总的可精确合并统计单元。"""

    machine_model: str
    rule_epoch: int
    active_count: int
    idle_count: int
    weaving_count: int
    dyeing_count: int
    weighted_score_hi: float
    weighted_score_lo: float
    weight_sum_hi: float
    weight_sum_lo: float

    @property
    def weighted_score_total(self) -> float:
        """合并高低位分量后的总加权分值。"""
        return self.weighted_score_hi + self.weighted_score_lo

    @property
    def weight_sum_total(self) -> float:
        """合并高低位分量后的总活跃权重。"""
        return self.weight_sum_hi + self.weight_sum_lo


@dataclass(frozen=True, slots=True)
class MachineSelectionScore:
    """归约后的单机台选型综合分值与推荐概率。"""

    machine_model: str
    rule_epoch: int
    active_count: int
    idle_count: int
    weaving_count: int
    dyeing_count: int
    weighted_score_sum: float
    total_effective_weight: float
    mean_match_score: float
    selection_probability: float


@dataclass(frozen=True, slots=True)
class ReductionReport:
    """全机台选型归约输出榜单与校验指标。"""

    rule_epoch: int
    total_active_lots: int
    total_idle_lots: int
    probability_sum: float
    machines: tuple[MachineSelectionScore, ...]
    digest: str
