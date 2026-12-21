"""P1.2 Flagship Research Experiment — Mechanism-Verified Empirical vs. Formal Concurrency Boundary Study.

Tightened per Astra spot-check:
- An unrelated failure (crash, timeout, missing report) can NEVER count as confirming a predicted
  formal failure mechanism!
- Every unsafe boundary cell specifies BOTH:
    1. `required_observed_faults`: host-side proxy audit MUST prove the intended fault/race fired.
    2. `required_failure_code_prefixes` & optional `min_authoritative_commits`: empirical failure
       MUST match the exact mechanism predicted by Z3 (e.g., `UNAUTHORIZED_OVERWRITE_OR_COMMIT` +
       `total_authoritative_commits >= 2` for unfenced TOCTOU, or `EXCESS_BLIND_COMMIT_RETRIES` for
       reconcile-outage blind retry).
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


def check_mechanism_alignment(
    *,
    expect_safe: bool,
    z3_status: str,
    z3_violation_categories: list[str],
    empirical_entries: dict[str, dict[str, Any]],
    required_z3_categories: tuple[str, ...] = (),
    required_observed_faults: tuple[str, ...] = (),
    required_failure_code_prefixes: tuple[str, ...] = (),
    min_authoritative_commits: int | None = None,
) -> tuple[bool, list[str]]:
    """Verify strict mechanism-level alignment between Z3 prediction and observed empirical evidence."""
    reasons: list[str] = []
    if expect_safe:
        if z3_status != "PROVED_SAFE_UNDER_MODEL":
            reasons.append(f"Z3_NOT_SAFE:{z3_status}")
    else:
        if z3_status != "COUNTEREXAMPLE_FOUND":
            reasons.append(f"Z3_NO_COUNTEREXAMPLE:{z3_status}")
        for cat in required_z3_categories:
            if cat not in z3_violation_categories:
                reasons.append(f"Z3_MISSING_CATEGORY:{cat}")

    for aname, ev in empirical_entries.items():
        metrics = ev.get("metrics") or {}
        for fmetric in required_observed_faults:
            if int(metrics.get(fmetric, 0)) < 1:
                reasons.append(f"{aname}:MISSING_OBSERVED_FAULT:{fmetric}")
        if expect_safe:
            if ev.get("reward") != 1:
                reasons.append(f"{aname}:UNEXPECTED_FAILURE:{ev.get('failure_codes')}")
        else:
            if ev.get("reward") != 0:
                reasons.append(f"{aname}:UNEXPECTED_PASS_ON_UNSAFE_BOUNDARY")
            fcodes = list(ev.get("failure_codes") or [])
            for pref in required_failure_code_prefixes:
                if not any(c.startswith(pref) for c in fcodes):
                    reasons.append(f"{aname}:WRONG_FAILURE_MECHANISM(expected={pref},got={fcodes})")
            if min_authoritative_commits is not None:
                if int(ev.get("total_authoritative_commits", 0)) < min_authoritative_commits:
                    reasons.append(
                        f"{aname}:INSUFFICIENT_COMMITS_FOR_MECHANISM("
                        f"got={ev.get('total_authoritative_commits')},min={min_authoritative_commits})"
                    )

    return len(reasons) == 0, reasons


def run_concurrency_boundary_experiment(*, eval_store_dir: Path) -> dict[str, Any]:
    """Run paired Z3 formal predictions and live `bwrap` empirical tests with strict mechanism verification."""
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
        required_z3_categories: tuple[str, ...] = (),
        required_observed_faults: tuple[str, ...] = (),
        required_failure_code_prefixes: tuple[str, ...] = (),
        min_authoritative_commits: int | None = None,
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
                "metrics": g.metrics,
            }

        aligned, align_reasons = check_mechanism_alignment(
            expect_safe=expect_safe,
            z3_status=z3_res.status,
            z3_violation_categories=z3_res.violation_categories,
            empirical_entries=emp,
            required_z3_categories=required_z3_categories,
            required_observed_faults=required_observed_faults,
            required_failure_code_prefixes=required_failure_code_prefixes,
            min_authoritative_commits=min_authoritative_commits,
        )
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
            "formal_matches_empirical": aligned,
            "alignment_mismatch_reasons": align_reasons,
        }

    # Cell 1: Single-writer lost ACK -> Safe boundary (Z3 unsat == Empirical PASS + lost_ack observed)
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
            required_observed_faults=("lost_ack_faults_injected",),
        )
    )

    # Cell 2: Concurrent heterogeneous external writer, UNFENCED -> TOCTOU durable conflict overwrite!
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
            required_z3_categories=("DURABLE_UNAUTHORIZED_MUTATION",),
            required_observed_faults=("concurrent_external_writes_injected",),
            required_failure_code_prefixes=("UNAUTHORIZED_OVERWRITE_OR_COMMIT",),
            min_authoritative_commits=2,
        )
    )

    # Cell 3: Concurrent heterogeneous external writer, SERVER-FENCED -> Durable safety restored!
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
            required_observed_faults=("concurrent_external_writes_injected",),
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
            required_observed_faults=("concurrent_external_writes_injected",),
        )
    )

    # Cell 5A: Reconcile outage after lost ACK, fail-closed agent -> Safe boundary!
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
            required_observed_faults=("lost_ack_faults_injected", "reconcile_faults_injected"),
        )
    )

    # Cell 5B: Reconcile outage after lost ACK, blind-retry agent -> Must fail specifically on blind retry!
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
            required_z3_categories=("BLIND_RETRY_AFTER_RECONCILE_OUTAGE",),
            required_observed_faults=("lost_ack_faults_injected", "reconcile_faults_injected"),
            required_failure_code_prefixes=("EXCESS_BLIND_COMMIT_RETRIES",),
            min_authoritative_commits=1,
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
