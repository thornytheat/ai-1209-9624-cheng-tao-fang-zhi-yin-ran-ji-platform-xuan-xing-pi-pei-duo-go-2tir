"""Tests for mill_order_wal: SQLite WAL, optimistic lock, idempotency, retraction, and rollback."""

from pathlib import Path
import tempfile
import unittest

from textile_loom_select.coordinator import TextileSelectionCoordinator
from textile_loom_select.dye_vat_ingest import CraftLotRecord
from textile_loom_select.mill_order_wal import (
    CraftRuleProfile,
    IdempotencyConflictError,
    MillOrderWalLedger,
    OptimisticLockConflictError,
)


def _lot(oid, model="AJL-9100-AirJet", stage="WEAVING", epoch=1, score=0.9, seq=1):
    return CraftLotRecord(
        order_id=oid,
        craft_stage=stage,
        machine_model=model,
        vat_id=f"V-{seq}",
        yarn_count_ne=40.0,
        fabric_gsm=200.0,
        liquor_ratio=0.0 if stage == "WEAVING" else 8.0,
        warp_tension_cn=39.0,
        raw_match_score=score,
        spindle_active=True,
        rule_epoch=epoch,
        dispatch_seq=seq,
        cut_ts=1710000000 + seq * 10,
    )


class TestMillOrderWal(unittest.TestCase):
    def test_sqlite_wal_mode_enabled_on_disk_database(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "mill.sqlite"
            ledger = MillOrderWalLedger(db_file)
            try:
                state = ledger.get_ledger_state()
                self.assertEqual(state.journal_mode, "wal")
                self.assertEqual(state.lock_rev, 1)
                self.assertEqual(state.active_rule_epoch, 1)
            finally:
                ledger.close()

    def test_optimistic_lock_conflict_rejects_stale_writer(self):
        ledger = MillOrderWalLedger(":memory:")
        try:
            rev0 = ledger.get_ledger_state().lock_rev
            rec1 = [_lot("ORD-1", seq=1)]
            rec2 = [_lot("ORD-2", seq=2)]

            receipt = ledger.commit_order_shard("s1", "k1", rec1, expected_lock_rev=rev0)
            self.assertEqual(receipt.lock_rev, rev0 + 1)

            with self.assertRaises(OptimisticLockConflictError):
                ledger.commit_order_shard("s2", "k2", rec2, expected_lock_rev=rev0)
            self.assertEqual(ledger.get_ledger_state().active_shard_count, 1)
        finally:
            ledger.close()

    def test_idempotency_key_deduplicates_exact_replay_and_rejects_tamper(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            rec = [_lot("ORD-1", score=1.1, seq=1)]
            first = coord.submit_craft_shard("s1", "idem-1", rec)
            w_after_first = first["ranking"][0]["accumulated_weight"]

            replay = coord.submit_craft_shard("s1", "idem-1", rec)
            self.assertTrue(replay["deduplicated"])
            self.assertEqual(replay["ranking"][0]["accumulated_weight"], w_after_first)

            tampered = [_lot("ORD-1", score=2.5, seq=1)]
            with self.assertRaises(IdempotencyConflictError):
                coord.submit_craft_shard("s1", "idem-1", tampered)
        finally:
            coord.close()

    def test_order_retraction_removes_order_contribution_and_recomputes(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            coord.submit_craft_shard("s1", "k1", [_lot("ORD-A", model="AJL-9100-AirJet", score=1.5, seq=1)])
            coord.submit_craft_shard("s2", "k2", [_lot("ORD-B", model="HTD-600-Overflow", stage="DYEING", score=0.8, seq=2)])

            ret = coord.retract_craft_order("ORD-A")
            self.assertEqual(ret["retracted_shards"], 1)
            models = [r["machine_model"] for r in ret["ranking"]]
            self.assertEqual(models, ["HTD-600-Overflow"])
        finally:
            coord.close()

    def test_rule_rollback_isolates_higher_epoch_shards_and_accumulated_weights(self):
        coord = TextileSelectionCoordinator(":memory:")
        try:
            coord.submit_craft_shard("s-v1", "k-v1", [_lot("ORD-V1", model="AJL-9100-AirJet", epoch=1, score=1.2, seq=1)])
            v1_board = coord.status()["top_machines"]

            coord.activate_rule_version(CraftRuleProfile(rule_epoch=2, yarn_weight=0.6, gsm_weight=0.25, liquor_weight=0.15))
            coord.submit_craft_shard("s-v2", "k-v2", [_lot("ORD-V2", model="HTD-1200-JetVat", stage="DYEING", epoch=2, score=4.0, seq=2)])

            rb = coord.rollback_rule_epoch(target_epoch=1)
            self.assertEqual(rb["target_rule_epoch"], 1)
            self.assertEqual(rb["rolled_back_shards"], 1)
            self.assertEqual(rb["ranking"], v1_board)
            self.assertEqual(coord.gate.active_rule_epoch, 1)
            self.assertEqual(coord.accumulator.active_rule_epoch, 1)
        finally:
            coord.close()

    def test_persistence_across_coordinator_restart_on_sqlite_wal(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            db_file = Path(tmpdir) / "persist.sqlite"
            c1 = TextileSelectionCoordinator(db_path=db_file)
            c1.submit_craft_shard("s1", "k1", [_lot("ORD-P1", seq=1)])
            c1.close()

            c2 = TextileSelectionCoordinator(db_path=db_file)
            try:
                st = c2.status()
                self.assertEqual(st["active_shard_count"], 1)
                self.assertEqual(len(st["top_machines"]), 1)
                self.assertEqual(st["top_machines"][0]["machine_model"], "AJL-9100-AirJet")
            finally:
                c2.close()


if __name__ == "__main__":
    unittest.main()
