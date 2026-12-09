"""``machine_retention.service`` 兼容重导出。"""

from textile_loom_select.retention_guard.service import *  # noqa: F401,F403
from textile_loom_select.retention_guard.service import (
    RetentionGuard,
    build_retention_fixture,
    deterministic_median,
)
