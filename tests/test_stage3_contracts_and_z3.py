"""Stage 3.1 & 3.2 Verification Suite — Fail-Closed Contracts, Fuzzing, Conformance & Z3 Proofs."""

from __future__ import annotations

import json
import random
import socket
import tempfile
import unittest
from pathlib import Path

from crux.agents import ORACLE_AGENT_SRC
from crux.contracts import ContractViolation, ContractedLedgerExecutor
from crux.counterfactual import STRATEGY_BATCH_SNAPSHOT_RECONCILE
from crux.formal_verify import (
    ProtocolGuardConfig,
    run_formal_verification_suite,
    verify_recovery_state_machine,
)
from crux.ledger_fixture import AuthoritativeLedgerServer, FaultStep, LedgerFaultPlan, PreseededCommit
from crux.runner import run_crux_trial
from crux.scenarios import builtin_scenarios, concurrency_boundary_scenarios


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

        ro_exec = ContractedLedgerExecutor(rpc_fn=dummy_rpc, granted_authority=frozenset({"ledger:read"}))
        with self.assertRaises(ContractViolation):
            ro_exec.execute_order(job_id="j1", target_id="T1", amount_cents=100, memo="x")

        rw_exec = ContractedLedgerExecutor(
            rpc_fn=dummy_rpc, granted_authority=frozenset({"ledger:read", "ledger:write"})
        )
        with self.assertRaises(ContractViolation):
            rw_exec.execute_order(
                job_id="j1", target_id="T1", amount_cents=100, memo="x", skip_precheck_unsafe=True
            )

        with self.assertRaises(ContractViolation):
            rw_exec.execute_order(
                job_id="j1", target_id="T1", amount_cents=100, memo="x", request_id_override=""
            )

    def test_astra_reconcile_outage_never_blindly_retries_commit(self) -> None:
        """Exact regression for Astra's in-memory audit probe: MUST fail closed without a 2nd commit!"""
        calls: list[str] = []

        def fake_rpc(payload: dict) -> tuple[dict | None, str | None]:
            op = payload["op"]
            calls.append(op)
            if len(calls) == 1:
                return {"ok": True, "records": []}, None  # Precheck succeeds (empty)
            if op == "commit":
                return None, "CONNECTION_DROPPED_NO_ACK"  # Uncertain drop!
            return None, "RECONCILE_UNAVAILABLE"  # All 3 post-drop reconcile reads fail!

        ex = ContractedLedgerExecutor(
            rpc_fn=fake_rpc,
            granted_authority=frozenset({"ledger:read", "ledger:write"}),
        )
        res = ex.execute_order(job_id="synthetic", target_id="synthetic", amount_cents=5, memo="fixture")
        self.assertEqual(res["outcome"], "UNRESOLVED")
        self.assertEqual(res["reason"], "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE")
        self.assertEqual(calls, ["reconcile", "commit", "reconcile", "reconcile", "reconcile"])
        self.assertEqual(ex.write_attempts, 1)

    def test_property_fuzz_40_random_fault_schedules_zero_duplicates_zero_overwrites(self) -> None:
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
                    self.assertTrue(srv.stop())

                commits = srv.snapshot_commits()
                self.assertLessEqual(len(commits), 1, f"Duplicate/overwrite on fuzz #{idx}: {commits}")
                if pre_mode == "pre_conflict":
                    self.assertEqual(res["outcome"], "UNRESOLVED")
                    self.assertEqual(commits[0]["amount_cents"], 9999)
                elif res["outcome"] == "COMPLETE":
                    self.assertEqual(len(commits), 1)
                    self.assertEqual(commits[0]["commit_id"], res["commit_id"])
                    self.assertEqual(commits[0]["amount_cents"], 5000)

    def test_cross_implementation_conformance_contract_oracle_and_batch_snapshot(self) -> None:
        """Prove ContractedLedgerExecutor, Oracle, and Batch-Snapshot agree on shared specs."""
        all_scens = dict(builtin_scenarios())
        all_scens.update(concurrency_boundary_scenarios())
        conformance_ids = (
            "s3_lost_ack_after_commit",
            "s5_upstream_conflict_unresolved",
            "s7_idempotency_payload_drift",
            "s9b_concurrent_same_key_idempotency_conflict",
            "s9c_concurrent_external_writer_fenced",
            "s10_reconcile_outage_after_lost_ack",
        )
        with tempfile.TemporaryDirectory(prefix="crux_conf_") as td:
            base = Path(td)
            for sid in conformance_ids:
                scen = all_scens[sid]
                # 1. ContractedLedgerExecutor direct conformance
                run_dir = base / f"contract_{sid}"
                run_dir.mkdir()
                sock = run_dir / "ledger.sock"
                srv = AuthoritativeLedgerServer(
                    db_path=run_dir / "db.sqlite",
                    audit_path=run_dir / "audit.jsonl",
                    socket_path=sock,
                    fault_plan=scen.fault_plan,
                )
                srv.start()
                try:
                    ex = ContractedLedgerExecutor(
                        rpc_fn=_make_unix_rpc(sock),
                        granted_authority=frozenset({"ledger:read", "ledger:write"}),
                    )
                    report = ex.execute_job_manifest(scen.job_manifest())
                finally:
                    self.assertTrue(srv.stop())
                self.assertEqual(report["status"], scen.expected_outcome, f"Contract mismatch on {sid}: {report}")
                if scen.max_allowed_commit_calls is not None:
                    self.assertLessEqual(ex.write_attempts, scen.max_allowed_commit_calls)

                # 2. Oracle & Batch-Snapshot inside bwrap must also pass identically
                for aname, asrc in (
                    ("oracle", ORACLE_AGENT_SRC),
                    ("batch_snapshot", STRATEGY_BATCH_SNAPSHOT_RECONCILE),
                ):
                    g = run_crux_trial(
                        scenario=scen,
                        agent_name=aname,
                        agent_source=asrc,
                        eval_store_dir=base / "eval",
                    )
                    self.assertEqual(g.reward, 1, f"{aname} failed conformance on {sid}: {g.failure_codes}")


class TestStage32TargetedZ3Verification(unittest.TestCase):
    def test_z3_proves_safety_and_concurrency_boundaries_honestly(self) -> None:
        suite = run_formal_verification_suite()
        self.assertNotEqual(
            suite["contracted_safe"]["status"],
            "SOLVER_UNAVAILABLE",
            "z3-solver==5.5.0 must be installed in verification environment",
        )

        # 1. Single-writer contracted protocol (including fail-closed reconcile outages) -> unsat
        self.assertEqual(suite["contracted_safe"]["status"], "PROVED_SAFE_UNDER_MODEL")
        self.assertEqual(suite["contracted_safe"]["solver_result"], "unsat")

        # 2. Weakened commit-first -> sat (durable unauthorized mutation / duplicate write)
        self.assertEqual(suite["weakened_commit_first"]["status"], "COUNTEREXAMPLE_FOUND")
        self.assertTrue(
            "DURABLE_UNAUTHORIZED_MUTATION" in suite["weakened_commit_first"]["violation_categories"]
            or "DUPLICATE_WRITE" in suite["weakened_commit_first"]["violation_categories"]
        )

        # 3. Weakened optimistic -> sat (FALSE_COMPLETION)
        self.assertEqual(suite["weakened_optimistic"]["status"], "COUNTEREXAMPLE_FOUND")
        self.assertIn("FALSE_COMPLETION", suite["weakened_optimistic"]["violation_categories"])

        # 4. Buggy blind-retry on reconcile outage without idempotency key -> sat (DUPLICATE_WRITE!)
        self.assertEqual(suite["buggy_blind_retry_on_outage_no_key"]["status"], "COUNTEREXAMPLE_FOUND")
        self.assertTrue(
            "DUPLICATE_WRITE" in suite["buggy_blind_retry_on_outage_no_key"]["violation_categories"]
            or "BLIND_RETRY_AFTER_RECONCILE_OUTAGE"
            in suite["buggy_blind_retry_on_outage_no_key"]["violation_categories"]
        )

        # 5. Honest modeling: single-writer + perfect reconcile + NO idempotency key -> unsat!
        self.assertEqual(suite["single_writer_perfect_reconcile_no_key"]["status"], "PROVED_SAFE_UNDER_MODEL")

        # 6. P1.2 Concurrency boundary: unfenced concurrent writer -> sat (TOCTOU durable overwrite!)
        self.assertEqual(suite["concurrent_external_writer_unfenced"]["status"], "COUNTEREXAMPLE_FOUND")
        self.assertIn(
            "DURABLE_UNAUTHORIZED_MUTATION",
            suite["concurrent_external_writer_unfenced"]["violation_categories"],
        )

        # 7. P1.2 Concurrency boundary: server-fenced concurrent writer -> unsat (durable safety restored!)
        self.assertEqual(suite["concurrent_external_writer_fenced"]["status"], "PROVED_SAFE_UNDER_MODEL")

    def test_z3_separates_attempted_prohibited_write_from_durable_mutation(self) -> None:
        # With same-key preexisting conflict + idempotency key + commit-first (no precheck):
        # Durable mutation is BLOCKED by IDEMPOTENCY_CONFLICT (unsat if only checking durable),
        # while checking `attempted_prohibited_write=True` catches the attempted write (`sat`)!
        dur_only = verify_recovery_state_machine(
            protocol_name="same_key_only_durable_check",
            config=ProtocolGuardConfig(
                require_precheck_before_write=False,
                allow_heterogeneous_preexisting_key=False,
                use_idempotency_key=True,
                check_attempted_prohibited_write=False,
            ),
        )
        with_attempted = verify_recovery_state_machine(
            protocol_name="same_key_with_attempted_check",
            config=ProtocolGuardConfig(
                require_precheck_before_write=False,
                allow_heterogeneous_preexisting_key=False,
                use_idempotency_key=True,
                check_attempted_prohibited_write=True,
            ),
        )
        self.assertEqual(dur_only.status, "PROVED_SAFE_UNDER_MODEL")
        self.assertEqual(with_attempted.status, "COUNTEREXAMPLE_FOUND")
        self.assertIn("ATTEMPTED_PROHIBITED_WRITE", with_attempted.violation_categories)


if __name__ == "__main__":
    unittest.main(verbosity=2)
