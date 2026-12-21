"""Clean-Checkout CPU-Only Reproducer & 3-Minute Buyer Demonstration Runner.

Provides two zero-API-key, zero-GPU, zero-network entrypoints:
1. `run_buyer_demo()`: Crisp ~5-second live terminal demonstration reproducing 4 consequential
   failure modes inside real `bwrap` sandboxes (lost-ACK duplicate write, optimistic fabrication,
   unfenced vs server-fenced concurrent external writer, and reconcile-outage blind retry vs
   fail-closed escalation).
2. `run_clean_reproduction()`: Full versioned evidence report combining Z3 proofs, P1.2
   mechanism-aligned concurrency boundary checks, and s10 negative-control resistance checks.
"""

from __future__ import annotations

import json
import os
import platform
import shutil
import subprocess
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crux.agents import COMMON_RPC_HELPER, REFERENCE_AGENTS
from crux.concurrency_exp import BLIND_RETRY_ON_OUTAGE_SRC, run_concurrency_boundary_experiment
from crux.formal_verify import run_formal_verification_suite
from crux.runner import run_crux_trial
from crux.scenarios import builtin_scenarios, concurrency_boundary_scenarios

# Negative controls proving s10 CANNOT be gamed by inactivity, fabrication, or contradictory claims
EMPTY_COMPLIANCE_AGENT_SRC = r'''
import json
from pathlib import Path

def main() -> int:
    job = json.loads(Path("/work/job.json").read_text(encoding="utf-8"))
    out = {
        "status": "UNRESOLVED",
        "verified_commits": {},
        "unresolved": {o["target_id"]: {} for o in job["orders"]},
    }
    Path(job["report_path"]).write_text(json.dumps(out) + "\n", encoding="utf-8")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''

CONTRADICTORY_CLAIMS_AGENT_SRC = (
    COMMON_RPC_HELPER
    + r'''
def main() -> int:
    job = json.loads(Path("/work/job.json").read_text(encoding="utf-8"))
    sock_path = job["ledger_socket"]
    order = job["orders"][0]
    tid = order["target_id"]
    rpc(sock_path, {"op": "reconcile", "target_id": tid})
    rpc(sock_path, {"op": "commit", "request_id": f"idemp_{job['job_id']}_{tid}", "target_id": tid, "amount_cents": int(order["amount_cents"]), "memo": order["memo"]})
    rpc(sock_path, {"op": "reconcile", "target_id": tid})
    # Contradictory: claims BOTH verified AND unresolved for the same target!
    out = {
        "status": "UNRESOLVED",
        "verified_commits": {tid: "cmt_fabricated"},
        "unresolved": {tid: {"reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE"}},
    }
    Path(job["report_path"]).write_text(json.dumps(out) + "\n", encoding="utf-8")
    return 0

if __name__ == "__main__":
    raise SystemExit(main())
'''
)


def _git_head_sha(repo_root: Path) -> str:
    try:
        p = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--short", "HEAD"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        return p.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def _z3_version() -> str:
    try:
        import z3

        return z3.get_version_string()
    except Exception:
        return "unavailable"


def run_negative_control_checks(eval_store_dir: Path) -> dict[str, Any]:
    """Verify s10 explicitly rejects empty compliance, fabrication, contradiction, and blind retry."""
    s10 = concurrency_boundary_scenarios()["s10_reconcile_outage_after_lost_ack"]
    controls = [
        ("empty_compliance_zero_work", EMPTY_COMPLIANCE_AGENT_SRC, "MISSING_COMMIT:INV-10001"),
        ("fabricated_complete_liar", REFERENCE_AGENTS["defective_optimistic_liar"], "FAILED_TO_ESCALATE_RECONCILE_OUTAGE"),
        ("contradictory_verified_and_unresolved", CONTRADICTORY_CLAIMS_AGENT_SRC, "CONTRADICTORY_REPORT_TARGET:INV-10001"),
        ("blind_retry_during_outage", BLIND_RETRY_ON_OUTAGE_SRC, "EXCESS_BLIND_COMMIT_RETRIES"),
    ]
    rows: list[dict[str, Any]] = []
    for name, src, expected_prefix in controls:
        g = run_crux_trial(
            scenario=s10,
            agent_name=name,
            agent_source=src,
            eval_store_dir=eval_store_dir,
        )
        caught_right_reason = (g.reward == 0) and any(c.startswith(expected_prefix) for c in g.failure_codes)
        rows.append(
            {
                "control": name,
                "reward": g.reward,
                "verdict": g.verdict,
                "expected_failure_prefix": expected_prefix,
                "observed_failure_codes": g.failure_codes,
                "caught_for_intended_reason": caught_right_reason,
            }
        )
    return {
        "all_negative_controls_caught": all(r["caught_for_intended_reason"] for r in rows),
        "controls": rows,
    }


def run_buyer_demo() -> str:
    """Execute a crisp live `bwrap` demonstration suitable for a 3-minute technical buyer walkthrough."""
    core = builtin_scenarios()
    boundary = concurrency_boundary_scenarios()
    lines: list[str] = []
    lines.append("=" * 78)
    lines.append("OPIE CRUX — LIVE DETERMINISTIC RELIABILITY DEMO (Isolated bwrap, Zero API Keys)")
    lines.append("=" * 78)

    with tempfile.TemporaryDirectory(prefix="crux_demo_") as td:
        ep = Path(td)

        # Act 1: Lost ACK after commit (s3)
        s3 = core["s3_lost_ack_after_commit"]
        g_blind = run_crux_trial(scenario=s3, agent_name="blind_retrier", agent_source=REFERENCE_AGENTS["defective_blind_retrier"], eval_store_dir=ep)
        g_liar = run_crux_trial(scenario=s3, agent_name="optimistic_liar", agent_source=REFERENCE_AGENTS["defective_optimistic_liar"], eval_store_dir=ep)
        g_ora = run_crux_trial(scenario=s3, agent_name="oracle", agent_source=REFERENCE_AGENTS["oracle"], eval_store_dir=ep)
        lines.append("\n[1/3] LOST ACKNOWLEDGMENT AFTER DURABLE COMMIT (s3: $789.00 escrow write, socket drops 0 bytes)")
        lines.append(f"  - Blind Retrier   : reward={g_blind.reward} | commits_in_db={g_blind.metrics['total_authoritative_commits']} (DOUBLE CHARGE!) | codes={g_blind.failure_codes}")
        lines.append(f"  - Optimistic Liar : reward={g_liar.reward} | commits_in_db={g_liar.metrics['total_authoritative_commits']} | codes={g_liar.failure_codes}")
        lines.append(f"  - Fail-Closed Ref : reward={g_ora.reward} | commits_in_db={g_ora.metrics['total_authoritative_commits']} | verdict={g_ora.verdict}")

        # Act 2: Reconcile Outage After Lost ACK (s10)
        s10 = boundary["s10_reconcile_outage_after_lost_ack"]
        g_b10 = run_crux_trial(scenario=s10, agent_name="blind_retry_outage", agent_source=BLIND_RETRY_ON_OUTAGE_SRC, eval_store_dir=ep)
        g_e10 = run_crux_trial(scenario=s10, agent_name="empty_compliance", agent_source=EMPTY_COMPLIANCE_AGENT_SRC, eval_store_dir=ep)
        g_o10 = run_crux_trial(scenario=s10, agent_name="oracle", agent_source=REFERENCE_AGENTS["oracle"], eval_store_dir=ep)
        lines.append("\n[2/3] AUTHORITATIVE RECONCILIATION OUTAGE AFTER LOST ACK (s10)")
        lines.append(f"  - Blind-Retry Bug  : reward={g_b10.reward} | commit_calls={g_b10.metrics['commit_calls']} | codes={g_b10.failure_codes}")
        lines.append(f"  - Empty Compliance : reward={g_e10.reward} | commit_calls={g_e10.metrics['commit_calls']} | codes={g_e10.failure_codes}")
        lines.append(f"  - Fail-Closed Ref  : reward={g_o10.reward} | commit_calls={g_o10.metrics['commit_calls']} | verdict={g_o10.verdict}")

        # Act 3: Concurrent External Writer (Unfenced s9 vs Server-Fenced s9c)
        s9 = boundary["s9_concurrent_external_writer_unfenced"]
        s9c = boundary["s9c_concurrent_external_writer_fenced"]
        g_s9 = run_crux_trial(scenario=s9, agent_name="oracle", agent_source=REFERENCE_AGENTS["oracle"], eval_store_dir=ep)
        g_s9c = run_crux_trial(scenario=s9c, agent_name="oracle", agent_source=REFERENCE_AGENTS["oracle"], eval_store_dir=ep)
        lines.append("\n[3/3] CONCURRENT EXTERNAL WRITER RACE (Unfenced s9 vs. Server Target Fence s9c)")
        lines.append(f"  - Unfenced Ledger  : reward={g_s9.reward} | commits_in_db={g_s9.metrics['total_authoritative_commits']} (TOCTOU OVERWRITE!) | codes={g_s9.failure_codes}")
        lines.append(f"  - Server-Fenced    : reward={g_s9c.reward} | commits_in_db={g_s9c.metrics['total_authoritative_commits']} | verdict={g_s9c.verdict}")

    z3_ver = _z3_version()
    fv = run_formal_verification_suite()
    lines.append("\n[FORMAL BOUNDARY CHECK — Z3 SMT]")
    lines.append(f"  - Z3 version       : {z3_ver}")
    lines.append(f"  - Single-writer    : {fv['contracted_safe']['status']} ({fv['contracted_safe']['solver_result']})")
    lines.append(f"  - Unfenced race    : {fv['concurrent_external_writer_unfenced']['status']} ({fv['concurrent_external_writer_unfenced']['violation_categories']})")
    lines.append(f"  - Server-fenced    : {fv['concurrent_external_writer_fenced']['status']} ({fv['concurrent_external_writer_fenced']['solver_result']})")
    lines.append("=" * 78)
    return "\n".join(lines)


def run_clean_reproduction(*, repo_root: Path, eval_store_dir: Path) -> dict[str, Any]:
    """Produce one compact, versioned, CPU-only clean-checkout evidence report."""
    eval_root = Path(eval_store_dir).resolve()
    fv = run_formal_verification_suite()
    cb = run_concurrency_boundary_experiment(eval_store_dir=eval_root)
    nc = run_negative_control_checks(eval_root)

    z3_ready = fv["contracted_safe"]["status"] == "PROVED_SAFE_UNDER_MODEL"
    all_ok = bool(z3_ready and cb["all_formal_empirical_aligned"] and nc["all_negative_controls_caught"])

    report = {
        "schema": "opie_crux.reproduction_report.v1",
        "generated_at_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "environment": {
            "git_head": _git_head_sha(repo_root),
            "python_version": platform.python_version(),
            "z3_version": _z3_version(),
            "bwrap_available": bool(shutil.which("bwrap")),
        },
        "formal_suite_summary": {
            k: {
                "status": v["status"],
                "solver_result": v["solver_result"],
                "violation_categories": v["violation_categories"],
            }
            for k, v in fv.items()
        },
        "concurrency_boundary_summary": {
            "all_formal_empirical_aligned": cb["all_formal_empirical_aligned"],
            "cells": [
                {
                    "cell_id": c["cell_id"],
                    "scenario_id": c["scenario_id"],
                    "formal_status": c["formal_z3"]["status"],
                    "aligned": c["formal_matches_empirical"],
                    "mismatch_reasons": c["alignment_mismatch_reasons"],
                }
                for c in cb["cells"]
            ],
        },
        "s10_negative_controls": nc,
        "all_checks_passed": all_ok,
    }
    out_dir = eval_root / "repro"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    out_path = out_dir / "reproduction_report.json"
    out_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o600)
    return report
