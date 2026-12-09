"""Tests for retention_guard and the ledger-anchored cut / rollback / retry invariants.

These tests encode the operational guarantees from the task brief:

* 超高纱支克重/空锭洪峰被识别为整批偏差并隔离，正常机台名次不随批次切法跳动；
* 单条污染只做记录级阻尼，不代替整批偏差，也不连带清除同批真实新机；
* 少样本但读数连贯、物理可行的新机型凭凭据保留；
* 任意切分下协调器榜单与全量台账重建结果逐权重一致；
* 回滚后迟到补录、同片同键/异键重试都不改变有效留用范围。
"""

import json
import tempfile
import time
import unittest
from pathlib import Path

from textile_loom_select.cli import run_retention_replay_command
from textile_loom_select.coordinator import TextileSelectionCoordinator
from textile_loom_select.dye_vat_ingest import DyeVatIngestor
from textile_loom_select.dye_vat_ingest.contracts import CraftLotRecord
from textile_loom_select.http_api import TextileHttpDispatcher
from textile_loom_select.mill_order_wal.contracts import CraftRuleProfile
from textile_loom_select.retention_guard import (
    BatchDeviationClass,
    LotScreenClass,
    MachineRetentionTier,
    RetentionAction,
    RetentionConfig,
    RetentionGuard,
    RetentionReport,
    build_retention_fixture,
)
from textile_loom_select.vat_cancel_probe.service import generate_synthetic_craft_lots

CATALOG = (
    "AJL-9100-AirJet",
    "AJL-7200-Dobby",
    "HTD-600-Overflow",
    "HTD-1200-JetVat",
)


def _screen_records(records, known_models=CATALOG, config=None):
    ingestor = DyeVatIngestor()
    sliced = ingestor.ingest_batch(records, slice_id="test-screen")
    guard = RetentionGuard(config or RetentionConfig(known_models=tuple(known_models)))
    return guard, sliced, guard.screen(sliced.lots)


def _board_map(coord, epoch=1):
    board = coord.accumulator.get_board(epoch)
    return {e.machine_model: e.accumulated_weight for e in board.entries}, [
        e.machine_model for e in board.entries
    ]


class TestRetentionGuardUnit(unittest.TestCase):
    def test_flood_peak_batch_is_declared_deviation_and_quarantined(self):
        fx = build_retention_fixture()
        records = fx["base_lots"] + fx["flood_lots"]
        guard, sliced, report = _screen_records(records)

        flood_batch = next(b for b in report.batches if b.batch_id == "ORD-FLOOD-PEAK")
        self.assertEqual(
            flood_batch.deviation_class, BatchDeviationClass.BATCH_DEVIATION.value
        )
        self.assertEqual(flood_batch.hard_extreme_count, 40)
        self.assertEqual(flood_batch.quarantined_count, 40)
        self.assertEqual(report.quarantined_lot_count, 40)
        self.assertIn("FLOOD-ULTRA-PEAK", report.quarantined_models)
        self.assertNotIn("FLOOD-ULTRA-PEAK", report.retained_models)

        flood_decisions = [
            d for d in report.lot_decisions if d.order_id == "ORD-FLOOD-PEAK"
        ]
        self.assertEqual(len(flood_decisions), 40)
        self.assertTrue(
            all(d.action == RetentionAction.QUARANTINE.value for d in flood_decisions)
        )
        screened = guard.apply_screening(sliced.lots, report)
        self.assertTrue(all(not lot.is_active for lot in screened if lot.record.order_id == "ORD-FLOOD-PEAK"))
        # 正常目录机型全部保留且凭据计数完整
        for model in CATALOG:
            decision = report.machine_map()[model]
            self.assertTrue(decision.retained, model)
            self.assertEqual(decision.tier, MachineRetentionTier.CATALOG.value)

    def test_empty_spindle_flood_is_masked_without_other_effects(self):
        fx = build_retention_fixture()
        _, _, report = _screen_records(fx["idle_flood_lots"])
        self.assertEqual(report.active_lots, 0)
        self.assertEqual(report.inactive_lots, 30)
        self.assertEqual(report.retained_models, ())
        self.assertTrue(
            all(
                d.screen_class == LotScreenClass.IDLE_MASKED.value
                and d.action == RetentionAction.NONE.value
                for d in report.lot_decisions
            )
        )

    def test_few_sample_coherent_new_machine_is_retained_on_evidence(self):
        fx = build_retention_fixture()
        records = fx["base_lots"] + fx["new_model_lots"]
        _, _, report = _screen_records(records)
        new = report.machine_map()["AJL-NEW-8800"]
        self.assertTrue(new.retained)
        self.assertEqual(new.tier, MachineRetentionTier.NEW_PROVISIONAL.value)
        self.assertEqual(new.evidence_lots, 3)
        self.assertEqual(new.quarantined_lots, 0)
        self.assertIn("AJL-NEW-8800", report.new_models_retained)
        self.assertLess(new.relative_spread, 0.2)

    def test_single_contaminant_is_damped_not_treated_as_whole_batch_deviation(self):
        fx = build_retention_fixture()
        # 12 条正常记录同属一个业务工单批次
        base = [
            CraftLotRecord(**{**rec.to_dict(), "order_id": "ORD-NORMAL-BATCH"})
            for rec in fx["base_lots"][:12]
        ]
        # 同一正常工单内混入一条超高克重污染记录
        flood0 = fx["flood_lots"][0]
        contaminant = CraftLotRecord(
            **{
                **flood0.to_dict(),
                "order_id": "ORD-NORMAL-BATCH",
                "machine_model": "AJL-9100-AirJet",
                "dispatch_seq": 9001,
                "fabric_gsm": 88888.0,
                "yarn_count_ne": 40.0,
            }
        )
        records = base + [contaminant]
        guard, sliced, report = _screen_records(records)

        batch = next(b for b in report.batches if b.batch_id == "ORD-NORMAL-BATCH")
        self.assertEqual(
            batch.deviation_class, BatchDeviationClass.SINGLE_CONTAMINATION.value
        )
        self.assertEqual(batch.active_count, 13)
        self.assertEqual(batch.hard_extreme_count, 1)
        self.assertEqual(batch.quarantined_count, 0)

        cont_decision = report.decision_for_key(contaminant.canonical_key())
        self.assertEqual(cont_decision.action, RetentionAction.DAMP.value)
        self.assertGreater(cont_decision.retention_factor, 0.0)
        self.assertLess(cont_decision.retention_factor, 1.0)

        screened = guard.apply_screening(sliced.lots, report)
        screened_cont = next(
            lot for lot in screened if lot.record.canonical_key() == contaminant.canonical_key()
        )
        self.assertTrue(screened_cont.is_active)
        self.assertLess(screened_cont.effective_weight, 1.0)
        # winsorize 后极值不再进入校准的原始尺度
        self.assertLessEqual(screened_cont.sanitized_gsm, 20000.0)

        machine = report.machine_map()["AJL-9100-AirJet"]
        self.assertTrue(machine.retained)
        self.assertEqual(machine.damped_lots, 1)
        # 同批次正常记录全部保留
        normal_decisions = [
            d for d in report.lot_decisions
            if d.order_id == "ORD-NORMAL-BATCH" and d.canonical_key != contaminant.canonical_key()
        ]
        self.assertEqual(len(normal_decisions), 12)
        self.assertTrue(all(d.action == RetentionAction.KEEP.value for d in normal_decisions))

    def test_report_digest_is_order_independent(self):
        fx = build_retention_fixture()
        records = fx["base_lots"] + fx["flood_lots"] + fx["new_model_lots"]
        _, _, report_a = _screen_records(records)
        _, _, report_b = _screen_records(list(reversed(records)))
        self.assertEqual(report_a.digest, report_b.digest)
        map_a = {d.canonical_key: d for d in report_a.lot_decisions}
        map_b = {d.canonical_key: d for d in report_b.lot_decisions}
        self.assertEqual(set(map_a), set(map_b))
        for key, da in map_a.items():
            db = map_b[key]
            self.assertEqual((da.action, da.retention_factor, da.screen_class),
                             (db.action, db.retention_factor, db.screen_class))

    def test_empty_and_invalid_config(self):
        empty = RetentionReport.empty()
        self.assertEqual(empty.retained_models, ())
        with self.assertRaises(Exception):
            RetentionConfig(robust_z_soft=20.0, robust_z_hard=10.0)
        guard = RetentionGuard()
        with self.assertRaises(Exception):
            guard.screen([], rule_epoch=0)


class TestCoordinatorCutAndRecoveryInvariants(unittest.TestCase):
    def test_retention_replay_cli_reports_all_invariants_passing(self):
        result = run_retention_replay_command()
        self.assertTrue(result["all_passed"], msg=json.dumps(result["checks"], ensure_ascii=False))
        for name, passed in result["checks"].items():
            self.assertTrue(passed, msg=name)

    def test_arbitrary_cuts_yield_identical_board_and_retention_digest(self):
        fx = build_retention_fixture()
        records = fx["base_lots"] + fx["flood_lots"] + fx["idle_flood_lots"]

        def run(mode_chunks):
            coord = TextileSelectionCoordinator(":memory:")
            try:
                for idx, chunk in enumerate(mode_chunks):
                    coord.submit_craft_shard(f"cut-s-{idx}", f"cut-k-{idx}", chunk)
                weights, order = _board_map(coord)
                summary = coord._retention_summary()
                return weights, order, summary["digest"], summary["retained_models"]
            finally:
                coord.close()

        reference = run([records])
        irregular = []
        cursor = 0
        sizes = [2, 7, 1, 13, 5, 11, 3, 17, 9]
        i = 0
        while cursor < len(records):
            size = sizes[i % len(sizes)]
            irregular.append(records[cursor : cursor + size])
            cursor += size
            i += 1

        by_order: dict[str, list] = {}
        for rec in records:
            by_order.setdefault(rec.order_id, []).append(rec)

        for label, chunks in (("irregular", irregular), ("by_order", list(by_order.values()))):
            weights, order, digest, retained = run(chunks)
            self.assertEqual(order, reference[1], msg=label)
            self.assertEqual(digest, reference[2], msg=label)
            self.assertEqual(retained, reference[3], msg=label)
            for model, weight in reference[0].items():
                self.assertAlmostEqual(weights[model], weight, places=12, msg=label)

    def test_rollback_late_backfill_and_retry_lock_retention_scope(self):
        fx = build_retention_fixture()
        coord = TextileSelectionCoordinator(":memory:")
        try:
            base = fx["base_lots"]
            coord.submit_craft_shard("t-v1-a", "t-v1-ka", base[:12])
            coord.submit_craft_shard("t-v1-b", "t-v1-kb", base[12:])
            coord.activate_rule_version(
                CraftRuleProfile(rule_epoch=2, yarn_weight=0.5, gsm_weight=0.3, liquor_weight=0.2)
            )
            coord.submit_craft_shard("t-v2-flood", "t-v2-kf", fx["v2_flood_lots"])
            rollback = coord.rollback_rule_epoch(target_epoch=1)
            self.assertEqual(rollback["rolled_back_shards"], 1)

            late_mixed = fx["new_model_lots"] + fx["late_flood_lots"]
            coord.submit_craft_shard("t-late-mixed", "t-late-k-mixed", late_mixed)
            coord.submit_craft_shard("t-late-idle", "t-late-k-idle", fx["late_idle_lots"])

            weights_before, order_before = _board_map(coord)
            retention_before = coord._retention_summary()
            self.assertIn("AJL-NEW-8800", order_before)
            self.assertIn("AJL-NEW-8800", retention_before["retained_models"])
            self.assertIn("FLOOD-LATE-PEAK", retention_before["quarantined_models"])
            self.assertNotIn("FLOOD-LATE-PEAK", order_before)

            # 同幂等键重试
            replay_same = coord.submit_craft_shard(
                "t-late-mixed", "t-late-k-mixed", late_mixed
            )
            self.assertTrue(replay_same["deduplicated"])
            weights_retry, order_retry = _board_map(coord)
            self.assertEqual(weights_retry, weights_before)
            self.assertEqual(order_retry, order_before)

            # 同 shard_id 换新幂等键重试：账本按分片身份去重
            replay_new_key = coord.submit_craft_shard(
                "t-late-mixed", "t-late-k-retry", late_mixed
            )
            self.assertTrue(replay_new_key["deduplicated"])
            weights_retry2, order_retry2 = _board_map(coord)
            self.assertEqual(weights_retry2, weights_before)
            self.assertEqual(order_retry2, order_before)
            self.assertEqual(coord.ledger.get_ledger_state().active_shard_count, 4)
        finally:
            coord.close()

    def test_new_machine_survives_inside_same_deviant_order_as_flood(self):
        """新机的连贯样本与洪峰记录同属一个工单/同片混装时，不得遭连带误判。"""
        fx = build_retention_fixture()
        new_mixed = [
            CraftLotRecord(
                **{**r.to_dict(), "order_id": "ORD-MIXED-COLLATERAL", "dispatch_seq": 700 + k}
            )
            for k, r in enumerate(fx["new_model_lots"])
        ]
        flood_mixed = [
            CraftLotRecord(
                **{**r.to_dict(), "order_id": "ORD-MIXED-COLLATERAL", "dispatch_seq": 720 + i}
            )
            for i, r in enumerate(fx["late_flood_lots"])
        ]
        records = fx["base_lots"] + new_mixed + flood_mixed

        coord = TextileSelectionCoordinator(":memory:")
        try:
            res = coord.submit_craft_shard("mixed-s1", "mixed-k1", records)
            retention = res["retention"]
            mixed_batch = next(
                b for b in retention["batches"] if b["batch_id"] == "ORD-MIXED-COLLATERAL"
            )
            self.assertEqual(mixed_batch["deviation_class"], BatchDeviationClass.BATCH_DEVIATION.value)
            machine_map = {m["machine_model"]: m for m in retention["machines"]}
            new_decision = machine_map["AJL-NEW-8800"]
            self.assertTrue(new_decision["retained"])
            self.assertEqual(new_decision["tier"], MachineRetentionTier.NEW_PROVISIONAL.value)
            self.assertEqual(new_decision["evidence_lots"], 3)
            self.assertEqual(new_decision["quarantined_lots"], 0)
            flood_decision = machine_map["FLOOD-LATE-PEAK"]
            self.assertFalse(flood_decision["retained"])
            self.assertEqual(flood_decision["quarantined_lots"], 20)
            self.assertIn("AJL-NEW-8800", [e["machine_model"] for e in res["ranking"]])
        finally:
            coord.close()

        # 同一台账任意切分后终态逐权重/摘要一致
        chunks: list[list] = []
        cursor = 0
        sizes = [3, 1, 7, 2, 5, 11]
        while cursor < len(records):
            size = sizes[len(chunks) % len(sizes)]
            chunks.append(records[cursor : cursor + size])
            cursor += size
        c1 = TextileSelectionCoordinator(":memory:")
        c2 = TextileSelectionCoordinator(":memory:")
        try:
            c1.submit_craft_shard("mix-ref", "mix-ref-k", records)
            for i, chunk in enumerate(chunks):
                c2.submit_craft_shard(f"mix-cut-{i}", f"mix-cut-k-{i}", chunk)
            w1, o1 = _board_map(c1)
            w2, o2 = _board_map(c2)
            self.assertEqual(o1, o2)
            self.assertEqual(w1, w2)
            self.assertEqual(
                c1._retention_summary()["digest"], c2._retention_summary()["digest"]
            )
        finally:
            c1.close()
            c2.close()

    def test_disk_persistence_rebuilds_same_retention_scope_after_restart(self):
        fx = build_retention_fixture()
        records = fx["base_lots"] + fx["flood_lots"]
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "retention.sqlite"
            c1 = TextileSelectionCoordinator(db_path=db_file)
            try:
                c1.submit_craft_shard("disk-s1", "disk-k1", records[:40])
                c1.submit_craft_shard("disk-s2", "disk-k2", records[40:])
                w1, order1 = _board_map(c1)
                summary1 = c1._retention_summary()
            finally:
                c1.close()

            c2 = TextileSelectionCoordinator(db_path=db_file)
            try:
                w2, order2 = _board_map(c2)
                summary2 = c2._retention_summary()
                self.assertEqual(order2, order1)
                self.assertEqual(summary2["digest"], summary1["digest"])
                for model, weight in w1.items():
                    self.assertAlmostEqual(w2[model], weight, places=12)
                self.assertIn("FLOOD-ULTRA-PEAK", summary2["quarantined_models"])
                self.assertEqual(set(CATALOG), set(summary2["retained_models"]))
            finally:
                c2.close()


class TestRetentionHttpSurface(unittest.TestCase):
    def test_retention_evaluate_and_summary_routes(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            dispatcher = TextileHttpDispatcher(coord)
            fx = build_retention_fixture()
            body = json.dumps(
                {"records": [r.to_dict() for r in fx["base_lots"] + fx["new_model_lots"] + fx["flood_lots"][:10]]}
            ).encode("utf-8")
            code, payload = dispatcher.dispatch("POST", "/api/v1/retention/evaluate", body)
            self.assertEqual(code, 200, msg=payload)
            self.assertIn("retention", payload)
            self.assertTrue(payload["retention"]["retained_model_count"] >= 4)
            self.assertIn("AJL-NEW-8800", payload["retention"]["new_models_retained"])
            self.assertIn("FLOOD-ULTRA-PEAK", payload["retention"]["quarantined_models"])

            submit_body = json.dumps(
                {"shard_id": "http-ret-s1", "idempotency_key": "http-ret-k1",
                 "records": [r.to_dict() for r in fx["base_lots"]]}
            ).encode("utf-8")
            code, _ = dispatcher.dispatch("POST", "/api/v1/ingest-reduce", submit_body)
            self.assertEqual(code, 200)
            code, summary = dispatcher.dispatch("GET", "/api/v1/retention/summary", b"")
            self.assertEqual(code, 200)
            self.assertEqual(set(summary["retention"]["retained_models"]), set(CATALOG))

            code, bad = dispatcher.dispatch(
                "POST", "/api/v1/retention/evaluate", json.dumps({"records": {}}).encode()
            )
            self.assertEqual(code, 400)
        finally:
            coord.close()


class TestRetentionScale(unittest.TestCase):
    def test_screen_handles_large_flood_without_linearity_regression(self):
        clean = generate_synthetic_craft_lots(1200, rule_epoch=1)
        fx = build_retention_fixture()
        records = list(clean) + fx["flood_lots"] + fx["idle_flood_lots"]
        guard = RetentionGuard(RetentionConfig(known_models=CATALOG))
        ingestor = DyeVatIngestor()
        sliced = ingestor.ingest_batch(records, slice_id="scale")
        t0 = time.perf_counter()
        report = guard.screen(sliced.lots)
        screened = guard.apply_screening(sliced.lots, report)
        elapsed = time.perf_counter() - t0
        self.assertEqual(len(screened), len(sliced.lots))
        self.assertEqual(report.quarantined_lot_count, 40)
        self.assertLess(elapsed, 5.0, msg=f"screen took {elapsed:.3f}s for {len(records)} records")


if __name__ == "__main__":
    unittest.main()
