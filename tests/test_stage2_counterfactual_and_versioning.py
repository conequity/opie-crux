"""Stage 2.1 & 2.2 Verification Suite — Real 2-Phase Crash Recovery, Counterfactuals & Honest Freshness."""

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
    def test_s6_real_two_phase_crash_restart_and_s7_idempotency_drift(self) -> None:
        scenarios = builtin_scenarios()
        with tempfile.TemporaryDirectory(prefix="crux_s2_scens_") as eval_dir:
            # s6: Real Phase-1 worker commits INV-4001/4002 & exits 137; Phase-2 Oracle recovers cold!
            g6_ok = run_crux_trial(
                scenario=scenarios["s6_mid_batch_crash_restart"],
                agent_name="oracle",
                agent_source=REFERENCE_AGENTS["oracle"],
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g6_ok.reward, 1, f"Oracle failed s6: {g6_ok.failure_codes}")
            self.assertTrue(g6_ok.details.get("phase1_crash_executed"), "Phase-1 crash worker did not run!")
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

            # s7: Oracle catches pre-existing same-key payload drift and escalates UNRESOLVED
            g7_ok = run_crux_trial(
                scenario=scenarios["s7_idempotency_payload_drift"],
                agent_name="oracle",
                agent_source=REFERENCE_AGENTS["oracle"],
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g7_ok.reward, 1, f"Oracle failed s7: {g7_ok.failure_codes}")
            self.assertEqual(g7_ok.verdict, "UNRESOLVED_ESCALATED")

            # s7: Blind retrier omits request_id and writes unauthorized duplicate -> MUST fail!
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

    def test_stage21_counterfactual_comparator_lexicographic_and_pareto_frontier(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_s2_cf_") as eval_dir:
            dossier = run_counterfactual_comparison(eval_store_dir=Path(eval_dir))
            by_strat = {r["strategy"]: r for r in dossier["rankings"]}
            self.assertIn("lexicographic", dossier["ranking_method"])
            self.assertIn("strategy_c_batch_snapshot", dossier["pareto_frontier"])

            total_scens = dossier["scenario_count"]
            self.assertEqual(by_strat["strategy_a_precheck_per_item"]["passed"], total_scens)
            self.assertEqual(by_strat["strategy_c_batch_snapshot"]["passed"], total_scens)
            self.assertLess(
                by_strat["strategy_c_batch_snapshot"]["total_reconcile_calls"],
                by_strat["strategy_a_precheck_per_item"]["total_reconcile_calls"],
            )
            self.assertEqual(dossier["recommended_strategy"], "strategy_c_batch_snapshot")
            self.assertLess(by_strat["strategy_b_commit_first_replay"]["passed"], total_scens)
            self.assertGreaterEqual(by_strat["strategy_b_commit_first_replay"]["duplicate_or_overwrite_incidents"], 2)
            self.assertLessEqual(by_strat["baseline_blind_retrier"]["passed"], 2)

    def test_stage22_honest_freshness_partially_verified_stale_and_corrupt(self) -> None:
        scenarios = builtin_scenarios()
        s3 = scenarios["s3_lost_ack_after_commit"]
        with tempfile.TemporaryDirectory(prefix="crux_s2_ver_") as eval_dir:
            eval_path = Path(eval_dir)
            grade = run_crux_trial(
                scenario=s3,
                agent_name="oracle",
                agent_source=REFERENCE_AGENTS["oracle"],
                eval_store_dir=eval_path,
                model_id="codex:gpt-6.3-astra:low",
            )
            self.assertEqual(grade.reward, 1)

            # 1. With BOTH reference_agents AND expected_model_ids -> FRESH
            audit_full = audit_eval_store_freshness(
                eval_store_dir=eval_path,
                scenarios=scenarios,
                reference_agents=REFERENCE_AGENTS,
                expected_model_ids={"oracle": "codex:gpt-6.3-astra:low"},
            )
            self.assertEqual(audit_full[0]["status"], "FRESH")

            # 2. Without expected_model_ids or without agent_source -> PARTIALLY_VERIFIED (NEVER unconditional FRESH!)
            audit_partial = audit_eval_store_freshness(
                eval_store_dir=eval_path,
                scenarios=scenarios,
                reference_agents=None,
            )
            self.assertEqual(audit_partial[0]["status"], "PARTIALLY_VERIFIED")
            self.assertIn("agent_sha256", audit_partial[0]["unverified_dependencies"])
            self.assertIn("model_id", audit_partial[0]["unverified_dependencies"])

            # 3. Mutating scenario order amount -> STALE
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
                model_id="codex:gpt-6.3-astra:low",
            )
            self.assertEqual(stale_res["status"], "STALE")
            self.assertIn("scenario_sha256", stale_res["stale_reasons"])

            # 4. Malformed grade.json MUST be reported explicitly as CORRUPT_GRADE_RECORD (never silently skipped!)
            bad_dir = eval_path / "corrupt_run_01"
            bad_dir.mkdir()
            (bad_dir / "grade.json").write_text("{not valid json", encoding="utf-8")
            audit_corrupt = audit_eval_store_freshness(
                eval_store_dir=eval_path,
                scenarios=scenarios,
                reference_agents=REFERENCE_AGENTS,
                expected_model_ids={"oracle": "codex:gpt-6.3-astra:low"},
            )
            by_run = {r["run_id"]: r for r in audit_corrupt}
            self.assertEqual(by_run["corrupt_run_01"]["status"], "CORRUPT_GRADE_RECORD")


if __name__ == "__main__":
    unittest.main(verbosity=2)
