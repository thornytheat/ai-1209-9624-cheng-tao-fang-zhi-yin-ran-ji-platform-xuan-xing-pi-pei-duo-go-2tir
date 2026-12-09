"""机台选型排序权重累积、L2 范数裁剪、衰减调度与版本隔离服务。"""

from __future__ import annotations

import math
from typing import Sequence

from textile_loom_select.loom_match_reduce.contracts import ReductionReport
from textile_loom_select.weave_score_accum.contracts import (
    AccumConfig,
    AccumStepReceipt,
    AccumulationError,
    MachineRankEntry,
    MachineRankingBoard,
    NonFiniteWeightError,
)


class _EpochLedgerState:
    """单规则版本隔离的内部权重状态槽位。"""

    def __init__(self) -> None:
        self.weights: dict[str, float] = {}
        self.last_deltas: dict[str, float] = {}
        self.active_counts: dict[str, int] = {}
        self.step_count: int = 0


class WeaveScoreAccumulator:
    """维护按规则版本隔离的机台排序权重，并执行范数裁剪与指数衰减。"""

    def __init__(self, config: AccumConfig | None = None) -> None:
        self.config = config or AccumConfig()
        self._active_epoch = self.config.initial_rule_epoch
        self._ledgers: dict[int, _EpochLedgerState] = {
            self._active_epoch: _EpochLedgerState()
        }

    @property
    def active_rule_epoch(self) -> int:
        """当前生效的排序规则版本号。"""
        return self._active_epoch

    def _get_ledger(self, rule_epoch: int) -> _EpochLedgerState:
        if rule_epoch <= 0:
            raise AccumulationError(f"规则版本号必须为正整数: {rule_epoch}")
        ledger = self._ledgers.get(rule_epoch)
        if ledger is None:
            ledger = _EpochLedgerState()
            self._ledgers[rule_epoch] = ledger
        return ledger

    def apply_reduction(
        self,
        report: ReductionReport,
        step_gain: float = 1.0,
    ) -> AccumStepReceipt:
        """基于归约报告执行单步 L2 范数裁剪与衰减累积；异常非有限值将被拒绝。"""
        if not math.isfinite(step_gain) or step_gain < 0.0:
            raise NonFiniteWeightError(f"非法 step_gain: {step_gain}")
        if report.rule_epoch != self._active_epoch:
            raise AccumulationError(
                f"归约报告版本 {report.rule_epoch} 与当前激活版本 {self._active_epoch} 不一致"
            )

        raw_deltas: dict[str, float] = {}
        active_adds: dict[str, int] = {}
        for item in report.machines:
            if not (
                math.isfinite(item.weighted_score_sum)
                and math.isfinite(item.mean_match_score)
                and math.isfinite(item.selection_probability)
            ):
                raise NonFiniteWeightError(
                    f"机台 {item.machine_model} 含有非有限分数，拒绝更新累积权重"
                )
            if item.active_count <= 0 or item.total_effective_weight <= 0.0:
                continue
            delta = step_gain * item.mean_match_score * (0.5 + item.selection_probability)
            if not math.isfinite(delta):
                raise NonFiniteWeightError(f"机台 {item.machine_model} 增量溢出")
            raw_deltas[item.machine_model] = delta
            active_adds[item.machine_model] = item.active_count

        ledger = self._get_ledger(self._active_epoch)
        if not raw_deltas:
            return AccumStepReceipt(
                rule_epoch=self._active_epoch,
                step_index=ledger.step_count,
                raw_l2_norm=0.0,
                clipped_l2_norm=0.0,
                was_clipped=False,
                decay_applied=1.0,
                active_machines_updated=0,
            )

        raw_norm = math.sqrt(math.fsum(val * val for val in raw_deltas.values()))
        scale = 1.0
        was_clipped = False
        if raw_norm > self.config.max_step_norm:
            scale = self.config.max_step_norm / raw_norm
            was_clipped = True

        clipped_deltas = {m: d * scale for m, d in raw_deltas.items()}
        clipped_norm = math.sqrt(math.fsum(val * val for val in clipped_deltas.values()))

        decay = self.config.decay_rate if ledger.step_count > 0 else 1.0
        for model in list(ledger.weights):
            ledger.weights[model] *= decay

        for model in sorted(clipped_deltas):
            prev = ledger.weights.get(model, 0.0)
            delta_val = clipped_deltas[model]
            ledger.weights[model] = prev + delta_val
            ledger.last_deltas[model] = delta_val
            ledger.active_counts[model] = ledger.active_counts.get(model, 0) + active_adds[model]

        ledger.step_count += 1
        return AccumStepReceipt(
            rule_epoch=self._active_epoch,
            step_index=ledger.step_count,
            raw_l2_norm=raw_norm,
            clipped_l2_norm=clipped_norm,
            was_clipped=was_clipped,
            decay_applied=decay,
            active_machines_updated=len(clipped_deltas),
        )

    def replay_reductions(
        self,
        reports: Sequence[ReductionReport],
        rule_epoch: int,
        step_gain: float = 1.0,
    ) -> MachineRankingBoard:
        """清空指定规则版本状态并按序重放归约序列，用于撤单或回滚重算。"""
        if rule_epoch <= 0:
            raise AccumulationError(f"非法规则版本: {rule_epoch}")
        self._active_epoch = rule_epoch
        self._ledgers[rule_epoch] = _EpochLedgerState()
        for rep in reports:
            self.apply_reduction(rep, step_gain=step_gain)
        return self.get_board(rule_epoch)

    def switch_or_rollback_epoch(
        self,
        target_epoch: int,
        purge_above_target: bool = True,
    ) -> MachineRankingBoard:
        """切换至目标规则版本；回滚时清除高于目标版本的残留累积状态。"""
        if target_epoch <= 0:
            raise AccumulationError(f"非法目标规则版本: {target_epoch}")
        if purge_above_target:
            stale_epochs = [ep for ep in self._ledgers if ep > target_epoch]
            for ep in stale_epochs:
                del self._ledgers[ep]
        self._active_epoch = target_epoch
        self._get_ledger(target_epoch)
        return self.get_board(target_epoch)

    def reset_epoch(self, rule_epoch: int | None = None) -> None:
        """重置指定或当前规则版本的累积权重槽位。"""
        ep = rule_epoch if rule_epoch is not None else self._active_epoch
        self._ledgers[ep] = _EpochLedgerState()

    def get_board(self, rule_epoch: int | None = None) -> MachineRankingBoard:
        """导出指定规则版本下的确定性机台选型排名榜单。"""
        ep = rule_epoch if rule_epoch is not None else self._active_epoch
        ledger = self._get_ledger(ep)
        ordered_models = sorted(
            ledger.weights,
            key=lambda m: (-ledger.weights[m], -ledger.active_counts.get(m, 0), m),
        )
        entries: list[MachineRankEntry] = []
        for idx, model in enumerate(ordered_models, 1):
            w = ledger.weights[model]
            entries.append(
                MachineRankEntry(
                    rank=idx,
                    machine_model=model,
                    rule_epoch=ep,
                    accumulated_weight=w,
                    last_delta_applied=ledger.last_deltas.get(model, 0.0),
                    active_lots_total=ledger.active_counts.get(model, 0),
                )
            )
        total_l2 = math.sqrt(math.fsum(e.accumulated_weight * e.accumulated_weight for e in entries))
        return MachineRankingBoard(
            rule_epoch=ep,
            step_count=ledger.step_count,
            entries=tuple(entries),
            total_weight_l2=total_l2,
        )
