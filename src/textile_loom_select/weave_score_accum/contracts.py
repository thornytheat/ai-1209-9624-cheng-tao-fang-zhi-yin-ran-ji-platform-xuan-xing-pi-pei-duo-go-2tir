"""机台选型排序权重累积与版本隔离的数据契约。"""

from __future__ import annotations

from dataclasses import dataclass


class AccumulationError(ValueError):
    """排序权重累积或版本状态切换异常。"""


class NonFiniteWeightError(AccumulationError):
    """检测到非有限权重输入，已阻止状态污染。"""


@dataclass(frozen=True, slots=True)
class AccumConfig:
    """排序权重裁剪阈值、指数衰减率与默认版本配置。"""

    max_step_norm: float = 12.0
    decay_rate: float = 0.92
    initial_rule_epoch: int = 1
    min_weight_display: float = 1e-12

    def __post_init__(self) -> None:
        if self.max_step_norm <= 0.0:
            raise AccumulationError("max_step_norm 必须大于 0")
        if not (0.0 < self.decay_rate <= 1.0):
            raise AccumulationError("decay_rate 必须位于 (0, 1]")
        if self.initial_rule_epoch <= 0:
            raise AccumulationError("initial_rule_epoch 必须为正整数")


@dataclass(frozen=True, slots=True)
class MachineRankEntry:
    """单个机台在指定规则版本下的累积排序条目。"""

    rank: int
    machine_model: str
    rule_epoch: int
    accumulated_weight: float
    last_delta_applied: float
    active_lots_total: int


@dataclass(frozen=True, slots=True)
class AccumStepReceipt:
    """单步排序权重累积的执行回执与裁剪审计信息。"""

    rule_epoch: int
    step_index: int
    raw_l2_norm: float
    clipped_l2_norm: float
    was_clipped: bool
    decay_applied: float
    active_machines_updated: int


@dataclass(frozen=True, slots=True)
class MachineRankingBoard:
    """当前激活规则版本下的完整机台选型推荐榜单。"""

    rule_epoch: int
    step_count: int
    entries: tuple[MachineRankEntry, ...]
    total_weight_l2: float
