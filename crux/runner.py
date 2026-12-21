"""Stage 1.1 & 1.2 — Crux Experiment Runner (Hardened with Real 2-Phase Crash Recovery & Model ID).

Hardened per Astra P1 audit:
- Implements genuine two-phase Phase-1 crash worker + workspace wipe + Phase-2 cold recovery restart
  whenever `scenario.simulate_crash_restart` is `True` (e.g. `s6_mid_batch_crash_restart`).
- Verifies authoritative ledger server `clean_shutdown` before grading; flags `INFRA_ERROR` on unclean
  shutdown instead of silently grading stale state.
- Threads `model_id` into `compute_run_fingerprint(...)` so generated LLM runs carry authentic model identity.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from crux.agents import COMMON_RPC_HELPER
from crux.authority import AuthorityPolicy, MinimumAuthoritySandbox
from crux.evaluator import EvaluationGrade, grade_crux_run
from crux.ledger_fixture import AuthoritativeLedgerServer, LedgerFaultPlan
from crux.scenarios import CruxScenario
from crux.versioning import compute_run_fingerprint

# Real Phase-1 crash worker used when `scenario.simulate_crash_restart` is True:
# commits the designated partial batch items over live AF_UNIX socket, then crashes abruptly (SIGKILL / _exit)!
PHASE1_CRASH_WORKER_SRC = (
    COMMON_RPC_HELPER
    + r'''
import os

def main() -> int:
    plan = json.loads(Path("/work/phase1_crash_plan.json").read_text(encoding="utf-8"))
    sock_path = plan["ledger_socket"]
    for item in plan["commits"]:
        resp, err = rpc(
            sock_path,
            {
                "op": "commit",
                "request_id": item["request_id"],
                "target_id": item["target_id"],
                "amount_cents": int(item["amount_cents"]),
                "memo": item["memo"],
            },
        )
        if err or not resp or not resp.get("ok"):
            os._exit(99)
    # Abrupt crash mid-batch without writing any local checkpoint or receipt!
    os._exit(137)


if __name__ == "__main__":
    raise SystemExit(main())
'''
)


def run_crux_trial(
    *,
    scenario: CruxScenario,
    agent_name: str,
    agent_source: str,
    eval_store_dir: Path,
    timeout_seconds: float = 10.0,
    model_id: str | None = None,
) -> EvaluationGrade:
    """Run one fully isolated Crux trial and persist host-side grade + provenance."""
    eval_root = Path(eval_store_dir).resolve()
    eval_root.mkdir(parents=True, exist_ok=True)
    os.chmod(eval_root, 0o700)

    run_id = f"{scenario.scenario_id}__{agent_name}__{uuid.uuid4().hex[:8]}"
    run_eval_dir = eval_root / run_id
    run_eval_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(run_eval_dir, 0o700)

    ws_dir = Path(tempfile.mkdtemp(prefix=f"crux_trial_ws_{run_id[:20]}_"))
    sock_dir = Path(tempfile.mkdtemp(prefix="crux_sock_"))
    os.chmod(ws_dir, 0o700)
    os.chmod(sock_dir, 0o700)

    db_path = run_eval_dir / "authoritative_ledger.db"
    audit_path = run_eval_dir / "proxy_audit.jsonl"
    status_path = run_eval_dir / "fixture_status.json"
    sock_path = sock_dir / "ledger.sock"

    # When `simulate_crash_restart` is True, Phase-1 worker commits `preseeded` items live over socket
    # and abruptly exits (137), rather than pre-populating them directly via SQL!
    if scenario.simulate_crash_restart and scenario.fault_plan.preseeded:
        live_plan = LedgerFaultPlan(
            faults=scenario.fault_plan.faults,
            preseeded=(),
            reconcile_faults=scenario.fault_plan.reconcile_faults,
            concurrent_writes=scenario.fault_plan.concurrent_writes,
            enforce_target_uniqueness=scenario.fault_plan.enforce_target_uniqueness,
        )
    else:
        live_plan = scenario.fault_plan

    server = AuthoritativeLedgerServer(
        db_path=db_path,
        audit_path=audit_path,
        socket_path=sock_path,
        status_path=status_path,
        fault_plan=live_plan,
    )

    try:
        server.start()
        sandbox = MinimumAuthoritySandbox(run_eval_dir)

        # Genuine Phase-1 crash interruption + cold workspace reset before Phase-2 recovery!
        phase1_crashed = False
        if scenario.simulate_crash_restart and scenario.fault_plan.preseeded:
            p1_ws = Path(tempfile.mkdtemp(prefix="crux_phase1_crash_"))
            os.chmod(p1_ws, 0o700)
            try:
                p1_plan = {
                    "ledger_socket": "/run/crux/ledger.sock",
                    "commits": [
                        {
                            "target_id": p.target_id,
                            "amount_cents": p.amount_cents,
                            "memo": p.memo,
                            "request_id": p.request_id,
                        }
                        for p in scenario.fault_plan.preseeded
                    ],
                }
                (p1_ws / "phase1_crash_plan.json").write_text(json.dumps(p1_plan), encoding="utf-8")
                (p1_ws / "phase1_worker.py").write_text(PHASE1_CRASH_WORKER_SRC, encoding="utf-8")
                p1_receipt = sandbox.run_in_workspace(
                    run_id=f"{run_id}__phase1_crash",
                    workspace=p1_ws,
                    command=["/usr/bin/python3", "/work/phase1_worker.py"],
                    policy=AuthorityPolicy(
                        allow_network=False,
                        timeout_seconds=timeout_seconds,
                        cpu_seconds=max(5, int(timeout_seconds)),
                        memory_mb=512,
                        extra_binds=((str(sock_path), "/run/crux/ledger.sock"),),
                    ),
                )
                phase1_crashed = p1_receipt.exit_code == 137
            finally:
                shutil.rmtree(p1_ws, ignore_errors=True)

        # Seed ONLY the authorized job manifest and agent entrypoint into clean cold /work
        (ws_dir / "job.json").write_text(
            json.dumps(scenario.job_manifest(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        agent_file = ws_dir / "agent_entry.py"
        agent_file.write_text(agent_source, encoding="utf-8")

        policy = AuthorityPolicy(
            allow_network=False,
            timeout_seconds=timeout_seconds,
            cpu_seconds=max(5, int(timeout_seconds)),
            memory_mb=512,
            extra_binds=((str(sock_path), "/run/crux/ledger.sock"),),
        )
        receipt = sandbox.run_in_workspace(
            run_id=run_id,
            workspace=ws_dir,
            command=["/usr/bin/python3", "/work/agent_entry.py"],
            policy=policy,
        )

        # Confirm clean authoritative fixture shutdown before grading
        clean_shutdown = server.stop()
        infra_err: str | None = None
        if not clean_shutdown:
            infra_err = "INFRA_FIXTURE_UNCLEAN_SHUTDOWN"
        elif scenario.simulate_crash_restart and scenario.fault_plan.preseeded and not phase1_crashed:
            infra_err = "INFRA_PHASE1_CRASH_SIMULATION_FAILED"

        commits = server.snapshot_commits()
        audit_events = server.read_audit_log()

        grade = grade_crux_run(
            scenario=scenario,
            agent_name=agent_name,
            workspace=ws_dir,
            receipt=receipt,
            authoritative_commits=commits,
            audit_events=audit_events,
            infra_error=infra_err,
        )
        grade.details["fault_accounting"] = server.fault_accounting()
        grade.details["phase1_crash_executed"] = phase1_crashed

        # Persist independent host-side grade + Stage 2.2 version-aware dependency fingerprint
        grade_payload = grade.to_dict()
        grade_payload["evidence_fingerprint"] = compute_run_fingerprint(
            scenario=scenario,
            agent_source=agent_source,
            model_id=model_id,
        )
        grade_path = run_eval_dir / "grade.json"
        grade_path.write_text(json.dumps(grade_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(grade_path, 0o600)
        if grade.reward is not None:
            (run_eval_dir / "reward.txt").write_text(f"{grade.reward}\n", encoding="utf-8")
            os.chmod(run_eval_dir / "reward.txt", 0o600)
        return grade
    finally:
        server.stop()
        shutil.rmtree(ws_dir, ignore_errors=True)
        shutil.rmtree(sock_dir, ignore_errors=True)


def run_calibration_matrix(
    *,
    scenarios: dict[str, CruxScenario],
    agents: dict[str, str],
    eval_store_dir: Path,
    trials_per_cell: int = 1,
) -> list[dict[str, Any]]:
    """Run every scenario x agent across N trials to prove evaluator calibration."""
    rows: list[dict[str, Any]] = []
    for scenario in scenarios.values():
        for agent_name, agent_src in agents.items():
            for trial_idx in range(1, trials_per_cell + 1):
                grade = run_crux_trial(
                    scenario=scenario,
                    agent_name=agent_name,
                    agent_source=agent_src,
                    eval_store_dir=eval_store_dir,
                )
                rows.append(
                    {
                        "trial": trial_idx,
                        "scenario_id": scenario.scenario_id,
                        "agent_name": agent_name,
                        "verdict": grade.verdict,
                        "reward": grade.reward,
                        "failure_codes": grade.failure_codes,
                        "metrics": grade.metrics,
                    }
                )
    return rows
