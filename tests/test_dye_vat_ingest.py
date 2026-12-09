"""Tests for dye_vat_ingest: craft slicing, idle spindle masking, and horizon guard."""

import unittest

from textile_loom_select.dye_vat_ingest import (
    CraftIngestError,
    CraftLotRecord,
    DyeVatIngestor,
    FutureHorizonLeakageError,
    IngestPolicy,
    SlotMaskReason,
)


def _sample_record(**overrides):
    base = {
        "order_id": "ORD-201",
        "craft_stage": "DYEING",
        "machine_model": "HTD-600-Overflow",
        "vat_id": "VAT-01",
        "yarn_count_ne": 40.0,
        "fabric_gsm": 210.0,
        "liquor_ratio": 8.0,
        "warp_tension_cn": 28.0,
        "raw_match_score": 0.85,
        "spindle_active": True,
        "rule_epoch": 1,
        "dispatch_seq": 1,
        "cut_ts": 1710000100,
    }
    base.update(overrides)
    return CraftLotRecord(**base)


class TestDyeVatIngest(unittest.TestCase):
    def test_active_record_preserves_sanitized_values(self):
        ingestor = DyeVatIngestor(IngestPolicy(eval_horizon_ts=1750000000))
        lot = ingestor.evaluate_record(_sample_record())
        self.assertTrue(lot.is_active)
        self.assertEqual(lot.mask_reason, SlotMaskReason.ACTIVE)
        self.assertEqual(lot.effective_weight, 1.0)
        self.assertEqual(lot.sanitized_gsm, 210.0)

    def test_idle_spindle_zeroes_all_numeric_contributions(self):
        ingestor = DyeVatIngestor()
        lot = ingestor.evaluate_record(
            _sample_record(spindle_active=False, raw_match_score=999.0, yarn_count_ne=60.0)
        )
        self.assertFalse(lot.is_active)
        self.assertEqual(lot.mask_reason, SlotMaskReason.IDLE_SPINDLE)
        self.assertEqual(lot.effective_weight, 0.0)
        self.assertEqual(lot.sanitized_match_score, 0.0)
        self.assertEqual(lot.sanitized_yarn_ne, 0.0)

    def test_sentinel_and_non_finite_readings_are_masked(self):
        ingestor = DyeVatIngestor()
        nan_lot = ingestor.evaluate_record(_sample_record(fabric_gsm=float("nan")))
        sentinel_lot = ingestor.evaluate_record(_sample_record(yarn_count_ne=-999.0))
        zero_liquor_dye = ingestor.evaluate_record(_sample_record(craft_stage="DYEING", liquor_ratio=0.0))

        self.assertEqual(nan_lot.mask_reason, SlotMaskReason.NON_FINITE)
        self.assertEqual(nan_lot.effective_weight, 0.0)
        self.assertEqual(sentinel_lot.mask_reason, SlotMaskReason.SENTINEL_VALUE)
        self.assertEqual(sentinel_lot.effective_weight, 0.0)
        self.assertEqual(zero_liquor_dye.mask_reason, SlotMaskReason.SENTINEL_VALUE)

    def test_future_horizon_records_are_dropped_or_rejected(self):
        cur = _sample_record(order_id="ORD-NOW", cut_ts=1710000000)
        future = _sample_record(order_id="ORD-FUTURE", cut_ts=1850000000)

        lenient = DyeVatIngestor(IngestPolicy(eval_horizon_ts=1750000000, strict_horizon=False))
        sliced = lenient.ingest_batch([cur, future], slice_id="h-check")
        self.assertEqual(sliced.active_count, 1)
        self.assertEqual(sliced.future_rejected_count, 1)
        self.assertEqual(sliced.future_rejected_orders, ("ORD-FUTURE",))
        self.assertEqual(len(sliced.lots), 1)

        strict = DyeVatIngestor(IngestPolicy(eval_horizon_ts=1750000000, strict_horizon=True))
        with self.assertRaises(FutureHorizonLeakageError):
            strict.evaluate_record(future)

    def test_irregular_micro_batch_slicing_and_shard_partitioning(self):
        ingestor = DyeVatIngestor()
        records = [_sample_record(order_id=f"ORD-{i}", dispatch_seq=i) for i in range(1, 11)]
        micro = ingestor.slice_into_micro_batches(records, batch_sizes=[2, 5, 3])
        self.assertEqual([len(s.lots) for s in micro], [2, 5, 3])

        shards = ingestor.partition_by_craft_shard(records, num_shards=3)
        self.assertEqual(len(shards), 3)
        self.assertEqual(sum(s.active_count for s in shards), 10)

    def test_invalid_stage_or_missing_fields_raise_ingest_error(self):
        ingestor = DyeVatIngestor()
        with self.assertRaises(CraftIngestError):
            ingestor.validate_record({"order_id": "ORD-X", "craft_stage": "SPINNING"})
        with self.assertRaises(CraftIngestError):
            ingestor.validate_record({"order_id": "ORD-X"})


if __name__ == "__main__":
    unittest.main()
