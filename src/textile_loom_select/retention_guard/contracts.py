"""批量洪峰偏差甄别与机台留用凭据契约。

本模块把“入池洪峰”拆解为三个互不替代的判定层级：

1. 单条记录级污染（``LotRetentionDecision``）：稳健 MAD  z 分数 + 物理可行域，
   对孤立尖峰执行平滑阻尼或 winsorize，绝不因一条脏记录否定整批/整机。
2. 业务批次级偏差（``BatchRetentionVerdict``）：以稳定的工单 ``order_id`` 为批次
   单位（与任意微批切法无关），当批次内硬性极端记录占比超过阈值时判定整批偏差，
   仅隔离其中的偏差记录，保留同批中证据可信的新机样本。
3. 机台级留用凭据（``MachineRetentionDecision``）：按机台汇总经筛选后存活的
   连贯、物理可行样本；目录机型与证据充分的少样本新机型均予保留，零可信证据的
   机型才进入隔离范围。

所有统计仅依赖全量台账记录的规范取值（中位数/MAD/排序），因此任意切分、乱序、
重试、回滚后补录得到的留用范围与摘要完全一致。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from enum import Enum
from typing import Any, Sequence


class RetentionError(ValueError):
    """留用甄别配置或输入异常。"""


class LotScreenClass(str, Enum):
    """单条工艺记录的甄别类别。"""

    CLEAN = "CLEAN"
    DAMPED_OUTLIER = "DAMPED_OUTLIER"
    BATCH_DEVIATION = "BATCH_DEVIATION"
    IDLE_MASKED = "IDLE_MASKED"


class RetentionAction(str, Enum):
    """对单条记录在后续归约管线中的处置动作。"""

    KEEP = "KEEP"
    DAMP = "DAMP"
    QUARANTINE = "QUARANTINE"
    NONE = "NONE"


class BatchDeviationClass(str, Enum):
    """业务工单批次的整体偏差类别。"""

    NORMAL = "NORMAL"
    SINGLE_CONTAMINATION = "SINGLE_CONTAMINATION"
    BATCH_DEVIATION = "BATCH_DEVIATION"


class MachineRetentionTier(str, Enum):
    """机台留用分层与凭据状态。"""

    CATALOG = "CATALOG"
    NEW_PROVISIONAL = "NEW_PROVISIONAL"
    PARTIAL_CONTAINED = "PARTIAL_CONTAINED"
    QUARANTINED = "QUARANTINED"
    NO_EVIDENCE = "NO_EVIDENCE"


@dataclass(frozen=True, slots=True)
class RetentionConfig:
    """洪峰甄别与新机留用的可调参数（全部为确定性阈值）。"""

    robust_mad_scale: float = 1.4826
    robust_z_soft: float = 5.0
    robust_z_hard: float = 12.0
    robust_clip_k: float = 8.0
    mad_floor: float = 1e-6
    relative_dev_ref_floor: float = 1.0
    relative_deviation_guard: float = 0.5
    physical_yarn_ne_max: float = 500.0
    physical_gsm_max: float = 2000.0
    batch_deviation_fraction: float = 0.6
    containment_floor: float = 0.15
    new_model_min_evidence: int = 1
    coherence_max_relative_spread: float = 0.6
    known_models: tuple[str, ...] = field(default_factory=tuple)

    def __post_init__(self) -> None:
        if self.robust_z_soft <= 0.0 or self.robust_z_hard <= self.robust_z_soft:
            raise RetentionError("稳健 z 阈值必须满足 0 < soft < hard")
        if not (0.0 < self.batch_deviation_fraction <= 1.0):
            raise RetentionError("批次偏差占比阈值必须位于 (0, 1]")
        if not (0.0 < self.containment_floor <= 1.0):
            raise RetentionError("阻尼下界必须位于 (0, 1]")
        if self.physical_yarn_ne_max <= 0.0 or self.physical_gsm_max <= 0.0:
            raise RetentionError("物理可行域上限必须为正数")
        if self.new_model_min_evidence <= 0:
            raise RetentionError("新机最小凭据样本数必须为正整数")


@dataclass(frozen=True, slots=True)
class RobustAxisStats:
    """单轴全量稳健中心与尺度。"""

    count: int
    center: float
    mad: float
    scale: float

    @property
    def usable(self) -> bool:
        return self.count >= 3 and self.scale > 0.0


@dataclass(frozen=True, slots=True)
class LotRetentionDecision:
    """单条记录的甄别结论与处置系数（与输入批次逐项对齐）。"""

    canonical_key: tuple[str, str, str, str, int]
    order_id: str
    machine_model: str
    is_active: bool
    screen_class: str
    action: str
    retention_factor: float
    z_yarn: float
    z_gsm: float
    physical_yarn_exceed: bool
    physical_gsm_exceed: bool
    batch_id: str
    reason: str


@dataclass(frozen=True, slots=True)
class BatchRetentionVerdict:
    """以工单为稳定单位的批次偏差裁决。"""

    batch_id: str
    record_count: int
    active_count: int
    hard_extreme_count: int
    soft_outlier_count: int
    flagged_fraction: float
    deviation_class: str
    quarantined_count: int
    damped_count: int
    reason: str


@dataclass(frozen=True, slots=True)
class MachineRetentionDecision:
    """单机台的有效留用结论与凭据摘要。"""

    machine_model: str
    retained: bool
    tier: str
    total_lots: int
    evidence_lots: int
    damped_lots: int
    quarantined_lots: int
    median_yarn_ne: float
    median_gsm: float
    relative_spread: float
    reason_codes: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RetentionReport:
    """全量台账一次甄别得到的完整留用报告（切分不变）。"""

    rule_epoch: int
    total_lots: int
    active_lots: int
    inactive_lots: int
    kept_lot_count: int
    damped_lot_count: int
    quarantined_lot_count: int
    robust_yarn: RobustAxisStats
    robust_gsm: RobustAxisStats
    lot_decisions: tuple[LotRetentionDecision, ...]
    batches: tuple[BatchRetentionVerdict, ...]
    machines: tuple[MachineRetentionDecision, ...]
    retained_models: tuple[str, ...]
    new_models_retained: tuple[str, ...]
    quarantined_models: tuple[str, ...]
    digest: str

    def machine_map(self) -> dict[str, MachineRetentionDecision]:
        """按机台型号索引留用结论。"""
        return {item.machine_model: item for item in self.machines}

    def decision_for_key(
        self, canonical_key: tuple[str, str, str, str, int]
    ) -> LotRetentionDecision | None:
        """按规范主键查找单条结论。"""
        for decision in self.lot_decisions:
            if decision.canonical_key == canonical_key:
                return decision
        return None

    def summary(self) -> dict[str, Any]:
        """序列化为 HTTP/CLI 友好的纯数据摘要。"""
        return {
            "rule_epoch": self.rule_epoch,
            "digest": self.digest,
            "total_lots": self.total_lots,
            "active_lots": self.active_lots,
            "inactive_lots": self.inactive_lots,
            "kept_lot_count": self.kept_lot_count,
            "damped_lot_count": self.damped_lot_count,
            "quarantined_lot_count": self.quarantined_lot_count,
            "robust_yarn_center": round(self.robust_yarn.center, 6),
            "robust_yarn_scale": round(self.robust_yarn.scale, 6),
            "robust_gsm_center": round(self.robust_gsm.center, 6),
            "robust_gsm_scale": round(self.robust_gsm.scale, 6),
            "retained_model_count": len(self.retained_models),
            "retained_models": list(self.retained_models),
            "new_models_retained": list(self.new_models_retained),
            "quarantined_models": list(self.quarantined_models),
            "batches": [
                {
                    "batch_id": b.batch_id,
                    "active_count": b.active_count,
                    "hard_extreme_count": b.hard_extreme_count,
                    "soft_outlier_count": b.soft_outlier_count,
                    "flagged_fraction": round(b.flagged_fraction, 6),
                    "deviation_class": b.deviation_class,
                    "quarantined_count": b.quarantined_count,
                    "damped_count": b.damped_count,
                    "reason": b.reason,
                }
                for b in self.batches
            ],
            "machines": [
                {
                    "machine_model": m.machine_model,
                    "retained": m.retained,
                    "tier": m.tier,
                    "total_lots": m.total_lots,
                    "evidence_lots": m.evidence_lots,
                    "damped_lots": m.damped_lots,
                    "quarantined_lots": m.quarantined_lots,
                    "median_yarn_ne": round(m.median_yarn_ne, 6),
                    "median_gsm": round(m.median_gsm, 6),
                    "relative_spread": round(m.relative_spread, 6),
                    "reason_codes": list(m.reason_codes),
                }
                for m in self.machines
            ],
        }

    @classmethod
    def empty(cls, rule_epoch: int = 1) -> "RetentionReport":
        """空台账的确定性空报告。"""
        axis = RobustAxisStats(count=0, center=0.0, mad=0.0, scale=0.0)
        return cls(
            rule_epoch=rule_epoch,
            total_lots=0,
            active_lots=0,
            inactive_lots=0,
            kept_lot_count=0,
            damped_lot_count=0,
            quarantined_lot_count=0,
            robust_yarn=axis,
            robust_gsm=axis,
            lot_decisions=(),
            batches=(),
            machines=(),
            retained_models=(),
            new_models_retained=(),
            quarantined_models=(),
            digest="retention-empty",
        )


def decisions_to_jsonable(decisions: Sequence[LotRetentionDecision]) -> list[dict[str, Any]]:
    """供摘要/调试使用的单条结论列表。"""
    return [
        {
            "key": list(d.canonical_key),
            "order_id": d.order_id,
            "machine_model": d.machine_model,
            "screen_class": d.screen_class,
            "action": d.action,
            "retention_factor": round(d.retention_factor, 6),
            "z_yarn": round(d.z_yarn, 4),
            "z_gsm": round(d.z_gsm, 4),
            "reason": d.reason,
        }
        for d in decisions
    ]
