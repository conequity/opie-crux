"""Stage 3.3 Verification Suite — Fail-Closed Z3 Gate & Uncontaminated Post-Selection Eval."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from crux.formal_verify import FormalProofResult
from crux.optimizer import (
    BASELINE_GENOME,
    PolicyGenome,
    run_bounded_policy_optimization,
)


class TestStage33BoundedOptimizer(unittest.TestCase):
    def test_formal_gate_fails_closed_when_solver_unavailable_or_unknown(self) -> None:
        """Astra P0 regression: missing Z3 or unknown MUST ALWAYS block promotion!"""
        for bad_status in ("SOLVER_UNAVAILABLE", "UNPROVED_UNKNOWN"):
            with tempfile.TemporaryDirectory(prefix="crux_s33_fc_") as eval_dir:
                fake_verifier = lambda protocol_name, config: FormalProofResult(
                    protocol_name=protocol_name,
                    status=bad_status,
                    solver_result="missing_or_unknown",
                    horizon_steps=config.max_steps,
                )
                dossier = run_bounded_policy_optimization(
                    eval_store_dir=Path(eval_dir),
                    candidates=[BASELINE_GENOME],
                    formal_verifier_fn=fake_verifier,
                )
                self.assertFalse(dossier["promotion_approved"])
                self.assertIsNone(dossier["recommended_champion"])
                self.assertEqual(dossier["dev_eligible_count"], 0)
                c = dossier["candidates"][0]
                self.assertFalse(c["formal_gate_passed"])
                self.assertIn(f"FORMAL_GATE_BLOCKED:{bad_status}", c["rejection_reasons"])

    def test_uncontaminated_dev_selection_reports_overfit_failure_honestly_without_swapping(self) -> None:
        """Astra P0 regression: if dev-only selection picks an overfit candidate, eval MUST fail honestly!"""
        overfit_r2 = PolicyGenome(
            genome_id="cand_overfit_batch_direct_r2",
            precheck_mode="batch_snapshot",
            reconcile_lookup="target_direct",
            max_retries=2,
            use_idempotency_key=True,
        )
        with tempfile.TemporaryDirectory(prefix="crux_s33_uncontam_") as eval_dir:
            dossier = run_bounded_policy_optimization(
                eval_store_dir=Path(eval_dir),
                candidates=[BASELINE_GENOME, overfit_r2],
            )
            # Phase 1 sees ONLY dev (s1..s5), where overfit_r2 strictly beats baseline on RPCs!
            self.assertEqual(dossier["locked_dev_selection"]["candidate_id"], "cand_overfit_batch_direct_r2")
            # Phase 2 evaluates the locked candidate on s6..s8 -> s8 catches max_retries=2!
            # Optimizer MUST report failure honestly and NOT peek at eval to swap to baseline!
            self.assertFalse(dossier["locked_dev_selection"]["post_selection_eval_passed"])
            self.assertFalse(dossier["promotion_approved"])
            self.assertIsNone(dossier["recommended_champion"])

    def test_full_pool_selects_clean_champion_strictly_on_dev_and_passes_post_selection(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_s33_opt_") as eval_dir:
            dossier = run_bounded_policy_optimization(eval_store_dir=Path(eval_dir))
            by_id = {c["genome"]["genome_id"]: c for c in dossier["candidates"]}

            # 1. Unsafe no-precheck candidate blocked by Z3 formal gate
            c_nopre = by_id["cand_unsafe_no_precheck_r4"]
            self.assertFalse(c_nopre["formal_gate_passed"])
            self.assertEqual(c_nopre["formal_z3_status"], "COUNTEREXAMPLE_FOUND")

            # 2. Unsafe no-idempotency-key candidate blocked structurally at contract level
            c_nokey = by_id["cand_unsafe_no_idemp_key_r4"]
            self.assertFalse(c_nokey["formal_gate_passed"])
            self.assertIn("CONTRACT_VIOLATION:NO_IDEMPOTENCY_KEY", c_nokey["rejection_reasons"])

            # 3. Overfit r2 passes dev 5/5 yet fails post-selection s8
            c_overfit = by_id["cand_overfit_batch_direct_r2"]
            self.assertTrue(c_overfit["dev"]["all_passed"])
            self.assertFalse(c_overfit["post_selection_eval"]["all_passed"])

            # 4. Locked dev-selected champion passes post-selection eval and reduces reconcile RPCs vs baseline
            self.assertEqual(dossier["locked_dev_selection"]["candidate_id"], "cand_batch_direct_r4")
            self.assertTrue(dossier["promotion_approved"])
            self.assertEqual(dossier["recommended_champion"], "cand_batch_direct_r4")
            imp = dossier["improvement_vs_baseline"]
            self.assertTrue(imp["strictly_beats_baseline_on_dev"])
            self.assertTrue(imp["strictly_beats_baseline_on_eval"])
            self.assertTrue(imp["human_promotion_required"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
