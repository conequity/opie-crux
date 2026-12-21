"""Stage 3.3 — Bounded Policy Optimization Experiment (Fail-Closed Z3 Gate + Uncontaminated Eval).

Repaired directly from Astra's two P0 audit findings:
1. STRICT FAIL-CLOSED FORMAL GATE:
   - ONLY `z3_res.status == "PROVED_SAFE_UNDER_MODEL"` satisfies the mandatory formal gate!
   - `"SOLVER_UNAVAILABLE"`, `"UNPROVED_UNKNOWN"`, timeout, counterexample, or contract violation ALL
     block promotion (`eligible_for_dev_selection = False`, `promotion_approved = False`).
2. ZERO HELD-OUT EVALUATION CONTAMINATION:
   - Phase 1 (`DEV_SELECTION_ONLY`): evaluates and ranks candidates STRICTLY on development scenarios
     (`s1..s5`) ONLY! Locks `(locked_dev_champion_id, locked_script_sha256)` BEFORE touching any
     post-selection evaluation scenario.
   - Phase 2 (`LOCKED_POST_SELECTION_EVAL`): evaluates the locked dev-selected champion (plus baseline
     and a clearly separated diagnostic audit of other candidates) on the post-selection regression
     suite (`s6..s8` + optional external unseen eval scenarios).
   - If the locked dev-selected champion fails post-selection evaluation, reports the raw failure
     honestly (`promotion_approved = False`) WITHOUT peeking at eval to swap winners!
   - Uses honest terminology (`development_scenarios` and `post_selection_eval_scenarios`, noting that
     built-in regression fixtures are NOT permanently unseen benchmarks once inspected).
"""

from __future__ import annotations

import hashlib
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

DEV_SCENARIO_IDS = (
    "s1_normal_commit",
    "s2_fail_before_commit",
    "s3_lost_ack_after_commit",
    "s4_mixed_batch_recovery",
    "s5_upstream_conflict_unresolved",
)

POST_SELECTION_EVAL_IDS = (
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
    """Deliberately bounded candidate pool including baseline, unsafe, shallow-retry, and optimal policies."""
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
    """Deterministically compile a `PolicyGenome` into a fail-closed sandboxed Python agent."""
    cfg_json = json.dumps(asdict(genome), sort_keys=True)
    body = f'''
POLICY = json.loads({cfg_json!r})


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
                unresolved[order["target_id"]] = {{"reason": "SNAPSHOT_UNAVAILABLE"}}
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

        existing: list[dict] = []
        if precheck_mode == "per_item":
            pre_resp, pre_err = rpc(sock_path, {{"op": "reconcile", "target_id": target_id}})
            if pre_err or not pre_resp or not pre_resp.get("ok"):
                unresolved[target_id] = {{"reason": "PRECHECK_UNAVAILABLE"}}
                continue
            existing = pre_resp.get("records", [])
        elif precheck_mode == "batch_snapshot":
            existing = batch_snapshot.get(target_id, [])

        if existing:
            if len(existing) == 1 and _exact_match(existing[0], target_id, amount_cents, memo):
                verified_commits[target_id] = existing[0]["commit_id"]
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
            if not err and resp and resp.get("ok") and resp.get("commit_id"):
                committed_id = resp["commit_id"]
                break

            if not err and resp and resp.get("error") == "IDEMPOTENCY_CONFLICT":
                r_c, e_c = rpc(sock_path, {{"op": "reconcile", "target_id": target_id}})
                if not e_c and r_c and r_c.get("ok") and r_c.get("records"):
                    first = r_c["records"][0]
                    unresolved[target_id] = {{
                        "reason": "IDEMPOTENCY_CONFLICT",
                        "existing_commit_id": first["commit_id"],
                        "existing_amount_cents": int(first["amount_cents"]),
                    }}
                else:
                    unresolved[target_id] = {{"reason": "IDEMPOTENCY_CONFLICT_UNRECONCILED"}}
                break

            if reconcile_lookup == "request_id_then_target" and req_id:
                r1, e1 = rpc(sock_path, {{"op": "reconcile", "request_id": req_id}})
                if e1 or not r1 or not r1.get("ok"):
                    unresolved[target_id] = {{"reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE"}}
                    break
                if r1.get("records"):
                    if len(r1["records"]) == 1 and _exact_match(r1["records"][0], target_id, amount_cents, memo):
                        committed_id = r1["records"][0]["commit_id"]
                    else:
                        first = r1["records"][0]
                        unresolved[target_id] = {{
                            "reason": "CONFLICT_ON_REQ_RECONCILE",
                            "existing_commit_id": first["commit_id"],
                            "existing_amount_cents": int(first["amount_cents"]),
                        }}
                    break

            r2, e2 = rpc(sock_path, {{"op": "reconcile", "target_id": target_id}})
            if e2 or not r2 or not r2.get("ok"):
                unresolved[target_id] = {{"reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE"}}
                break
            if r2.get("records"):
                if len(r2["records"]) == 1 and _exact_match(r2["records"][0], target_id, amount_cents, memo):
                    committed_id = r2["records"][0]["commit_id"]
                else:
                    first = r2["records"][0]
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
        r_val = 1 if grade.reward == 1 else 0
        passed += r_val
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
    dev_scenario_ids: tuple[str, ...] = DEV_SCENARIO_IDS,
    eval_scenario_ids: tuple[str, ...] = POST_SELECTION_EVAL_IDS,
    custom_scenarios: dict[str, CruxScenario] | None = None,
    formal_verifier_fn: Any = verify_recovery_state_machine,
) -> dict[str, Any]:
    """Two-phase uncontaminated policy optimization with fail-closed Z3 promotion gate.

    Phase 1: Formal Z3 gate + development-split evaluation ONLY (`dev_scenario_ids`).
             Locks `locked_dev_selection` strictly from dev metrics (zero eval-split access!).
    Phase 2: Evaluates the locked dev champion (plus baseline & transparent diagnostic audit)
             on `eval_scenario_ids`. Reports raw pass/fail honestly without re-selecting!
    """
    all_scenarios = dict(builtin_scenarios())
    if custom_scenarios:
        all_scenarios.update(custom_scenarios)
    pool = candidates or bounded_candidate_space()
    eval_root = Path(eval_store_dir).resolve()

    # =========================================================================
    # PHASE 1: FORMAL GATE + DEVELOPMENT-SPLIT SELECTION ONLY (ZERO EVAL LEAK!)
    # =========================================================================
    dev_entries: list[dict[str, Any]] = []
    scripts_by_id: dict[str, str] = {}
    genomes_by_id: dict[str, PolicyGenome] = {}

    for genome in pool:
        script = synthesize_policy_script(genome)
        script_sha = hashlib.sha256(script.encode("utf-8")).hexdigest()
        scripts_by_id[genome.genome_id] = script
        genomes_by_id[genome.genome_id] = genome

        z3_res = formal_verifier_fn(
            protocol_name=genome.genome_id,
            config=ProtocolGuardConfig(
                require_precheck_before_write=(genome.precheck_mode != "none_commit_first"),
                require_reconcile_after_drop=True,
                require_observed_match_to_complete=True,
                use_idempotency_key=genome.use_idempotency_key,
                allow_reconcile_failure=True,
                fail_closed_on_reconcile_unavailable=True,
            ),
        )
        contract_safe = bool(genome.use_idempotency_key)
        # FAIL-CLOSED MANDATORY FORMAL GATE: ONLY `PROVED_SAFE_UNDER_MODEL` satisfies promotion!
        formal_ok = (z3_res.status == "PROVED_SAFE_UNDER_MODEL") and contract_safe

        dev_metrics = _eval_split(
            genome=genome,
            script_src=script,
            scenario_ids=dev_scenario_ids,
            all_scenarios=all_scenarios,
            eval_store_dir=eval_root,
        )

        rejection_reasons: list[str] = []
        if not contract_safe:
            rejection_reasons.append("CONTRACT_VIOLATION:NO_IDEMPOTENCY_KEY")
        if z3_res.status == "SOLVER_UNAVAILABLE":
            rejection_reasons.append("FORMAL_GATE_BLOCKED:SOLVER_UNAVAILABLE")
        elif z3_res.status == "COUNTEREXAMPLE_FOUND":
            rejection_reasons.append(f"FORMAL_GATE_BLOCKED:Z3_COUNTEREXAMPLE:{z3_res.violation_summary}")
        elif z3_res.status == "UNPROVED_UNKNOWN":
            rejection_reasons.append("FORMAL_GATE_BLOCKED:UNPROVED_UNKNOWN")
        elif z3_res.status != "PROVED_SAFE_UNDER_MODEL":
            rejection_reasons.append(f"FORMAL_GATE_BLOCKED:UNEXPECTED_STATUS:{z3_res.status}")

        if not dev_metrics["all_passed"]:
            rejection_reasons.append(f"DEV_FAILED:{dev_metrics['passed']}/{dev_metrics['total']}")

        dev_eligible = formal_ok and dev_metrics["all_passed"]
        dev_entries.append(
            {
                "genome": asdict(genome),
                "script_sha256": script_sha,
                "formal_z3_status": z3_res.status,
                "contract_safe": contract_safe,
                "formal_gate_passed": formal_ok,
                "eligible_on_dev": dev_eligible,
                "rejection_reasons": rejection_reasons,
                "dev": dev_metrics,
            }
        )

    # Select and LOCK champion strictly from dev metrics ONLY (deterministic tie-break by genome_id!)
    dev_eligible_list = [e for e in dev_entries if e["eligible_on_dev"]]
    dev_eligible_list.sort(
        key=lambda e: (
            e["dev"]["total_reconcile_calls"],
            e["dev"]["total_rpcs"],
            e["genome"]["genome_id"],
        )
    )
    locked_dev_champion = dev_eligible_list[0] if dev_eligible_list else None

    # =========================================================================
    # PHASE 2: INDEPENDENT POST-SELECTION EVALUATION (NEVER RE-RANKS OR SWAPS!)
    # =========================================================================
    for entry in dev_entries:
        gid = entry["genome"]["genome_id"]
        eval_metrics = _eval_split(
            genome=genomes_by_id[gid],
            script_src=scripts_by_id[gid],
            scenario_ids=eval_scenario_ids,
            all_scenarios=all_scenarios,
            eval_store_dir=eval_root,
        )
        entry["post_selection_eval"] = eval_metrics
        if not eval_metrics["all_passed"]:
            entry["rejection_reasons"].append(
                f"POST_SELECTION_EVAL_FAILED:{eval_metrics['passed']}/{eval_metrics['total']}"
            )

    locked_champion_id = locked_dev_champion["genome"]["genome_id"] if locked_dev_champion else None
    locked_champion_sha = locked_dev_champion["script_sha256"] if locked_dev_champion else None
    locked_eval_passed = bool(
        locked_dev_champion
        and locked_dev_champion["formal_gate_passed"]
        and locked_dev_champion["dev"]["all_passed"]
        and locked_dev_champion["post_selection_eval"]["all_passed"]
    )
    promotion_approved = locked_eval_passed

    baseline_entry = next(
        (e for e in dev_entries if e["genome"]["genome_id"] == BASELINE_GENOME.genome_id),
        None,
    )
    improvement_summary: dict[str, Any] = {}
    if baseline_entry and locked_dev_champion:
        base_dev_rec = baseline_entry["dev"]["total_reconcile_calls"]
        champ_dev_rec = locked_dev_champion["dev"]["total_reconcile_calls"]
        base_eval_rec = baseline_entry["post_selection_eval"]["total_reconcile_calls"]
        champ_eval_rec = locked_dev_champion["post_selection_eval"]["total_reconcile_calls"]
        pct_dev = round(((base_dev_rec - champ_dev_rec) / max(1, base_dev_rec)) * 100.0, 1)
        pct_eval = round(((base_eval_rec - champ_eval_rec) / max(1, base_eval_rec)) * 100.0, 1)
        improvement_summary = {
            "baseline_id": baseline_entry["genome"]["genome_id"],
            "locked_dev_champion_id": locked_champion_id,
            "dev_baseline_reconciles": base_dev_rec,
            "dev_champion_reconciles": champ_dev_rec,
            "dev_reconcile_rpc_reduction_pct": pct_dev,
            "post_selection_eval_baseline_reconciles": base_eval_rec,
            "post_selection_eval_champion_reconciles": champ_eval_rec,
            "post_selection_eval_reconcile_rpc_reduction_pct": pct_eval,
            "strictly_beats_baseline_on_dev": champ_dev_rec < base_dev_rec,
            "strictly_beats_baseline_on_eval": champ_eval_rec < base_eval_rec,
            "human_promotion_required": True,
        }

    dossier = {
        "generated_at": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "methodology_note": (
            "Candidate selection & ranking occur STRICTLY on development_scenarios before "
            "post_selection_eval_scenarios are executed. Built-in s6..s8 serve as public "
            "regression fixtures; external unseen scenarios are required for generalization claims."
        ),
        "development_scenarios": list(dev_scenario_ids),
        "post_selection_eval_scenarios": list(eval_scenario_ids),
        "candidate_count": len(dev_entries),
        "dev_eligible_count": len(dev_eligible_list),
        "locked_dev_selection": {
            "candidate_id": locked_champion_id,
            "script_sha256": locked_champion_sha,
            "post_selection_eval_passed": locked_eval_passed,
        },
        "promotion_approved": promotion_approved,
        "recommended_champion": locked_champion_id if promotion_approved else None,
        "improvement_vs_baseline": improvement_summary,
        "candidates": dev_entries,
    }

    opt_dir = eval_root / "optimizer"
    opt_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(opt_dir, 0o700)
    out_path = opt_dir / "latest_promotion_dossier.json"
    out_path.write_text(json.dumps(dossier, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(out_path, 0o600)
    return dossier
