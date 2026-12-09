"""染整与织造工艺分片接入、空锭掩码与未来时间窗口守卫服务。"""

from __future__ import annotations

import hashlib
import math
from typing import Any, Iterable, Sequence

from textile_loom_select.dye_vat_ingest.contracts import (
    ALLOWED_CRAFT_STAGES,
    CraftBatchSlice,
    CraftIngestError,
    CraftLotRecord,
    FutureHorizonLeakageError,
    IngestPolicy,
    IngestedLot,
    SlotMaskReason,
)


class DyeVatIngestor:
    """负责多工艺分片清洗、空锭零权重判定与未来工单截断。"""

    def __init__(self, policy: IngestPolicy | None = None) -> None:
        self.policy = policy or IngestPolicy()

    def validate_record(self, raw: CraftLotRecord | dict[str, Any]) -> CraftLotRecord:
        """将原始载荷转换为强类型工艺分片记录并验证基本约束。"""
        record = raw if isinstance(raw, CraftLotRecord) else CraftLotRecord.from_dict(raw)
        if record.craft_stage not in ALLOWED_CRAFT_STAGES:
            raise CraftIngestError(f"不支持的工艺阶段: {record.craft_stage}")
        if record.rule_epoch <= 0:
            raise CraftIngestError(f"无效规则版本号: {record.rule_epoch}")
        if record.cut_ts <= 0:
            raise CraftIngestError(f"无效采集时间戳: {record.cut_ts}")
        return record

    def _classify_numeric_defect(self, record: CraftLotRecord) -> SlotMaskReason | None:
        """检查核心数值指标中是否存在非有限值或哨兵占位值。"""
        metrics = (
            record.yarn_count_ne,
            record.fabric_gsm,
            record.liquor_ratio,
            record.warp_tension_cn,
            record.raw_match_score,
        )
        for val in metrics:
            if not math.isfinite(val):
                return SlotMaskReason.NON_FINITE
        for val in (record.yarn_count_ne, record.fabric_gsm, record.liquor_ratio, record.warp_tension_cn):
            if val <= self.policy.sentinel_floor:
                return SlotMaskReason.SENTINEL_VALUE
        if record.yarn_count_ne <= 0.0 or record.fabric_gsm <= 0.0:
            return SlotMaskReason.SENTINEL_VALUE
        if record.craft_stage == "DYEING" and record.liquor_ratio <= 0.0:
            return SlotMaskReason.SENTINEL_VALUE
        return None

    def evaluate_record(self, raw: CraftLotRecord | dict[str, Any]) -> IngestedLot:
        """判定单条工艺记录是否活跃；停机空锭与异常哨兵强制清零贡献。"""
        record = self.validate_record(raw)
        if record.cut_ts > self.policy.eval_horizon_ts:
            if self.policy.strict_horizon:
                raise FutureHorizonLeakageError(
                    f"工单 {record.order_id} 时间戳 {record.cut_ts} 超过截止线 {self.policy.eval_horizon_ts}"
                )
            return self._masked_lot(record, SlotMaskReason.FUTURE_HORIZON)

        if not record.spindle_active:
            return self._masked_lot(record, SlotMaskReason.IDLE_SPINDLE)

        defect = self._classify_numeric_defect(record)
        if defect is not None:
            return self._masked_lot(record, defect)

        return IngestedLot(
            record=record,
            is_active=True,
            mask_reason=SlotMaskReason.ACTIVE,
            effective_weight=self.policy.default_slot_weight,
            sanitized_yarn_ne=record.yarn_count_ne,
            sanitized_gsm=record.fabric_gsm,
            sanitized_liquor=record.liquor_ratio,
            sanitized_tension_cn=record.warp_tension_cn,
            sanitized_match_score=record.raw_match_score,
        )

    @staticmethod
    def _masked_lot(record: CraftLotRecord, reason: SlotMaskReason) -> IngestedLot:
        """构造严格零贡献的掩码记录，彻底清零所有数值特征。"""
        return IngestedLot(
            record=record,
            is_active=False,
            mask_reason=reason,
            effective_weight=0.0,
            sanitized_yarn_ne=0.0,
            sanitized_gsm=0.0,
            sanitized_liquor=0.0,
            sanitized_tension_cn=0.0,
            sanitized_match_score=0.0,
        )

    def ingest_batch(
        self,
        records: Iterable[CraftLotRecord | dict[str, Any]],
        slice_id: str = "slice-0",
        drop_future_horizon: bool = True,
    ) -> CraftBatchSlice:
        """接入整批工艺分片，拦截未来工单并统计活跃与空锭数量。"""
        kept: list[IngestedLot] = []
        active_count = 0
        masked_count = 0
        future_orders: list[str] = []

        for item in records:
            lot = self.evaluate_record(item)
            if lot.mask_reason == SlotMaskReason.FUTURE_HORIZON:
                future_orders.append(lot.record.order_id)
                if drop_future_horizon:
                    continue
            if lot.is_active:
                active_count += 1
            else:
                masked_count += 1
            kept.append(lot)

        return CraftBatchSlice(
            slice_id=slice_id,
            lots=tuple(kept),
            active_count=active_count,
            masked_count=masked_count,
            future_rejected_count=len(future_orders),
            future_rejected_orders=tuple(sorted(set(future_orders))),
            eval_horizon_ts=self.policy.eval_horizon_ts,
        )

    def slice_into_micro_batches(
        self,
        records: Sequence[CraftLotRecord | dict[str, Any]],
        batch_sizes: Sequence[int] | None = None,
        batch_size: int = 4,
    ) -> list[CraftBatchSlice]:
        """按指定切分尺寸序列或固定微批大小拆分工艺记录。"""
        materialized = list(records)
        if not materialized:
            return []

        slices: list[CraftBatchSlice] = []
        if batch_sizes is not None:
            cursor = 0
            idx = 0
            for sz in batch_sizes:
                if sz <= 0:
                    raise CraftIngestError(f"微批大小必须大于 0: {sz}")
                if cursor >= len(materialized):
                    break
                chunk = materialized[cursor : cursor + sz]
                slices.append(self.ingest_batch(chunk, slice_id=f"micro-{idx}"))
                cursor += sz
                idx += 1
            if cursor < len(materialized):
                slices.append(self.ingest_batch(materialized[cursor:], slice_id=f"micro-{idx}"))
            return slices

        if batch_size <= 0:
            raise CraftIngestError(f"batch_size 必须大于 0: {batch_size}")
        for idx, start in enumerate(range(0, len(materialized), batch_size)):
            chunk = materialized[start : start + batch_size]
            slices.append(self.ingest_batch(chunk, slice_id=f"micro-{idx}"))
        return slices

    def partition_by_craft_shard(
        self,
        records: Sequence[CraftLotRecord | dict[str, Any]],
        num_shards: int = 3,
    ) -> list[CraftBatchSlice]:
        """按工单与染缸槽位稳定哈希将记录分配至多个独立工艺分片。"""
        if num_shards <= 0:
            raise CraftIngestError(f"num_shards 必须大于 0: {num_shards}")
        buckets: list[list[CraftLotRecord]] = [[] for _ in range(num_shards)]
        for raw in records:
            rec = self.validate_record(raw)
            key = f"{rec.craft_stage}:{rec.order_id}:{rec.vat_id}".encode("utf-8")
            slot = int(hashlib.blake2b(key, digest_size=4).hexdigest(), 16) % num_shards
            buckets[slot].append(rec)
        return [
            self.ingest_batch(bucket, slice_id=f"shard-{idx}")
            for idx, bucket in enumerate(buckets)
        ]

    @staticmethod
    def filter_active_lots(batch: CraftBatchSlice) -> tuple[IngestedLot, ...]:
        """提取已通过掩码校验的活跃工艺条目。"""
        return tuple(lot for lot in batch.lots if lot.is_active)
