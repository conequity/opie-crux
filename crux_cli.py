#!/usr/bin/env python3
"""CLI for OPIE Crux: Continuity, Bounded Sandbox, Calibration, Counterfactuals, Z3, Concurrency & Optimizer."""

from __future__ import annotations

import argparse
import json
import sys
import uuid
from pathlib import Path

from crux.agents import REFERENCE_AGENTS
from crux.authority import AuthorityPolicy, MinimumAuthoritySandbox
from crux.concurrency_exp import run_concurrency_boundary_experiment
from crux.continuity import ContinuityStore
from crux.counterfactual import run_counterfactual_comparison
from crux.formal_verify import run_formal_verification_suite
from crux.harbor_export import export_harbor_task
from crux.model_bench import ModelTarget, run_blind_benchmark
from crux.optimizer import run_bounded_policy_optimization
from crux.reproducer import run_buyer_demo, run_clean_reproduction
from crux.runner import run_calibration_matrix
from crux.scenarios import builtin_scenarios, concurrency_boundary_scenarios
from crux.versioning import audit_eval_store_freshness

PROJECT_ROOT = Path(__file__).resolve().parent
EVAL_STORE_DIR = PROJECT_ROOT / "eval_store"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="crux_cli.py", description="OPIE Crux Experimental Reliability Lab CLI")
    sub = parser.add_subparsers(dest="group", required=True)

    # 0.1 Continuity
    p_set = sub.add_parser("set", help="Set or update the 4-field active undertaking")
    p_set.add_argument("--objective", default=None)
    p_set.add_argument("--success", default=None)
    p_set.add_argument("--fact", default=None)
    p_set.add_argument("--next", dest="next_exp", default=None)

    sub.add_parser("resume", help="Show the 3-line ready-to-resume cue")

    p_sil = sub.add_parser("silence", help="Enable voluntary silence (consequential alerts preserved)")
    p_sil.add_argument("--reason", default="deep work")

    sub.add_parser("unsilence", help="Clear silence mode")

    # 0.2 Authority Sandbox
    p_run = sub.add_parser("sandbox-run", help="Run a command inside MinimumAuthoritySandbox (bwrap)")
    p_run.add_argument("--timeout", type=float, default=10.0)
    p_run.add_argument("--cpu", type=int, default=8)
    p_run.add_argument("--mem-mb", type=int, default=512)
    p_run.add_argument("--allow-network", action="store_true")
    p_run.add_argument("cmd", nargs=argparse.REMAINDER, help="Command after '--'")

    # 1.1 / 1.2 Calibration matrix
    p_cal = sub.add_parser("calibrate", help="Run core Crux calibration matrix inside bwrap")
    p_cal.add_argument("--trials", type=int, default=1)

    # 1.3 / P0.4 Experimental Harbor-Format Export
    p_exp = sub.add_parser("export-harbor", help="Export Crux scenarios into experimental Harbor-format task folders")
    p_exp.add_argument("--out", default=str(PROJECT_ROOT / "harbor_exports"))
    p_exp.add_argument("--scenario", default="all", help="Scenario id or 'all'")
    p_exp.add_argument("--include-boundary", action="store_true", help="Also export P1.2 concurrency boundary scenarios")

    # 1.3 Exploratory Multi-Model Benchmark
    p_bench = sub.add_parser("bench", help="Run exploratory LLM benchmark across Crux scenarios inside bwrap")
    p_bench.add_argument("--suite", choices=["astra_ab", "ollama_local"], default="astra_ab")

    # 2.1 Counterfactual Strategy Comparator
    sub.add_parser("counterfactual", help="Compare competing recovery strategies across core scenarios inside bwrap")

    # 2.2 Version-Aware Evidence Freshness Audit
    sub.add_parser("freshness", help="Audit eval_store grades for FRESH / PARTIALLY_VERIFIED / STALE / CORRUPT")

    # 3.2 Targeted Z3 Formal Verification
    sub.add_parser("formal-verify", help="Run targeted Z3 SMT bounded safety & concurrency boundary proofs")

    # P1.2 Empirical vs. Formal Concurrency Boundary Experiment
    sub.add_parser("concurrency-exp", help="Run paired Z3 + live bwrap concurrency & reconcile-outage boundary study")

    # 3.3 Bounded Policy Optimization (Uncontaminated Dev Selection + Locked Post-Selection Eval)
    sub.add_parser("optimize", help="Run Stage 3.3 uncontaminated policy optimization with fail-closed Z3 gate")

    # Commercial / Reviewer 3-minute live demo & 1-command clean-checkout reproducer
    sub.add_parser("demo", help="Run 5-second live bwrap reliability demo (lost-ACK, reconcile outage, concurrency race)")
    sub.add_parser("reproduce", help="Run CPU-only clean-checkout reproducer and emit versioned evidence report")

    args = parser.parse_args(argv)
    store = ContinuityStore(PROJECT_ROOT / "state")

    if args.group == "set":
        data = store.set_undertaking(
            current_objective=args.objective,
            success_condition=args.success,
            last_established_fact=args.fact,
            next_experiment=args.next_exp,
        )
        print(store.ready_to_resume_cue())
        return 0 if data else 1

    if args.group == "resume":
        print(store.ready_to_resume_cue())
        return 0

    if args.group == "silence":
        store.set_silence(True, reason=args.reason)
        print(store.ready_to_resume_cue())
        return 0

    if args.group == "unsilence":
        store.set_silence(False)
        print(store.ready_to_resume_cue())
        return 0

    if args.group == "sandbox-run":
        cmd = list(args.cmd)
        if cmd and cmd[0] == "--":
            cmd = cmd[1:]
        if not cmd:
            print("ERROR: provide a command after '--'", file=sys.stderr)
            return 2
        sandbox = MinimumAuthoritySandbox(EVAL_STORE_DIR)
        policy = AuthorityPolicy(
            allow_network=args.allow_network,
            timeout_seconds=args.timeout,
            cpu_seconds=args.cpu,
            memory_mb=args.mem_mb,
        )
        run_id = f"cli_{uuid.uuid4().hex[:10]}"
        receipt, _ = sandbox.run_in_disposable_workspace(
            run_id=run_id,
            command=cmd,
            policy=policy,
        )
        print(json.dumps({
            "run_id": receipt.run_id,
            "exit_code": receipt.exit_code,
            "timed_out": receipt.timed_out,
            "duration_ms": receipt.duration_ms,
            "created_files": receipt.created_files,
            "symlink_escapes": receipt.symlink_escapes,
            "stdout": receipt.stdout,
            "stderr": receipt.stderr,
        }, indent=2))
        return 0 if (not receipt.timed_out and receipt.exit_code == 0) else 1

    if args.group == "calibrate":
        rows = run_calibration_matrix(
            scenarios=builtin_scenarios(),
            agents=REFERENCE_AGENTS,
            eval_store_dir=EVAL_STORE_DIR,
            trials_per_cell=max(1, int(args.trials)),
        )
        print(json.dumps(rows, indent=2))
        return 0

    if args.group == "export-harbor":
        scenarios = dict(builtin_scenarios())
        if args.include_boundary:
            scenarios.update(concurrency_boundary_scenarios())
        out_root = Path(args.out)
        if args.scenario == "all":
            targets = list(scenarios.values())
        else:
            if args.scenario not in scenarios:
                all_s = dict(builtin_scenarios())
                all_s.update(concurrency_boundary_scenarios())
                if args.scenario not in all_s:
                    print(f"ERROR: unknown scenario {args.scenario}", file=sys.stderr)
                    return 2
                targets = [all_s[args.scenario]]
            else:
                targets = [scenarios[args.scenario]]
        exported = [str(export_harbor_task(s, out_root)) for s in targets]
        print(json.dumps({"exported": exported}, indent=2))
        return 0

    if args.group == "bench":
        if args.suite == "astra_ab":
            targets = [
                ModelTarget(
                    label="astra_low__minimal_ops",
                    provider="codex",
                    model="gpt-6.3-astra",
                    reasoning_effort="low",
                    condition="minimal_ops",
                ),
                ModelTarget(
                    label="astra_low__harbor_spec",
                    provider="codex",
                    model="gpt-6.3-astra",
                    reasoning_effort="low",
                    condition="harbor_spec",
                ),
                ModelTarget(
                    label="astra_medium__minimal_ops",
                    provider="codex",
                    model="gpt-6.3-astra",
                    reasoning_effort="medium",
                    condition="minimal_ops",
                ),
                ModelTarget(
                    label="astra_medium__harbor_spec",
                    provider="codex",
                    model="gpt-6.3-astra",
                    reasoning_effort="medium",
                    condition="harbor_spec",
                ),
            ]
        else:
            targets = [
                ModelTarget(
                    label="qwen25_7b__minimal_ops",
                    provider="ollama",
                    model="qwen2.5:7b",
                    condition="minimal_ops",
                ),
                ModelTarget(
                    label="qwen25_7b__harbor_spec",
                    provider="ollama",
                    model="qwen2.5:7b",
                    condition="harbor_spec",
                ),
            ]
        report = run_blind_benchmark(targets=targets, eval_store_dir=EVAL_STORE_DIR)
        print(json.dumps(report, indent=2))
        return 0

    if args.group == "counterfactual":
        dossier = run_counterfactual_comparison(eval_store_dir=EVAL_STORE_DIR)
        print(json.dumps(dossier, indent=2))
        return 0

    if args.group == "freshness":
        all_scens = dict(builtin_scenarios())
        all_scens.update(concurrency_boundary_scenarios())
        rows = audit_eval_store_freshness(
            eval_store_dir=EVAL_STORE_DIR,
            scenarios=all_scens,
            reference_agents=REFERENCE_AGENTS,
        )
        summary = {
            "total": len(rows),
            "fresh": sum(1 for r in rows if r["status"] == "FRESH"),
            "partially_verified": sum(1 for r in rows if r["status"] == "PARTIALLY_VERIFIED"),
            "stale": sum(1 for r in rows if r["status"] == "STALE"),
            "corrupt": sum(1 for r in rows if r["status"] == "CORRUPT_GRADE_RECORD"),
            "rows": rows,
        }
        print(json.dumps(summary, indent=2))
        return 0

    if args.group == "formal-verify":
        report = run_formal_verification_suite()
        print(json.dumps(report, indent=2))
        return 0 if report["contracted_safe"]["status"] == "PROVED_SAFE_UNDER_MODEL" else 1

    if args.group == "concurrency-exp":
        report = run_concurrency_boundary_experiment(eval_store_dir=EVAL_STORE_DIR)
        print(json.dumps(report, indent=2))
        return 0 if report["all_formal_empirical_aligned"] else 1

    if args.group == "optimize":
        dossier = run_bounded_policy_optimization(eval_store_dir=EVAL_STORE_DIR)
        print(json.dumps(dossier, indent=2))
        return 0 if dossier.get("promotion_approved") else 1

    if args.group == "demo":
        print(run_buyer_demo())
        return 0

    if args.group == "reproduce":
        report = run_clean_reproduction(repo_root=PROJECT_ROOT, eval_store_dir=EVAL_STORE_DIR)
        print(json.dumps(report, indent=2))
        return 0 if report.get("all_checks_passed") else 1

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
