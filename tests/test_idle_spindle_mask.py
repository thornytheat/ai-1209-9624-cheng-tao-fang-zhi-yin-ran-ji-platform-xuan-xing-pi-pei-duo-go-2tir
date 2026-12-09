"""Tests for idle_spindle_mask: large-offset cancellation, zero-variance, and idle masking."""

import unittest

from textile_loom_select.dye_vat_ingest import CraftLotRecord, DyeVatIngestor, IngestPolicy
from textile_loom_select.idle_spindle_mask import ScalingConfig, SpindleMaskScaler


def _lot(seq, gsm, yarn=40.0, liquor=8.0, active=True, cut_ts=1710000000, score=0.8):
    return CraftLotRecord(
        order_id=f"ORD-{seq}",
        craft_stage="DYEING",
        machine_model="HTD-600-Overflow",
        vat_id=f"VAT-{(seq % 3) + 1}",
        yarn_count_ne=yarn,
        fabric_gsm=gsm,
        liquor_ratio=liquor,
        warp_tension_cn=27.0,
        raw_match_score=score,
        spindle_active=active,
        rule_epoch=1,
        dispatch_seq=seq,
        cut_ts=cut_ts,
    )


class TestIdleSpindleMask(unittest.TestCase):
    def test_large_offset_gsm_retains_sub_unit_variance_precision(self):
        offset = 1e9
        records = [
            _lot(1, offset + 0.12, yarn=offset + 1.0, liquor=8.0),
            _lot(2, offset + 0.36, yarn=offset + 3.0, liquor=8.4),
            _lot(3, offset + 0.24, yarn=offset + 2.0, liquor=8.2),
        ]
        ingested = DyeVatIngestor().ingest_batch(records)
        scaler = SpindleMaskScaler(ScalingConfig(calibration_cutoff_ts=1750000000))
        snap = scaler.fit_snapshot([ingested])

        self.assertAlmostEqual(snap.gsm_moment.mean - offset, 0.24, places=7)
        # Var({0.12, 0.24, 0.36}) = ((0.12)^2 + 0 + (0.12)^2) / 3 = 0.0096
        self.assertAlmostEqual(snap.gsm_moment.variance, 0.0096, places=7)
        scaled = scaler.transform_batch([ingested], snap)
        self.assertLess(scaled[0].z_gsm, 0.0)
        self.assertAlmostEqual(scaled[2].z_gsm, 0.0, places=7)
        self.assertGreater(scaled[1].z_gsm, 0.0)

    def test_idle_spindles_do_not_shift_mean_or_variance_and_emit_zero(self):
        active_records = [_lot(1, 200.0), _lot(2, 220.0), _lot(3, 210.0)]
        with_idle = active_records + [
            _lot(4, 90000.0, yarn=900.0, active=False, score=999.0),
            _lot(5, float("nan"), active=True, score=999.0),
        ]
        ingestor = DyeVatIngestor()
        scaler = SpindleMaskScaler()

        snap_clean = scaler.fit_snapshot([ingestor.ingest_batch(active_records)])
        snap_mixed = scaler.fit_snapshot([ingestor.ingest_batch(with_idle)])

        self.assertEqual(snap_clean.active_count, snap_mixed.active_count)
        self.assertAlmostEqual(snap_clean.gsm_moment.mean, snap_mixed.gsm_moment.mean, places=12)
        self.assertAlmostEqual(snap_clean.gsm_moment.variance, snap_mixed.gsm_moment.variance, places=12)

        features = scaler.transform_batch([ingestor.ingest_batch(with_idle)], snap_mixed)
        for idle_feat in features[3:]:
            self.assertFalse(idle_feat.is_active)
            self.assertEqual(idle_feat.z_yarn, 0.0)
            self.assertEqual(idle_feat.z_gsm, 0.0)
            self.assertEqual(idle_feat.composite_affinity, 0.0)
            self.assertEqual(idle_feat.effective_weight, 0.0)

    def test_zero_variance_and_all_idle_batches_guard_division_by_zero(self):
        const_records = [_lot(1, 180.0, yarn=32.0, liquor=8.0), _lot(2, 180.0, yarn=32.0, liquor=8.0)]
        ingestor = DyeVatIngestor()
        scaler = SpindleMaskScaler()

        const_slice = ingestor.ingest_batch(const_records)
        snap_const = scaler.fit_snapshot([const_slice])
        feats_const = scaler.transform_batch([const_slice], snap_const)
        self.assertEqual(feats_const[0].z_gsm, 0.0)
        self.assertEqual(feats_const[0].z_yarn, 0.0)

        idle_only = ingestor.ingest_batch([_lot(3, 200.0, active=False)])
        snap_empty = scaler.fit_snapshot([idle_only])
        self.assertEqual(snap_empty.active_count, 0)
        feats_empty = scaler.transform_batch([idle_only], snap_empty)
        self.assertEqual(feats_empty[0].composite_affinity, 0.0)

    def test_calibration_cutoff_blocks_future_samples_from_scaler_fit(self):
        records = [
            _lot(1, 200.0, cut_ts=1710000000),
            _lot(2, 220.0, cut_ts=1710000100),
            _lot(3, 50000.0, cut_ts=1760000000),
        ]
        ingestor = DyeVatIngestor(IngestPolicy(eval_horizon_ts=1800000000))
        sliced = ingestor.ingest_batch(records)
        scaler = SpindleMaskScaler(ScalingConfig(calibration_cutoff_ts=1750000000))
        snap = scaler.fit_snapshot([sliced])

        self.assertEqual(snap.active_count, 2)
        self.assertEqual(snap.future_skipped_count, 1)
        self.assertAlmostEqual(snap.gsm_moment.mean, 210.0, places=12)

    def test_sharded_snapshot_merge_matches_full_batch_snapshot(self):
        records = [_lot(i, 180.0 + i * 7.5, yarn=28.0 + i * 2.0, liquor=7.0 + (i % 4) * 0.5) for i in range(1, 13)]
        ingestor = DyeVatIngestor()
        scaler = SpindleMaskScaler()

        full_snap = scaler.fit_snapshot([ingestor.ingest_batch(records)])
        s1 = scaler.fit_snapshot([ingestor.ingest_batch(records[:5])])
        s2 = scaler.fit_snapshot([ingestor.ingest_batch(records[5:])])
        merged = scaler.merge_snapshots([s2, s1])

        self.assertEqual(merged.active_count, full_snap.active_count)
        self.assertAlmostEqual(merged.gsm_moment.mean, full_snap.gsm_moment.mean, places=11)
        self.assertAlmostEqual(merged.gsm_moment.variance, full_snap.gsm_moment.variance, places=10)
        self.assertAlmostEqual(merged.yarn_moment.variance, full_snap.yarn_moment.variance, places=10)

    def test_extreme_outlier_z_score_is_clamped_within_bounds(self):
        records = [_lot(1, 200.0), _lot(2, 201.0), _lot(3, 199.0)]
        ingestor = DyeVatIngestor()
        scaler = SpindleMaskScaler(ScalingConfig(max_z_abs=15.0))
        snap = scaler.fit_snapshot([ingestor.ingest_batch(records)])
        extreme = ingestor.evaluate_record(_lot(4, 1e7, cut_ts=1710000000))
        feat = scaler.transform_lot(extreme, snap)
        self.assertEqual(feat.z_gsm, 15.0)


if __name__ == "__main__":
    unittest.main()
