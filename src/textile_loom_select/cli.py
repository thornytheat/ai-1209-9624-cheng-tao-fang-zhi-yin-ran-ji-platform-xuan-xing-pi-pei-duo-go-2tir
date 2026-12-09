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
from textile_loom_select.retention_guard import build_retention_fixture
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

        # 6. 洪峰切分/回滚补录/新机凭据/同片重试的留用不变性综合回放
        retention_replay = run_retention_replay_command()
        outcomes["checks"]["retention_flood_new_machine_invariants"] = bool(
            retention_replay["all_passed"]
        )
        outcomes["retention_checks"] = retention_replay["checks"]
        outcomes["all_faults_handled"] = all(outcomes["checks"].values())
        return outcomes
    finally:
        coord.close()


def _board_weight_snapshot(coord: TextileSelectionCoordinator) -> tuple[dict[str, float], list[str], dict[str, Any]]:
    """读取协调器当前激活版本的原始权重快照、名次序列与留用摘要。"""
    state = coord.ledger.get_ledger_state()
    board = coord.accumulator.get_board(state.active_rule_epoch)
    weights = {entry.machine_model: entry.accumulated_weight for entry in board.entries}
    order = [entry.machine_model for entry in board.entries]
    return weights, order, coord._retention_summary()


def _chunk_records(records: list[CraftLotRecord], sizes: Sequence[int]) -> list[list[CraftLotRecord]]:
    chunks: list[list[CraftLotRecord]] = []
    cursor = 0
    idx = 0
    while cursor < len(records):
        size = sizes[idx % len(sizes)]
        chunks.append(list(records[cursor : cursor + size]))
        cursor += size
        idx += 1
    return [chunk for chunk in chunks if chunk]


def run_retention_replay_command() -> dict[str, Any]:
    """回放洪峰切分、回滚后迟到补录与同片重试，核验有效留用范围的不变性。"""
    import random

    fx = build_retention_fixture()
    checks: dict[str, bool] = {}
    details: dict[str, Any] = {"modes": {}}

    cut_set = fx["base_lots"] + fx["flood_lots"] + fx["idle_flood_lots"]
    irregular = _chunk_records(cut_set, [2, 7, 1, 13, 5, 11, 3, 17, 9])
    by_order: dict[str, list[CraftLotRecord]] = {}
    for rec in cut_set:
        by_order.setdefault(rec.order_id, []).append(rec)
    shuffled = list(cut_set)
    random.Random(2611).shuffle(shuffled)
    shuffled_cuts = _chunk_records(shuffled, [4, 1, 9, 6, 2, 12, 3])

    mode_cuts = {
        "full_single_shard": [cut_set],
        "irregular_micro": irregular,
        "by_business_order": list(by_order.values()),
        "shuffled_irregular": shuffled_cuts,
    }

    reference_weights: dict[str, float] | None = None
    reference_order: list[str] | None = None
    max_cut_diff = 0.0
    cut_invariant = True
    mode_summaries: dict[str, Any] = {}

    for mode_name, chunks in mode_cuts.items():
        coord = TextileSelectionCoordinator(":memory:")
        try:
            for ci, chunk in enumerate(chunks):
                coord.submit_craft_shard(f"rr-{mode_name}-s{ci}", f"rr-{mode_name}-k{ci}", chunk)
            weights, order, retention = _board_weight_snapshot(coord)
            mode_summaries[mode_name] = {
                "ranking": order,
                "retained_models": retention["retained_models"],
                "quarantined_models": retention["quarantined_models"],
                "retention_digest": retention["digest"],
            }
            if reference_weights is None:
                reference_weights = weights
                reference_order = order
            else:
                models = set(reference_weights) | set(weights)
                diff = max(abs(reference_weights.get(m, 0.0) - weights.get(m, 0.0)) for m in models)
                max_cut_diff = max(max_cut_diff, diff)
                if diff > 1e-9 or order != reference_order:
                    cut_invariant = False
        finally:
            coord.close()

    checks["arbitrary_cut_board_matches_full_ledger"] = cut_invariant
    checks["flood_peak_models_quarantined"] = all(
        "FLOOD-ULTRA-PEAK" not in summary["retained_models"]
        and "FLOOD-ULTRA-PEAK" in summary["quarantined_models"]
        for summary in mode_summaries.values()
    )
    checks["normal_fleet_stable_under_all_cuts"] = all(
        summary["ranking"] == reference_order
        for summary in mode_summaries.values()
    )
    details["max_cut_weight_diff"] = max_cut_diff
    details["reference_ranking"] = reference_order
    details["modes"] = mode_summaries

    # ---- 回滚 -> 迟到补录（新机与洪峰同片混装）-> 同片重试 ----------------
    coord = TextileSelectionCoordinator(":memory:")
    try:
        base = fx["base_lots"]
        coord.submit_craft_shard("rr-v1-a", "rr-v1-ka", base[: len(base) // 2])
        coord.submit_craft_shard("rr-v1-b", "rr-v1-kb", base[len(base) // 2 :])
        coord.activate_rule_version(
            CraftRuleProfile(rule_epoch=2, yarn_weight=0.50, gsm_weight=0.30, liquor_weight=0.20)
        )
        coord.submit_craft_shard("rr-v2-flood", "rr-v2-kf", fx["v2_flood_lots"])
        rb = coord.rollback_rule_epoch(target_epoch=1)

        late_mixed = fx["new_model_lots"] + fx["late_flood_lots"]
        first_late = coord.submit_craft_shard("rr-late-mixed", "rr-late-k-mixed", late_mixed)
        coord.submit_craft_shard("rr-late-idle", "rr-late-k-idle", fx["late_idle_lots"])
        weights_late, order_late, retention_late = _board_weight_snapshot(coord)

        # 同幂等键原样重试
        retry_same_key = coord.submit_craft_shard("rr-late-mixed", "rr-late-k-mixed", late_mixed)
        weights_retry1, order_retry1, retention_retry1 = _board_weight_snapshot(coord)

        # 同 shard_id 但换新幂等键重试（模拟重试器重新生成请求键）
        retry_new_key = coord.submit_craft_shard("rr-late-mixed", "rr-late-k-retry-new", late_mixed)
        weights_retry2, order_retry2, retention_retry2 = _board_weight_snapshot(coord)

        new_model = "AJL-NEW-8800"
        checks["rollback_restored_epoch_one"] = rb["target_rule_epoch"] == 1
        checks["late_new_machine_kept_with_evidence"] = (
            new_model in retention_late["retained_models"]
            and any(m["machine_model"] == new_model and m["retained"] and m["evidence_lots"] >= 3
                    and m["tier"] == "NEW_PROVISIONAL"
                    for m in retention_late["machines"])
            and new_model in order_late
        )
        checks["late_flood_quarantined_not_in_board"] = (
            "FLOOD-LATE-PEAK" in retention_late["quarantined_models"]
            and "FLOOD-LATE-PEAK" not in order_late
            and "FLOOD-LATE-PEAK" not in retention_late["retained_models"]
        )
        checks["same_key_retry_keeps_retention_scope"] = (
            retry_same_key["deduplicated"] is True
            and weights_retry1 == weights_late
            and order_retry1 == order_late
            and retention_retry1["digest"] == retention_late["digest"]
        )
        checks["same_shard_retry_new_key_keeps_scope"] = (
            retry_new_key["deduplicated"] is True
            and weights_retry2 == weights_late
            and order_retry2 == order_late
            and retention_retry2["digest"] == retention_late["digest"]
        )

        # 迟到记录采用另一种切分序列重放整条回滚链路，终态必须一致。
        coord2 = TextileSelectionCoordinator(":memory:")
        try:
            coord2.submit_craft_shard("rr2-v1-a", "rr2-v1-ka", base[: len(base) // 2])
            coord2.submit_craft_shard("rr2-v1-b", "rr2-v1-kb", base[len(base) // 2 :])
            coord2.activate_rule_version(
                CraftRuleProfile(rule_epoch=2, yarn_weight=0.50, gsm_weight=0.30, liquor_weight=0.20)
            )
            coord2.submit_craft_shard("rr2-v2-flood", "rr2-v2-kf", fx["v2_flood_lots"])
            coord2.rollback_rule_epoch(target_epoch=1)
            late_chunks = _chunk_records(late_mixed + fx["late_idle_lots"], [2, 3, 5, 1, 7, 4])
            for ci, chunk in enumerate(late_chunks):
                coord2.submit_craft_shard(f"rr2-late-{ci}", f"rr2-late-k-{ci}", chunk)
            weights_alt, order_alt, retention_alt = _board_weight_snapshot(coord2)
            models = set(weights_late) | set(weights_alt)
            late_diff = max(abs(weights_late.get(m, 0.0) - weights_alt.get(m, 0.0)) for m in models)
            checks["late_backfill_arbitrary_cut_parity"] = (
                late_diff <= 1e-9
                and order_alt == order_late
                and retention_alt["digest"] == retention_late["digest"]
                and set(retention_alt["retained_models"]) == set(retention_late["retained_models"])
            )
            details["late_cut_max_weight_diff"] = late_diff
            details["late_reference_ranking"] = order_late
            details["late_alt_ranking"] = order_alt
            details["late_retention"] = retention_late
            details["first_late_digest"] = first_late["reduction_digest"]
        finally:
            coord2.close()
    finally:
        coord.close()

    return {
        "command": "retention-replay",
        "all_passed": all(checks.values()),
        "checks": checks,
        "details": details,
    }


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

    p_retention = sub.add_parser(
        "retention-replay",
        help="回放超高纱支克重/空锭洪峰、回滚补录、新机凭据与同片重试不变性",
    )
    p_retention.set_defaults(func="retention-replay")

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

    if args.subcommand == "retention-replay":
        print(json.dumps(run_retention_replay_command(), ensure_ascii=False, indent=2))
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
