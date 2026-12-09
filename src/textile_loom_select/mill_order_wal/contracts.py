"""SQLite WAL 工艺账本、乐观锁与撤单回滚契约。"""

from __future__ import annotations

from dataclasses import dataclass

from textile_loom_select.dye_vat_ingest.contracts import CraftLotRecord


class WalStorageError(RuntimeError):
    """账本存储或事务状态异常。"""


class OptimisticLockConflictError(WalStorageError):
    """乐观锁版本号不匹配导致的并发写入冲突。"""


class IdempotencyConflictError(WalStorageError):
    """相同幂等键提交了不同工艺分片载荷导致的冲突。"""


@dataclass(frozen=True, slots=True)
class CraftRuleProfile:
    """持久化存储的选型规则版本参数档案。"""

    rule_epoch: int
    yarn_weight: float = 0.42
    gsm_weight: float = 0.33
    liquor_weight: float = 0.25
    tension_mad_threshold: float = 3.5
    decay_rate: float = 0.92
    created_ts: int = 1700000000


@dataclass(frozen=True, slots=True)
class LedgerState:
    """当前账本锁版本、激活规则与日志模式状态。"""

    lock_rev: int
    active_rule_epoch: int
    journal_mode: str
    active_shard_count: int
    active_rule: CraftRuleProfile


@dataclass(frozen=True, slots=True)
class ShardCommitReceipt:
    """工艺分片提交回执（支持幂等重放识别）。"""

    shard_id: str
    idempotency_key: str
    rule_epoch: int
    lock_rev: int
    record_count: int
    deduplicated: bool
    payload_hash: str


@dataclass(frozen=True, slots=True)
class RetractionReceipt:
    """迟到工单撤销后的账本更新与重算数据源回执。"""

    order_id: str
    retracted_shards: int
    new_lock_rev: int
    active_rule_epoch: int
    remaining_records: tuple[CraftLotRecord, ...]


@dataclass(frozen=True, slots=True)
class RollbackReceipt:
    """选型规则版本回滚后的账本隔离与恢复数据回执。"""

    previous_rule_epoch: int
    target_rule_epoch: int
    new_lock_rev: int
    rolled_back_shards: int
    rolled_back_snapshots: int
    restored_rule: CraftRuleProfile
    remaining_records: tuple[CraftLotRecord, ...]
