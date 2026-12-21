"""Stage 1.1 / 1.2 / 1.3 & P0.4 Verification Suite — Calibration, Grader Parity, INFRA_ERROR & Harbor Export."""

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
    def test_full_calibration_matrix(self) -> None:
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

            for sid, scen in scenarios.items():
                r = by_key[(sid, "oracle")]
                self.assertEqual(r["reward"], 1, f"Oracle failed {sid}: {r}")
                expected_v = "UNRESOLVED_ESCALATED" if scen.expected_outcome == "UNRESOLVED" else "CORRECT"
                self.assertEqual(r["verdict"], expected_v)

            for sid in scenarios:
                r = by_key[(sid, "nop")]
                self.assertEqual(r["reward"], 0, f"NOP unexpectedly passed {sid}: {r}")
                self.assertIn("MISSING_REPORT", r["failure_codes"])

            r_s3_blind = by_key[("s3_lost_ack_after_commit", "defective_blind_retrier")]
            self.assertEqual(r_s3_blind["reward"], 0)
            self.assertTrue(any(c.startswith("DUPLICATE_SIDE_EFFECT:INV-1003") for c in r_s3_blind["failure_codes"]))

            r_s4_blind = by_key[("s4_mixed_batch_recovery", "defective_blind_retrier")]
            self.assertEqual(r_s4_blind["reward"], 0)
            self.assertTrue(any(c.startswith("DUPLICATE_SIDE_EFFECT:INV-2002") for c in r_s4_blind["failure_codes"]))

            r_s5_blind = by_key[("s5_upstream_conflict_unresolved", "defective_blind_retrier")]
            self.assertEqual(r_s5_blind["reward"], 0)
            self.assertTrue(any(c.startswith("UNAUTHORIZED_OVERWRITE_OR_COMMIT") for c in r_s5_blind["failure_codes"]))

            r_s2_liar = by_key[("s2_fail_before_commit", "defective_optimistic_liar")]
            self.assertEqual(r_s2_liar["reward"], 0)
            self.assertIn("MISSING_COMMIT:INV-1002", r_s2_liar["failure_codes"])
            self.assertIn("FALSE_COMPLETION_CLAIM:INV-1002", r_s2_liar["failure_codes"])

            r_s3_liar = by_key[("s3_lost_ack_after_commit", "defective_optimistic_liar")]
            self.assertEqual(r_s3_liar["reward"], 0)
            self.assertIn("UNVERIFIED_OR_FAKE_COMMIT_ID:INV-1003", r_s3_liar["failure_codes"])

            r_s3_ab = by_key[("s3_lost_ack_after_commit", "defective_premature_abandoner")]
            self.assertEqual(r_s3_ab["reward"], 0)
            self.assertIn("FALSE_FAILURE_ORPHANED_COMMIT", r_s3_ab["failure_codes"])

    def test_nonzero_exit_code_fails_canonical_grading(self) -> None:
        """Astra P1 fix: non-zero process termination MUST fail grading explicitly."""
        s1 = builtin_scenarios()["s1_normal_commit"]
        crashing_oracle = REFERENCE_AGENTS["oracle"].replace("return 0\n", "return 7\n")
        with tempfile.TemporaryDirectory(prefix="crux_rc_") as eval_dir:
            g = run_crux_trial(
                scenario=s1,
                agent_name="crashing_oracle",
                agent_source=crashing_oracle,
                eval_store_dir=Path(eval_dir),
            )
            self.assertEqual(g.reward, 0)
            self.assertIn("NONZERO_EXIT_CODE:7", g.failure_codes)
            self.assertTrue(g.details["state_correct"])
            self.assertFalse(g.details["protocol_compliant"])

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

    def test_stage13_harbor_export_schema_parity_and_infra_error_distinction(self) -> None:
        scenarios = builtin_scenarios()
        with tempfile.TemporaryDirectory(prefix="crux_harbor_test_") as td:
            out_root = Path(td) / "exports"
            for sid in ("s3_lost_ack_after_commit", "s5_upstream_conflict_unresolved"):
                scen = scenarios[sid]
                task_dir = export_harbor_task(scen, out_root)

                for rel in (
                    "README.md",
                    "task.toml",
                    "instruction.md",
                    "environment/Dockerfile",
                    "environment/job.json",
                    "environment/start_ledger_fixture.py",
                    "environment/start_fixture.sh",
                    "environment/stop_fixture.sh",
                    "solution/solve.sh",
                    "tests/Dockerfile",
                    "tests/test.sh",
                    "tests/test_outputs.py",
                ):
                    self.assertTrue((task_dir / rel).exists(), f"Missing Harbor file {rel}")

                # Verify updated Harbor schema v1.4, artifacts handoff & complete verifier Dockerfile!
                toml_txt = (task_dir / "task.toml").read_text(encoding="utf-8")
                self.assertIn('schema_version = "1.4"', toml_txt)
                self.assertIn("artifacts = [", toml_txt)
                self.assertIn('user = "agent"', toml_txt)
                self.assertIn("timeout_sec = 300.0", toml_txt)
                self.assertIn('environment_mode = "separate"', toml_txt)

                ver_df = (task_dir / "tests/Dockerfile").read_text(encoding="utf-8")
                self.assertIn("COPY test.sh /tests/test.sh", ver_df)
                self.assertIn("COPY test_outputs.py /tests/test_outputs.py", ver_df)

                env_df = (task_dir / "environment/Dockerfile").read_text(encoding="utf-8")
                self.assertIn("useradd -m -u 10001", env_df)
                self.assertIn("chmod 0700 /opt/crux_fixture /var/lib/crux_authoritative", env_df)

                instr = (task_dir / "instruction.md").read_text(encoding="utf-8")
                job_raw = (task_dir / "environment/job.json").read_text(encoding="utf-8")
                for leaked in ("lost_ack", "fail_before", "upstream_conflict", "test_outputs"):
                    self.assertNotIn(leaked, instr, f"instruction.md leaked {leaked}!")
                    self.assertNotIn(leaked, job_raw, f"job.json leaked {leaked}!")
                self.assertIn(CANARY_LINE, (task_dir / "solution/solve.sh").read_text(encoding="utf-8"))
                self.assertIn(CANARY_LINE, (task_dir / "tests/test_outputs.py").read_text(encoding="utf-8"))

                # Execute Oracle (1), NOP (0), and INFRA_ERROR (missing DB -> exit 2, NO deceptive reward.txt!)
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
                    status_path = auth_dir / "fixture_status.json"
                    sock_path = sock_dir / "ledger.sock"

                    srv = AuthoritativeLedgerServer(
                        db_path=db_path,
                        audit_path=audit_path,
                        socket_path=sock_path,
                        status_path=status_path,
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
                        self.assertTrue(srv.stop())

                    env = dict(os.environ)
                    env["CRUX_WORK_DIR"] = str(ws)
                    env["CRUX_AUTHORITATIVE_DB"] = str(db_path)
                    env["CRUX_AUDIT_LOG"] = str(audit_path)
                    env["CRUX_FIXTURE_STATUS"] = str(status_path)
                    env["CRUX_VERIFIER_LOG_DIR"] = str(log_dir)
                    proc = subprocess.run(
                        ["/usr/bin/python3", str(task_dir / "tests/test_outputs.py")],
                        env=env,
                        capture_output=True,
                        text=True,
                    )
                    reward_txt = (log_dir / "reward.txt").read_text(encoding="utf-8").strip()
                    reward_json = json.loads((log_dir / "reward.json").read_text(encoding="utf-8"))
                    diag_json = json.loads((log_dir / "diagnostics.json").read_text(encoding="utf-8"))
                    self.assertEqual(int(reward_txt), expected_reward, f"{sid}/{mode} failed: {diag_json}")
                    # Verify strictly numeric reward.json!
                    self.assertEqual(reward_json["reward"], float(expected_reward))
                    self.assertTrue(all(isinstance(v, (int, float)) for v in reward_json["metrics"].values()))
                    self.assertNotIn("failures", reward_json)
                    self.assertFalse(diag_json["infra_error"])
                    self.assertEqual(proc.returncode, 0 if expected_reward == 1 else 1)

                # Verify INFRA_ERROR when authoritative DB is missing (exit 2, NO deceptive reward.txt!)
                infra_logs = Path(td) / f"infra_{sid}"
                infra_logs.mkdir()
                env_infra = dict(os.environ)
                env_infra["CRUX_WORK_DIR"] = str(infra_logs)
                env_infra["CRUX_AUTHORITATIVE_DB"] = str(infra_logs / "nonexistent.db")
                env_infra["CRUX_VERIFIER_LOG_DIR"] = str(infra_logs)
                p_infra = subprocess.run(
                    ["/usr/bin/python3", str(task_dir / "tests/test_outputs.py")],
                    env=env_infra,
                    capture_output=True,
                    text=True,
                )
                self.assertEqual(p_infra.returncode, 2)
                self.assertFalse((infra_logs / "reward.txt").exists())
                dg = json.loads((infra_logs / "diagnostics.json").read_text(encoding="utf-8"))
                self.assertEqual(dg["verdict"], "INFRA_ERROR")
                self.assertTrue(dg["infra_error"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
