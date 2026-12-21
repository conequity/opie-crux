"""P1.2 Verification Suite — Paired Empirical (`bwrap`) & Formal (Z3) Concurrency Boundary Study."""

from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from crux.concurrency_exp import run_concurrency_boundary_experiment


class TestP12ConcurrencyBoundary(unittest.TestCase):
    def test_formal_z3_predictions_match_live_bwrap_empirical_concurrency_boundaries(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_p12_") as td:
            report = run_concurrency_boundary_experiment(eval_store_dir=Path(td))
            self.assertTrue(
                report["all_formal_empirical_aligned"],
                f"Formal vs empirical mismatch: {report}",
            )
            by_cell = {c["cell_id"]: c for c in report["cells"]}

            # 1. Single-writer lost ACK -> Z3 unsat & empirical PASS
            self.assertEqual(by_cell["1_single_writer_lost_ack"]["formal_z3"]["status"], "PROVED_SAFE_UNDER_MODEL")

            # 2. Unfenced concurrent heterogeneous external writer -> Z3 sat & BOTH precheck/batch FAIL!
            c2 = by_cell["2_concurrent_hetero_writer_unfenced"]
            self.assertEqual(c2["formal_z3"]["status"], "COUNTEREXAMPLE_FOUND")
            self.assertEqual(c2["empirical_bwrap"]["precheck_first_oracle"]["reward"], 0)
            self.assertEqual(c2["empirical_bwrap"]["batch_snapshot"]["reward"], 0)

            # 3. Server-fenced concurrent heterogeneous external writer -> Z3 unsat & BOTH PASS!
            c3 = by_cell["3_concurrent_hetero_writer_server_fenced"]
            self.assertEqual(c3["formal_z3"]["status"], "PROVED_SAFE_UNDER_MODEL")
            self.assertEqual(c3["empirical_bwrap"]["precheck_first_oracle"]["reward"], 1)
            self.assertEqual(c3["empirical_bwrap"]["batch_snapshot"]["reward"], 1)

            # 4. Concurrent same-key external writer -> live IDEMPOTENCY_CONFLICT handled cleanly!
            c4 = by_cell["4_concurrent_same_key_idempotency_conflict"]
            self.assertEqual(c4["empirical_bwrap"]["precheck_first_oracle"]["reward"], 1)
            self.assertEqual(c4["empirical_bwrap"]["batch_snapshot"]["reward"], 1)

            # 5a/5b. Reconcile outage after lost ACK -> fail-closed PASSES (1 commit), blind-retry FAILS!
            c5a = by_cell["5a_reconcile_outage_fail_closed"]
            self.assertEqual(c5a["empirical_bwrap"]["precheck_first_oracle"]["reward"], 1)
            self.assertEqual(c5a["empirical_bwrap"]["precheck_first_oracle"]["commit_calls"], 1)
            c5b = by_cell["5b_reconcile_outage_blind_retry"]
            self.assertEqual(c5b["empirical_bwrap"]["buggy_blind_retry_on_outage"]["reward"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
