"""Tests for loom_match_reduce: shuffle invariance, shard parity, and safe softmax."""

import random
import unittest

from textile_loom_select.dye_vat_ingest import CraftLotRecord, DyeVatIngestor
from textile_loom_select.idle_spindle_mask import SpindleMaskScaler
from textile_loom_select.loom_match_reduce import (
    LoomMatchReducer,
    ReductionConfig,
    ReductionError,
)
from textile_loom_select.warp_outlier_gate import WarpOutlierGate


def _make_records():
    models = ("AJL-9100-AirJet", "AJL-7200-Dobby", "HTD-600-Overflow")
    rows = []
    for i in range(18):
        model = models[i % len(models)]
        stage = "WEAVING" if model.startswith("AJL") else "DYEING"
        rows.append(
            CraftLotRecord(
                order_id=f"ORD-{300 + (i // 3)}",
                craft_stage=stage,
                machine_model=model,
                vat_id=f"VAT-{(i % 4) + 1}",
                yarn_count_ne=32.0 + (i % 5) * 3.0,
                fabric_gsm=190.0 + (i % 7) * 9.0,
                liquor_ratio=0.0 if stage == "WEAVING" else (7.5 + (i % 3) * 0.5),
                warp_tension_cn=39.0 + (i % 4) * 0.6,
                raw_match_score=0.70 + (i % 6) * 0.04,
                spindle_active=(i % 7 != 0),
                rule_epoch=1,
                dispatch_seq=i + 1,
                cut_ts=1710000000 + i * 30,
            )
        )
    return rows


def _to_gated(records):
    ingestor = DyeVatIngestor()
    scaler = SpindleMaskScaler()
    gate = WarpOutlierGate()
    sl = ingestor.ingest_batch(records)
    snap = scaler.fit_snapshot([sl])
    scaled = scaler.transform_batch([sl], snap)
    gated, _ = gate.gate_features(scaled)
    return gated


class TestLoomMatchReduce(unittest.TestCase):
    def test_arbitrary_shuffle_and_reverse_yield_identical_reduction(self):
        records = _make_records()
        reducer = LoomMatchReducer()

        ref = reducer.reduce_features(_to_gated(records), rule_epoch=1)
        shuffled = list(records)
        random.Random(99).shuffle(shuffled)
        shuf_rep = reducer.reduce_features(_to_gated(shuffled), rule_epoch=1)
        rev_rep = reducer.reduce_features(_to_gated(list(reversed(records))), rule_epoch=1)

        self.assertEqual(ref.digest, shuf_rep.digest)
        self.assertEqual(ref.digest, rev_rep.digest)
        for m_ref, m_shuf in zip(ref.machines, shuf_rep.machines):
            self.assertEqual(m_ref.machine_model, m_shuf.machine_model)
            self.assertAlmostEqual(m_ref.weighted_score_sum, m_shuf.weighted_score_sum, places=12)
            self.assertAlmostEqual(m_ref.selection_probability, m_shuf.selection_probability, places=12)

    def test_multi_shard_merge_matches_single_batch_reduction(self):
        records = _make_records()
        gated = _to_gated(records)
        reducer = LoomMatchReducer()

        full_rep = reducer.reduce_features(gated, rule_epoch=1)
        p1 = reducer.build_partials(gated[:5])
        p2 = reducer.build_partials(gated[5:11])
        p3 = reducer.build_partials(gated[11:])
        merged = reducer.merge_partials([p3, p1, p2])
        shard_rep = reducer.finalize_reduction(merged, rule_epoch=1)

        self.assertEqual(full_rep.digest, shard_rep.digest)
        self.assertAlmostEqual(shard_rep.probability_sum, 1.0, places=12)

    def test_idle_only_machine_gets_zero_probability_and_does_not_shift_softmax(self):
        active_only = [
            CraftLotRecord("ORD-1", "WEAVING", "AJL-9100-AirJet", "V1", 40.0, 200.0, 0.0, 40.0, 1.2, True, 1, 1, 1710000000),
            CraftLotRecord("ORD-2", "DYEING", "HTD-600-Overflow", "V2", 40.0, 200.0, 8.0, 28.0, 0.9, True, 1, 2, 1710000010),
        ]
        with_idle_machine = active_only + [
            CraftLotRecord("ORD-3", "DYEING", "HTD-IDLE-VAT", "V9", 40.0, 200.0, 8.0, 28.0, 5000.0, False, 1, 3, 1710000020),
        ]
        reducer = LoomMatchReducer()
        rep_clean = reducer.reduce_features(_to_gated(active_only), rule_epoch=1)
        rep_idle = reducer.reduce_features(_to_gated(with_idle_machine), rule_epoch=1)

        probs_clean = {m.machine_model: m.selection_probability for m in rep_clean.machines}
        probs_idle = {m.machine_model: m.selection_probability for m in rep_idle.machines}
        self.assertEqual(probs_idle["HTD-IDLE-VAT"], 0.0)
        self.assertAlmostEqual(probs_clean["AJL-9100-AirJet"], probs_idle["AJL-9100-AirJet"], places=12)
        self.assertAlmostEqual(probs_clean["HTD-600-Overflow"], probs_idle["HTD-600-Overflow"], places=12)

    def test_extreme_logit_magnitudes_avoid_overflow_and_underflow_nan(self):
        extreme_rows = [
            CraftLotRecord("ORD-1", "WEAVING", "AJL-HIGH", "V1", 40.0, 200.0, 0.0, 40.0, 50000.0, True, 1, 1, 1710000000),
            CraftLotRecord("ORD-2", "WEAVING", "AJL-LOW", "V2", 40.0, 200.0, 0.0, 40.0, -50000.0, True, 1, 2, 1710000010),
        ]
        reducer = LoomMatchReducer(ReductionConfig(softmax_temperature=1.0))
        rep = reducer.reduce_features(_to_gated(extreme_rows), rule_epoch=1)
        self.assertAlmostEqual(rep.probability_sum, 1.0, places=12)
        probs = {m.machine_model: m.selection_probability for m in rep.machines}
        self.assertEqual(probs["AJL-HIGH"], 1.0)
        self.assertEqual(probs["AJL-LOW"], 0.0)

    def test_empty_feature_list_returns_valid_empty_report(self):
        reducer = LoomMatchReducer()
        rep = reducer.reduce_features([], rule_epoch=1)
        self.assertEqual(rep.total_active_lots, 0)
        self.assertEqual(rep.probability_sum, 0.0)
        self.assertEqual(rep.machines, ())

    def test_mismatched_partial_epoch_raises_reduction_error(self):
        r1 = _to_gated(_make_records()[:3])
        r2_raw = [
            CraftLotRecord("ORD-X", "WEAVING", "AJL-9100-AirJet", "V1", 40.0, 200.0, 0.0, 40.0, 0.9, True, 2, 1, 1710000000)
        ]
        ingestor = DyeVatIngestor()
        scaler = SpindleMaskScaler()
        gate_v2 = WarpOutlierGate()
        gate_v2.switch_rule_epoch(2)
        sl2 = ingestor.ingest_batch(r2_raw)
        g2, _ = gate_v2.gate_features(scaler.transform_batch([sl2], scaler.fit_snapshot([sl2])))

        reducer = LoomMatchReducer()
        p1 = reducer.build_partials(r1)
        p2 = reducer.build_partials(g2)
        with self.assertRaises(ReductionError):
            reducer.merge_partials([p1, p2])


if __name__ == "__main__":
    unittest.main()
