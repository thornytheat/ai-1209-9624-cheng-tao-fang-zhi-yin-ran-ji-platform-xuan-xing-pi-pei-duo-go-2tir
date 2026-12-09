"""Tests for vat_cancel_probe: multi-craft parity, retraction parity, and tracemalloc O(N) probe."""

import unittest

from textile_loom_select.dye_vat_ingest import CraftLotRecord
from textile_loom_select.vat_cancel_probe import ProbeError, VatCancellationProbe
from textile_loom_select.vat_cancel_probe.service import generate_synthetic_craft_lots


class TestVatCancelProbe(unittest.TestCase):
    def test_parity_suite_passes_across_single_micro_shuffle_and_shards(self):
        lots = generate_synthetic_craft_lots(24, rule_epoch=1)
        probe = VatCancellationProbe()
        report = probe.run_parity_suite(lots, tolerance=1e-12)

        self.assertTrue(report.all_passed)
        self.assertLessEqual(report.max_overall_diff, 1e-12)
        self.assertEqual(len(report.cases), 4)
        for case in report.cases:
            self.assertTrue(case.passed)
            self.assertEqual(case.digest, report.reference_digest)

    def test_parity_suite_holds_under_large_gsm_offset_and_idle_spindles(self):
        base_lots = generate_synthetic_craft_lots(16, rule_epoch=1)
        offset_lots = [
            CraftLotRecord(
                **{
                    **r.to_dict(),
                    "fabric_gsm": 1e9 + (i * 0.17),
                    "spindle_active": (i % 4 != 0),
                }
            )
            for i, r in enumerate(base_lots)
        ]
        probe = VatCancellationProbe()
        report = probe.run_parity_suite(offset_lots, tolerance=1e-10)
        self.assertTrue(report.all_passed)

    def test_retraction_parity_matches_fresh_run_excluding_cancelled_order(self):
        lots = generate_synthetic_craft_lots(20, rule_epoch=1)
        probe = VatCancellationProbe()
        res = probe.verify_retraction_parity(lots, cancel_order_id="ORD-1002", tolerance=1e-12)

        self.assertTrue(res.passed)
        self.assertEqual(res.retracted_digest, res.fresh_digest)
        self.assertLessEqual(res.max_weight_diff, 1e-12)

    def test_memory_probe_reports_bounded_linear_peak_memory(self):
        probe = VatCancellationProbe()
        bench_small = probe.run_memory_probe(item_count=120)
        bench_large = probe.run_memory_probe(item_count=360)

        self.assertTrue(bench_small.linear_memory_ok)
        self.assertTrue(bench_large.linear_memory_ok)
        self.assertGreater(bench_large.throughput_items_per_sec, 0.0)
        self.assertNotEqual(bench_large.top_machine_model, "NONE")

    def test_synthetic_generator_creates_weaving_dyeing_and_idle_mix(self):
        lots = generate_synthetic_craft_lots(22, rule_epoch=1)
        stages = {r.craft_stage for r in lots}
        active_flags = {r.spindle_active for r in lots}
        self.assertEqual(stages, {"WEAVING", "DYEING"})
        self.assertEqual(active_flags, {True, False})

    def test_probe_rejects_empty_or_non_positive_inputs(self):
        probe = VatCancellationProbe()
        with self.assertRaises(ProbeError):
            probe.run_parity_suite([])
        with self.assertRaises(ProbeError):
            probe.run_memory_probe(item_count=0)


if __name__ == "__main__":
    unittest.main()
