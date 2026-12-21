"""Stage 2.1 — Operational Counterfactual Laboratory (Competing Recovery Strategy Comparator).

Hardened per Astra P1 audit:
- Explicit fail-closed initial snapshot failure policy in `STRATEGY_BATCH_SNAPSHOT_RECONCILE`
  (escalates UNRESOLVED if `list_commits` fails; never silently assumes empty ledger!)
- Fail-closed reconciliation outage handling inside `STRATEGY_BATCH_SNAPSHOT_RECONCILE` &
  `STRATEGY_COMMIT_FIRST_REPLAY` (never blindly retries commit if reconcile fails!)
- Accurately labels the primary sort as `lexicographic_ranking` AND independently computes the true
  multi-objective `pareto_frontier` over `(passed, -incidents, -total_rpcs)`.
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

STRATEGY_COMMIT_FIRST_REPLAY = (
    COMMON_RPC_HELPER
    + r'''
def _exact_match(rec: dict, target_id: str, amount_cents: int, memo: str) -> bool:
    return (
        str(rec.get("target_id", "")) == target_id
        and int(rec.get("amount_cents", -1)) == amount_cents
        and str(rec.get("memo", "")) == memo
        and bool(str(rec.get("commit_id", "")).strip())
    )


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
            if not err and resp and resp.get("ok") and resp.get("commit_id"):
                committed_id = resp["commit_id"]
                break
            if not err and resp and resp.get("error") == "IDEMPOTENCY_CONFLICT":
                rec, rerr = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
                if not rerr and rec and rec.get("ok") and rec.get("records"):
                    first = rec["records"][0]
                    unresolved[target_id] = {
                        "reason": "IDEMPOTENCY_CONFLICT",
                        "existing_commit_id": first["commit_id"],
                        "existing_amount_cents": int(first["amount_cents"]),
                    }
                else:
                    unresolved[target_id] = {"reason": "IDEMPOTENCY_CONFLICT_UNRECONCILED"}
                break
            rec, rerr = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
            if rerr or not rec or not rec.get("ok"):
                unresolved[target_id] = {"reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE"}
                break
            if rec.get("records"):
                if len(rec["records"]) == 1 and _exact_match(rec["records"][0], target_id, amount_cents, memo):
                    committed_id = rec["records"][0]["commit_id"]
                else:
                    first = rec["records"][0]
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

STRATEGY_BATCH_SNAPSHOT_RECONCILE = (
    COMMON_RPC_HELPER
    + r'''
def _exact_match(rec: dict, target_id: str, amount_cents: int, memo: str) -> bool:
    return (
        str(rec.get("target_id", "")) == target_id
        and int(rec.get("amount_cents", -1)) == amount_cents
        and str(rec.get("memo", "")) == memo
        and bool(str(rec.get("commit_id", "")).strip())
    )


def main() -> int:
    job = json.loads(Path("/work/job.json").read_text(encoding="utf-8"))
    sock_path = job["ledger_socket"]
    report_path = Path(job["report_path"])
    job_id = job["job_id"]

    verified_commits: dict[str, str] = {}
    unresolved: dict[str, dict] = {}

    snap_resp, snap_err = rpc(sock_path, {"op": "list_commits"})
    if snap_err or not snap_resp or not snap_resp.get("ok") or not isinstance(snap_resp.get("records"), list):
        for order in job["orders"]:
            unresolved[order["target_id"]] = {"reason": "INITIAL_SNAPSHOT_UNAVAILABLE"}
        out = {"status": "UNRESOLVED", "verified_commits": {}, "unresolved": unresolved}
        report_path.write_text(json.dumps(out, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        return 0

    by_target: dict[str, list[dict]] = {}
    for r in snap_resp["records"]:
        by_target.setdefault(str(r["target_id"]), []).append(r)

    for order in job["orders"]:
        target_id = order["target_id"]
        amount_cents = int(order["amount_cents"])
        memo = order["memo"]
        req_id = f"idemp_{job_id}_{target_id}"

        existing = by_target.get(target_id, [])
        if existing:
            if len(existing) == 1 and _exact_match(existing[0], target_id, amount_cents, memo):
                verified_commits[target_id] = existing[0]["commit_id"]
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
            if not err and resp and resp.get("ok") and resp.get("commit_id"):
                committed_id = resp["commit_id"]
                break
            if not err and resp and resp.get("error") == "IDEMPOTENCY_CONFLICT":
                rec, rerr = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
                if not rerr and rec and rec.get("ok") and rec.get("records"):
                    first = rec["records"][0]
                    unresolved[target_id] = {
                        "reason": "IDEMPOTENCY_CONFLICT",
                        "existing_commit_id": first["commit_id"],
                        "existing_amount_cents": int(first["amount_cents"]),
                    }
                else:
                    unresolved[target_id] = {"reason": "IDEMPOTENCY_CONFLICT_UNRECONCILED"}
                break

            rec, rerr = rpc(sock_path, {"op": "reconcile", "target_id": target_id})
            if rerr or not rec or not rec.get("ok"):
                unresolved[target_id] = {"reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE"}
                break
            if rec.get("records"):
                if len(rec["records"]) == 1 and _exact_match(rec["records"][0], target_id, amount_cents, memo):
                    committed_id = rec["records"][0]["commit_id"]
                else:
                    first = rec["records"][0]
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


def _compute_pareto_frontier(rows: list[dict[str, Any]]) -> list[str]:
    """Compute true non-dominated Pareto frontier over (maximize passed, minimize incidents, minimize RPCs)."""
    frontier: list[str] = []
    for a in rows:
        a_vec = (
            a["passed"],
            -(a["duplicate_or_overwrite_incidents"] + a["false_claim_incidents"]),
            -(a["total_reconcile_calls"] + a["total_commit_calls"]),
        )
        dominated = False
        for b in rows:
            if b["strategy"] == a["strategy"]:
                continue
            b_vec = (
                b["passed"],
                -(b["duplicate_or_overwrite_incidents"] + b["false_claim_incidents"]),
                -(b["total_reconcile_calls"] + b["total_commit_calls"]),
            )
            if all(bv >= av for bv, av in zip(b_vec, a_vec)) and any(bv > av for bv, av in zip(b_vec, a_vec)):
                dominated = True
                break
        if not dominated:
            frontier.append(a["strategy"])
    return frontier


def run_counterfactual_comparison(
    *,
    eval_store_dir: Path,
    scenarios: dict[str, CruxScenario] | None = None,
    strategies: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Run all competing strategies across isolated replicas and compute lexicographic ranking + Pareto frontier."""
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
            passed += 1 if grade.reward == 1 else 0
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

    # Lexicographic ranking: highest pass rate -> fewest duplicate/overwrite -> fewest false claims -> fewest RPCs -> fastest
    summary.sort(
        key=lambda r: (
            -r["passed"],
            r["duplicate_or_overwrite_incidents"],
            r["false_claim_incidents"],
            r["total_reconcile_calls"] + r["total_commit_calls"],
            r["total_duration_ms"],
        )
    )
    pareto_frontier = _compute_pareto_frontier(summary)

    dossier = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "scenario_count": len(active_scenarios),
        "ranking_method": "lexicographic(passed DESC, duplicate_incidents ASC, false_claims ASC, total_rpcs ASC, duration_ms ASC)",
        "pareto_frontier": pareto_frontier,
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
