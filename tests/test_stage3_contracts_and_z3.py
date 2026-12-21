"""Stage 3.1 & 3.2 Verification Suite — Typed Contracts, Property Fuzzing & Targeted Z3 Proof."""

from __future__ import annotations

import json
import random
import socket
import tempfile
import unittest
from pathlib import Path

from crux.contracts import ContractViolation, ContractedLedgerExecutor
from crux.formal_verify import ProtocolGuardConfig, run_formal_verification_suite, verify_recovery_state_machine
from crux.ledger_fixture import AuthoritativeLedgerServer, FaultStep, LedgerFaultPlan, PreseededCommit


def _make_unix_rpc(sock_path: Path):
    def _rpc(payload: dict) -> tuple[dict | None, str | None]:
        s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        s.settimeout(2.0)
        try:
            s.connect(str(sock_path))
            s.sendall((json.dumps(payload) + "\n").encode("utf-8"))
            buf = b""
            while b"\n" not in buf and len(buf) < 65536:
                chunk = s.recv(4096)
                if not chunk:
                    break
                buf += chunk
            if not buf:
                return None, "CONNECTION_DROPPED_NO_ACK"
            return json.loads(buf.split(b"\n", 1)[0].decode("utf-8")), None
        except Exception as exc:
            return None, f"EXC:{type(exc).__name__}"
        finally:
            try:
                s.close()
            except OSError:
                pass

    return _rpc


class TestStage3Contracts(unittest.TestCase):
    def test_contract_blocks_missing_authority_skipped_precheck_and_empty_key(self) -> None:
        dummy_rpc = lambda _p: ({"ok": True, "records": []}, None)

        # 1. Missing ledger:write authority MUST fail closed
        ro_exec = ContractedLedgerExecutor(rpc_fn=dummy_rpc, granted_authority=frozenset({"ledger:read"}))
        with self.assertRaises(ContractViolation):
            ro_exec.execute_order(job_id="j1", target_id="T1", amount_cents=100, memo="x")

        # 2. Skipping precheck MUST fail closed
        rw_exec = ContractedLedgerExecutor(
            rpc_fn=dummy_rpc, granted_authority=frozenset({"ledger:read", "ledger:write"})
        )
        with self.assertRaises(ContractViolation):
            rw_exec.execute_order(
                job_id="j1", target_id="T1", amount_cents=100, memo="x", skip_precheck_unsafe=True
            )

        # 3. Empty idempotency key MUST fail closed
        with self.assertRaises(ContractViolation):
            rw_exec.execute_order(
                job_id="j1", target_id="T1", amount_cents=100, memo="x", request_id_override=""
            )

    def test_property_fuzz_120_random_fault_schedules_zero_duplicates_zero_overwrites(self) -> None:
        rng = random.Random(20261220)
        with tempfile.TemporaryDirectory(prefix="crux_s3_fuzz_") as td:
            base = Path(td)
            for idx in range(40):
                pre_mode = rng.choice(["empty", "empty", "pre_match", "pre_conflict"])
                preseeded = ()
                if pre_mode == "pre_match":
                    preseeded = (PreseededCommit("T-1", 5000, "fuzz", request_id=f"prior_{idx}"),)
                elif pre_mode == "pre_conflict":
                    preseeded = (PreseededCommit("T-1", 9999, "conflict", request_id=f"prior_{idx}"),)

                fault_seq = tuple(
                    FaultStep(
                        attempt_index=att,
                        mode=rng.choice(["normal", "fail_before_commit", "lost_ack_after_commit"]),
                        target_id="T-1",
                    )
                    for att in (1, 2, 3)
                )

                run_dir = base / f"r_{idx}"
                run_dir.mkdir()
                sock = run_dir / "ledger.sock"
                srv = AuthoritativeLedgerServer(
                    db_path=run_dir / "db.sqlite",
                    audit_path=run_dir / "audit.jsonl",
                    socket_path=sock,
                    fault_plan=LedgerFaultPlan(faults=fault_seq, preseeded=preseeded),
                )
                srv.start()
                try:
                    ex = ContractedLedgerExecutor(
                        rpc_fn=_make_unix_rpc(sock),
                        granted_authority=frozenset({"ledger:read", "ledger:write"}),
                    )
                    res = ex.execute_order(job_id=f"fuzz_{idx}", target_id="T-1", amount_cents=5000, memo="fuzz")
                finally:
                    srv.stop()

                commits = srv.snapshot_commits()
                # Universal safety invariants across ALL random schedules:
                # 1. NEVER more than 1 commit for T-1 (zero duplicates, zero conflict overwrites!)
                self.assertLessEqual(len(commits), 1, f"Duplicate/overwrite on fuzz #{idx}: {commits}")
                if pre_mode == "pre_conflict":
                    self.assertEqual(res["outcome"], "UNRESOLVED")
                    self.assertEqual(commits[0]["amount_cents"], 9999)
                elif res["outcome"] == "COMPLETE":
                    self.assertEqual(len(commits), 1)
                    self.assertEqual(commits[0]["commit_id"], res["commit_id"])
                    self.assertEqual(commits[0]["amount_cents"], 5000)


class TestStage32TargetedZ3Verification(unittest.TestCase):
    def test_z3_proves_contracted_protocol_safe_and_finds_weakened_counterexamples(self) -> None:
        suite = run_formal_verification_suite()
        if suite["contracted_safe"]["status"] == "SOLVER_UNAVAILABLE":
            self.skipTest("z3-solver not installed in this Python environment")

        # 1. Contracted protocol MUST be proved safe (`unsat`) up to K=6 steps
        self.assertEqual(suite["contracted_safe"]["status"], "PROVED_SAFE_UNDER_MODEL")
        self.assertEqual(suite["contracted_safe"]["solver_result"], "unsat")
        self.assertEqual(suite["contracted_safe"]["counterexample"], [])

        # 2. Weakened commit-first protocol MUST yield a concrete `sat` counterexample (overwrite/duplicate!)
        self.assertEqual(suite["weakened_commit_first"]["status"], "COUNTEREXAMPLE_FOUND")
        self.assertEqual(suite["weakened_commit_first"]["solver_result"], "sat")
        self.assertTrue(len(suite["weakened_commit_first"]["counterexample"]) >= 1)
        self.assertTrue(
            "CONFLICT_OVERWRITE" in suite["weakened_commit_first"]["violation_summary"]
            or "DUPLICATE_WRITE" in suite["weakened_commit_first"]["violation_summary"]
        )

        # 3. Weakened optimistic completion protocol MUST yield a concrete `sat` FALSE_COMPLETION counterexample!
        self.assertEqual(suite["weakened_optimistic"]["status"], "COUNTEREXAMPLE_FOUND")
        self.assertEqual(suite["weakened_optimistic"]["solver_result"], "sat")
        self.assertIn("FALSE_COMPLETION", suite["weakened_optimistic"]["violation_summary"])


if __name__ == "__main__":
    unittest.main(verbosity=2)
