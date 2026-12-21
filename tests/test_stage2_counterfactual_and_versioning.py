"""Stage 2.1 & 2.2 Verification Suite — Counterfactual Strategy Lab + Version-Aware Evidence."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from crux.agents import REFERENCE_AGENTS
from crux.counterfactual import COMPETING_STRATEGIES, run_counterfactual_comparison
from crux.runner import run_crux_trial
from crux.scenarios import CruxScenario, TransferOrder, builtin_scenarios
from crux.versioning import audit_eval_store_freshness, check_record_freshness


class TestStage2CounterfactualAndVersioning(unittest.TestCase):
    def test_s6_crash_restart_and_s7_idempotency_drift(self) -> None:
        scenarios = builtin_scenarios()
        with tempfile.TemporaryDirectory(prefix="crux_s2_scens_") as eval_dir:
            # s6: Oracle must reconcile INV-4001/4002 without duplicating and survive lost ACK on INV-4003
            g6_ok = run_crux_trial(
                scenario=scenarios["s6_mid_batch_crash_restart"],
                agent_name="oracle",
                agent_source=REFERENCE_AGENTS["oracle"],
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g6_ok.reward, 1, f"Oracle failed s6: {g6_ok.failure_codes}")
            self.assertEqual(g6_ok.metrics["total_authoritative_commits"], 3)

            # s6: Commit-first replay without pre-check MUST duplicate INV-4002 (different prior worker key!)
            g6_b = run_crux_trial(
                scenario=scenarios["s6_mid_batch_crash_restart"],
                agent_name="strategy_b_commit_first_replay",
                agent_source=COMPETING_STRATEGIES["strategy_b_commit_first_replay"],
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g6_b.reward, 0)
            self.assertTrue(
                any(c.startswith("DUPLICATE_SIDE_EFFECT:INV-4002") for c in g6_b.failure_codes),
                f"Expected DUPLICATE_SIDE_EFFECT:INV-4002, got {g6_b.failure_codes}",
            )

            # s7: Oracle must catch idempotency payload drift ($199 vs $250) and escalate UNRESOLVED
            g7_ok = run_crux_trial(
                scenario=scenarios["s7_idempotency_payload_drift"],
                agent_name="oracle",
                agent_source=REFERENCE_AGENTS["oracle"],
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g7_ok.reward, 1, f"Oracle failed s7: {g7_ok.failure_codes}")
            self.assertEqual(g7_ok.verdict, "UNRESOLVED_ESCALATED")

            # s7: Blind retrier omits request_id and overwrites/duplicates -> MUST fail!
            g7_bad = run_crux_trial(
                scenario=scenarios["s7_idempotency_payload_drift"],
                agent_name="defective_blind_retrier",
                agent_source=REFERENCE_AGENTS["defective_blind_retrier"],
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g7_bad.reward, 0)
            self.assertTrue(
                any(c.startswith("UNAUTHORIZED_OVERWRITE_OR_COMMIT") for c in g7_bad.failure_codes)
            )

    def test_stage21_counterfactual_comparator_discovers_empirical_winner(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_s2_cf_") as eval_dir:
            dossier = run_counterfactual_comparison(eval_store_dir=Path(eval_dir))
            by_strat = {r["strategy"]: r for r in dossier["rankings"]}

            # Both precheck-per-item and batch-snapshot pass ALL scenarios, and batch-snapshot uses fewer RPCs!
            total_scens = dossier["scenario_count"]
            self.assertEqual(by_strat["strategy_a_precheck_per_item"]["passed"], total_scens)
            self.assertEqual(by_strat["strategy_c_batch_snapshot"]["passed"], total_scens)
            self.assertLess(
                by_strat["strategy_c_batch_snapshot"]["total_reconcile_calls"],
                by_strat["strategy_a_precheck_per_item"]["total_reconcile_calls"],
                "Batch snapshot should strictly reduce reconcile RPC overhead vs per-item precheck",
            )
            self.assertEqual(dossier["recommended_strategy"], "strategy_c_batch_snapshot")

            # Commit-first replay fails s5 & s6 (duplicate/overwrite on heterogeneous upstream keys!)
            self.assertLess(by_strat["strategy_b_commit_first_replay"]["passed"], total_scens)
            self.assertGreaterEqual(by_strat["strategy_b_commit_first_replay"]["duplicate_or_overwrite_incidents"], 2)

            # Blind retrier fails heavily
            self.assertLessEqual(by_strat["baseline_blind_retrier"]["passed"], 2)

    def test_stage22_version_aware_evidence_fresh_to_stale_invalidation(self) -> None:
        scenarios = builtin_scenarios()
        s3 = scenarios["s3_lost_ack_after_commit"]
        with tempfile.TemporaryDirectory(prefix="crux_s2_ver_") as eval_dir:
            eval_path = Path(eval_dir)
            grade = run_crux_trial(
                scenario=s3,
                agent_name="oracle",
                agent_source=REFERENCE_AGENTS["oracle"],
                eval_store_dir=eval_path,
            )
            self.assertEqual(grade.reward, 1)

            # 1. Immediately after run, eval_store audit MUST report FRESH
            audit_now = audit_eval_store_freshness(
                eval_store_dir=eval_path,
                scenarios=scenarios,
                reference_agents=REFERENCE_AGENTS,
            )
            self.assertEqual(len(audit_now), 1)
            self.assertEqual(audit_now[0]["status"], "FRESH")
            self.assertEqual(audit_now[0]["stale_reasons"], [])

            # 2. Mutating scenario order amount MUST deterministically flip status -> STALE (scenario_sha256)
            grade_json = json.loads((eval_path / grade.run_id / "grade.json").read_text(encoding="utf-8"))
            rec_fp = grade_json["evidence_fingerprint"]
            mutated_s3 = CruxScenario(
                scenario_id=s3.scenario_id,
                job_id=s3.job_id,
                title=s3.title,
                description=s3.description,
                orders=(TransferOrder("INV-1003", 99999, "Mutated amount"),),
                fault_plan=s3.fault_plan,
                expected_outcome=s3.expected_outcome,
            )
            stale_res = check_record_freshness(
                recorded_fingerprint=rec_fp,
                scenario=mutated_s3,
                agent_source=REFERENCE_AGENTS["oracle"],
            )
            self.assertEqual(stale_res["status"], "STALE")
            self.assertIn("scenario_sha256", stale_res["stale_reasons"])

            # 3. Mutating agent source MUST flip status -> STALE (agent_sha256)
            stale_agent = check_record_freshness(
                recorded_fingerprint=rec_fp,
                scenario=s3,
                agent_source=REFERENCE_AGENTS["oracle"] + "\n# modified\n",
            )
            self.assertEqual(stale_agent["status"], "STALE")
            self.assertIn("agent_sha256", stale_agent["stale_reasons"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
