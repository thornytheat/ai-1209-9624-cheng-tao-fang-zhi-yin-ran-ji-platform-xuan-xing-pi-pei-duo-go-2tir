"""染整与织造工艺分片接入的数据结构与异常定义。"""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import hashlib
import json
from typing import Any

ALLOWED_CRAFT_STAGES: frozenset[str] = frozenset({"WEAVING", "DYEING"})


class SlotMaskReason(str, Enum):
    """锭位或染缸槽位掩码判定原因。"""

    ACTIVE = "ACTIVE"
    IDLE_SPINDLE = "IDLE_SPINDLE"
    SENTINEL_VALUE = "SENTINEL_VALUE"
    NON_FINITE = "NON_FINITE"
    FUTURE_HORIZON = "FUTURE_HORIZON"
    BATCH_DEVIATION = "BATCH_DEVIATION"
    RECORD_CONTAMINATION = "RECORD_CONTAMINATION"


class CraftIngestError(ValueError):
    """工艺分片结构校验或数值契约错误。"""


class FutureHorizonLeakageError(CraftIngestError):
    """检测到超出当前评估时间截止线的未来工单分片。"""


@dataclass(frozen=True, slots=True)
class IngestPolicy:
    """接入层的空锭掩码与时间窗口裁剪策略。"""

    eval_horizon_ts: int = 1800000000
    sentinel_floor: float = -500.0
    strict_horizon: bool = False
    default_slot_weight: float = 1.0

    def __post_init__(self) -> None:
        if self.eval_horizon_ts <= 0:
            raise CraftIngestError("eval_horizon_ts 必须为正整数")
        if self.default_slot_weight <= 0.0:
            raise CraftIngestError("default_slot_weight 必须大于 0")


@dataclass(frozen=True, slots=True)
class CraftLotRecord:
    """单条喷气织机或高温溢流染缸工艺分片记录。"""

    order_id: str
    craft_stage: str
    machine_model: str
    vat_id: str
    yarn_count_ne: float
    fabric_gsm: float
    liquor_ratio: float
    warp_tension_cn: float
    raw_match_score: float
    spindle_active: bool
    rule_epoch: int
    dispatch_seq: int
    cut_ts: int

    def canonical_key(self) -> tuple[str, str, str, str, int]:
        """返回跨分片确定性归约使用的规范主键。"""
        return (
            self.machine_model,
            self.craft_stage,
            self.order_id,
            self.vat_id,
            self.dispatch_seq,
        )

    def to_dict(self) -> dict[str, Any]:
        """序列化为可稳定哈希的标准字典。"""
        return {
            "order_id": self.order_id,
            "craft_stage": self.craft_stage,
            "machine_model": self.machine_model,
            "vat_id": self.vat_id,
            "yarn_count_ne": self.yarn_count_ne,
            "fabric_gsm": self.fabric_gsm,
            "liquor_ratio": self.liquor_ratio,
            "warp_tension_cn": self.warp_tension_cn,
            "raw_match_score": self.raw_match_score,
            "spindle_active": self.spindle_active,
            "rule_epoch": self.rule_epoch,
            "dispatch_seq": self.dispatch_seq,
            "cut_ts": self.cut_ts,
        }

    def payload_digest(self) -> str:
        """计算用于幂等去重的稳定 SHA-256 摘要。"""
        encoded = json.dumps(self.to_dict(), sort_keys=True, separators=(",", ":")).encode("utf-8")
        return hashlib.sha256(encoded).hexdigest()

    @classmethod
    def from_dict(cls, raw: dict[str, Any]) -> CraftLotRecord:
        """从字典构建并校验必填文本字段。"""
        required = (
            "order_id",
            "craft_stage",
            "machine_model",
            "vat_id",
            "yarn_count_ne",
            "fabric_gsm",
            "liquor_ratio",
            "warp_tension_cn",
            "raw_match_score",
            "spindle_active",
            "rule_epoch",
            "dispatch_seq",
            "cut_ts",
        )
        missing = [k for k in required if k not in raw]
        if missing:
            raise CraftIngestError(f"工艺分片缺少字段: {', '.join(missing)}")
        stage = str(raw["craft_stage"]).strip().upper()
        if stage not in ALLOWED_CRAFT_STAGES:
            raise CraftIngestError(f"非法工艺阶段: {stage}")
        order_id = str(raw["order_id"]).strip()
        machine_model = str(raw["machine_model"]).strip()
        vat_id = str(raw["vat_id"]).strip()
        if not order_id or not machine_model or not vat_id:
            raise CraftIngestError("order_id / machine_model / vat_id 不能为空")
        return cls(
            order_id=order_id,
            craft_stage=stage,
            machine_model=machine_model,
            vat_id=vat_id,
            yarn_count_ne=float(raw["yarn_count_ne"]),
            fabric_gsm=float(raw["fabric_gsm"]),
            liquor_ratio=float(raw["liquor_ratio"]),
            warp_tension_cn=float(raw["warp_tension_cn"]),
            raw_match_score=float(raw["raw_match_score"]),
            spindle_active=bool(raw["spindle_active"]),
            rule_epoch=int(raw["rule_epoch"]),
            dispatch_seq=int(raw["dispatch_seq"]),
            cut_ts=int(raw["cut_ts"]),
        )


@dataclass(frozen=True, slots=True)
class IngestedLot:
    """经过接入掩码判定后的规范工艺分片条目。"""

    record: CraftLotRecord
    is_active: bool
    mask_reason: SlotMaskReason
    effective_weight: float
    sanitized_yarn_ne: float
    sanitized_gsm: float
    sanitized_liquor: float
    sanitized_tension_cn: float
    sanitized_match_score: float


@dataclass(frozen=True, slots=True)
class CraftBatchSlice:
    """按批切分且已拦截未来时间窗口的工艺分片集合。"""

    slice_id: str
    lots: tuple[IngestedLot, ...]
    active_count: int
    masked_count: int
    future_rejected_count: int
    future_rejected_orders: tuple[str, ...]
    eval_horizon_ts: int
