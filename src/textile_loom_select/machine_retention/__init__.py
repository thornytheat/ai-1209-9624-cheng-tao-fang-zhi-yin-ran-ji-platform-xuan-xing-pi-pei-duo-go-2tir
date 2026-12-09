"""machine_retention 兼容入口：权威实现位于 ``textile_loom_select.retention_guard``。"""

from textile_loom_select.retention_guard.contracts import (
    BatchDeviationClass,
    BatchRetentionVerdict,
    LotRetentionDecision,
    LotScreenClass,
    MachineRetentionDecision,
    MachineRetentionTier,
    RetentionAction,
    RetentionConfig,
    RetentionError,
    RetentionReport,
    RobustAxisStats,
)
from textile_loom_select.retention_guard.service import (
    RetentionGuard,
    build_retention_fixture,
    deterministic_median,
)

__all__ = [
    "BatchDeviationClass",
    "BatchRetentionVerdict",
    "LotRetentionDecision",
    "LotScreenClass",
    "MachineRetentionDecision",
    "MachineRetentionTier",
    "RetentionAction",
    "RetentionConfig",
    "RetentionError",
    "RetentionGuard",
    "RetentionReport",
    "RobustAxisStats",
    "build_retention_fixture",
    "deterministic_median",
]
