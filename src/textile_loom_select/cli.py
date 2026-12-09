"""成套纺织印染机台选型系统命令行入口。"""

from __future__ import annotations

import argparse
from dataclasses import asdict
import json
import os
from typing import Any, Sequence

from textile_loom_select.coordinator import TextileSelectionCoordinator
from textile_loom_select.dye_vat_ingest.contracts import CraftLotRecord, IngestPolicy
from textile_loom_select.dye_vat_ingest.service import DyeVatIngestor
from textile_loom_select.http_api import create_http_server
from textile_loom_select.loom_match_reduce.contracts import MachineSelectionScore, ReductionReport
from textile_loom_select.mill_order_wal.contracts import (
    CraftRuleProfile,
    IdempotencyConflictError,
    OptimisticLockConflictError,
)
from textile_loom_select.vat_cancel_probe.service import (
    VatCancellationProbe,
    generate_synthetic_craft_lots,
)
from textile_loom_select.warp_outlier_gate.contracts import StaleRuleEpochError
from textile_loom_select.weave_score_accum.contracts import NonFiniteWeightError
from textile_loom_select.weave_score_accum.service import WeaveScoreAccumulator


def run_demo_command(db_path: str = ":memory:") -> dict[str, Any]:
    """运行端到端纺织选型演示：接入分片、撤单重算、规则升级与版本回滚。"""
    coord = TextileSelectionCoordinator(db_path=db_path)
    try:
        lots = generate_synthetic_craft_lots(12, rule_epoch=1)
        shard_a = [r for r in lots if r.order_id == "ORD-1000"]
        shard_b = [r for r in lots if r.order_id != "ORD-1000"]

        res_a = coord.submit_craft_shard("demo-s1", "demo-k1", shard_a)
        res_b = coord.submit_craft_shard("demo-s2", "demo-k2", shard_b)
        parity = coord.run_parity_probe(count=16)
        retract_res = coord.retract_craft_order("ORD-1000")

        coord.activate_rule_version(
            CraftRuleProfile(rule_epoch=2, yarn_weight=0.50, gsm_weight=0.30, liquor_weight=0.20)
        )
        v2_lots = generate_synthetic_craft_lots(6, rule_epoch=2)
        coord.submit_craft_shard("demo-v2-s1", "demo-v2-k1", v2_lots)
        rollback_res = coord.rollback_rule_epoch(target_epoch=1)

        return {
            "command": "demo",
            "initial_submit_digest": res_a["reduction_digest"],
            "combined_top_machine": res_b["ranking"][0]["machine_model"] if res_b["ranking"] else None,
            "parity_all_passed": parity["all_passed"],
            "retracted_order": retract_res["order_id"],
            "retracted_shards": retract_res["retracted_shards"],
            "rollback_target_epoch": rollback_res["target_rule_epoch"],
            "rolled_back_shards": rollback_res["rolled_back_shards"],
            "final_ranking": rollback_res["ranking"],
        }
    finally:
        coord.close()


def run_bench_command(items: int) -> dict[str, Any]:
    """运行基于 tracemalloc 的线性内存与吞吐基准探测。"""
    probe = VatCancellationProbe()
    report = probe.run_memory_probe(item_count=items)
    payload = asdict(report)
    payload["command"] = "bench"
    return payload


def run_fault_replay_command() -> dict[str, Any]:
    """回放典型工程故障场景并验证拦截与隔离恢复能力。"""
    outcomes: dict[str, Any] = {"command": "fault-replay", "checks": {}}
    coord = TextileSelectionCoordinator(db_path=":memory:")
    try:
        sample = generate_synthetic_craft_lots(4, rule_epoch=1)
        rev0 = coord.status()["lock_rev"]
        coord.submit_craft_shard("fr-s1", "fr-idem-1", sample, expected_lock_rev=rev0)

        # 1. 乐观锁冲突拦截
        lock_blocked = False
        try:
            coord.submit_craft_shard("fr-s2", "fr-idem-2", sample, expected_lock_rev=rev0)
        except OptimisticLockConflictError:
            lock_blocked = True
        outcomes["checks"]["optimistic_lock_conflict_caught"] = lock_blocked

        # 2. 幂等键载荷篡改拦截
        idem_blocked = False
        tampered = list(sample)
        tampered[0] = CraftLotRecord(
            **{**sample[0].to_dict(), "raw_match_score": sample[0].raw_match_score + 0.25}
        )
        try:
            coord.submit_craft_shard("fr-s1", "fr-idem-1", tampered)
        except IdempotencyConflictError:
            idem_blocked = True
        outcomes["checks"]["idempotency_conflict_caught"] = idem_blocked

        # 3. 过期规则版本围栏拦截
        stale_blocked = False
        stale_lot = CraftLotRecord(**{**sample[0].to_dict(), "rule_epoch": 99})
        try:
            coord.submit_craft_shard("fr-s3", "fr-idem-3", [stale_lot])
        except StaleRuleEpochError:
            stale_blocked = True
        outcomes["checks"]["stale_rule_epoch_fenced"] = stale_blocked

        # 4. 未来时间窗口拦截
        ingestor = DyeVatIngestor(IngestPolicy(eval_horizon_ts=1710000050, strict_horizon=False))
        future_lot = CraftLotRecord(**{**sample[0].to_dict(), "cut_ts": 1790000000})
        sliced = ingestor.ingest_batch([sample[0], future_lot])
        outcomes["checks"]["future_horizon_rejected"] = sliced.future_rejected_count == 1

        # 5. 非有限权重防污染拦截
        nan_blocked = False
        accum = WeaveScoreAccumulator()
        bad_report = ReductionReport(
            rule_epoch=1,
            total_active_lots=1,
            total_idle_lots=0,
            probability_sum=1.0,
            machines=(
                MachineSelectionScore(
                    machine_model="AJL-9100-AirJet",
                    rule_epoch=1,
                    active_count=1,
                    idle_count=0,
                    weaving_count=1,
                    dyeing_count=0,
                    weighted_score_sum=float("nan"),
                    total_effective_weight=1.0,
                    mean_match_score=float("nan"),
                    selection_probability=1.0,
                ),
            ),
            digest="bad-nan",
        )
        try:
            accum.apply_reduction(bad_report)
        except NonFiniteWeightError:
            nan_blocked = True
        outcomes["checks"]["non_finite_weight_blocked"] = nan_blocked
        outcomes["all_faults_handled"] = all(outcomes["checks"].values())
        return outcomes
    finally:
        coord.close()


def build_parser() -> argparse.ArgumentParser:
    """构建标准库 CLI 参数解析器。"""
    parser = argparse.ArgumentParser(
        prog="textile-loom-select",
        description="成套纺织印染机台选型匹配与多工艺分片合并工具",
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_demo = sub.add_parser("demo", help="运行端到端工艺合并、撤单与回滚演示")
    p_demo.add_argument("--db-path", default=":memory:")

    p_bench = sub.add_parser("bench", help="运行 O(N) 内存与吞吐基准")
    p_bench.add_argument("--items", type=int, default=400)

    sub.add_parser("fault-replay", help="回放并发冲突、过期规则与异常数值故障")

    p_serve = sub.add_parser("serve", help="启动标准库 ThreadingHTTPServer 服务")
    p_serve.add_argument("--host", default="0.0.0.0")
    p_serve.add_argument("--port", type=int, default=8000)
    p_serve.add_argument("--db-path", default=os.environ.get("TEXTILE_DB_PATH", ":memory:"))
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI 主入口函数。"""
    parser = build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)

    if args.subcommand == "demo":
        print(json.dumps(run_demo_command(db_path=args.db_path), ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "bench":
        print(json.dumps(run_bench_command(items=args.items), ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "fault-replay":
        print(json.dumps(run_fault_replay_command(), ensure_ascii=False, indent=2))
        return 0

    if args.subcommand == "serve":
        coord = TextileSelectionCoordinator(
            db_path=args.db_path,
            config_path=os.environ.get("TEXTILE_CONFIG_PATH"),
        )
        server = create_http_server(coord, host=args.host, port=args.port)
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
        finally:
            server.shutdown()
            server.server_close()
            coord.close()
        return 0

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
