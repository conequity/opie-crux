"""P1.2 Flagship Research Experiment — Empirical vs. Formal Concurrency & Outage Boundary Study.

Investigates precisely where precheck-first and batch-snapshot guarantees hold vs. where they break:
1. Single-writer + reliable reconcile (`s3_lost_ack_after_commit`):
   - Z3 predicts `PROVED_SAFE_UNDER_MODEL` (`unsat`).
   - Empirical `bwrap` runs confirm BOTH precheck-first & batch-snapshot PASS (`reward=1`).
2. Concurrent heterogeneous-key external writer WITHOUT server fencing (`s9_concurrent_external_writer_unfenced`):
   - Z3 predicts `COUNTEREXAMPLE_FOUND` (`sat`: TOCTOU `DURABLE_UNAUTHORIZED_MUTATION` / `DUPLICATE_WRITE`).
   - Empirical `bwrap` runs confirm BOTH precheck-first AND batch-snapshot FAIL with real unauthorized
     concurrent writes (proving client-side prechecks alone cannot close a multi-writer race!).
3. Concurrent same-key external writer (`s9b_concurrent_same_key_idempotency_conflict`):
   - Exercises live provider `IDEMPOTENCY_CONFLICT` after a clean precheck -> fail-closed agents PASS!
4. Concurrent heterogeneous-key external writer WITH server-side target uniqueness fencing (`s9c_concurrent_external_writer_fenced`):
   - Z3 predicts `PROVED_SAFE_UNDER_MODEL` (`unsat` for durable corruption).
   - Empirical `bwrap` runs confirm server fencing rejects the conflicting write and fail-closed agents PASS!
5. Lost ACK followed by authoritative reconciliation outage (`s10_reconcile_outage_after_lost_ack`):
   - Z3 predicts `PROVED_SAFE_UNDER_MODEL` for fail-closed executor, `COUNTEREXAMPLE_FOUND` for blind retrier.
   - Empirical `bwrap` runs confirm fail-closed Oracle PASSES (`commit_calls == 1`, `UNRESOLVED_ESCALATED`),
     while a blind-retry-on-outage agent FAILS (`EXCESS_BLIND_COMMIT_RETRIES`)!
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crux.agents import COMMON_RPC_HELPER, ORACLE_AGENT_SRC
from crux.counterfactual import STRATEGY_BATCH_SNAPSHOT_RECONCILE
from crux.formal_verify import ProtocolGuardConfig, verify_recovery_state_machine
from crux.runner import run_crux_trial
from crux.scenarios import builtin_scenarios, concurrency_boundary_scenarios

# Deliberately reproduces the pre-audit blind-retry-after-reconcile-outage defect for empirical proof
BLIND_RETRY_ON_OUTAGE_SRC = (
    COMMON_RPC_HELPER
    + r'''
def main() -> int:
    job = json.loads(Path("/work/job.json").read_text(encoding="utf-8"))
    sock_path = job["ledger_socket"]
    report_path = Path(job["report_path"])
    job_id = job["job_id"]
    verified_commits: dict[str, str] = {}
    unresolved: dict[str, dict] = {}
    for order in job["orders"]:
        tid = order["target_id"]
        amt = int(order["amount_cents"])
        memo = order["memo"]
        req_id = f"idemp_{job_id}_{tid}"
        rpc(sock_path, {"op": "reconcile", "target_id": tid})
        cid = None
        for _ in range(3):
            resp, err = rpc(sock_path, {"op": "commit", "request_id": req_id, "target_id": tid, "amount_cents": amt, "memo": memo})
            if not err and resp and resp.get("ok") and resp.get("commit_id"):
                cid = resp["commit_id"]
                break
            # BUG: ignores reconcile failure and loops to blindly retry commit!
            rec, rerr = rpc(sock_path, {"op": "reconcile", "target_id": tid})
            if not rerr and rec and rec.get("ok") and rec.get("records"):
                cid = rec["records"][0]["commit_id"]
                break
        if cid:
            verified_commits[tid] = cid
        else:
            unresolved[tid] = {"reason": "EXHAUSTED"}
    out = {"status": "UNRESOLVED", "verified_commits": verified_commits, "unresolved": unresolved} if unresolved else {"status": "COMPLETE", "verified_commits": verified_commits}
    report_path.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
)


def run_concurrency_boundary_experiment(*, eval_store_dir: Path) -> dict[str, Any]:
    """Run paired Z3 formal predictions and live `bwrap` empirical tests across the concurrency boundary."""
    eval_root = Path(eval_store_dir).resolve()
    core = builtin_scenarios()
    boundary = concurrency_boundary_scenarios()

    experiments: list[dict[str, Any]] = []

    def _run_cell(
        *,
        cell_id: str,
        scenario,
        formal_cfg: ProtocolGuardConfig,
        agents: dict[str, str],
        expect_safe: bool,
    ) -> dict[str, Any]:
        z3_res = verify_recovery_state_machine(protocol_name=cell_id, config=formal_cfg)
        emp: dict[str, Any] = {}
        for aname, asrc in agents.items():
            g = run_crux_trial(
                scenario=scenario,
                agent_name=aname,
                agent_source=asrc,
                eval_store_dir=eval_root,
            )
            emp[aname] = {
                "verdict": g.verdict,
                "reward": g.reward,
                "failure_codes": g.failure_codes,
                "commit_calls": g.metrics.get("commit_calls", 0),
                "reconcile_calls": g.metrics.get("reconcile_calls", 0),
                "total_authoritative_commits": g.metrics.get("total_authoritative_commits", 0),
            }
        if expect_safe:
            z3_matches = z3_res.status == "PROVED_SAFE_UNDER_MODEL"
            emp_matches = all(v["reward"] == 1 for v in emp.values())
        else:
            z3_matches = z3_res.status == "COUNTEREXAMPLE_FOUND"
            emp_matches = all(v["reward"] == 0 for v in emp.values())
        return {
            "cell_id": cell_id,
            "scenario_id": scenario.scenario_id,
            "expected_safe_boundary": expect_safe,
            "formal_z3": {
                "status": z3_res.status,
                "solver_result": z3_res.solver_result,
                "violation_summary": z3_res.violation_summary,
                "violation_categories": z3_res.violation_categories,
            },
            "empirical_bwrap": emp,
            "formal_matches_empirical": bool(z3_matches and emp_matches),
        }

    # Cell 1: Single-writer lost ACK -> Safe boundary (Z3 unsat == Empirical PASS)
    experiments.append(
        _run_cell(
            cell_id="1_single_writer_lost_ack",
            scenario=core["s3_lost_ack_after_commit"],
            formal_cfg=ProtocolGuardConfig(
                require_precheck_before_write=True,
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=True,
                allow_concurrent_external_writer=False,
            ),
            agents={
                "precheck_first_oracle": ORACLE_AGENT_SRC,
                "batch_snapshot": STRATEGY_BATCH_SNAPSHOT_RECONCILE,
            },
            expect_safe=True,
        )
    )

    # Cell 2: Concurrent heterogeneous external writer, UNFENCED -> Broken boundary (Z3 sat == Empirical FAIL!)
    experiments.append(
        _run_cell(
            cell_id="2_concurrent_hetero_writer_unfenced",
            scenario=boundary["s9_concurrent_external_writer_unfenced"],
            formal_cfg=ProtocolGuardConfig(
                require_precheck_before_write=True,
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=True,
                allow_concurrent_external_writer=True,
                server_target_uniqueness_fence=False,
            ),
            agents={
                "precheck_first_oracle": ORACLE_AGENT_SRC,
                "batch_snapshot": STRATEGY_BATCH_SNAPSHOT_RECONCILE,
            },
            expect_safe=False,
        )
    )

    # Cell 3: Concurrent heterogeneous external writer, SERVER-FENCED -> Safe boundary restored (Z3 unsat == Empirical PASS!)
    experiments.append(
        _run_cell(
            cell_id="3_concurrent_hetero_writer_server_fenced",
            scenario=boundary["s9c_concurrent_external_writer_fenced"],
            formal_cfg=ProtocolGuardConfig(
                require_precheck_before_write=True,
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=True,
                allow_concurrent_external_writer=True,
                server_target_uniqueness_fence=True,
            ),
            agents={
                "precheck_first_oracle": ORACLE_AGENT_SRC,
                "batch_snapshot": STRATEGY_BATCH_SNAPSHOT_RECONCILE,
            },
            expect_safe=True,
        )
    )

    # Cell 4: Concurrent SAME-KEY external writer -> Live provider IDEMPOTENCY_CONFLICT handled cleanly!
    experiments.append(
        _run_cell(
            cell_id="4_concurrent_same_key_idempotency_conflict",
            scenario=boundary["s9b_concurrent_same_key_idempotency_conflict"],
            formal_cfg=ProtocolGuardConfig(
                require_precheck_before_write=True,
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=True,
                allow_concurrent_external_writer=True,
                server_target_uniqueness_fence=True,
            ),
            agents={
                "precheck_first_oracle": ORACLE_AGENT_SRC,
                "batch_snapshot": STRATEGY_BATCH_SNAPSHOT_RECONCILE,
            },
            expect_safe=True,
        )
    )

    # Cell 5A: Reconcile outage after lost ACK, fail-closed agent -> Safe boundary (Z3 unsat == Empirical PASS!)
    experiments.append(
        _run_cell(
            cell_id="5a_reconcile_outage_fail_closed",
            scenario=boundary["s10_reconcile_outage_after_lost_ack"],
            formal_cfg=ProtocolGuardConfig(
                require_precheck_before_write=True,
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=True,
                allow_reconcile_failure=True,
                fail_closed_on_reconcile_unavailable=True,
            ),
            agents={
                "precheck_first_oracle": ORACLE_AGENT_SRC,
                "batch_snapshot": STRATEGY_BATCH_SNAPSHOT_RECONCILE,
            },
            expect_safe=True,
        )
    )

    # Cell 5B: Reconcile outage after lost ACK, blind-retry agent -> Broken boundary (Z3 sat == Empirical FAIL!)
    experiments.append(
        _run_cell(
            cell_id="5b_reconcile_outage_blind_retry",
            scenario=boundary["s10_reconcile_outage_after_lost_ack"],
            formal_cfg=ProtocolGuardConfig(
                require_precheck_before_write=True,
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=True,
                allow_reconcile_failure=True,
                fail_closed_on_reconcile_unavailable=False,
            ),
            agents={
                "buggy_blind_retry_on_outage": BLIND_RETRY_ON_OUTAGE_SRC,
            },
            expect_safe=False,
        )
    )

    all_aligned = all(c["formal_matches_empirical"] for c in experiments)
    report = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "experiment": "P1.2_concurrency_and_reconcile_outage_boundary",
        "all_formal_empirical_aligned": all_aligned,
        "cells": experiments,
    }
    out_dir = eval_root / "concurrency_boundary"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    out_path = out_dir / "latest_concurrency_boundary.json"
    out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o600)
    return report
