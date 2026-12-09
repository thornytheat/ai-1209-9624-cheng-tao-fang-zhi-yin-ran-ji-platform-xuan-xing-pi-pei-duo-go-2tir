"""跨染整与织造工艺分片确定性选型分值归约模块。"""

from textile_loom_select.loom_match_reduce.contracts import (
    CraftPartialAccumulator,
    MachineSelectionScore,
    ReductionConfig,
    ReductionError,
    ReductionReport,
)
from textile_loom_select.loom_match_reduce.service import LoomMatchReducer

__all__ = [
    "CraftPartialAccumulator",
    "LoomMatchReducer",
    "MachineSelectionScore",
    "ReductionConfig",
    "ReductionError",
    "ReductionReport",
]
