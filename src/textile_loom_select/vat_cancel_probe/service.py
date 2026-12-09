"""多工艺分片等价性验证、撤单重算核验与线性内存基准服务。"""

from __future__ import annotations

import random
import time
import tracemalloc
from typing import Sequence

from textile_loom_select.dye_vat_ingest.contracts import CraftLotRecord, IngestPolicy
from textile_loom_select.dye_vat_ingest.service import DyeVatIngestor
from textile_loom_select.idle_spindle_mask.contracts import ScalingConfig
from textile_loom_select.idle_spindle_mask.service import SpindleMaskScaler
from textile_loom_select.loom_match_reduce.contracts import ReductionConfig, ReductionReport
from textile_loom_select.loom_match_reduce.service import LoomMatchReducer
from textile_loom_select.mill_order_wal.service import MillOrderWalLedger
from textile_loom_select.vat_cancel_probe.contracts import (
    MemoryBenchReport,
    MultiCraftParityReport,
    ParityCaseResult,
    ProbeError,
    RetractionParityReport,
)
from textile_loom_select.warp_outlier_gate.contracts import WarpGateConfig
from textile_loom_select.warp_outlier_gate.service import WarpOutlierGate
from textile_loom_select.weave_score_accum.contracts import AccumConfig
from textile_loom_select.weave_score_accum.service import WeaveScoreAccumulator


def generate_synthetic_craft_lots(count: int, rule_epoch: int = 1) -> list[CraftLotRecord]:
    """生成涵盖喷气织机与高温溢流染缸的确定性仿真工艺分片序列。"""
    if count <= 0:
        raise ProbeError(f"count 必须大于 0: {count}")
    models = (
        ("AJL-9100-AirJet", "WEAVING"),
        ("AJL-7200-Dobby", "WEAVING"),
        ("HTD-600-Overflow", "DYEING"),
        ("HTD-1200-JetVat", "DYEING"),
    )
    lots: list[CraftLotRecord] = []
    for idx in range(count):
        model, stage = models[idx % len(models)]
        is_idle = (idx % 11) == 0
        lots.append(
            CraftLotRecord(
                order_id=f"ORD-{1000 + (idx // 4)}",
                craft_stage=stage,
                machine_model=model,
                vat_id=f"VAT-{(idx % 7) + 1:02d}",
                yarn_count_ne=32.0 + (idx % 5) * 4.0,
                fabric_gsm=185.0 + (idx % 9) * 12.5,
                liquor_ratio=0.0 if stage == "WEAVING" else (7.2 + (idx % 4) * 0.6),
                warp_tension_cn=38.5 + (idx % 6) * 0.8,
                raw_match_score=0.72 + ((idx * 17) % 25) * 0.01,
                spindle_active=not is_idle,
                rule_epoch=rule_epoch,
                dispatch_seq=idx + 1,
                cut_ts=1710000000 + idx * 60,
            )
        )
    return lots


class VatCancellationProbe:
    """负责验证不同分片切分方式、乱序输入、工单撤单的数值一致性和内存线性度。"""

    def __init__(
        self,
        eval_horizon_ts: int = 1800000000,
        calibration_cutoff_ts: int = 1750000000,
        rule_epoch: int = 1,
    ) -> None:
        self.eval_horizon_ts = eval_horizon_ts
        self.calibration_cutoff_ts = calibration_cutoff_ts
        self.rule_epoch = rule_epoch

    def _run_sharded_pipeline(self, slices: Sequence[Sequence[CraftLotRecord]]) -> ReductionReport:
        """在多个独立切分片段上分别拟合缩放快照并执行跨分片归约合并。"""
        ingestor = DyeVatIngestor(IngestPolicy(eval_horizon_ts=self.eval_horizon_ts))
        scaler = SpindleMaskScaler(ScalingConfig(calibration_cutoff_ts=self.calibration_cutoff_ts))
        gate = WarpOutlierGate(WarpGateConfig(active_rule_epoch=self.rule_epoch))
        reducer = LoomMatchReducer(ReductionConfig())

        ingested_slices = [
            ingestor.ingest_batch(chunk, slice_id=f"probe-{idx}")
            for idx, chunk in enumerate(slices)
        ]
        snapshots = [scaler.fit_snapshot([sl]) for sl in ingested_slices]
        global_snapshot = scaler.merge_snapshots(snapshots)

        all_scaled = scaler.transform_batch(ingested_slices, global_snapshot)
        global_baseline = gate.fit_baseline(all_scaled)

        partial_list = []
        for sl in ingested_slices:
            scaled_sl = scaler.transform_batch([sl], global_snapshot)
            gated_sl, _ = gate.gate_features(scaled_sl, baseline=global_baseline)
            partial_list.append(reducer.build_partials(gated_sl))

        merged = reducer.merge_partials(partial_list)
        return reducer.finalize_reduction(merged, rule_epoch=self.rule_epoch)

    def run_parity_suite(
        self,
        records: Sequence[CraftLotRecord],
        tolerance: float = 1e-12,
    ) -> MultiCraftParityReport:
        """核验单条流式、不规则微批、乱序重排与多染缸分片合并与全量运行完全等价。"""
        if not records:
            raise ProbeError("等价性校验输入记录不能为空")
        full_report = self._run_sharded_pipeline([list(records)])

        shuffled = list(records)
        rng = random.Random(202611)
        rng.shuffle(shuffled)

        irregular_sizes = [2, 5, 3, 1, 7]
        micro_slices: list[list[CraftLotRecord]] = []
        cursor = 0
        idx = 0
        while cursor < len(records):
            sz = irregular_sizes[idx % len(irregular_sizes)]
            micro_slices.append(list(records[cursor : cursor + sz]))
            cursor += sz
            idx += 1

        shard_buckets: list[list[CraftLotRecord]] = [[], [], [], []]
        for pos, rec in enumerate(shuffled):
            shard_buckets[pos % 4].append(rec)

        modes = (
            ("single_item_stream", [[r] for r in records]),
            ("micro_batch_irregular", micro_slices),
            ("reversed_and_shuffled", [list(reversed(records))]),
            ("multi_vat_shard_merge", [b for b in shard_buckets if b]),
        )

        ref_by_model = {m.machine_model: m for m in full_report.machines}
        cases: list[ParityCaseResult] = []
        max_overall = 0.0

        for mode_name, chunks in modes:
            rep = self._run_sharded_pipeline(chunks)
            cand_by_model = {m.machine_model: m for m in rep.machines}
            max_score_diff = 0.0
            max_prob_diff = 0.0
            for model in sorted(ref_by_model):
                r_m = ref_by_model[model]
                c_m = cand_by_model.get(model)
                if c_m is None:
                    max_score_diff = float("inf")
                    max_prob_diff = float("inf")
                    continue
                max_score_diff = max(
                    max_score_diff,
                    abs(r_m.weighted_score_sum - c_m.weighted_score_sum),
                    abs(r_m.mean_match_score - c_m.mean_match_score),
                )
                max_prob_diff = max(
                    max_prob_diff,
                    abs(r_m.selection_probability - c_m.selection_probability),
                )
            mode_max = max(max_score_diff, max_prob_diff)
            max_overall = max(max_overall, mode_max)
            passed = mode_max <= tolerance and rep.digest == full_report.digest
            cases.append(
                ParityCaseResult(
                    mode_name=mode_name,
                    max_score_diff=max_score_diff,
                    max_prob_diff=max_prob_diff,
                    digest=rep.digest,
                    passed=passed,
                )
            )

        return MultiCraftParityReport(
            rule_epoch=self.rule_epoch,
            reference_digest=full_report.digest,
            max_overall_diff=max_overall,
            all_passed=all(c.passed for c in cases),
            cases=tuple(cases),
        )

    def verify_retraction_parity(
        self,
        records: Sequence[CraftLotRecord],
        cancel_order_id: str,
        tolerance: float = 1e-12,
    ) -> RetractionParityReport:
        """核验账本撤销工单重算与全新流水线剔除该工单运行结果一致。"""
        ledger = MillOrderWalLedger(":memory:")
        try:
            by_order: dict[str, list[CraftLotRecord]] = {}
            for rec in records:
                by_order.setdefault(rec.order_id, []).append(rec)

            rev = ledger.get_ledger_state().lock_rev
            for idx, oid in enumerate(sorted(by_order)):
                receipt = ledger.commit_order_shard(
                    shard_id=f"probe-shard-{idx}",
                    idempotency_key=f"probe-idem-{oid}",
                    records=by_order[oid],
                    expected_lock_rev=rev,
                )
                rev = receipt.lock_rev

            retraction = ledger.retract_order(cancel_order_id, expected_lock_rev=rev)
            retracted_rep = self._run_sharded_pipeline([list(retraction.remaining_records)])
            fresh_records = [r for r in records if r.order_id != cancel_order_id]
            fresh_rep = self._run_sharded_pipeline([fresh_records])

            accum_a = WeaveScoreAccumulator(AccumConfig(initial_rule_epoch=self.rule_epoch))
            accum_b = WeaveScoreAccumulator(AccumConfig(initial_rule_epoch=self.rule_epoch))
            board_a = accum_a.replay_reductions([retracted_rep], rule_epoch=self.rule_epoch)
            board_b = accum_b.replay_reductions([fresh_rep], rule_epoch=self.rule_epoch)

            map_a = {e.machine_model: e.accumulated_weight for e in board_a.entries}
            map_b = {e.machine_model: e.accumulated_weight for e in board_b.entries}
            max_diff = 0.0
            for model in set(map_a) | set(map_b):
                max_diff = max(max_diff, abs(map_a.get(model, 0.0) - map_b.get(model, 0.0)))

            passed = max_diff <= tolerance and retracted_rep.digest == fresh_rep.digest
            return RetractionParityReport(
                order_id=cancel_order_id,
                retracted_digest=retracted_rep.digest,
                fresh_digest=fresh_rep.digest,
                max_weight_diff=max_diff,
                passed=passed,
            )
        finally:
            ledger.close()

    def run_memory_probe(self, item_count: int = 400) -> MemoryBenchReport:
        """使用 tracemalloc 测量批量流式合并的峰值内存占用与吞吐速率。"""
        if item_count <= 0:
            raise ProbeError(f"item_count 必须大于 0: {item_count}")
        lots = generate_synthetic_craft_lots(item_count, rule_epoch=self.rule_epoch)

        tracemalloc.start()
        t0 = time.perf_counter()
        report = self._run_sharded_pipeline([lots[i : i + 50] for i in range(0, len(lots), 50)])
        elapsed_s = max(time.perf_counter() - t0, 1e-9)
        _, peak_bytes = tracemalloc.get_traced_memory()
        tracemalloc.stop()

        bytes_per_item = peak_bytes / item_count
        top_model = report.machines[0].machine_model if report.machines else "NONE"
        return MemoryBenchReport(
            item_count=item_count,
            elapsed_ms=round(elapsed_s * 1000.0, 3),
            peak_memory_bytes=int(peak_bytes),
            bytes_per_item=round(bytes_per_item, 2),
            throughput_items_per_sec=round(item_count / elapsed_s, 1),
            linear_memory_ok=bytes_per_item < 8192.0,
            top_machine_model=top_model,
        )
