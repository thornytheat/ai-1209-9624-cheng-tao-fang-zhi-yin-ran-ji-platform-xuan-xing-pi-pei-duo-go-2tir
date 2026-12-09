"""多工艺等价性检验、撤单一致性校验与内存基准探针契约。"""

from __future__ import annotations

from dataclasses import dataclass


class ProbeError(ValueError):
    """等价性探测或性能基准参数异常。"""


@dataclass(frozen=True, slots=True)
class ParityCaseResult:
    """单一分片切分或乱序模式与全量基准的对比结果。"""

    mode_name: str
    max_score_diff: float
    max_prob_diff: float
    digest: str
    passed: bool


@dataclass(frozen=True, slots=True)
class MultiCraftParityReport:
    """跨单条/微批/乱序/多缸并发分片的等价性综合报告。"""

    rule_epoch: int
    reference_digest: str
    max_overall_diff: float
    all_passed: bool
    cases: tuple[ParityCaseResult, ...]


@dataclass(frozen=True, slots=True)
class RetractionParityReport:
    """工单撤单重算与全新流水线排他执行的一致性比对报告。"""

    order_id: str
    retracted_digest: str
    fresh_digest: str
    max_weight_diff: float
    passed: bool


@dataclass(frozen=True, slots=True)
class MemoryBenchReport:
    """基于 tracemalloc 的线性内存与吞吐基准探测报告。"""

    item_count: int
    elapsed_ms: float
    peak_memory_bytes: int
    bytes_per_item: float
    throughput_items_per_sec: float
    linear_memory_ok: bool
    top_machine_model: str
