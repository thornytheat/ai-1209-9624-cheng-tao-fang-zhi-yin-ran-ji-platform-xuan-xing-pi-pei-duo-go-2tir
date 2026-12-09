"""成套纺织印染机台选型系统全链路协调编排器。"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Sequence

from textile_loom_select.dye_vat_ingest.contracts import CraftLotRecord, IngestPolicy
from textile_loom_select.dye_vat_ingest.service import DyeVatIngestor
from textile_loom_select.idle_spindle_mask.contracts import ScalingConfig
from textile_loom_select.idle_spindle_mask.service import SpindleMaskScaler
from textile_loom_select.loom_match_reduce.contracts import ReductionConfig, ReductionReport
from textile_loom_select.loom_match_reduce.service import LoomMatchReducer
from textile_loom_select.mill_order_wal.contracts import CraftRuleProfile
from textile_loom_select.mill_order_wal.service import MillOrderWalLedger
from textile_loom_select.vat_cancel_probe.service import (
    VatCancellationProbe,
    generate_synthetic_craft_lots,
)
from textile_loom_select.warp_outlier_gate.contracts import WarpGateConfig
from textile_loom_select.warp_outlier_gate.service import WarpOutlierGate
from textile_loom_select.weave_score_accum.contracts import AccumConfig, MachineRankingBoard
from textile_loom_select.weave_score_accum.service import WeaveScoreAccumulator


def load_defaults_config(config_path: str | Path | None = None) -> dict[str, Any]:
    """读取本地 defaults.json 配置，缺失时使用内建标准参数。"""
    if config_path is not None:
        p = Path(config_path)
        if p.is_file():
            return json.loads(p.read_text(encoding="utf-8"))
    candidate = Path(__file__).resolve().parents[2] / "config" / "defaults.json"
    if candidate.is_file():
        return json.loads(candidate.read_text(encoding="utf-8"))
    return {
        "craft_defaults": {
            "active_rule_epoch": 1,
            "eval_horizon_ts": 1800000000,
            "calibration_cutoff_ts": 1750000000,
            "liquor_ratio_target": 8.0,
            "yarn_count_weight": 0.42,
            "gsm_weight": 0.33,
            "liquor_weight": 0.25,
            "tension_mad_threshold": 3.5,
            "outlier_damping_floor": 0.15,
            "max_step_norm": 12.0,
            "decay_rate": 0.92,
            "softmax_temperature": 1.25,
            "std_floor": 1e-9,
        }
    }


class TextileSelectionCoordinator:
    """统一编排工艺接入、特征掩码、张力门控、归约累积与 WAL 账本操作。"""

    def __init__(
        self,
        db_path: str | Path = ":memory:",
        config_path: str | Path | None = None,
    ) -> None:
        raw_cfg = load_defaults_config(config_path)
        defaults = raw_cfg.get("craft_defaults", {})

        self.eval_horizon_ts = int(defaults.get("eval_horizon_ts", 1800000000))
        self.calibration_cutoff_ts = int(defaults.get("calibration_cutoff_ts", 1750000000))
        self.liquor_ratio_target = float(defaults.get("liquor_ratio_target", 8.0))
        self.outlier_damping_floor = float(defaults.get("outlier_damping_floor", 0.15))
        self.max_step_norm = float(defaults.get("max_step_norm", 12.0))
        self.softmax_temperature = float(defaults.get("softmax_temperature", 1.25))
        self.std_floor = float(defaults.get("std_floor", 1e-9))

        self.ledger = MillOrderWalLedger(db_path=db_path)
        state = self.ledger.get_ledger_state()
        self.ingestor = DyeVatIngestor(
            IngestPolicy(eval_horizon_ts=self.eval_horizon_ts)
        )
        self.scaler = self._build_scaler(state.active_rule)
        self.gate = self._build_gate(state.active_rule)
        self.reducer = LoomMatchReducer(
            ReductionConfig(softmax_temperature=self.softmax_temperature)
        )
        self.accumulator = WeaveScoreAccumulator(
            AccumConfig(
                max_step_norm=self.max_step_norm,
                decay_rate=state.active_rule.decay_rate,
                initial_rule_epoch=state.active_rule_epoch,
            )
        )
        self.probe = VatCancellationProbe(
            eval_horizon_ts=self.eval_horizon_ts,
            calibration_cutoff_ts=self.calibration_cutoff_ts,
            rule_epoch=state.active_rule_epoch,
        )
        self._last_reduction: ReductionReport | None = None
        self._replay_from_records(
            self.ledger.load_active_records(state.active_rule_epoch),
            rule_epoch=state.active_rule_epoch,
        )

    def close(self) -> None:
        """释放账本连接资源。"""
        self.ledger.close()

    def _build_scaler(self, rule: CraftRuleProfile) -> SpindleMaskScaler:
        return SpindleMaskScaler(
            ScalingConfig(
                calibration_cutoff_ts=self.calibration_cutoff_ts,
                yarn_weight=rule.yarn_weight,
                gsm_weight=rule.gsm_weight,
                liquor_weight=rule.liquor_weight,
                liquor_ratio_target=self.liquor_ratio_target,
                std_floor=self.std_floor,
            )
        )

    def _build_gate(self, rule: CraftRuleProfile) -> WarpOutlierGate:
        return WarpOutlierGate(
            WarpGateConfig(
                active_rule_epoch=rule.rule_epoch,
                tension_mad_threshold=rule.tension_mad_threshold,
                outlier_damping_floor=self.outlier_damping_floor,
                strict_epoch_fence=True,
            )
        )

    def _evaluate_pipeline(self, records: Sequence[CraftLotRecord]) -> tuple[ReductionReport, dict[str, int]]:
        """执行无状态前向管线：接入掩码 -> 缩放校准 -> 张力门控 -> 确定性归约。"""
        sliced = self.ingestor.ingest_batch(records, slice_id="pipeline-batch")
        snap = self.scaler.fit_snapshot([sliced])
        scaled = self.scaler.transform_batch([sliced], snap)
        gated, audit = self.gate.gate_features(scaled)
        reduction = self.reducer.reduce_features(gated, rule_epoch=self.gate.active_rule_epoch)
        stats = {
            "active_lots": sliced.active_count,
            "masked_lots": sliced.masked_count,
            "future_rejected_lots": sliced.future_rejected_count,
            "damped_outliers": audit.damped_count,
        }
        return reduction, stats

    def _replay_from_records(
        self,
        records: Sequence[CraftLotRecord],
        rule_epoch: int,
    ) -> MachineRankingBoard:
        """基于持久化活跃分片完整重建排序累积器与最近归约摘要。"""
        if not records:
            self._last_reduction = None
            return self.accumulator.replay_reductions([], rule_epoch=rule_epoch)
        reduction, _ = self._evaluate_pipeline(records)
        self._last_reduction = reduction
        return self.accumulator.replay_reductions([reduction], rule_epoch=rule_epoch)

    def status(self) -> dict[str, Any]:
        """返回服务运行状态、账本锁版本、规则版本与当前排名前列机台。"""
        state = self.ledger.get_ledger_state()
        board = self.accumulator.get_board(state.active_rule_epoch)
        return {
            "status": "ok",
            "journal_mode": state.journal_mode,
            "lock_rev": state.lock_rev,
            "active_rule_epoch": state.active_rule_epoch,
            "active_shard_count": state.active_shard_count,
            "board_step_count": board.step_count,
            "top_machines": [
                {
                    "rank": e.rank,
                    "machine_model": e.machine_model,
                    "accumulated_weight": round(e.accumulated_weight, 8),
                    "active_lots_total": e.active_lots_total,
                }
                for e in board.entries
            ],
        }

    def submit_craft_shard(
        self,
        shard_id: str,
        idempotency_key: str,
        raw_records: Sequence[CraftLotRecord | dict[str, Any]],
        expected_lock_rev: int | None = None,
    ) -> dict[str, Any]:
        """提交一组工艺分片，完成归约累积并原子落盘至 WAL 账本。"""
        records = [self.ingestor.validate_record(item) for item in raw_records]
        reduction, pipe_stats = self._evaluate_pipeline(records)
        rev = (
            expected_lock_rev
            if expected_lock_rev is not None
            else self.ledger.get_ledger_state().lock_rev
        )
        receipt = self.ledger.commit_order_shard(
            shard_id=shard_id,
            idempotency_key=idempotency_key,
            records=records,
            expected_lock_rev=rev,
        )
        if not receipt.deduplicated:
            self.accumulator.apply_reduction(reduction)
            self._last_reduction = reduction

        board = self.accumulator.get_board(receipt.rule_epoch)
        return {
            "shard_id": receipt.shard_id,
            "idempotency_key": receipt.idempotency_key,
            "deduplicated": receipt.deduplicated,
            "lock_rev": receipt.lock_rev,
            "rule_epoch": receipt.rule_epoch,
            "reduction_digest": reduction.digest,
            "pipeline_stats": pipe_stats,
            "ranking": [
                {
                    "rank": e.rank,
                    "machine_model": e.machine_model,
                    "accumulated_weight": round(e.accumulated_weight, 8),
                    "active_lots_total": e.active_lots_total,
                }
                for e in board.entries
            ],
        }

    def retract_craft_order(
        self,
        order_id: str,
        expected_lock_rev: int | None = None,
    ) -> dict[str, Any]:
        """撤销指定工单全部活跃分片并精确重算当前规则榜单。"""
        rev = (
            expected_lock_rev
            if expected_lock_rev is not None
            else self.ledger.get_ledger_state().lock_rev
        )
        receipt = self.ledger.retract_order(order_id=order_id, expected_lock_rev=rev)
        board = self._replay_from_records(
            receipt.remaining_records,
            rule_epoch=receipt.active_rule_epoch,
        )
        return {
            "order_id": receipt.order_id,
            "retracted_shards": receipt.retracted_shards,
            "lock_rev": receipt.new_lock_rev,
            "rule_epoch": receipt.active_rule_epoch,
            "ranking": [
                {
                    "rank": e.rank,
                    "machine_model": e.machine_model,
                    "accumulated_weight": round(e.accumulated_weight, 8),
                    "active_lots_total": e.active_lots_total,
                }
                for e in board.entries
            ],
        }

    def activate_rule_version(
        self,
        profile: CraftRuleProfile,
        expected_lock_rev: int | None = None,
    ) -> dict[str, Any]:
        """注册并激活新版本选型规则，同步切换张力围栏与累积器版本槽位。"""
        rev = (
            expected_lock_rev
            if expected_lock_rev is not None
            else self.ledger.get_ledger_state().lock_rev
        )
        state = self.ledger.register_rule_version(profile, expected_lock_rev=rev, activate=True)
        self.scaler = self._build_scaler(state.active_rule)
        self.gate = self._build_gate(state.active_rule)
        self.accumulator = WeaveScoreAccumulator(
            AccumConfig(
                max_step_norm=self.max_step_norm,
                decay_rate=state.active_rule.decay_rate,
                initial_rule_epoch=state.active_rule_epoch,
            )
        )
        self.probe = VatCancellationProbe(
            eval_horizon_ts=self.eval_horizon_ts,
            calibration_cutoff_ts=self.calibration_cutoff_ts,
            rule_epoch=state.active_rule_epoch,
        )
        return {
            "lock_rev": state.lock_rev,
            "active_rule_epoch": state.active_rule_epoch,
            "yarn_weight": state.active_rule.yarn_weight,
            "gsm_weight": state.active_rule.gsm_weight,
            "liquor_weight": state.active_rule.liquor_weight,
        }

    def rollback_rule_epoch(
        self,
        target_epoch: int,
        expected_lock_rev: int | None = None,
    ) -> dict[str, Any]:
        """回滚至历史规则版本，清除高版本分片并隔离跨模块累积状态。"""
        rev = (
            expected_lock_rev
            if expected_lock_rev is not None
            else self.ledger.get_ledger_state().lock_rev
        )
        receipt = self.ledger.rollback_rule_version(target_epoch=target_epoch, expected_lock_rev=rev)
        self.scaler = self._build_scaler(receipt.restored_rule)
        self.gate = self._build_gate(receipt.restored_rule)
        self.accumulator.switch_or_rollback_epoch(target_epoch, purge_above_target=True)
        board = self._replay_from_records(receipt.remaining_records, rule_epoch=target_epoch)
        self.probe = VatCancellationProbe(
            eval_horizon_ts=self.eval_horizon_ts,
            calibration_cutoff_ts=self.calibration_cutoff_ts,
            rule_epoch=target_epoch,
        )
        return {
            "previous_rule_epoch": receipt.previous_rule_epoch,
            "target_rule_epoch": receipt.target_rule_epoch,
            "lock_rev": receipt.new_lock_rev,
            "rolled_back_shards": receipt.rolled_back_shards,
            "rolled_back_snapshots": receipt.rolled_back_snapshots,
            "ranking": [
                {
                    "rank": e.rank,
                    "machine_model": e.machine_model,
                    "accumulated_weight": round(e.accumulated_weight, 8),
                    "active_lots_total": e.active_lots_total,
                }
                for e in board.entries
            ],
        }

    def run_parity_probe(self, count: int = 24) -> dict[str, Any]:
        """执行合成多工艺分片等价性与撤单一致性探测。"""
        state = self.ledger.get_ledger_state()
        lots = generate_synthetic_craft_lots(count, rule_epoch=state.active_rule_epoch)
        probe = VatCancellationProbe(
            eval_horizon_ts=self.eval_horizon_ts,
            calibration_cutoff_ts=self.calibration_cutoff_ts,
            rule_epoch=state.active_rule_epoch,
        )
        parity = probe.run_parity_suite(lots)
        cancel_oid = lots[0].order_id
        retract_parity = probe.verify_retraction_parity(lots, cancel_order_id=cancel_oid)
        return {
            "rule_epoch": parity.rule_epoch,
            "reference_digest": parity.reference_digest,
            "all_passed": parity.all_passed and retract_parity.passed,
            "max_overall_diff": parity.max_overall_diff,
            "retraction_max_diff": retract_parity.max_weight_diff,
            "cases": [
                {
                    "mode_name": c.mode_name,
                    "passed": c.passed,
                    "max_score_diff": c.max_score_diff,
                    "max_prob_diff": c.max_prob_diff,
                }
                for c in parity.cases
            ],
        }
