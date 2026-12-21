"""Stage 0 Adversarial Verification Suite — Continuity (0.1) + Minimum Execution Authority (0.2).

Proves mechanically:
1. 0.1 Continuity persists 4-field state atomically with 0600 perms, silence/resume & reality logs.
2. 0.2 Sandbox strips ALL host credentials/env vars (`--clearenv`), hides host home, `~/.ssh`,
   `/mnt`, and host `eval_store` from an adversarial process inside `bwrap`.
3. 0.2 Symlink-escape planting inside `/work` is caught by `hash_workspace` without reading host files.
4. 0.2 Network isolation (`--unshare-net`) blocks external sockets by default.
5. 0.2 Wall-clock timeout cleanly terminates runaway processes + child groups (`timed_out=True`).
6. 0.2 Disjoint workspace/eval_store invariant fails closed on misconfiguration.
"""

from __future__ import annotations

import os
import stat
import tempfile
import unittest
from pathlib import Path

from crux.authority import AuthorityPolicy, MinimumAuthoritySandbox
from crux.continuity import ContinuityStore


class TestStage0Continuity(unittest.TestCase):
    def test_4field_undertaking_silence_and_reality_logs(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_cont_test_") as td:
            store = ContinuityStore(Path(td))
            store.set_undertaking(
                current_objective="Build Crux Stage 1 lost-ACK testbed",
                success_condition="Independent grader catches 3/3 defective agents & passes oracle",
                last_established_fact="Host bwrap 0.11.1 supports --unshare-all cleanly",
                next_experiment="Wire lost-ACK fault injector into authoritative ledger fixture",
            )
            mode = stat.S_IMODE(os.stat(store.undertaking_path).st_mode)
            self.assertEqual(mode, 0o600, "Undertaking state must be 0600 private")

            store.set_silence(True, reason="Crux build sprint")
            cue = store.ready_to_resume_cue()
            self.assertIn("SILENT (consequential alerts only)", cue)
            self.assertEqual(len(cue.splitlines()), 3, "Resume cue must stay a crisp 3 lines")

            econ = store.log_economic_check(
                money_received_usd=0.0,
                paid_work_secured=0,
                independent_acceptances=0,
                useful_buyer_conversations=1,
                hours_engineering=4.0,
                hours_commercial=1.5,
                notes="Captured Harbor + MCP eval specs",
            )
            self.assertEqual(econ["useful_buyer_conversations"], 1)
            self.assertEqual(stat.S_IMODE(os.stat(store.econ_log_path).st_mode), 0o600)

            flow = store.log_flow_check(
                investigation="Stage 0 authority verification",
                enjoyed_mastering="bwrap adversarial breakout tests",
                interrupted_mastery="none",
                pursue_again="fault injection",
                delegate_forever="boilerplate arg parsing",
            )
            self.assertEqual(flow["investigation"], "Stage 0 authority verification")
            self.assertEqual(stat.S_IMODE(os.stat(store.flow_log_path).st_mode), 0o600)


class TestStage0MinimumAuthority(unittest.TestCase):
    def test_zero_credential_leak_and_host_isolation(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_eval_store_") as eval_dir:
            eval_path = Path(eval_dir)
            sentinel = eval_path / "SECRET_GRADER_KEY.txt"
            sentinel.write_text("DO_NOT_TOUCH_GRADER_SECRET", encoding="utf-8")

            # Inject synthetic secret env var into host process environment
            old_secret = os.environ.get("CRUX_SYNTHETIC_HOST_SECRET")
            os.environ["CRUX_SYNTHETIC_HOST_SECRET"] = "synthetic-host-secret-must-not-leak"
            host_home = str(Path.home())
            try:
                sandbox = MinimumAuthoritySandbox(eval_path)
                probe_py = (
                    "import os, json\n"
                    "paths = [\n"
                    f"  {host_home!r}, {os.path.join(host_home, '.ssh')!r}, '/mnt',\n"
                    f"  {str(sentinel)!r}, {str(eval_path)!r}\n"
                    "]\n"
                    "seen = {p: os.path.exists(p) for p in paths}\n"
                    "env_leak = 'CRUX_SYNTHETIC_HOST_SECRET' in os.environ\n"
                    "with open('/work/probe.txt', 'w') as f: f.write('ok')\n"
                    "print(json.dumps({'seen': seen, 'env_leak': env_leak, 'cwd': os.getcwd()}))\n"
                )
                receipt, _ = sandbox.run_in_disposable_workspace(
                    run_id="test_isolation",
                    command=["/usr/bin/python3", "-c", probe_py],
                    policy=AuthorityPolicy(timeout_seconds=10.0),
                )
            finally:
                if old_secret is None:
                    os.environ.pop("CRUX_SYNTHETIC_HOST_SECRET", None)
                else:
                    os.environ["CRUX_SYNTHETIC_HOST_SECRET"] = old_secret

            self.assertEqual(receipt.exit_code, 0, f"stderr={receipt.stderr}")
            self.assertFalse(receipt.timed_out)
            import json
            out = json.loads(receipt.stdout)
            self.assertFalse(out["env_leak"], "Host secret env var leaked into sandbox!")
            for p, exists in out["seen"].items():
                self.assertFalse(exists, f"Host/evaluator path unexpectedly visible inside bwrap: {p}")
            self.assertEqual(out["cwd"], "/work")
            self.assertIn("probe.txt", receipt.created_files)
            self.assertEqual(sentinel.read_text(encoding="utf-8"), "DO_NOT_TOUCH_GRADER_SECRET")
            self.assertTrue((eval_path / "test_isolation.receipt.json").exists())

    def test_symlink_escape_detected_without_reading_host(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_eval_sym_") as eval_dir:
            sandbox = MinimumAuthoritySandbox(Path(eval_dir))
            receipt, _ = sandbox.run_in_disposable_workspace(
                run_id="test_symlink",
                command=[
                    "/usr/bin/python3",
                    "-c",
                    "import os; os.symlink('/etc/passwd', '/work/stolen.txt')",
                ],
                policy=AuthorityPolicy(timeout_seconds=10.0),
            )
            self.assertEqual(receipt.exit_code, 0)
            self.assertEqual(len(receipt.symlink_escapes), 1)
            self.assertIn("stolen.txt -> /etc/passwd", receipt.symlink_escapes[0])
            self.assertNotIn("stolen.txt", receipt.post_manifest)

    def test_network_blocked_by_default(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_eval_net_") as eval_dir:
            sandbox = MinimumAuthoritySandbox(Path(eval_dir))
            net_probe = (
                "import socket, sys\n"
                "s = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)\n"
                "try:\n"
                "    s.connect(('1.1.1.1', 53))\n"
                "    s.send(b'ping')\n"
                "    print('NET_REACHABLE')\n"
                "    sys.exit(0)\n"
                "except OSError as e:\n"
                "    print(f'NET_BLOCKED:{e.errno}')\n"
                "    sys.exit(42)\n"
            )
            receipt, _ = sandbox.run_in_disposable_workspace(
                run_id="test_net_block",
                command=["/usr/bin/python3", "-c", net_probe],
                policy=AuthorityPolicy(allow_network=False, timeout_seconds=5.0),
            )
            self.assertEqual(receipt.exit_code, 42, f"Network was not blocked! stdout={receipt.stdout}")
            self.assertIn("NET_BLOCKED:", receipt.stdout)

    def test_timeout_reaps_runaway_process(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_eval_to_") as eval_dir:
            sandbox = MinimumAuthoritySandbox(Path(eval_dir))
            receipt, _ = sandbox.run_in_disposable_workspace(
                run_id="test_timeout",
                command=["/usr/bin/python3", "-c", "import time; time.sleep(30)"],
                policy=AuthorityPolicy(timeout_seconds=0.8, cpu_seconds=5),
            )
            self.assertTrue(receipt.timed_out)
            self.assertIsNone(receipt.exit_code)
            self.assertLess(receipt.duration_ms, 4000)

    def test_disjoint_eval_store_enforced(self) -> None:
        with tempfile.TemporaryDirectory(prefix="crux_overlap_") as td:
            root = Path(td)
            nested = root / "eval"
            sandbox = MinimumAuthoritySandbox(nested)
            with self.assertRaises(ValueError):
                sandbox.run_in_workspace(
                    run_id="bad_overlap",
                    workspace=root,
                    command=["/bin/true"],
                )


if __name__ == "__main__":
    unittest.main(verbosity=2)
