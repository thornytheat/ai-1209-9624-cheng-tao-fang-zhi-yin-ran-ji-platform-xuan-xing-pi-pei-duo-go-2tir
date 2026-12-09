"""Tests for weave_score_accum: norm clipping, decay schedule, non-finite guard, and epoch isolation."""

import math
import unittest

from textile_loom_select.loom_match_reduce import MachineSelectionScore, ReductionReport
from textile_loom_select.weave_score_accum import (
    AccumConfig,
    AccumulationError,
    NonFiniteWeightError,
    WeaveScoreAccumulator,
)


def _rep(scores_dict, rule_epoch=1, active_counts=None):
    active_counts = active_counts or {}
    machines = []
    for model, (mean_s, prob) in scores_dict.items():
        cnt = active_counts.get(model, 2)
        machines.append(
            MachineSelectionScore(
                machine_model=model,
                rule_epoch=rule_epoch,
                active_count=cnt,
                idle_count=0,
                weaving_count=cnt,
                dyeing_count=0,
                weighted_score_sum=mean_s * cnt,
                total_effective_weight=float(cnt),
                mean_match_score=mean_s,
                selection_probability=prob,
            )
        )
    return ReductionReport(
        rule_epoch=rule_epoch,
        total_active_lots=sum(m.active_count for m in machines),
        total_idle_lots=0,
        probability_sum=sum(m.selection_probability for m in machines),
        machines=tuple(machines),
        digest="stub-digest",
    )


class TestWeaveScoreAccum(unittest.TestCase):
    def test_l2_norm_clipping_bounds_extreme_score_spikes(self):
        accum = WeaveScoreAccumulator(AccumConfig(max_step_norm=5.0, decay_rate=0.9))
        rep = _rep({"AJL-9100": (1000.0, 0.8), "HTD-600": (500.0, 0.2)})
        receipt = accum.apply_reduction(rep)

        self.assertTrue(receipt.was_clipped)
        self.assertGreater(receipt.raw_l2_norm, 5.0)
        self.assertAlmostEqual(receipt.clipped_l2_norm, 5.0, places=9)
        board = accum.get_board()
        self.assertAlmostEqual(board.total_weight_l2, 5.0, places=9)

    def test_exponential_decay_applied_across_sequential_steps(self):
        accum = WeaveScoreAccumulator(AccumConfig(max_step_norm=100.0, decay_rate=0.5))
        r1 = _rep({"AJL-9100": (2.0, 0.5)})  # delta = 2.0 * (0.5 + 0.5) = 2.0
        r2 = _rep({"AJL-9100": (4.0, 0.5)})  # delta = 4.0 * 1.0 = 4.0 -> 2.0*0.5 + 4.0 = 5.0

        rec1 = accum.apply_reduction(r1)
        rec2 = accum.apply_reduction(r2)
        self.assertEqual(rec1.decay_applied, 1.0)
        self.assertEqual(rec2.decay_applied, 0.5)
        board = accum.get_board()
        self.assertAlmostEqual(board.entries[0].accumulated_weight, 5.0, places=12)

    def test_non_finite_weight_input_is_rejected_without_corrupting_state(self):
        accum = WeaveScoreAccumulator()
        accum.apply_reduction(_rep({"AJL-9100": (1.0, 1.0)}))
        before = accum.get_board().entries[0].accumulated_weight

        bad = _rep({"AJL-9100": (float("nan"), 1.0)})
        with self.assertRaises(NonFiniteWeightError):
            accum.apply_reduction(bad)
        after = accum.get_board().entries[0].accumulated_weight
        self.assertEqual(before, after)
        self.assertTrue(math.isfinite(after))

    def test_epoch_rollback_isolates_and_purges_higher_epoch_weights(self):
        accum = WeaveScoreAccumulator(AccumConfig(initial_rule_epoch=1))
        accum.apply_reduction(_rep({"AJL-9100": (1.2, 1.0)}, rule_epoch=1))
        v1_weight = accum.get_board(1).entries[0].accumulated_weight

        accum.switch_or_rollback_epoch(2, purge_above_target=False)
        accum.apply_reduction(_rep({"HTD-9999": (9.0, 1.0)}, rule_epoch=2))
        self.assertEqual(accum.get_board(2).entries[0].machine_model, "HTD-9999")

        board_v1 = accum.switch_or_rollback_epoch(1, purge_above_target=True)
        self.assertEqual([e.machine_model for e in board_v1.entries], ["AJL-9100"])
        self.assertEqual(board_v1.entries[0].accumulated_weight, v1_weight)
        # Purged epoch 2 must now be empty
        self.assertEqual(accum.get_board(2).step_count, 0)

    def test_idle_only_reduction_does_not_trigger_decay_or_step_increment(self):
        accum = WeaveScoreAccumulator(AccumConfig(decay_rate=0.5))
        accum.apply_reduction(_rep({"AJL-9100": (2.0, 0.5)}, active_counts={"AJL-9100": 2}))
        w_before = accum.get_board().entries[0].accumulated_weight

        idle_rep = _rep({"HTD-IDLE": (10.0, 0.0)}, active_counts={"HTD-IDLE": 0})
        receipt = accum.apply_reduction(idle_rep)
        self.assertEqual(receipt.active_machines_updated, 0)
        self.assertEqual(accum.get_board().entries[0].accumulated_weight, w_before)

    def test_epoch_mismatch_raises_accumulation_error(self):
        accum = WeaveScoreAccumulator(AccumConfig(initial_rule_epoch=1))
        with self.assertRaises(AccumulationError):
            accum.apply_reduction(_rep({"AJL-9100": (1.0, 1.0)}, rule_epoch=3))


if __name__ == "__main__":
    unittest.main()
