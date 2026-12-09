"""Tests for warp_outlier_gate: tension MAD damping, idle passthrough, and epoch fencing."""

import unittest

from textile_loom_select.dye_vat_ingest import CraftLotRecord, DyeVatIngestor
from textile_loom_select.idle_spindle_mask import SpindleMaskScaler
from textile_loom_select.warp_outlier_gate import (
    StaleRuleEpochError,
    WarpGateConfig,
    WarpOutlierGate,
)


def _scaled_features(tensions, epoch=1, actives=None):
    actives = actives or [True] * len(tensions)
    records = [
        CraftLotRecord(
            order_id=f"ORD-{i}",
            craft_stage="WEAVING",
            machine_model="AJL-9100-AirJet",
            vat_id=f"V-{i}",
            yarn_count_ne=40.0,
            fabric_gsm=200.0 + i,
            liquor_ratio=0.0,
            warp_tension_cn=t,
            raw_match_score=1.0,
            spindle_active=act,
            rule_epoch=epoch,
            dispatch_seq=i + 1,
            cut_ts=1710000000 + i * 10,
        )
        for i, (t, act) in enumerate(zip(tensions, actives))
    ]
    ingestor = DyeVatIngestor()
    scaler = SpindleMaskScaler()
    sl = ingestor.ingest_batch(records)
    snap = scaler.fit_snapshot([sl])
    return scaler.transform_batch([sl], snap)


class TestWarpOutlierGate(unittest.TestCase):
    def test_extreme_warp_tension_spike_is_damped_toward_floor(self):
        feats = _scaled_features([40.0, 41.0, 39.5, 40.5, 40.2, 260.0])
        gate = WarpOutlierGate(WarpGateConfig(active_rule_epoch=1, tension_mad_threshold=3.5, outlier_damping_floor=0.15))
        gated, audit = gate.gate_features(feats)

        self.assertEqual(audit.damped_count, 1)
        self.assertFalse(gated[0].outlier_flagged)
        self.assertEqual(gated[0].damping_factor, 1.0)
        self.assertTrue(gated[-1].outlier_flagged)
        self.assertLess(gated[-1].damping_factor, 0.5)
        self.assertGreaterEqual(gated[-1].damping_factor, 0.15)

    def test_idle_spindles_do_not_corrupt_tension_median_or_mad(self):
        clean_feats = _scaled_features([40.0, 41.0, 39.0, 40.5])
        mixed_feats = _scaled_features(
            [40.0, 41.0, 39.0, 40.5, 9999.0, 8888.0],
            actives=[True, True, True, True, False, False],
        )
        gate = WarpOutlierGate()
        b_clean = gate.fit_baseline(clean_feats)
        b_mixed = gate.fit_baseline(mixed_feats)

        self.assertEqual(b_clean.active_sample_count, b_mixed.active_sample_count)
        self.assertEqual(b_clean.median_tension_cn, b_mixed.median_tension_cn)
        self.assertEqual(b_clean.mad_tension_cn, b_mixed.mad_tension_cn)

    def test_stale_rule_epoch_raises_under_strict_fence(self):
        feats = _scaled_features([40.0, 41.0, 39.0], epoch=1)
        gate = WarpOutlierGate(WarpGateConfig(active_rule_epoch=2, strict_epoch_fence=True))
        with self.assertRaises(StaleRuleEpochError):
            gate.gate_features(feats)

    def test_non_strict_fence_isolates_stale_epoch_with_zero_weight(self):
        feats_v1 = _scaled_features([40.0, 41.0, 39.0], epoch=1)
        feats_v2 = _scaled_features([40.0, 41.0, 39.0], epoch=2)
        gate = WarpOutlierGate(WarpGateConfig(active_rule_epoch=2, strict_epoch_fence=False))
        gated, audit = gate.gate_features(feats_v1 + feats_v2)

        self.assertEqual(audit.stale_fenced_count, 3)
        self.assertEqual(audit.active_passed, 3)
        for item in gated[:3]:
            self.assertTrue(item.stale_fenced)
            self.assertEqual(item.effective_weight, 0.0)
            self.assertEqual(item.gated_score, 0.0)

    def test_switch_rule_epoch_updates_fence_target(self):
        feats_v2 = _scaled_features([40.0, 41.0, 39.0], epoch=2)
        gate = WarpOutlierGate(WarpGateConfig(active_rule_epoch=1, strict_epoch_fence=True))
        with self.assertRaises(StaleRuleEpochError):
            gate.gate_features(feats_v2)

        gate.switch_rule_epoch(2)
        gated, audit = gate.gate_features(feats_v2)
        self.assertEqual(audit.rule_epoch, 2)
        self.assertEqual(audit.active_passed, 3)
        self.assertTrue(all(g.is_active for g in gated))

    def test_constant_normal_tension_mad_zero_still_catches_huge_spike(self):
        feats = _scaled_features([40.0, 40.0, 40.0, 40.0, 140.0])
        gate = WarpOutlierGate()
        gated, audit = gate.gate_features(feats)
        self.assertEqual(audit.damped_count, 1)
        self.assertTrue(gated[-1].outlier_flagged)
        self.assertLess(gated[-1].damping_factor, 1.0)


if __name__ == "__main__":
    unittest.main()
