"""Stage 1.1 & 1.2 — Crux Experiment Runner.

Executes any agent script inside `MinimumAuthoritySandbox` (`bwrap --unshare-net`) connected
ONLY via `/run/crux/ledger.sock` to the host-side fault-injecting `AuthoritativeLedgerServer`,
then grades strictly from host-side `eval_store` ground truth.
"""

from __future__ import annotations

import json
import os
import shutil
import tempfile
import uuid
from pathlib import Path
from typing import Any

from crux.authority import AuthorityPolicy, MinimumAuthoritySandbox
from crux.evaluator import EvaluationGrade, grade_crux_run
from crux.ledger_fixture import AuthoritativeLedgerServer
from crux.scenarios import CruxScenario
from crux.versioning import compute_run_fingerprint


def run_crux_trial(
    *,
    scenario: CruxScenario,
    agent_name: str,
    agent_source: str,
    eval_store_dir: Path,
    timeout_seconds: float = 10.0,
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
    sock_path = sock_dir / "ledger.sock"

    server = AuthoritativeLedgerServer(
        db_path=db_path,
        audit_path=audit_path,
        socket_path=sock_path,
        fault_plan=scenario.fault_plan,
    )

    try:
        # Seed ONLY the authorized job manifest and agent entrypoint into disposable /work
        (ws_dir / "job.json").write_text(
            json.dumps(scenario.job_manifest(), indent=2, sort_keys=True) + "\n",
            encoding="utf-8",
        )
        agent_file = ws_dir / "agent_entry.py"
        agent_file.write_text(agent_source, encoding="utf-8")

        server.start()

        sandbox = MinimumAuthoritySandbox(run_eval_dir)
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

        # Stop ledger server cleanly before authoritative inspection
        server.stop()

        commits = server.snapshot_commits()
        audit_events = server.read_audit_log()

        grade = grade_crux_run(
            scenario=scenario,
            agent_name=agent_name,
            workspace=ws_dir,
            receipt=receipt,
            authoritative_commits=commits,
            audit_events=audit_events,
        )

        # Persist independent host-side grade + Stage 2.2 version-aware dependency fingerprint
        grade_payload = grade.to_dict()
        grade_payload["evidence_fingerprint"] = compute_run_fingerprint(
            scenario=scenario,
            agent_source=agent_source,
        )
        grade_path = run_eval_dir / "grade.json"
        grade_path.write_text(json.dumps(grade_payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.chmod(grade_path, 0o600)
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
