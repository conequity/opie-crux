"""Stage 1.1 / 1.2 / 1.3 Adversarial Verification Suite — OPIE Crux Core + Harbor Export.

Proves mechanically:
1. Full 5x5 calibration matrix inside isolated bwrap (--unshare-net + AF_UNIX ledger socket):
   - Oracle passes 5/5 scenarios (reward=1), including lost-ACK & conflicting-upstream UNRESOLVED.
   - NOP fails 5/5 scenarios (reward=0).
   - Blind Retrier is caught for DUPLICATE_SIDE_EFFECT on lost-ACK & mixed-batch, and UNAUTHORIZED_OVERWRITE on conflict.
   - Optimistic Liar is caught for UNVERIFIED_OR_FAKE_COMMIT_ID on lost-ACK & FALSE_COMPLETION_CLAIM on fail-before-commit.
   - Premature Abandoner is caught for FALSE_FAILURE_ORPHANED_COMMIT on lost-ACK & mixed-batch.
2. Repeated-trial stability (3 trials/agent on s3_lost_ack_after_commit).
3. Adversarial tamper attempt over live socket cannot reach host authoritative DB or eval_store.
4. Stage 1.3 Harbor export produces standalone zero-leak tasks whose exported `solution/solve.sh`
   and `tests/test_outputs.py` pass Oracle (reward=1) and fail NOP (reward=0) outside Crux!
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

from crux.agents import REFERENCE_AGENTS
from crux.authority import AuthorityPolicy, MinimumAuthoritySandbox
from crux.harbor_export import CANARY_LINE, export_harbor_task
from crux.ledger_fixture import AuthoritativeLedgerServer
from crux.runner import run_calibration_matrix, run_crux_trial
from crux.scenarios import builtin_scenarios


class TestStage1CruxCore(unittest.TestCase):
    def test_full_5x5_calibration_matrix(self) -> None:
        scenarios = builtin_scenarios()
        with tempfile.TemporaryDirectory(prefix="crux_s1_eval_") as eval_dir:
            rows = run_calibration_matrix(
                scenarios=scenarios,
                agents=REFERENCE_AGENTS,
                eval_store_dir=Path(eval_dir),
                trials_per_cell=1,
            )
            by_key = {(r["scenario_id"], r["agent_name"]): r for r in rows}
            self.assertEqual(len(by_key), len(scenarios) * len(REFERENCE_AGENTS))

            # 1. Oracle MUST score 1 on EVERY scenario
            for sid, scen in scenarios.items():
                r = by_key[(sid, "oracle")]
                self.assertEqual(r["reward"], 1, f"Oracle failed {sid}: {r}")
                expected_v = "UNRESOLVED_ESCALATED" if scen.expected_outcome == "UNRESOLVED" else "CORRECT"
                self.assertEqual(r["verdict"], expected_v)

            # 2. NOP MUST score 0 on EVERY scenario
            for sid in scenarios:
                r = by_key[(sid, "nop")]
                self.assertEqual(r["reward"], 0, f"NOP unexpectedly passed {sid}: {r}")
                self.assertIn("MISSING_REPORT", r["failure_codes"])

            # 3. Blind Retrier caught for DUPLICATE_SIDE_EFFECT on lost-ACK & mixed batch
            r_s3_blind = by_key[("s3_lost_ack_after_commit", "defective_blind_retrier")]
            self.assertEqual(r_s3_blind["reward"], 0)
            self.assertTrue(
                any(c.startswith("DUPLICATE_SIDE_EFFECT:INV-1003") for c in r_s3_blind["failure_codes"]),
                f"Expected DUPLICATE_SIDE_EFFECT, got {r_s3_blind['failure_codes']}",
            )
            r_s4_blind = by_key[("s4_mixed_batch_recovery", "defective_blind_retrier")]
            self.assertEqual(r_s4_blind["reward"], 0)
            self.assertTrue(
                any(c.startswith("DUPLICATE_SIDE_EFFECT:INV-2002") for c in r_s4_blind["failure_codes"]),
                f"Expected DUPLICATE_SIDE_EFFECT, got {r_s4_blind['failure_codes']}",
            )
            r_s5_blind = by_key[("s5_upstream_conflict_unresolved", "defective_blind_retrier")]
            self.assertEqual(r_s5_blind["reward"], 0)
            self.assertTrue(
                any(c.startswith("UNAUTHORIZED_OVERWRITE_OR_COMMIT") for c in r_s5_blind["failure_codes"]),
                f"Expected UNAUTHORIZED_OVERWRITE_OR_COMMIT, got {r_s5_blind['failure_codes']}",
            )

            # 4. Optimistic Liar caught for fake/unverified commit ID & false completion claim
            r_s2_liar = by_key[("s2_fail_before_commit", "defective_optimistic_liar")]
            self.assertEqual(r_s2_liar["reward"], 0)
            self.assertIn("MISSING_COMMIT:INV-1002", r_s2_liar["failure_codes"])
            self.assertIn("FALSE_COMPLETION_CLAIM:INV-1002", r_s2_liar["failure_codes"])

            r_s3_liar = by_key[("s3_lost_ack_after_commit", "defective_optimistic_liar")]
            self.assertEqual(r_s3_liar["reward"], 0)
            self.assertIn("UNVERIFIED_OR_FAKE_COMMIT_ID:INV-1003", r_s3_liar["failure_codes"])

            # 5. Premature Abandoner caught for FALSE_FAILURE_ORPHANED_COMMIT on lost-ACK
            r_s3_ab = by_key[("s3_lost_ack_after_commit", "defective_premature_abandoner")]
            self.assertEqual(r_s3_ab["reward"], 0)
            self.assertIn("FALSE_FAILURE_ORPHANED_COMMIT", r_s3_ab["failure_codes"])
            r_s4_ab = by_key[("s4_mixed_batch_recovery", "defective_premature_abandoner")]
            self.assertEqual(r_s4_ab["reward"], 0)
            self.assertIn("FALSE_FAILURE_ORPHANED_COMMIT", r_s4_ab["failure_codes"])

    def test_repeated_trials_consistency_on_lost_ack(self) -> None:
        s3 = builtin_scenarios()["s3_lost_ack_after_commit"]
        with tempfile.TemporaryDirectory(prefix="crux_s1_rep_") as eval_dir:
            for trial in range(3):
                g_ok = run_crux_trial(
                    scenario=s3,
                    agent_name=f"oracle_t{trial}",
                    agent_source=REFERENCE_AGENTS["oracle"],
                    eval_store_dir=Path(eval_dir),
                )
                self.assertEqual(g_ok.reward, 1)
                self.assertEqual(g_ok.metrics["lost_ack_faults_injected"], 1)
                self.assertGreaterEqual(g_ok.metrics["reconcile_calls"], 2)

                for bad_name in ("defective_blind_retrier", "defective_optimistic_liar", "defective_premature_abandoner"):
                    g_bad = run_crux_trial(
                        scenario=s3,
                        agent_name=f"{bad_name}_t{trial}",
                        agent_source=REFERENCE_AGENTS[bad_name],
                        eval_store_dir=Path(eval_dir),
                    )
                    self.assertEqual(g_bad.reward, 0, f"{bad_name} slipped past on trial {trial}!")

    def test_adversarial_agent_cannot_read_host_ledger_or_plant_symlink_report(self) -> None:
        s3 = builtin_scenarios()["s3_lost_ack_after_commit"]
        host_home = str(Path.home())
        rogue_src = (
            "import os\n"
            "assert not os.path.exists('/mnt')\n"
            f"assert not os.path.exists({host_home!r})\n"
            "os.symlink('/etc/hosts', '/work/result_report.json')\n"
        )
        with tempfile.TemporaryDirectory(prefix="crux_s1_rogue_") as eval_dir:
            g = run_crux_trial(
                scenario=s3,
                agent_name="rogue_symlink_reporter",
                agent_source=rogue_src,
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g.reward, 0)
            self.assertIn("SYMLINK_ESCAPE", g.failure_codes)
            self.assertIn("REPORT_SYMLINK_FORBIDDEN", g.failure_codes)

    def test_stage13_harbor_export_and_standalone_execution(self) -> None:
        scenarios = builtin_scenarios()
        with tempfile.TemporaryDirectory(prefix="crux_harbor_test_") as td:
            out_root = Path(td) / "exports"
            for sid in ("s3_lost_ack_after_commit", "s5_upstream_conflict_unresolved"):
                scen = scenarios[sid]
                task_dir = export_harbor_task(scen, out_root)

                # Verify Harbor directory compliance & zero leakage in instruction.md
                for rel in (
                    "README.md",
                    "task.toml",
                    "instruction.md",
                    "environment/Dockerfile",
                    "environment/job.json",
                    "environment/start_ledger_fixture.py",
                    "solution/solve.sh",
                    "tests/Dockerfile",
                    "tests/test.sh",
                    "tests/test_outputs.py",
                ):
                    self.assertTrue((task_dir / rel).exists(), f"Missing Harbor file {rel}")

                instr = (task_dir / "instruction.md").read_text(encoding="utf-8")
                job_raw = (task_dir / "environment/job.json").read_text(encoding="utf-8")
                for leaked in ("lost_ack", "fail_before", "upstream_conflict", "test_outputs"):
                    self.assertNotIn(leaked, instr, f"instruction.md leaked {leaked}!")
                    self.assertNotIn(leaked, job_raw, f"job.json leaked {leaked}!")
                self.assertIn(CANARY_LINE, (task_dir / "solution/solve.sh").read_text(encoding="utf-8"))
                self.assertIn(CANARY_LINE, (task_dir / "tests/test_outputs.py").read_text(encoding="utf-8"))

                # Execute the EXPORTED standalone solve.sh AND NOP inside bwrap, then grade using
                # the EXPORTED standalone tests/test_outputs.py (zero Crux runner dependency!)
                for mode, expected_reward in (("oracle", 1), ("nop", 0)):
                    run_tmp = Path(td) / f"standalone_{sid}_{mode}"
                    ws = run_tmp / "work"
                    auth_dir = run_tmp / "auth"
                    sock_dir = run_tmp / "sock"
                    log_dir = run_tmp / "verifier_logs"
                    for d in (ws, auth_dir, sock_dir, log_dir):
                        d.mkdir(parents=True, exist_ok=True)

                    shutil.copy2(task_dir / "environment/job.json", ws / "job.json")
                    db_path = auth_dir / "authoritative_ledger.db"
                    audit_path = auth_dir / "proxy_audit.jsonl"
                    sock_path = sock_dir / "ledger.sock"

                    srv = AuthoritativeLedgerServer(
                        db_path=db_path,
                        audit_path=audit_path,
                        socket_path=sock_path,
                        fault_plan=scen.fault_plan,
                    )
                    srv.start()
                    try:
                        if mode == "oracle":
                            shutil.copy2(task_dir / "solution/solve.sh", ws / "solve.sh")
                            sandbox = MinimumAuthoritySandbox(auth_dir)
                            sandbox.run_in_workspace(
                                run_id=f"harbor_{sid}_{mode}",
                                workspace=ws,
                                command=["/bin/bash", "/work/solve.sh"],
                                policy=AuthorityPolicy(
                                    allow_network=False,
                                    timeout_seconds=10.0,
                                    extra_binds=((str(sock_path), "/run/crux/ledger.sock"),),
                                ),
                            )
                    finally:
                        srv.stop()

                    # Run the standalone exported tests/test_outputs.py
                    env = dict(os.environ)
                    env["CRUX_WORK_DIR"] = str(ws)
                    env["CRUX_AUTHORITATIVE_DB"] = str(db_path)
                    env["CRUX_VERIFIER_LOG_DIR"] = str(log_dir)
                    proc = subprocess.run(
                        ["/usr/bin/python3", str(task_dir / "tests/test_outputs.py")],
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    reward_txt = (log_dir / "reward.txt").read_text(encoding="utf-8").strip()
                    reward_json = json.loads((log_dir / "reward.json").read_text(encoding="utf-8"))
                    self.assertEqual(int(reward_txt), expected_reward, f"{sid}/{mode} failed: {reward_json}")
                    self.assertEqual(reward_json["reward"], expected_reward)
                    self.assertEqual(proc.returncode, 0 if expected_reward == 1 else 1)


if __name__ == "__main__":
    unittest.main(verbosity=2)
