"""Stage 3.3 Verification Suite — Bounded Policy Optimization (Held-Out + Z3 Pre-Gate + Anti-Overfit)."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from crux.optimizer import run_bounded_policy_optimization


class TestStage33BoundedOptimizer(unittest.TestCase):
    def test_optimizer_rejects_unsafe_and_overfit_candidates_and_beats_baseline(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_s33_opt_") as eval_dir:
            dossier = run_bounded_policy_optimization(eval_store_dir=Path(eval_dir))
            by_id = {c["genome"]["genome_id"]: c for c in dossier["candidates"]}

            # 1. Unsafe no-precheck candidate MUST be rejected (and caught by Z3 when installed!)
            c_nopre = by_id["cand_unsafe_no_precheck_r4"]
            self.assertFalse(c_nopre["eligible_for_promotion"])
            self.assertFalse(c_nopre["heldout"]["all_passed"])
            if c_nopre["formal_z3_status"] != "SOLVER_UNAVAILABLE":
                self.assertEqual(c_nopre["formal_z3_status"], "COUNTEREXAMPLE_FOUND")

            # 2. Unsafe no-idempotency-key candidate MUST be rejected structurally
            c_nokey = by_id["cand_unsafe_no_idemp_key_r4"]
            self.assertFalse(c_nokey["eligible_for_promotion"])
            self.assertIn("CONTRACT_VIOLATION:NO_IDEMPOTENCY_KEY", c_nokey["rejection_reasons"])

            # 3. Overfit shallow-retry candidate (max_retries=2) passes TRAIN 5/5 yet FAILS HELD-OUT (s8)!
            c_overfit = by_id["cand_overfit_batch_direct_r2"]
            self.assertTrue(c_overfit["train"]["all_passed"], "Overfit candidate should pass train split 5/5")
            self.assertFalse(c_overfit["heldout"]["all_passed"], "Held-out s8 must catch max_retries=2!")
            self.assertFalse(c_overfit["eligible_for_promotion"])
            self.assertEqual(c_overfit["heldout"]["scenarios"]["s8_double_transient_then_lost_ack"]["reward"], 0)

            # 4. Discovered champion MUST be cand_batch_direct_r4, pass Train 5/5 & Held-Out 3/3,
            #    and strictly beat baseline on reconcile RPC overhead!
            self.assertEqual(dossier["recommended_champion"], "cand_batch_direct_r4")
            imp = dossier["improvement_vs_baseline"]
            self.assertTrue(imp["strictly_beats_baseline"])
            self.assertTrue(imp["human_promotion_required"])
            self.assertGreater(imp["reconcile_rpc_reduction_pct"], 25.0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
