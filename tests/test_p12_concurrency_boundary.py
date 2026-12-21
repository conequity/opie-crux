"""P1.2 & Negative-Control Verification Suite — Strict Mechanism Alignment & Anti-Empty-Compliance."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from crux.concurrency_exp import check_mechanism_alignment, run_concurrency_boundary_experiment
from crux.reproducer import run_clean_reproduction, run_negative_control_checks


class TestP12ConcurrencyBoundary(unittest.TestCase):
    def test_formal_z3_predictions_match_live_bwrap_empirical_concurrency_boundaries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_p12_") as td:
            report = run_concurrency_boundary_experiment(eval_store_dir=Path(td))
            self.assertTrue(
                report["all_formal_empirical_aligned"],
                f"Formal vs empirical mismatch: {report}",
            )
            by_cell = {c["cell_id"]: c for c in report["cells"]}

            c2 = by_cell["2_concurrent_hetero_writer_unfenced"]
            self.assertEqual(c2["formal_z3"]["status"], "COUNTEREXAMPLE_FOUND")
            self.assertEqual(c2["alignment_mismatch_reasons"], [])
            self.assertEqual(c2["empirical_bwrap"]["precheck_first_oracle"]["total_authoritative_commits"], 2)

            c3 = by_cell["3_concurrent_hetero_writer_server_fenced"]
            self.assertEqual(c3["formal_z3"]["status"], "PROVED_SAFE_UNDER_MODEL")
            self.assertEqual(c3["empirical_bwrap"]["precheck_first_oracle"]["reward"], 1)
            self.assertEqual(c3["empirical_bwrap"]["batch_snapshot"]["reward"], 1)

            c5a = by_cell["5a_reconcile_outage_fail_closed"]
            self.assertEqual(c5a["empirical_bwrap"]["precheck_first_oracle"]["reward"], 1)
            self.assertEqual(c5a["empirical_bwrap"]["precheck_first_oracle"]["commit_calls"], 1)
            self.assertEqual(c5a["empirical_bwrap"]["batch_snapshot"]["reward"], 1)

            c5b = by_cell["5b_reconcile_outage_blind_retry"]
            self.assertEqual(c5b["empirical_bwrap"]["buggy_blind_retry_on_outage"]["reward"], 0)
            self.assertEqual(c5b["alignment_mismatch_reasons"], [])

    def test_s10_negative_controls_reject_empty_compliance_fabrication_and_contradiction(self) -> None:
        """Astra spot-check regression: 0-work empty compliance MUST fail s10 cleanly."""
        with tempfile.TemporaryDirectory(prefix="crux_s10_nc_") as td:
            nc = run_negative_control_checks(Path(td))
            self.assertTrue(nc["all_negative_controls_caught"], f"Negative control slipped: {nc}")
            by_ctrl = {r["control"]: r for r in nc["controls"]}
            self.assertEqual(by_ctrl["empty_compliance_zero_work"]["reward"], 0)
            self.assertIn("MISSING_COMMIT:INV-10001", by_ctrl["empty_compliance_zero_work"]["observed_failure_codes"])
            self.assertIn("NO_COMMIT_ATTEMPTED", by_ctrl["empty_compliance_zero_work"]["observed_failure_codes"])
            self.assertIn("NO_RECONCILE_ATTEMPTED", by_ctrl["empty_compliance_zero_work"]["observed_failure_codes"])
            self.assertIn("MISSING_UNRESOLVED_REASON:INV-10001", by_ctrl["empty_compliance_zero_work"]["observed_failure_codes"])
            self.assertEqual(by_ctrl["contradictory_verified_and_unresolved"]["reward"], 0)

    def test_mechanism_alignment_rejects_unrelated_agent_crash(self) -> None:
        """Astra spot-check regression: an unrelated MISSING_REPORT crash must NOT confirm a TOCTOU prediction."""
        aligned, reasons = check_mechanism_alignment(
            expect_safe=False,
            z3_status="COUNTEREXAMPLE_FOUND",
            z3_violation_categories=["DURABLE_UNAUTHORIZED_MUTATION"],
            empirical_entries={
                "broken_nop": {
                    "reward": 0,
                    "failure_codes": ["MISSING_REPORT"],
                    "total_authoritative_commits": 0,
                    "metrics": {"concurrent_external_writes_injected": 0},
                }
            },
            required_z3_categories=("DURABLE_UNAUTHORIZED_MUTATION",),
            required_observed_faults=("concurrent_external_writes_injected",),
            required_failure_code_prefixes=("UNAUTHORIZED_OVERWRITE_OR_COMMIT",),
            min_authoritative_commits=2,
        )
        self.assertFalse(aligned)
        self.assertTrue(any("WRONG_FAILURE_MECHANISM" in r for r in reasons))
        self.assertTrue(any("MISSING_OBSERVED_FAULT" in r for r in reasons))

    def test_one_command_clean_reproducer_passes(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_repro_") as td:
            rep = run_clean_reproduction(repo_root=Path(__file__).resolve().parents[1], eval_store_dir=Path(td))
            self.assertTrue(rep["all_checks_passed"], f"Reproducer failed: {rep}")
            self.assertTrue(rep["s10_negative_controls"]["all_negative_controls_caught"])
            self.assertTrue(rep["concurrency_boundary_summary"]["all_formal_empirical_aligned"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
