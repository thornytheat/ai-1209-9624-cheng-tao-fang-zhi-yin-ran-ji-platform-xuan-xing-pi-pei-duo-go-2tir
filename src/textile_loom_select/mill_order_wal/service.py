"""基于 SQLite WAL 的工艺规则账本、乐观锁、幂等去重、撤单与回滚服务。"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import sqlite3
import time
from typing import Sequence

from textile_loom_select.dye_vat_ingest.contracts import CraftLotRecord
from textile_loom_select.mill_order_wal.contracts import (
    CraftRuleProfile,
    IdempotencyConflictError,
    LedgerState,
    OptimisticLockConflictError,
    RetractionReceipt,
    RollbackReceipt,
    ShardCommitReceipt,
    WalStorageError,
)
from textile_loom_select.weave_score_accum.contracts import MachineRankingBoard


def _records_payload_hash(shard_id: str, records: Sequence[CraftLotRecord]) -> str:
    """生成工艺分片集合的确定性内容哈希，用于幂等校验。"""
    body = {
        "shard_id": shard_id,
        "records": [rec.to_dict() for rec in records],
    }
    raw = json.dumps(body, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


class MillOrderWalLedger:
    """封装 SQLite WAL 事务账本，支持乐观锁、幂等重放、撤单与版本回滚。"""

    def __init__(self, db_path: str | Path = ":memory:") -> None:
        self.db_path = str(db_path)
        if self.db_path != ":memory:":
            Path(self.db_path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.db_path, isolation_level=None, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._journal_mode = self._init_schema()

    def close(self) -> None:
        """关闭底层 SQLite 连接。"""
        self._conn.close()

    def _init_schema(self) -> str:
        """初始化 WAL 模式、规则表、分片表与排序快照表。"""
        mode_row = self._conn.execute("PRAGMA journal_mode=WAL;").fetchone()
        self._conn.execute("PRAGMA synchronous=NORMAL;")
        self._conn.execute("PRAGMA foreign_keys=ON;")
        journal_mode = str(mode_row[0]).lower() if mode_row else "memory"

        self._conn.executescript(
            """
            CREATE TABLE IF NOT EXISTS selection_rules (
                rule_epoch INTEGER PRIMARY KEY,
                yarn_weight REAL NOT NULL,
                gsm_weight REAL NOT NULL,
                liquor_weight REAL NOT NULL,
                tension_mad_threshold REAL NOT NULL,
                decay_rate REAL NOT NULL,
                is_active INTEGER NOT NULL,
                created_ts INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS mill_ledger_meta (
                id INTEGER PRIMARY KEY CHECK (id = 1),
                lock_rev INTEGER NOT NULL,
                active_rule_epoch INTEGER NOT NULL,
                updated_ts INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS order_shards (
                shard_id TEXT PRIMARY KEY,
                idempotency_key TEXT UNIQUE NOT NULL,
                payload_hash TEXT NOT NULL,
                order_id TEXT NOT NULL,
                rule_epoch INTEGER NOT NULL,
                status TEXT NOT NULL,
                payload_json TEXT NOT NULL,
                committed_ts INTEGER NOT NULL
            );
            CREATE TABLE IF NOT EXISTS ranking_snapshots (
                snapshot_id INTEGER PRIMARY KEY AUTOINCREMENT,
                rule_epoch INTEGER NOT NULL,
                lock_rev INTEGER NOT NULL,
                machine_model TEXT NOT NULL,
                accumulated_weight REAL NOT NULL,
                active_lots_total INTEGER NOT NULL,
                status TEXT NOT NULL,
                created_ts INTEGER NOT NULL
            );
            """
        )

        now_ts = int(time.time())
        meta = self._conn.execute("SELECT id FROM mill_ledger_meta WHERE id = 1").fetchone()
        if meta is None:
            self._conn.execute(
                """
                INSERT OR IGNORE INTO selection_rules (
                    rule_epoch, yarn_weight, gsm_weight, liquor_weight,
                    tension_mad_threshold, decay_rate, is_active, created_ts
                ) VALUES (1, 0.42, 0.33, 0.25, 3.5, 0.92, 1, ?)
                """,
                (now_ts,),
            )
            self._conn.execute(
                """
                INSERT INTO mill_ledger_meta (id, lock_rev, active_rule_epoch, updated_ts)
                VALUES (1, 1, 1, ?)
                """,
                (now_ts,),
            )
        return journal_mode

    def _begin_immediate(self) -> None:
        self._conn.execute("BEGIN IMMEDIATE;")

    def _fetch_meta(self) -> tuple[int, int]:
        row = self._conn.execute(
            "SELECT lock_rev, active_rule_epoch FROM mill_ledger_meta WHERE id = 1"
        ).fetchone()
        if row is None:
            raise WalStorageError("账本元数据表缺失")
        return int(row["lock_rev"]), int(row["active_rule_epoch"])

    def _fetch_rule(self, rule_epoch: int) -> CraftRuleProfile:
        row = self._conn.execute(
            "SELECT * FROM selection_rules WHERE rule_epoch = ?",
            (rule_epoch,),
        ).fetchone()
        if row is None:
            raise WalStorageError(f"未找到选型规则版本: {rule_epoch}")
        return CraftRuleProfile(
            rule_epoch=int(row["rule_epoch"]),
            yarn_weight=float(row["yarn_weight"]),
            gsm_weight=float(row["gsm_weight"]),
            liquor_weight=float(row["liquor_weight"]),
            tension_mad_threshold=float(row["tension_mad_threshold"]),
            decay_rate=float(row["decay_rate"]),
            created_ts=int(row["created_ts"]),
        )

    def get_ledger_state(self) -> LedgerState:
        """读取当前账本锁版本、激活规则及有效分片数量。"""
        lock_rev, active_epoch = self._fetch_meta()
        active_cnt = self._conn.execute(
            "SELECT COUNT(*) AS cnt FROM order_shards WHERE status = 'ACTIVE' AND rule_epoch = ?",
            (active_epoch,),
        ).fetchone()["cnt"]
        return LedgerState(
            lock_rev=lock_rev,
            active_rule_epoch=active_epoch,
            journal_mode=self._journal_mode,
            active_shard_count=int(active_cnt),
            active_rule=self._fetch_rule(active_epoch),
        )

    def register_rule_version(
        self,
        profile: CraftRuleProfile,
        expected_lock_rev: int,
        activate: bool = True,
    ) -> LedgerState:
        """在乐观锁保护下写入新规则版本并可选激活为当前版本。"""
        if profile.rule_epoch <= 0:
            raise WalStorageError(f"非法规则版本号: {profile.rule_epoch}")
        self._begin_immediate()
        try:
            lock_rev, active_epoch = self._fetch_meta()
            if lock_rev != expected_lock_rev:
                raise OptimisticLockConflictError(
                    f"注册规则锁冲突: expected={expected_lock_rev}, actual={lock_rev}"
                )
            now_ts = int(time.time())
            if activate:
                self._conn.execute("UPDATE selection_rules SET is_active = 0")
            self._conn.execute(
                """
                INSERT INTO selection_rules (
                    rule_epoch, yarn_weight, gsm_weight, liquor_weight,
                    tension_mad_threshold, decay_rate, is_active, created_ts
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(rule_epoch) DO UPDATE SET
                    yarn_weight = excluded.yarn_weight,
                    gsm_weight = excluded.gsm_weight,
                    liquor_weight = excluded.liquor_weight,
                    tension_mad_threshold = excluded.tension_mad_threshold,
                    decay_rate = excluded.decay_rate,
                    is_active = excluded.is_active
                """,
                (
                    profile.rule_epoch,
                    profile.yarn_weight,
                    profile.gsm_weight,
                    profile.liquor_weight,
                    profile.tension_mad_threshold,
                    profile.decay_rate,
                    1 if activate else 0,
                    profile.created_ts or now_ts,
                ),
            )
            new_rev = lock_rev + 1
            new_epoch = profile.rule_epoch if activate else active_epoch
            self._conn.execute(
                "UPDATE mill_ledger_meta SET lock_rev = ?, active_rule_epoch = ?, updated_ts = ? WHERE id = 1",
                (new_rev, new_epoch, now_ts),
            )
            self._conn.execute("COMMIT;")
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise
        return self.get_ledger_state()

    def commit_order_shard(
        self,
        shard_id: str,
        idempotency_key: str,
        records: Sequence[CraftLotRecord],
        expected_lock_rev: int,
        board: MachineRankingBoard | None = None,
    ) -> ShardCommitReceipt:
        """幂等提交工艺分片并写入可选排序快照；支持乐观锁冲突检测。"""
        if not shard_id or not idempotency_key:
            raise WalStorageError("shard_id 与 idempotency_key 不能为空")
        if not records:
            raise WalStorageError("提交分片不能为空")
        payload_hash = _records_payload_hash(shard_id, records)
        payload_json = json.dumps([r.to_dict() for r in records], sort_keys=True, separators=(",", ":"))
        order_id = records[0].order_id
        rule_epoch = records[0].rule_epoch

        self._begin_immediate()
        try:
            existing = self._conn.execute(
                "SELECT shard_id, payload_hash, rule_epoch, committed_ts FROM order_shards WHERE idempotency_key = ?",
                (idempotency_key,),
            ).fetchone()
            lock_rev, active_epoch = self._fetch_meta()
            if existing is not None:
                if existing["payload_hash"] != payload_hash:
                    raise IdempotencyConflictError(
                        f"幂等键 {idempotency_key} 载荷哈希冲突"
                    )
                self._conn.execute("COMMIT;")
                return ShardCommitReceipt(
                    shard_id=str(existing["shard_id"]),
                    idempotency_key=idempotency_key,
                    rule_epoch=int(existing["rule_epoch"]),
                    lock_rev=lock_rev,
                    record_count=len(records),
                    deduplicated=True,
                    payload_hash=payload_hash,
                )

            if lock_rev != expected_lock_rev:
                raise OptimisticLockConflictError(
                    f"分片提交锁冲突: expected={expected_lock_rev}, actual={lock_rev}"
                )
            if rule_epoch != active_epoch:
                raise WalStorageError(
                    f"分片版本 {rule_epoch} 与账本当前激活版本 {active_epoch} 不一致"
                )

            now_ts = int(time.time())
            try:
                self._conn.execute(
                    """
                    INSERT INTO order_shards (
                        shard_id, idempotency_key, payload_hash, order_id,
                        rule_epoch, status, payload_json, committed_ts
                    ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?, ?)
                    """,
                    (shard_id, idempotency_key, payload_hash, order_id, rule_epoch, payload_json, now_ts),
                )
            except sqlite3.IntegrityError:
                # 同片重试可能沿用 shard_id 但更换幂等键（或并发下幂等键竞争）：
                # 以已落盘的同一分片/同一载荷为准，返回幂等回执，绝不重复累积。
                existing_by_key = self._conn.execute(
                    "SELECT shard_id, idempotency_key, payload_hash, rule_epoch FROM order_shards WHERE idempotency_key = ?",
                    (idempotency_key,),
                ).fetchone()
                existing_by_shard = self._conn.execute(
                    "SELECT shard_id, idempotency_key, payload_hash, rule_epoch FROM order_shards WHERE shard_id = ?",
                    (shard_id,),
                ).fetchone()
                existing = existing_by_key or existing_by_shard
                if existing is None:
                    raise
                if existing["payload_hash"] != payload_hash:
                    raise IdempotencyConflictError(
                        f"分片 {shard_id} 的重试载荷与已提交内容哈希冲突"
                    )
                self._conn.execute("COMMIT;")
                return ShardCommitReceipt(
                    shard_id=str(existing["shard_id"]),
                    idempotency_key=str(existing["idempotency_key"]),
                    rule_epoch=int(existing["rule_epoch"]),
                    lock_rev=lock_rev,
                    record_count=len(records),
                    deduplicated=True,
                    payload_hash=payload_hash,
                )
            new_rev = lock_rev + 1
            if board is not None:
                for entry in board.entries:
                    self._conn.execute(
                        """
                        INSERT INTO ranking_snapshots (
                            rule_epoch, lock_rev, machine_model, accumulated_weight,
                            active_lots_total, status, created_ts
                        ) VALUES (?, ?, ?, ?, ?, 'ACTIVE', ?)
                        """,
                        (
                            rule_epoch,
                            new_rev,
                            entry.machine_model,
                            entry.accumulated_weight,
                            entry.active_lots_total,
                            now_ts,
                        ),
                    )
            self._conn.execute(
                "UPDATE mill_ledger_meta SET lock_rev = ?, updated_ts = ? WHERE id = 1",
                (new_rev, now_ts),
            )
            self._conn.execute("COMMIT;")
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

        return ShardCommitReceipt(
            shard_id=shard_id,
            idempotency_key=idempotency_key,
            rule_epoch=rule_epoch,
            lock_rev=new_rev,
            record_count=len(records),
            deduplicated=False,
            payload_hash=payload_hash,
        )

    def retract_order(self, order_id: str, expected_lock_rev: int) -> RetractionReceipt:
        """撤销指定工单下所有活跃工艺分片，返回剩余有效记录供确定性重算。"""
        if not order_id:
            raise WalStorageError("order_id 不能为空")
        self._begin_immediate()
        try:
            lock_rev, active_epoch = self._fetch_meta()
            if lock_rev != expected_lock_rev:
                raise OptimisticLockConflictError(
                    f"撤单锁冲突: expected={expected_lock_rev}, actual={lock_rev}"
                )
            cursor = self._conn.execute(
                """
                UPDATE order_shards SET status = 'RETRACTED'
                WHERE order_id = ? AND status = 'ACTIVE'
                """,
                (order_id,),
            )
            retracted_count = cursor.rowcount
            new_rev = lock_rev + 1
            self._conn.execute(
                "UPDATE mill_ledger_meta SET lock_rev = ?, updated_ts = ? WHERE id = 1",
                (new_rev, int(time.time())),
            )
            remaining = self._load_active_records_in_tx(active_epoch)
            self._conn.execute("COMMIT;")
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

        return RetractionReceipt(
            order_id=order_id,
            retracted_shards=int(retracted_count),
            new_lock_rev=new_rev,
            active_rule_epoch=active_epoch,
            remaining_records=remaining,
        )

    def rollback_rule_version(self, target_epoch: int, expected_lock_rev: int) -> RollbackReceipt:
        """将激活规则回滚至目标版本，并隔离清除高于目标版本的分片与排序快照。"""
        if target_epoch <= 0:
            raise WalStorageError(f"非法回滚目标版本: {target_epoch}")
        self._begin_immediate()
        try:
            lock_rev, prev_epoch = self._fetch_meta()
            if lock_rev != expected_lock_rev:
                raise OptimisticLockConflictError(
                    f"回滚锁冲突: expected={expected_lock_rev}, actual={lock_rev}"
                )
            restored_rule = self._fetch_rule(target_epoch)
            cur_shards = self._conn.execute(
                "UPDATE order_shards SET status = 'ROLLED_BACK' WHERE rule_epoch > ? AND status = 'ACTIVE'",
                (target_epoch,),
            )
            cur_snaps = self._conn.execute(
                "UPDATE ranking_snapshots SET status = 'ROLLED_BACK' WHERE rule_epoch > ? AND status = 'ACTIVE'",
                (target_epoch,),
            )
            self._conn.execute("UPDATE selection_rules SET is_active = 0")
            self._conn.execute(
                "UPDATE selection_rules SET is_active = 1 WHERE rule_epoch = ?",
                (target_epoch,),
            )
            new_rev = lock_rev + 1
            self._conn.execute(
                "UPDATE mill_ledger_meta SET lock_rev = ?, active_rule_epoch = ?, updated_ts = ? WHERE id = 1",
                (new_rev, target_epoch, int(time.time())),
            )
            remaining = self._load_active_records_in_tx(target_epoch)
            self._conn.execute("COMMIT;")
        except Exception:
            self._conn.execute("ROLLBACK;")
            raise

        return RollbackReceipt(
            previous_rule_epoch=prev_epoch,
            target_rule_epoch=target_epoch,
            new_lock_rev=new_rev,
            rolled_back_shards=int(cur_shards.rowcount),
            rolled_back_snapshots=int(cur_snaps.rowcount),
            restored_rule=restored_rule,
            remaining_records=remaining,
        )

    def load_active_records(self, rule_epoch: int | None = None) -> tuple[CraftLotRecord, ...]:
        """读取当前或指定版本下全部未撤单、未回滚的活跃工艺分片。"""
        _, active_epoch = self._fetch_meta()
        ep = rule_epoch if rule_epoch is not None else active_epoch
        return self._load_active_records_in_tx(ep)

    def _load_active_records_in_tx(self, rule_epoch: int) -> tuple[CraftLotRecord, ...]:
        rows = self._conn.execute(
            """
            SELECT payload_json FROM order_shards
            WHERE status = 'ACTIVE' AND rule_epoch = ?
            ORDER BY committed_ts ASC, shard_id ASC
            """,
            (rule_epoch,),
        ).fetchall()
        out: list[CraftLotRecord] = []
        for row in rows:
            items = json.loads(row["payload_json"])
            for raw in items:
                out.append(CraftLotRecord.from_dict(raw))
        return tuple(out)
