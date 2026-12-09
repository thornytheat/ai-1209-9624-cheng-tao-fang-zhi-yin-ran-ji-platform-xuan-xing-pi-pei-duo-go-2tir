"""批量洪峰偏差甄别、单条污染阻尼与少样本新机留用凭据模块。"""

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
