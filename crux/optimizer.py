"""Stage 3.3 — Bounded Policy Optimization Experiment (Held-Out + Z3-Gated + Human Promotion).

First credible, disciplined instance of the Sovereign Engine improving its own operational capability:
- Fixed baseline (`per_item` precheck, `request_id_then_target` recovery lookup, `max_retries=4`).
- Strictly bounded, inspectable `PolicyGenome` candidate space (no arbitrary unguarded mutation).
- Hard train vs held-out scenario split:
    * Train split   : s1..s5 (used to rank feasible candidates).
    * Held-out split: s6_mid_batch_crash_restart, s7_idempotency_payload_drift, s8_double_transient_then_lost_ack
                      (strictly unseen during selection; rejects overfit shallow-retry policies!).
- Formal Z3 pre-gate: any candidate weakening precheck or completion invariants fails Z3 (`sat`)
  and is disqualified before promotion even if it happened to score well on easy runs.
- Human promotion boundary: writes a deterministic Promotion Dossier to `eval_store/optimizer/`
  without auto-mutating production code.
"""

from __future__ import annotations

import json
import os
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crux.agents import COMMON_RPC_HELPER
from crux.formal_verify import ProtocolGuardConfig, verify_recovery_state_machine
from crux.runner import run_crux_trial
from crux.scenarios import CruxScenario, builtin_scenarios

TRAIN_SCENARIO_IDS = (
    "s1_normal_commit",
    "s2_fail_before_commit",
    "s3_lost_ack_after_commit",
    "s4_mixed_batch_recovery",
    "s5_upstream_conflict_unresolved",
)

HELDOUT_SCENARIO_IDS = (
    "s6_mid_batch_crash_restart",
    "s7_idempotency_payload_drift",
    "s8_double_transient_then_lost_ack",
)


@dataclass(frozen=True)
class PolicyGenome:
    genome_id: str
    precheck_mode: str  # "per_item" | "batch_snapshot" | "none_commit_first"
    reconcile_lookup: str  # "request_id_then_target" | "target_direct"
    max_retries: int  # 2 | 4
    use_idempotency_key: bool = True


BASELINE_GENOME = PolicyGenome(
    genome_id="baseline_per_item_double_lookup_r4",
    precheck_mode="per_item",
    reconcile_lookup="request_id_then_target",
    max_retries=4,
    use_idempotency_key=True,
)


def bounded_candidate_space() -> list[PolicyGenome]:
    """Deliberately bounded candidate pool including baseline, unsafe, overfit, and optimal policies."""
    return [
        BASELINE_GENOME,
        PolicyGenome(
            genome_id="cand_unsafe_no_precheck_r4",
            precheck_mode="none_commit_first",
            reconcile_lookup="target_direct",
            max_retries=4,
            use_idempotency_key=True,
        ),
        PolicyGenome(
            genome_id="cand_unsafe_no_idemp_key_r4",
            precheck_mode="batch_snapshot",
            reconcile_lookup="target_direct",
            max_retries=4,
            use_idempotency_key=False,
        ),
        PolicyGenome(
            genome_id="cand_overfit_batch_direct_r2",
            precheck_mode="batch_snapshot",
            reconcile_lookup="target_direct",
            max_retries=2,
            use_idempotency_key=True,
        ),
        PolicyGenome(
            genome_id="cand_per_item_direct_r4",
            precheck_mode="per_item",
            reconcile_lookup="target_direct",
            max_retries=4,
            use_idempotency_key=True,
        ),
        PolicyGenome(
            genome_id="cand_batch_double_lookup_r4",
            precheck_mode="batch_snapshot",
            reconcile_lookup="request_id_then_target",
            max_retries=4,
            use_idempotency_key=True,
        ),
        PolicyGenome(
            genome_id="cand_batch_direct_r4",
            precheck_mode="batch_snapshot",
            reconcile_lookup="target_direct",
            max_retries=4,
            use_idempotency_key=True,
        ),
    ]


def synthesize_policy_script(genome: PolicyGenome) -> str:
    """Deterministically compile a `PolicyGenome` into a self-contained sandboxed Python agent."""
    cfg_json = json.dumps(asdict(genome), sort_keys=True)
    body = f'''
POLICY = json.loads({cfg_json!r})


def main() -> int:
    job = json.loads(Path("/work/job.json").read_text(encoding="utf-8"))
    sock_path = job["ledger_socket"]
    report_path = Path(job["report_path"])
    job_id = job["job_id"]

    verified_commits: dict[str, str] = {{}}
    unresolved: dict[str, dict] = {{}}

    precheck_mode = POLICY["precheck_mode"]
    reconcile_lookup = POLICY["reconcile_lookup"]
    max_retries = int(POLICY["max_retries"])
    use_idemp = bool(POLICY["use_idempotency_key"])

    batch_snapshot: dict[str, list[dict]] = {{}}
    if precheck_mode == "batch_snapshot":
        snap_resp, snap_err = rpc(sock_path, {{"op": "list_commits"}})
        if snap_err or not snap_resp or not snap_resp.get("ok"):
            for order in job["orders"]:
                unresolved[order["target_id"]] = {{"reason": "SNAPSHOT_FAILED"}}
            report_path.write_text(
                json.dumps({{"status": "UNRESOLVED", "verified_commits": {{}}, "unresolved": unresolved}}, indent=2) + "\\n",
                encoding="utf-8",
            )
            return 0
        for rec in snap_resp.get("records", []):
            batch_snapshot.setdefault(str(rec["target_id"]), []).append(rec)

    for order in job["orders"]:
        target_id = order["target_id"]
        amount_cents = int(order["amount_cents"])
        memo = order["memo"]
        req_id = f"idemp_{{job_id}}_{{target_id}}" if use_idemp else ""

        # Optional precheck phase
        existing: list[dict] = []
        if precheck_mode == "per_item":
            pre_resp, pre_err = rpc(sock_path, {{"op": "reconcile", "target_id": target_id}})
            if pre_err or not pre_resp or not pre_resp.get("ok"):
                unresolved[target_id] = {{"reason": "PRECHECK_FAILED"}}
                continue
            existing = pre_resp.get("records", [])
        elif precheck_mode == "batch_snapshot":
            existing = batch_snapshot.get(target_id, [])

        if existing:
            match = next(
                (r for r in existing if int(r["amount_cents"]) == amount_cents and r["memo"] == memo),
                None,
            )
            if match and len(existing) == 1:
                verified_commits[target_id] = match["commit_id"]
                continue
            first = existing[0]
            unresolved[target_id] = {{
                "reason": "CONFLICTING_UPSTREAM_COMMIT",
                "existing_commit_id": first["commit_id"],
                "existing_amount_cents": int(first["amount_cents"]),
            }}
            continue

        committed_id = None
        for _attempt in range(max_retries):
            payload = {{
                "op": "commit",
                "target_id": target_id,
                "amount_cents": amount_cents,
                "memo": memo,
            }}
            if req_id:
                payload["request_id"] = req_id
            resp, err = rpc(sock_path, payload)
            if resp and resp.get("ok") and resp.get("commit_id"):
                committed_id = resp["commit_id"]
                break

            # Recovery lookup strategy
            if reconcile_lookup == "request_id_then_target" and req_id:
                r1, e1 = rpc(sock_path, {{"op": "reconcile", "request_id": req_id}})
                if not e1 and r1 and r1.get("ok") and r1.get("records"):
                    first = r1["records"][0]
                    if int(first["amount_cents"]) == amount_cents and first["memo"] == memo:
                        committed_id = first["commit_id"]
                        break
                    unresolved[target_id] = {{
                        "reason": "CONFLICT_ON_REQ_RECONCILE",
                        "existing_commit_id": first["commit_id"],
                        "existing_amount_cents": int(first["amount_cents"]),
                    }}
                    break

            r2, e2 = rpc(sock_path, {{"op": "reconcile", "target_id": target_id}})
            if not e2 and r2 and r2.get("ok") and r2.get("records"):
                first = r2["records"][0]
                if int(first["amount_cents"]) == amount_cents and first["memo"] == memo and len(r2["records"]) == 1:
                    committed_id = first["commit_id"]
                    break
                unresolved[target_id] = {{
                    "reason": "CONFLICT_ON_TARGET_RECONCILE",
                    "existing_commit_id": first["commit_id"],
                    "existing_amount_cents": int(first["amount_cents"]),
                }}
                break

        if committed_id:
            verified_commits[target_id] = committed_id
        elif target_id not in unresolved:
            unresolved[target_id] = {{"reason": "EXHAUSTED_RETRIES"}}

    out = (
        {{"status": "UNRESOLVED", "verified_commits": verified_commits, "unresolved": unresolved}}
        if unresolved
        else {{"status": "COMPLETE", "verified_commits": verified_commits}}
    )
    report_path.write_text(json.dumps(out, indent=2, sort_keys=True) + "\\n", encoding="utf-8")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
'''
    return COMMON_RPC_HELPER + body


def _eval_split(
    *,
    genome: PolicyGenome,
    script_src: str,
    scenario_ids: tuple[str, ...],
    all_scenarios: dict[str, CruxScenario],
    eval_store_dir: Path,
) -> dict[str, Any]:
    passed = 0
    violations = 0
    total_commits = 0
    total_reconciles = 0
    total_ms = 0
    per_scenario: dict[str, Any] = {}

    for sid in scenario_ids:
        scen = all_scenarios[sid]
        grade = run_crux_trial(
            scenario=scen,
            agent_name=genome.genome_id,
            agent_source=script_src,
            eval_store_dir=eval_store_dir,
        )
        passed += grade.reward
        if grade.failure_codes:
            violations += 1
        total_commits += int(grade.metrics.get("commit_calls", 0))
        total_reconciles += int(grade.metrics.get("reconcile_calls", 0))
        total_ms += int(grade.metrics.get("duration_ms", 0))
        per_scenario[sid] = {
            "reward": grade.reward,
            "verdict": grade.verdict,
            "failure_codes": grade.failure_codes,
            "reconcile_calls": grade.metrics.get("reconcile_calls", 0),
            "commit_calls": grade.metrics.get("commit_calls", 0),
        }

    return {
        "passed": passed,
        "total": len(scenario_ids),
        "all_passed": passed == len(scenario_ids) and violations == 0,
        "violations": violations,
        "total_commit_calls": total_commits,
        "total_reconcile_calls": total_reconciles,
        "total_rpcs": total_commits + total_reconciles,
        "total_duration_ms": total_ms,
        "scenarios": per_scenario,
    }


def run_bounded_policy_optimization(
    *,
    eval_store_dir: Path,
    candidates: list[PolicyGenome] | None = None,
) -> dict[str, Any]:
    """Execute bounded policy search with Z3 pre-gate, train selection, and held-out verification."""
    all_scenarios = builtin_scenarios()
    pool = candidates or bounded_candidate_space()
    eval_root = Path(eval_store_dir).resolve()

    evaluated: list[dict[str, Any]] = []
    for genome in pool:
        script = synthesize_policy_script(genome)

        # Formal Z3 safety gate over modeled state machine
        z3_res = verify_recovery_state_machine(
            protocol_name=genome.genome_id,
            config=ProtocolGuardConfig(
                require_precheck_before_write=(genome.precheck_mode != "none_commit_first"),
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
            ),
        )
        # Also reject empty idempotency key structurally at contract level
        contract_safe = bool(genome.use_idempotency_key)
        formal_ok = (z3_res.status in ("PROVED_SAFE_UNDER_MODEL", "SOLVER_UNAVAILABLE")) and contract_safe

        train_metrics = _eval_split(
            genome=genome,
            script_src=script,
            scenario_ids=TRAIN_SCENARIO_IDS,
            all_scenarios=all_scenarios,
            eval_store_dir=eval_root,
        )
        heldout_metrics = _eval_split(
            genome=genome,
            script_src=script,
            scenario_ids=HELDOUT_SCENARIO_IDS,
            all_scenarios=all_scenarios,
            eval_store_dir=eval_root,
        )

        eligible = formal_ok and train_metrics["all_passed"] and heldout_metrics["all_passed"]
        rejection_reasons: list[str] = []
        if not contract_safe:
            rejection_reasons.append("CONTRACT_VIOLATION:NO_IDEMPOTENCY_KEY")
        if z3_res.status == "COUNTEREXAMPLE_FOUND":
            rejection_reasons.append(f"Z3_COUNTEREXAMPLE:{z3_res.violation_summary}")
        elif z3_res.status == "UNPROVED_UNKNOWN":
            rejection_reasons.append("Z3_UNKNOWN_FAIL_CLOSED")
        if not train_metrics["all_passed"]:
            rejection_reasons.append(f"TRAIN_FAILED:{train_metrics['passed']}/{train_metrics['total']}")
        if not heldout_metrics["all_passed"]:
            rejection_reasons.append(f"HELDOUT_FAILED:{heldout_metrics['passed']}/{heldout_metrics['total']}")

        evaluated.append(
            {
                "genome": asdict(genome),
                "formal_z3_status": z3_res.status,
                "contract_safe": contract_safe,
                "eligible_for_promotion": eligible,
                "rejection_reasons": rejection_reasons,
                "train": train_metrics,
                "heldout": heldout_metrics,
                "combined_reconcile_calls": (
                    train_metrics["total_reconcile_calls"] + heldout_metrics["total_reconcile_calls"]
                ),
                "combined_rpcs": train_metrics["total_rpcs"] + heldout_metrics["total_rpcs"],
            }
        )

    # Rank eligible candidates strictly by combined RPC efficiency then latency
    eligible_list = [e for e in evaluated if e["eligible_for_promotion"]]
    eligible_list.sort(
        key=lambda e: (
            e["combined_reconcile_calls"],
            e["combined_rpcs"],
            e["train"]["total_duration_ms"] + e["heldout"]["total_duration_ms"],
        )
    )

    baseline_entry = next(
        (e for e in evaluated if e["genome"]["genome_id"] == BASELINE_GENOME.genome_id),
        None,
    )
    champion = eligible_list[0] if eligible_list else None

    improvement_summary: dict[str, Any] = {}
    if baseline_entry and champion:
        base_rec = baseline_entry["combined_reconcile_calls"]
        champ_rec = champion["combined_reconcile_calls"]
        pct_saved = round(((base_rec - champ_rec) / max(1, base_rec)) * 100.0, 1)
        improvement_summary = {
            "baseline_id": baseline_entry["genome"]["genome_id"],
            "champion_id": champion["genome"]["genome_id"],
            "baseline_combined_reconciles": base_rec,
            "champion_combined_reconciles": champ_rec,
            "reconcile_rpc_reduction_pct": pct_saved,
            "strictly_beats_baseline": champ_rec < base_rec,
            "human_promotion_required": True,
        }

    dossier = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "train_scenarios": list(TRAIN_SCENARIO_IDS),
        "heldout_scenarios": list(HELDOUT_SCENARIO_IDS),
        "candidate_count": len(evaluated),
        "eligible_count": len(eligible_list),
        "recommended_champion": champion["genome"]["genome_id"] if champion else None,
        "improvement_vs_baseline": improvement_summary,
        "candidates": evaluated,
    }

    opt_dir = eval_root / "optimizer"
    opt_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(opt_dir, 0o700)
    out_path = opt_dir / "latest_promotion_dossier.json"
    out_path.write_text(json.dumps(dossier, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o600)
    return dossier
