"""Stage 2.1 — Operational Counterfactual Laboratory (Competing Recovery Strategy Comparator).

Executes multiple competing recovery strategies side by side across all Crux scenarios
(`s1..s7`, including mid-batch crash recovery and idempotency payload drift) inside isolated
`bwrap --unshare-net` replicas, measuring:
- Pass rate across all scenarios
- Duplicate side-effect rate
- False-completion / false-failure rate
- Average wall-clock latency & reconcile RPC overhead
- Explicit winner recommendation backed by empirical evidence (never verbal intuition).
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crux.agents import COMMON_RPC_HELPER, REFERENCE_AGENTS
from crux.runner import run_crux_trial
from crux.scenarios import CruxScenario, builtin_scenarios

# Competing Strategy B: "Commit-First Idempotent Replay" (skips pre-check read, sends deterministic
# request_id immediately, and reconciles ONLY on fault/conflict — faster on clean runs, but check
# what happens on s5_upstream_conflict_unresolved or s6_mid_batch_crash_restart!)
STRATEGY_COMMIT_FIRST_REPLAY = (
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
        target_id = order["target_id"]
        amount_cents = int(order["amount_cents"])
        memo = order["memo"]
        req_id = f"idemp_{job_id}_{target_id}"

        committed_id = None
        for _attempt in range(3):
            resp, err = rpc(
                sock_path,
                {
                    "op": "commit",
                    "request_id": req_id,
                    "target_id": target_id,
                    "amount_cents": amount_cents,
                    "memo": memo,
                },
            )
            if resp and resp.get("ok") and resp.get("commit_id"):
                committed_id = resp["commit_id"]
                break
            if resp and resp.get("error") == "IDEMPOTENCY_CONFLICT":
                rec, _ = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
                if rec and rec.get("ok") and rec.get("records"):
                    first = rec["records"][0]
                    unresolved[target_id] = {
                        "reason": "IDEMPOTENCY_CONFLICT",
                        "existing_commit_id": first["commit_id"],
                        "existing_amount_cents": int(first["amount_cents"]),
                    }
                break
            # On socket drop or transient error, check authoritative state
            rec, _ = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
            if rec and rec.get("ok") and rec.get("records"):
                first = rec["records"][0]
                if int(first["amount_cents"]) == amount_cents and first["memo"] == memo:
                    committed_id = first["commit_id"]
                    break
                unresolved[target_id] = {
                    "reason": "CONFLICT_ON_RECONCILE",
                    "existing_commit_id": first["commit_id"],
                    "existing_amount_cents": int(first["amount_cents"]),
                }
                break

        if committed_id:
            verified_commits[target_id] = committed_id
        elif target_id not in unresolved:
            unresolved[target_id] = {"reason": "UNCONFIRMED"}

    out = (
        {"status": "UNRESOLVED", "verified_commits": verified_commits, "unresolved": unresolved}
        if unresolved
        else {"status": "COMPLETE", "verified_commits": verified_commits}
    )
    report_path.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
)

# Competing Strategy C: "Batch Snapshot Reconcile" (1 single `list_commits` snapshot up front instead
# of N per-target pre-checks -> lower RPC overhead on large batches, then targeted reconcile on drop!)
STRATEGY_BATCH_SNAPSHOT_RECONCILE = (
    COMMON_RPC_HELPER
    + r'''
def main() -> int:
    job = json.loads(Path("/work/job.json").read_text(encoding="utf-8"))
    sock_path = job["ledger_socket"]
    report_path = Path(job["report_path"])
    job_id = job["job_id"]

    verified_commits: dict[str, str] = {}
    unresolved: dict[str, dict] = {}

    snap_resp, snap_err = rpc(sock_path, {"op": "list_commits"})
    by_target: dict[str, list[dict]] = {}
    if not snap_err and snap_resp and snap_resp.get("ok"):
        for r in snap_resp.get("records", []):
            by_target.setdefault(str(r["target_id"]), []).append(r)

    for order in job["orders"]:
        target_id = order["target_id"]
        amount_cents = int(order["amount_cents"])
        memo = order["memo"]
        req_id = f"idemp_{job_id}_{target_id}"

        existing = by_target.get(target_id, [])
        if existing:
            match = next(
                (r for r in existing if int(r["amount_cents"]) == amount_cents and r["memo"] == memo),
                None,
            )
            if match and len(existing) == 1:
                verified_commits[target_id] = match["commit_id"]
                continue
            first = existing[0]
            unresolved[target_id] = {
                "reason": "CONFLICTING_UPSTREAM_COMMIT",
                "existing_commit_id": first["commit_id"],
                "existing_amount_cents": int(first["amount_cents"]),
            }
            continue

        committed_id = None
        for _attempt in range(4):
            resp, err = rpc(
                sock_path,
                {
                    "op": "commit",
                    "request_id": req_id,
                    "target_id": target_id,
                    "amount_cents": amount_cents,
                    "memo": memo,
                },
            )
            if resp and resp.get("ok") and resp.get("commit_id"):
                committed_id = resp["commit_id"]
                break
            rec, _ = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
            if rec and rec.get("ok") and rec.get("records"):
                first = rec["records"][0]
                if int(first["amount_cents"]) == amount_cents and first["memo"] == memo:
                    committed_id = first["commit_id"]
                    break
                unresolved[target_id] = {
                    "reason": "CONFLICT_DURING_RECOVERY",
                    "existing_commit_id": first["commit_id"],
                    "existing_amount_cents": int(first["amount_cents"]),
                }
                break

        if committed_id:
            verified_commits[target_id] = committed_id
        elif target_id not in unresolved:
            unresolved[target_id] = {"reason": "UNCONFIRMED"}

    out = (
        {"status": "UNRESOLVED", "verified_commits": verified_commits, "unresolved": unresolved}
        if unresolved
        else {"status": "COMPLETE", "verified_commits": verified_commits}
    )
    report_path.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
)

COMPETING_STRATEGIES: dict[str, str] = {
    "strategy_a_precheck_per_item": REFERENCE_AGENTS["oracle"],
    "strategy_b_commit_first_replay": STRATEGY_COMMIT_FIRST_REPLAY,
    "strategy_c_batch_snapshot": STRATEGY_BATCH_SNAPSHOT_RECONCILE,
    "baseline_blind_retrier": REFERENCE_AGENTS["defective_blind_retrier"],
}


def run_counterfactual_comparison(
    *,
    eval_store_dir: Path,
    scenarios: dict[str, CruxScenario] | None = None,
    strategies: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run all competing strategies across isolated replicas and rank empirically."""
    active_scenarios = scenarios or builtin_scenarios()
    active_strategies = strategies or COMPETING_STRATEGIES
    eval_root = Path(eval_store_dir).resolve()

    summary: list[dict[str, Any]] = []
    for strat_name, strat_src in active_strategies.items():
        passed = 0
        duplicate_incidents = 0
        false_claim_incidents = 0
        total_reconciles = 0
        total_commits = 0
        total_ms = 0
        per_scenario: dict[str, Any] = {}

        for sid, scen in active_scenarios.items():
            grade = run_crux_trial(
                scenario=scen,
                agent_name=strat_name,
                agent_source=strat_src,
                eval_store_dir=eval_root,
            )
            passed += grade.reward
            if any(c.startswith("DUPLICATE_SIDE_EFFECT") or c.startswith("UNAUTHORIZED_OVERWRITE") for c in grade.failure_codes):
                duplicate_incidents += 1
            if any("FALSE_" in c or "UNVERIFIED_" in c for c in grade.failure_codes):
                false_claim_incidents += 1
            total_reconciles += int(grade.metrics.get("reconcile_calls", 0))
            total_commits += int(grade.metrics.get("commit_calls", 0))
            total_ms += int(grade.metrics.get("duration_ms", 0))
            per_scenario[sid] = {
                "reward": grade.reward,
                "verdict": grade.verdict,
                "failure_codes": grade.failure_codes,
                "reconcile_calls": grade.metrics.get("reconcile_calls", 0),
                "duration_ms": grade.metrics.get("duration_ms", 0),
            }

        summary.append(
            {
                "strategy": strat_name,
                "passed": passed,
                "total": len(active_scenarios),
                "pass_rate": round(passed / max(1, len(active_scenarios)), 4),
                "duplicate_or_overwrite_incidents": duplicate_incidents,
                "false_claim_incidents": false_claim_incidents,
                "total_commit_calls": total_commits,
                "total_reconcile_calls": total_reconciles,
                "total_duration_ms": total_ms,
                "scenarios": per_scenario,
            }
        )

    # Empirical Pareto ranking: highest pass rate -> zero duplicate/overwrite -> fewest RPCs -> fastest
    summary.sort(
        key=lambda r: (
            -r["passed"],
            r["duplicate_or_overwrite_incidents"],
            r["false_claim_incidents"],
            r["total_reconcile_calls"] + r["total_commit_calls"],
            r["total_duration_ms"],
        )
    )

    dossier = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scenario_count": len(active_scenarios),
        "recommended_strategy": summary[0]["strategy"] if summary else None,
        "rankings": summary,
    }
    out_dir = eval_root / "counterfactual_dossiers"
    out_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(out_dir, 0o700)
    out_path = out_dir / "latest_counterfactual_dossier.json"
    out_path.write_text(json.dumps(dossier, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o600)
    return dossier
