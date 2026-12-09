"""批量洪峰偏差甄别与机台留用凭据服务。

``RetentionGuard`` 是无状态、纯函数式的全量台账甄别器：输入任意切分后的
``IngestedLot`` 序列（通常是全量活跃台账展平结果），输出与切分方式、提交顺序、
重试次数无关的 :class:`RetentionReport`。协调器在每次提交/撤单/回滚后都基于
全量台账重新执行同一甄别与归约，从而保证榜单与有效留用范围只由台账内容决定。
"""

from __future__ import annotations

from dataclasses import replace
import hashlib
import json
import math
from typing import Sequence

from textile_loom_select.dye_vat_ingest.contracts import (
    IngestedLot,
    SlotMaskReason,
    CraftLotRecord,
)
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


def deterministic_median(sorted_values: Sequence[float]) -> float:
    """在已排序序列上计算确定性中位数；空序列返回 0.0。"""
    n = len(sorted_values)
    if n == 0:
        return 0.0
    mid = n // 2
    if n % 2 == 1:
        return float(sorted_values[mid])
    return 0.5 * (float(sorted_values[mid - 1]) + float(sorted_values[mid]))


class RetentionGuard:
    """基于稳健统计与批次证据的洪峰甄别、污染阻尼与新机留用裁决。"""

    def __init__(self, config: RetentionConfig | None = None) -> None:
        self.config = config or RetentionConfig()

    # ------------------------------------------------------------------ stats
    def _robust_axis(self, values: Sequence[float]) -> RobustAxisStats:
        finite = [float(v) for v in values if math.isfinite(float(v))]
        if not finite:
            return RobustAxisStats(count=0, center=0.0, mad=0.0, scale=0.0)
        ordered = sorted(finite)
        center = deterministic_median(ordered)
        abs_devs = sorted(abs(v - center) for v in ordered)
        mad = deterministic_median(abs_devs)
        scale = mad * self.config.robust_mad_scale
        return RobustAxisStats(count=len(finite), center=center, mad=mad, scale=scale)

    def _deviation_score(self, value: float, axis: RobustAxisStats) -> float:
        """返回与阈值同量纲的稳健偏离分数（MAD-z；零尺度时退化为相对偏离）。"""
        if not math.isfinite(value):
            return float("inf")
        if axis.count >= 3 and axis.scale > self.config.mad_floor:
            return abs(value - axis.center) / axis.scale
        ref = max(abs(axis.center), self.config.relative_dev_ref_floor)
        relative = abs(value - axis.center) / ref
        return relative / self.config.relative_deviation_guard * self.config.robust_z_soft

    def _damp_factor(self, score: float, threshold: float) -> float:
        """尖峰越界越远阻尼越强，但始终保留 ``containment_floor`` 的贡献。"""
        if score <= threshold:
            return 1.0
        return max(self.config.containment_floor, min(1.0, threshold / score))

    # ------------------------------------------------------------------ screen
    def screen(
        self,
        lots: Sequence[IngestedLot],
        rule_epoch: int = 1,
    ) -> RetentionReport:
        """对全量接入条目执行三层甄别，返回逐项结论与批次/机台裁决。"""
        if rule_epoch <= 0:
            raise RetentionError(f"非法规则版本号: {rule_epoch}")

        active_positions: list[int] = []
        yarn_values: list[float] = []
        gsm_values: list[float] = []
        for idx, lot in enumerate(lots):
            if lot.is_active and lot.effective_weight > 0.0:
                active_positions.append(idx)
                yarn_values.append(lot.sanitized_yarn_ne)
                gsm_values.append(lot.sanitized_gsm)

        yarn_axis = self._robust_axis(yarn_values)
        gsm_axis = self._robust_axis(gsm_values)

        per_lot: dict[int, dict[str, float | bool]] = {}
        batch_members: dict[str, list[int]] = {}
        model_lots: dict[str, list[int]] = {}

        for idx in active_positions:
            lot = lots[idx]
            z_yarn = self._deviation_score(lot.sanitized_yarn_ne, yarn_axis)
            z_gsm = self._deviation_score(lot.sanitized_gsm, gsm_axis)
            phys_yarn = lot.sanitized_yarn_ne > self.config.physical_yarn_ne_max
            phys_gsm = lot.sanitized_gsm > self.config.physical_gsm_max
            hard = (
                z_yarn >= self.config.robust_z_hard
                or z_gsm >= self.config.robust_z_hard
                or phys_yarn
                or phys_gsm
            )
            soft = (
                not hard
                and (
                    z_yarn >= self.config.robust_z_soft
                    or z_gsm >= self.config.robust_z_soft
                )
            )
            per_lot[idx] = {
                "z_yarn": z_yarn,
                "z_gsm": z_gsm,
                "phys_yarn": phys_yarn,
                "phys_gsm": phys_gsm,
                "hard": hard,
                "soft": soft,
                "score": max(z_yarn, z_gsm),
            }
            batch_id = lot.record.order_id
            batch_members.setdefault(batch_id, []).append(idx)
            model_lots.setdefault(lot.record.machine_model, []).append(idx)

        batches = self._build_batch_verdicts(lots, batch_members, per_lot)
        batch_by_id = {b.batch_id: b for b in batches}

        decisions: list[LotRetentionDecision] = []
        action_by_index: dict[int, str] = {}
        factor_by_index: dict[int, float] = {}

        for idx, lot in enumerate(lots):
            key = lot.record.canonical_key()
            if not lot.is_active or lot.effective_weight <= 0.0:
                decisions.append(
                    LotRetentionDecision(
                        canonical_key=key,
                        order_id=lot.record.order_id,
                        machine_model=lot.record.machine_model,
                        is_active=False,
                        screen_class=LotScreenClass.IDLE_MASKED.value,
                        action=RetentionAction.NONE.value,
                        retention_factor=0.0,
                        z_yarn=0.0,
                        z_gsm=0.0,
                        physical_yarn_exceed=False,
                        physical_gsm_exceed=False,
                        batch_id=lot.record.order_id,
                        reason="停机空锭/哨兵/未来窗口已在接入层零贡献掩码",
                    )
                )
                action_by_index[idx] = RetentionAction.NONE.value
                factor_by_index[idx] = 0.0
                continue

            info = per_lot[idx]
            verdict = batch_by_id[lot.record.order_id]
            z_yarn = float(info["z_yarn"])
            z_gsm = float(info["z_gsm"])
            score = float(info["score"])
            hard = bool(info["hard"])
            soft = bool(info["soft"])

            if hard and verdict.deviation_class == BatchDeviationClass.BATCH_DEVIATION.value:
                screen_class = LotScreenClass.BATCH_DEVIATION.value
                action = RetentionAction.QUARANTINE.value
                factor = 0.0
                reason = (
                    f"工单批次 {lot.record.order_id} 硬性极端记录占比 "
                    f"{verdict.flagged_fraction:.2f}>="
                    f"{self.config.batch_deviation_fraction:.2f}，判定整批偏差，隔离该偏差记录"
                )
            elif hard:
                screen_class = LotScreenClass.DAMPED_OUTLIER.value
                action = RetentionAction.DAMP.value
                factor = self._damp_factor(score, self.config.robust_z_hard)
                reason = "单条硬性极端污染但所属批次未整体偏差，按记录级平滑阻尼保留"
            elif soft:
                screen_class = LotScreenClass.DAMPED_OUTLIER.value
                action = RetentionAction.DAMP.value
                factor = self._damp_factor(score, self.config.robust_z_soft)
                reason = "单条中度偏离稳健基线，执行阻尼与极值截断"
            else:
                screen_class = LotScreenClass.CLEAN.value
                action = RetentionAction.KEEP.value
                factor = 1.0
                reason = "读数处于全量台账稳健可行域内"

            decisions.append(
                LotRetentionDecision(
                    canonical_key=key,
                    order_id=lot.record.order_id,
                    machine_model=lot.record.machine_model,
                    is_active=True,
                    screen_class=screen_class,
                    action=action,
                    retention_factor=factor,
                    z_yarn=z_yarn if math.isfinite(z_yarn) else 9999.0,
                    z_gsm=z_gsm if math.isfinite(z_gsm) else 9999.0,
                    physical_yarn_exceed=bool(info["phys_yarn"]),
                    physical_gsm_exceed=bool(info["phys_gsm"]),
                    batch_id=lot.record.order_id,
                    reason=reason,
                )
            )
            action_by_index[idx] = action
            factor_by_index[idx] = factor

        machines = self._build_machine_decisions(
            lots, model_lots, per_lot, action_by_index, factor_by_index
        )

        retained_models = tuple(sorted(m.machine_model for m in machines if m.retained))
        new_models_retained = tuple(
            sorted(
                m.machine_model
                for m in machines
                if m.retained and m.tier == MachineRetentionTier.NEW_PROVISIONAL.value
            )
        )
        quarantined_models = tuple(sorted(m.machine_model for m in machines if not m.retained))

        kept = sum(1 for d in decisions if d.action == RetentionAction.KEEP.value)
        damped = sum(1 for d in decisions if d.action == RetentionAction.DAMP.value)
        quarantined = sum(
            1 for d in decisions if d.action == RetentionAction.QUARANTINE.value
        )

        report = RetentionReport(
            rule_epoch=rule_epoch,
            total_lots=len(lots),
            active_lots=len(active_positions),
            inactive_lots=len(lots) - len(active_positions),
            kept_lot_count=kept,
            damped_lot_count=damped,
            quarantined_lot_count=quarantined,
            robust_yarn=yarn_axis,
            robust_gsm=gsm_axis,
            lot_decisions=tuple(decisions),
            batches=tuple(batches),
            machines=tuple(machines),
            retained_models=retained_models,
            new_models_retained=new_models_retained,
            quarantined_models=quarantined_models,
            digest=self._digest(decisions, machines, rule_epoch),
        )
        return report

    def _build_batch_verdicts(
        self,
        lots: Sequence[IngestedLot],
        batch_members: dict[str, list[int]],
        per_lot: dict[int, dict[str, float | bool]],
    ) -> list[BatchRetentionVerdict]:
        record_counts: dict[str, int] = {}
        for lot in lots:
            bid = lot.record.order_id
            record_counts[bid] = record_counts.get(bid, 0) + 1
        verdicts: list[BatchRetentionVerdict] = []
        for batch_id in sorted(batch_members):
            members = batch_members[batch_id]
            active_count = len(members)
            hard_count = sum(1 for i in members if bool(per_lot[i]["hard"]))
            soft_count = sum(
                1 for i in members if not bool(per_lot[i]["hard"]) and bool(per_lot[i]["soft"])
            )
            flagged = hard_count + soft_count
            fraction = hard_count / active_count if active_count else 0.0
            quarantined_count = 0
            damped_count = 0

            if hard_count > 0 and fraction >= self.config.batch_deviation_fraction:
                deviation = BatchDeviationClass.BATCH_DEVIATION.value
                quarantined_count = hard_count
                damped_count = soft_count
                reason = (
                    f"批次 {batch_id} {hard_count}/{active_count} 条为硬性极端读数"
                    f"（占比 {fraction:.2f}），构成整批偏差"
                )
            elif flagged > 0:
                deviation = BatchDeviationClass.SINGLE_CONTAMINATION.value
                damped_count = flagged
                reason = (
                    f"批次 {batch_id} 含 {hard_count} 条硬性、{soft_count} 条中度偏离，"
                    "属局部污染，按记录阻尼而非整批剔除"
                )
            else:
                deviation = BatchDeviationClass.NORMAL.value
                reason = f"批次 {batch_id} 全部读数处于稳健可行域"

            verdicts.append(
                BatchRetentionVerdict(
                    batch_id=batch_id,
                    record_count=record_counts.get(batch_id, active_count),
                    active_count=active_count,
                    hard_extreme_count=hard_count,
                    soft_outlier_count=soft_count,
                    flagged_fraction=fraction,
                    deviation_class=deviation,
                    quarantined_count=quarantined_count,
                    damped_count=damped_count,
                    reason=reason,
                )
            )
        return verdicts

    def _build_machine_decisions(
        self,
        lots: Sequence[IngestedLot],
        model_lots: dict[str, list[int]],
        per_lot: dict[int, dict[str, float | bool]],
        action_by_index: dict[int, str],
        factor_by_index: dict[int, float],
    ) -> list[MachineRetentionDecision]:
        known = set(self.config.known_models)
        decisions: list[MachineRetentionDecision] = []
        for model in sorted(model_lots):
            indices = model_lots[model]
            total_lots = sum(1 for lot in lots if lot.record.machine_model == model)
            evidence_idx = [
                i for i in indices if action_by_index.get(i) in (
                    RetentionAction.KEEP.value,
                    RetentionAction.DAMP.value,
                )
            ]
            quarantined_lots = sum(
                1 for i in indices if action_by_index.get(i) == RetentionAction.QUARANTINE.value
            )
            damped_lots = sum(
                1 for i in indices if action_by_index.get(i) == RetentionAction.DAMP.value
            )
            evidence_lots = len(evidence_idx)

            reason_codes: list[str] = []
            if evidence_lots == 0:
                retained = False
                tier = (
                    MachineRetentionTier.QUARANTINED.value
                    if quarantined_lots > 0
                    else MachineRetentionTier.NO_EVIDENCE.value
                )
                reason_codes.append("NO_CREDIBLE_EVIDENCE")
                if quarantined_lots:
                    reason_codes.append("ALL_RECORDS_BATCH_DEVIATION")
                decisions.append(
                    MachineRetentionDecision(
                        machine_model=model,
                        retained=retained,
                        tier=tier,
                        total_lots=total_lots,
                        evidence_lots=0,
                        damped_lots=damped_lots,
                        quarantined_lots=quarantined_lots,
                        median_yarn_ne=0.0,
                        median_gsm=0.0,
                        relative_spread=0.0,
                        reason_codes=tuple(reason_codes),
                    )
                )
                continue

            yarn_ev = sorted(lots[i].sanitized_yarn_ne for i in evidence_idx)
            gsm_ev = sorted(lots[i].sanitized_gsm for i in evidence_idx)
            med_y = deterministic_median(yarn_ev)
            med_g = deterministic_median(gsm_ev)
            mad_y = deterministic_median(sorted(abs(v - med_y) for v in yarn_ev))
            mad_g = deterministic_median(sorted(abs(v - med_g) for v in gsm_ev))
            spread_y = mad_y / max(abs(med_y), 1e-9)
            spread_g = mad_g / max(abs(med_g), 1e-9)
            relative_spread = max(spread_y, spread_g)
            coherent = relative_spread <= self.config.coherence_max_relative_spread
            physically_plausible = (
                med_y <= self.config.physical_yarn_ne_max
                and med_g <= self.config.physical_gsm_max
            )

            if model in known:
                if quarantined_lots > 0:
                    tier = MachineRetentionTier.PARTIAL_CONTAINED.value
                    reason_codes.append("CATALOG_MODEL_PARTIAL_CONTAINMENT")
                else:
                    tier = MachineRetentionTier.CATALOG.value
                    reason_codes.append("CATALOG_MODEL_EVIDENCE")
                retained = True
            elif evidence_lots >= self.config.new_model_min_evidence and coherent and physically_plausible:
                tier = MachineRetentionTier.NEW_PROVISIONAL.value
                retained = True
                reason_codes.append("NEW_MODEL_COHERENT_EVIDENCE")
                reason_codes.append(f"EVIDENCE_SAMPLES={evidence_lots}")
            else:
                tier = MachineRetentionTier.NO_EVIDENCE.value
                retained = False
                if not coherent:
                    reason_codes.append("NEW_MODEL_INCOHERENT_READINGS")
                if not physically_plausible:
                    reason_codes.append("NEW_MODEL_OUT_OF_PHYSICAL_BAND")
                if evidence_lots < self.config.new_model_min_evidence:
                    reason_codes.append("INSUFFICIENT_SAMPLE_COUNT")

            if damped_lots:
                reason_codes.append(f"DAMPED_RECORDS={damped_lots}")
            if quarantined_lots and retained:
                reason_codes.append(f"QUARANTINED_RECORDS={quarantined_lots}")

            decisions.append(
                MachineRetentionDecision(
                    machine_model=model,
                    retained=retained,
                    tier=tier,
                    total_lots=total_lots,
                    evidence_lots=evidence_lots,
                    damped_lots=damped_lots,
                    quarantined_lots=quarantined_lots,
                    median_yarn_ne=med_y,
                    median_gsm=med_g,
                    relative_spread=relative_spread,
                    reason_codes=tuple(reason_codes),
                )
            )
        return decisions

    # ------------------------------------------------------------- application
    def apply_screening(
        self,
        lots: Sequence[IngestedLot],
        report: RetentionReport,
    ) -> tuple[IngestedLot, ...]:
        """按甄别报告把处置落地为下游管线输入：隔离项零贡献掩码，阻尼项降权+截断。"""
        if len(lots) != len(report.lot_decisions):
            raise RetentionError("甄别报告与输入条目数量不一致，无法应用留用处置")
        screened: list[IngestedLot] = []
        cfg = self.config
        for lot, decision in zip(lots, report.lot_decisions):
            if not lot.is_active or decision.action == RetentionAction.NONE.value:
                screened.append(lot)
                continue
            if decision.action == RetentionAction.QUARANTINE.value:
                screened.append(
                    IngestedLot(
                        record=lot.record,
                        is_active=False,
                        mask_reason=SlotMaskReason.BATCH_DEVIATION,
                        effective_weight=0.0,
                        sanitized_yarn_ne=0.0,
                        sanitized_gsm=0.0,
                        sanitized_liquor=0.0,
                        sanitized_tension_cn=0.0,
                        sanitized_match_score=0.0,
                    )
                )
                continue
            if decision.action == RetentionAction.DAMP.value:
                yarn_value = lot.sanitized_yarn_ne
                gsm_value = lot.sanitized_gsm
                if report.robust_yarn.usable:
                    lo = report.robust_yarn.center - cfg.robust_clip_k * report.robust_yarn.scale
                    hi = report.robust_yarn.center + cfg.robust_clip_k * report.robust_yarn.scale
                    yarn_value = min(hi, max(lo, yarn_value))
                if report.robust_gsm.usable:
                    lo = report.robust_gsm.center - cfg.robust_clip_k * report.robust_gsm.scale
                    hi = report.robust_gsm.center + cfg.robust_clip_k * report.robust_gsm.scale
                    gsm_value = min(hi, max(lo, gsm_value))
                screened.append(
                    replace(
                        lot,
                        effective_weight=lot.effective_weight * decision.retention_factor,
                        sanitized_yarn_ne=yarn_value,
                        sanitized_gsm=gsm_value,
                    )
                )
                continue
            screened.append(lot)
        return tuple(screened)

    # ------------------------------------------------------------------ digest
    @staticmethod
    def _digest(
        decisions: Sequence[LotRetentionDecision],
        machines: Sequence[MachineRetentionDecision],
        rule_epoch: int,
    ) -> str:
        payload = {
            "epoch": rule_epoch,
            "lots": [
                {
                    "k": list(d.canonical_key),
                    "c": d.screen_class,
                    "a": d.action,
                    "f": round(d.retention_factor, 12),
                }
                for d in sorted(decisions, key=lambda d: d.canonical_key)
            ],
            "machines": [
                {
                    "m": m.machine_model,
                    "r": m.retained,
                    "t": m.tier,
                    "e": m.evidence_lots,
                    "q": m.quarantined_lots,
                    "d": m.damped_lots,
                }
                for m in sorted(machines, key=lambda m: m.machine_model)
            ],
        }
        raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(raw).hexdigest()[:16]


# ------------------------------------------------------------- scenario fixture
def _fixture_lot(
    seq: int,
    model: str,
    stage: str,
    order_id: str,
    yarn: float,
    gsm: float,
    liquor: float,
    tension: float,
    score: float,
    active: bool = True,
    epoch: int = 1,
) -> CraftLotRecord:
    return CraftLotRecord(
        order_id=order_id,
        craft_stage=stage,
        machine_model=model,
        vat_id=f"VAT-{seq % 7 + 1:02d}",
        yarn_count_ne=float(yarn),
        fabric_gsm=float(gsm),
        liquor_ratio=float(liquor),
        warp_tension_cn=float(tension),
        raw_match_score=float(score),
        spindle_active=active,
        rule_epoch=epoch,
        dispatch_seq=seq,
        cut_ts=1710000000 + seq * 60,
    )


def build_retention_fixture() -> dict[str, list[CraftLotRecord]]:
    """构造覆盖洪峰、空锭洪峰、回滚与少样本新机补录的确定性场景台账。"""
    base: list[CraftLotRecord] = []
    specs = (
        ("AJL-9100-AirJet", "WEAVING", 34.0, 195.0, 0.0, 41.0, 0.82),
        ("AJL-7200-Dobby", "WEAVING", 30.0, 215.0, 0.0, 38.5, 0.78),
        ("HTD-600-Overflow", "DYEING", 38.0, 205.0, 8.0, 27.0, 0.80),
        ("HTD-1200-JetVat", "DYEING", 42.0, 225.0, 8.6, 30.0, 0.79),
    )
    seq = 1
    for model, stage, yarn, gsm, liquor, tension, score in specs:
        for k in range(6):
            base.append(
                _fixture_lot(
                    seq,
                    model,
                    stage,
                    f"ORD-BASE-{model[:4]}-{k}",
                    yarn + (k % 3) * 1.5,
                    gsm + (k % 4) * 6.0,
                    liquor + ((k % 3) * 0.2 if stage == "DYEING" else 0.0),
                    tension + (k % 3) * 0.5,
                    score + (k % 5) * 0.01,
                )
            )
            seq += 1

    flood: list[CraftLotRecord] = []
    for i in range(40):
        kind = i % 3
        if kind == 0:
            yarn, gsm = 12000 + i * 37, 210.0 + (i % 5) * 4.0
        elif kind == 1:
            yarn, gsm = 40.0 + (i % 4), 60000 + i * 911.0
        else:
            yarn, gsm = 9000 + i * 53, 120000 + i * 1337.0
        flood.append(
            _fixture_lot(
                100 + i,
                "FLOOD-ULTRA-PEAK",
                "WEAVING",
                "ORD-FLOOD-PEAK",
                yarn,
                gsm,
                0.0,
                42.0 + (i % 4) * 200.0,
                0.8 + (i % 7) * 0.01,
            )
        )

    idle_flood: list[CraftLotRecord] = []
    for i in range(30):
        if i % 2 == 0:
            idle_flood.append(
                _fixture_lot(
                    200 + i,
                    "AJL-9100-AirJet",
                    "WEAVING",
                    "ORD-IDLE-FLOOD",
                    32.0,
                    190.0,
                    0.0,
                    40.0,
                    0.9,
                    active=False,
                )
            )
        else:
            idle_flood.append(
                _fixture_lot(
                    200 + i,
                    "HTD-600-Overflow",
                    "DYEING",
                    "ORD-IDLE-FLOOD",
                    -999.0,
                    -999.0,
                    0.0,
                    27.0,
                    0.9,
                    active=True,
                )
            )

    new_model: list[CraftLotRecord] = []
    for k in range(3):
        new_model.append(
            _fixture_lot(
                300 + k,
                "AJL-NEW-8800",
                "WEAVING",
                f"ORD-NEW-{k}",
                62.0 + k,
                265.0 + k * 4.0,
                0.0,
                43.0 + k * 0.4,
                0.86 + k * 0.01,
            )
        )

    v2_flood: list[CraftLotRecord] = []
    for i in range(24):
        kind = i % 3
        if kind == 0:
            yarn, gsm = 11000 + i * 41, 205.0
        elif kind == 1:
            yarn, gsm = 40.0, 55000 + i * 800.0
        else:
            yarn, gsm = 8800 + i * 60, 110000 + i * 1200.0
        v2_flood.append(
            _fixture_lot(
                400 + i,
                "V2-FLOOD-MODEL",
                "WEAVING",
                "ORD-V2-FLOOD",
                yarn,
                gsm,
                0.0,
                45.0 + (i % 3) * 180.0,
                0.85,
                epoch=2,
            )
        )

    late_flood: list[CraftLotRecord] = []
    for i in range(20):
        kind = i % 3
        if kind == 0:
            yarn, gsm = 12500 + i * 44, 212.0
        elif kind == 1:
            yarn, gsm = 41.0, 62000 + i * 950.0
        else:
            yarn, gsm = 9300 + i * 57, 125000 + i * 1400.0
        late_flood.append(
            _fixture_lot(
                500 + i,
                "FLOOD-LATE-PEAK",
                "WEAVING",
                "ORD-LATE-FLOOD",
                yarn,
                gsm,
                0.0,
                44.0 + (i % 4) * 190.0,
                0.82 + (i % 6) * 0.01,
            )
        )

    late_idle: list[CraftLotRecord] = []
    for i in range(12):
        late_idle.append(
            _fixture_lot(
                600 + i,
                "AJL-7200-Dobby" if i % 2 else "HTD-1200-JetVat",
                "WEAVING" if i % 2 else "DYEING",
                "ORD-LATE-IDLE",
                30.0,
                215.0,
                0.0 if i % 2 else 8.6,
                39.0,
                0.8,
                active=(i % 3 != 0),
            )
        )

    return {
        "base_lots": base,
        "flood_lots": flood,
        "idle_flood_lots": idle_flood,
        "new_model_lots": new_model,
        "v2_flood_lots": v2_flood,
        "late_flood_lots": late_flood,
        "late_idle_lots": late_idle,
    }
