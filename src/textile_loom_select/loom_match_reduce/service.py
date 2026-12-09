"""跨工艺分片确定性归约、高低位残差累计与安全概率归一化服务。"""

from __future__ import annotations

from decimal import Decimal, localcontext
import hashlib
import json
import math
from typing import Iterable, Sequence

from textile_loom_select.loom_match_reduce.contracts import (
    CraftPartialAccumulator,
    MachineSelectionScore,
    ReductionConfig,
    ReductionError,
    ReductionReport,
)
from textile_loom_select.warp_outlier_gate.contracts import GatedCraftFeature

_DEC_PREC = 50


def _split_two_sum(acc_hi: float, acc_lo: float, delta: float) -> tuple[float, float]:
    """无误差双分量残差累计，降低长序列累加舍入漂移。"""
    total = acc_hi + delta
    if abs(acc_hi) >= abs(delta):
        err = (acc_hi - total) + delta
    else:
        err = (delta - total) + acc_hi
    new_lo = acc_lo + err
    # 重新规整高低位以保持残差界紧致
    re_hi = total + new_lo
    re_lo = (total - re_hi) + new_lo
    return re_hi, re_lo


class LoomMatchReducer:
    """跨染整与织造工艺分片执行乱序不变归约与概率分布计算。"""

    def __init__(self, config: ReductionConfig | None = None) -> None:
        self.config = config or ReductionConfig()

    def build_partials(
        self,
        features: Sequence[GatedCraftFeature],
    ) -> dict[str, CraftPartialAccumulator]:
        """按规范主键排序后汇总单分片内各机台的高精统计量。"""
        ordered = sorted(
            features,
            key=lambda item: item.feature.lot.record.canonical_key(),
        )
        buckets: dict[str, dict[str, object]] = {}

        for item in ordered:
            rec = item.feature.lot.record
            model = rec.machine_model
            entry = buckets.get(model)
            if entry is None:
                entry = {
                    "rule_epoch": item.rule_epoch,
                    "active": 0,
                    "idle": 0,
                    "weaving": 0,
                    "dyeing": 0,
                    "score_dec": Decimal(0),
                    "weight_dec": Decimal(0),
                }
                buckets[model] = entry

            if not item.is_active or item.effective_weight <= 0.0:
                entry["idle"] = int(entry["idle"]) + 1
                continue

            if not (math.isfinite(item.gated_score) and math.isfinite(item.effective_weight)):
                raise ReductionError(f"机台 {model} 出现非有限归约输入")

            entry["active"] = int(entry["active"]) + 1
            if rec.craft_stage == "WEAVING":
                entry["weaving"] = int(entry["weaving"]) + 1
            else:
                entry["dyeing"] = int(entry["dyeing"]) + 1

            with localcontext() as ctx:
                ctx.prec = _DEC_PREC
                w_dec = Decimal(str(item.effective_weight))
                s_dec = Decimal(str(item.gated_score)) * w_dec
                entry["score_dec"] = entry["score_dec"] + s_dec  # type: ignore[operator]
                entry["weight_dec"] = entry["weight_dec"] + w_dec  # type: ignore[operator]

        partials: dict[str, CraftPartialAccumulator] = {}
        for model in sorted(buckets):
            entry = buckets[model]
            score_val = entry["score_dec"]
            weight_val = entry["weight_dec"]
            with localcontext() as ctx:
                ctx.prec = _DEC_PREC
                score_hi = float(score_val)  # type: ignore[arg-type]
                score_lo = float(score_val - Decimal(str(score_hi)))  # type: ignore[operator]
                weight_hi = float(weight_val)  # type: ignore[arg-type]
                weight_lo = float(weight_val - Decimal(str(weight_hi)))  # type: ignore[operator]
            partials[model] = CraftPartialAccumulator(
                machine_model=model,
                rule_epoch=int(entry["rule_epoch"]),
                active_count=int(entry["active"]),
                idle_count=int(entry["idle"]),
                weaving_count=int(entry["weaving"]),
                dyeing_count=int(entry["dyeing"]),
                weighted_score_hi=score_hi,
                weighted_score_lo=score_lo,
                weight_sum_hi=weight_hi,
                weight_sum_lo=weight_lo,
            )
        return partials

    def merge_partials(
        self,
        shard_partials: Iterable[dict[str, CraftPartialAccumulator]],
    ) -> dict[str, CraftPartialAccumulator]:
        """跨分片确定性合并各机台局部统计单元，结果不受分片顺序影响。"""
        grouped: dict[str, list[CraftPartialAccumulator]] = {}
        for shard in shard_partials:
            for model, part in shard.items():
                grouped.setdefault(model, []).append(part)

        merged: dict[str, CraftPartialAccumulator] = {}
        for model in sorted(grouped):
            items = sorted(
                grouped[model],
                key=lambda p: (
                    p.rule_epoch,
                    p.active_count,
                    p.idle_count,
                    p.weighted_score_hi,
                    p.weight_sum_hi,
                ),
            )
            rule_epoch = items[0].rule_epoch
            active = 0
            idle = 0
            weaving = 0
            dyeing = 0
            s_hi, s_lo = 0.0, 0.0
            w_hi, w_lo = 0.0, 0.0

            for part in items:
                if part.rule_epoch != rule_epoch:
                    raise ReductionError(
                        f"机台 {model} 分片规则版本不一致: {part.rule_epoch} != {rule_epoch}"
                    )
                active += part.active_count
                idle += part.idle_count
                weaving += part.weaving_count
                dyeing += part.dyeing_count
                s_hi, s_lo = _split_two_sum(s_hi, s_lo, part.weighted_score_hi)
                s_hi, s_lo = _split_two_sum(s_hi, s_lo, part.weighted_score_lo)
                w_hi, w_lo = _split_two_sum(w_hi, w_lo, part.weight_sum_hi)
                w_hi, w_lo = _split_two_sum(w_hi, w_lo, part.weight_sum_lo)

            merged[model] = CraftPartialAccumulator(
                machine_model=model,
                rule_epoch=rule_epoch,
                active_count=active,
                idle_count=idle,
                weaving_count=weaving,
                dyeing_count=dyeing,
                weighted_score_hi=s_hi,
                weighted_score_lo=s_lo,
                weight_sum_hi=w_hi,
                weight_sum_lo=w_lo,
            )
        return merged

    def finalize_reduction(
        self,
        partials: dict[str, CraftPartialAccumulator],
        rule_epoch: int,
    ) -> ReductionReport:
        """从合并后的分机台统计量计算均值分与掩码安全推荐概率。"""
        if not partials:
            return ReductionReport(
                rule_epoch=rule_epoch,
                total_active_lots=0,
                total_idle_lots=0,
                probability_sum=0.0,
                machines=(),
                digest=hashlib.sha256(f"empty:{rule_epoch}".encode("utf-8")).hexdigest()[:16],
            )

        means: dict[str, float] = {}
        active_logits: dict[str, float] = {}
        temp = self.config.softmax_temperature

        for model in sorted(partials):
            part = partials[model]
            w_total = part.weight_sum_total
            s_total = part.weighted_score_total
            if part.active_count > 0 and w_total > self.config.min_weight_floor:
                mean_val = s_total / w_total
                means[model] = mean_val
                active_logits[model] = mean_val / temp
            else:
                means[model] = 0.0

        probs = self._safe_masked_softmax(active_logits)
        machines: list[MachineSelectionScore] = []
        total_active = 0
        total_idle = 0

        for model in sorted(partials):
            part = partials[model]
            total_active += part.active_count
            total_idle += part.idle_count
            machines.append(
                MachineSelectionScore(
                    machine_model=model,
                    rule_epoch=part.rule_epoch,
                    active_count=part.active_count,
                    idle_count=part.idle_count,
                    weaving_count=part.weaving_count,
                    dyeing_count=part.dyeing_count,
                    weighted_score_sum=part.weighted_score_total,
                    total_effective_weight=part.weight_sum_total,
                    mean_match_score=means[model],
                    selection_probability=probs.get(model, 0.0),
                )
            )

        machines.sort(key=lambda m: (-m.selection_probability, -m.mean_match_score, m.machine_model))
        prob_sum = math.fsum(m.selection_probability for m in machines)
        digest_payload = [
            {
                "m": m.machine_model,
                "a": m.active_count,
                "s": round(m.weighted_score_sum, 12),
                "w": round(m.total_effective_weight, 12),
                "p": round(m.selection_probability, 12),
            }
            for m in sorted(machines, key=lambda x: x.machine_model)
        ]
        digest = hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()[:16]
        return ReductionReport(
            rule_epoch=rule_epoch,
            total_active_lots=total_active,
            total_idle_lots=total_idle,
            probability_sum=prob_sum,
            machines=tuple(machines),
            digest=digest,
        )

    def reduce_features(
        self,
        features: Sequence[GatedCraftFeature],
        rule_epoch: int,
    ) -> ReductionReport:
        """端到端执行单批特征的确定性归约。"""
        partials = self.build_partials(features)
        return self.finalize_reduction(partials, rule_epoch=rule_epoch)

    def _safe_masked_softmax(self, active_logits: dict[str, float]) -> dict[str, float]:
        """仅在活跃机台上计算平移指数概率，避免空锭掩码项污染分母与极值。"""
        if not active_logits:
            return {}
        max_logit = max(active_logits.values())
        span = self.config.logit_clamp_span
        exps: dict[str, float] = {}
        for model in sorted(active_logits):
            shifted = active_logits[model] - max_logit
            if shifted < -span:
                exps[model] = 0.0
            else:
                exps[model] = math.exp(shifted)
        denom = math.fsum(exps.values())
        if denom <= 0.0 or not math.isfinite(denom):
            uniform = 1.0 / len(active_logits)
            return {model: uniform for model in active_logits}
        return {model: val / denom for model, val in exps.items()}
