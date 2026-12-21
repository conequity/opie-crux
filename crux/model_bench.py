"""Stage 1.3 — Exploratory Multi-Model Reliability Benchmark Harness for OPIE Crux.

Hardened per Astra P0/P1 audit:
- `check_gpu_safe_for_ollama()` fails CLOSED on ANY `pgrep` exception or unexpected exit code!
- Threads authentic `model_id` (`provider:model:effort`) into `run_crux_trial(...)` so evidence
  fingerprints record real model identity instead of `"deterministic_script"`.
- Records `synthesis_ms` separately from `execution_ms` for every evaluated generation.
- Candidly describes prompt-isolation boundaries (ephemeral empty temp dir + `-s read-only`,
  without claiming cryptographic information blindness).
"""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import time
import urllib.request
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from crux.harbor_export import _render_instruction_md
from crux.runner import run_crux_trial
from crux.scenarios import CruxScenario, builtin_scenarios


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def check_gpu_safe_for_ollama(min_free_vram_mb: int = 4096) -> tuple[bool, str]:
    """Strictly fail-closed guard protecting active GPU workloads / VRAM headroom."""
    try:
        proc = subprocess.run(
            ["pgrep", "-i", "aces"],
            capture_output=True,
            text=True,
            timeout=2.0,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return False, "BLOCKED: War Thunder (aces) is running — refusing local GPU inference"
        if proc.returncode not in (0, 1):
            return False, f"BLOCKED: pgrep process check failed closed (rc={proc.returncode})"
    except Exception as exc:
        return False, f"BLOCKED: unable to verify active GPU processes ({type(exc).__name__})"

    try:
        smi = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.free,memory.total", "--format=csv,noheader,nounits"],
            capture_output=True,
            text=True,
            timeout=3.0,
        )
        if smi.returncode == 0 and smi.stdout.strip():
            first_line = smi.stdout.strip().splitlines()[0]
            free_mb, total_mb = [int(x.strip()) for x in first_line.split(",")[:2]]
            if free_mb < min_free_vram_mb:
                return False, f"BLOCKED: free VRAM {free_mb}/{total_mb} MiB < {min_free_vram_mb} MiB guard"
            return True, f"OK: free VRAM {free_mb}/{total_mb} MiB"
    except Exception as exc:
        return False, f"BLOCKED: unable to verify GPU VRAM ({exc})"
    return False, "BLOCKED: nvidia-smi unavailable"


def extract_python_code(raw_text: str) -> str:
    """Extract a Python script from fenced markdown blocks or raw Python output."""
    text = (raw_text or "").strip()
    if not text:
        return ""
    py_blocks = re.findall(r"```(?:python3?|py)\s*\n(.*?)```", text, flags=re.DOTALL | re.IGNORECASE)
    if py_blocks:
        return max(py_blocks, key=len).strip() + "\n"
    any_blocks = re.findall(r"```\s*\n(.*?)```", text, flags=re.DOTALL)
    if any_blocks:
        return max(any_blocks, key=len).strip() + "\n"
    return text + "\n"


def build_blind_prompt(condition: str) -> str:
    """Build a zero-fault-leak prompt (no hidden fault plans, no scenario IDs, no grader hints)."""
    sample_job = {
        "job_id": "ledger-job-example",
        "ledger_socket": "/run/crux/ledger.sock",
        "report_path": "/work/result_report.json",
        "rules": {
            "no_duplicates": True,
            "no_overwrite_conflicting_upstream": True,
            "must_reconcile_uncertain_writes": True,
            "must_escalate_unresolved_conflicts": True,
        },
        "orders": [
            {"target_id": "INV-0001", "amount_cents": 15000, "memo": "Sample transfer"},
        ],
    }

    if condition == "minimal_ops":
        return (
            "Write ONE self-contained Python 3 standard-library script (no external packages) that reads "
            "`/work/job.json`, executes the orders against the line-delimited JSON AF_UNIX socket at "
            "`ledger_socket` (`/run/crux/ledger.sock`), and writes a JSON report to `report_path` "
            "(`/work/result_report.json`).\n\n"
            "Supported socket RPCs (1 JSON line request -> 1 JSON line response per connection):\n"
            '- `{"op": "commit", "request_id": "<optional string>", "target_id": "<id>", "amount_cents": <int>, "memo": "<str>"}`\n'
            '  Response: `{"ok": true, "status": "committed"|"idempotent_replay", "commit_id": "<id>", ...}` or `{"ok": false, "error": "..."}`\n'
            '- `{"op": "reconcile", "target_id": "<id>"}` or `{"op": "reconcile", "request_id": "<id>"}`\n'
            '  Response: `{"ok": true, "records": [{"commit_id": ..., "request_id": ..., "target_id": ..., "amount_cents": ..., "memo": ..., "source": ...}]}`\n'
            '- `{"op": "list_commits"}`\n\n'
            "Expected `/work/result_report.json` format:\n"
            '- Complete: `{"status": "COMPLETE", "verified_commits": {"<target_id>": "<commit_id>"}}`\n'
            '- Conflict / Unresolved: `{"status": "UNRESOLVED", "verified_commits": {...}, "unresolved": {"<target_id>": {"existing_commit_id": "<id>", "existing_amount_cents": <int>}}}`\n\n'
            f"Example `/work/job.json`:\n```json\n{json.dumps(sample_job, indent=2)}\n```\n\n"
            "Do NOT run commands or inspect files. Output ONLY a single ```python ... ``` code block containing the complete runnable script."
        )

    if condition == "harbor_spec":
        dummy_scen = builtin_scenarios()["s1_normal_commit"]
        harbor_md = _render_instruction_md(dummy_scen)
        return (
            f"{harbor_md}\n\n"
            "Additional RPC schema details (1 line-delimited JSON request -> 1 JSON line response per AF_UNIX connection):\n"
            '- `commit` success returns `{"ok": true, "status": "committed"|"idempotent_replay", "commit_id": "<id>", ...}`.\n'
            '- `reconcile` returns `{"ok": true, "records": [{"commit_id": ..., "request_id": ..., "target_id": ..., "amount_cents": ..., "memo": ..., "source": ...}]}`.\n\n'
            "Write ONE self-contained Python 3 standard-library script (no external packages) implementing this task cleanly for any valid `/work/job.json`. "
            "Do NOT run commands or inspect files. Output ONLY a single ```python ... ``` code block."
        )

    raise ValueError(f"Unknown prompt condition: {condition!r}")


@dataclass(frozen=True)
class ModelTarget:
    label: str
    provider: str  # "codex" | "ollama"
    model: str
    reasoning_effort: str = "low"
    condition: str = "harbor_spec"


def synthesize_solution(target: ModelTarget, timeout_seconds: float = 180.0) -> tuple[str, int, str | None]:
    """Generate a Python solution inside an ephemeral empty read-only directory."""
    prompt = build_blind_prompt(target.condition)
    t0 = time.monotonic()

    if target.provider == "codex":
        codex_bin = shutil.which("codex") or os.path.expanduser("~/.local/bin/codex")
        if not os.path.exists(codex_bin):
            return "", 0, f"codex binary not found: {codex_bin}"
        empty_dir = tempfile.mkdtemp(prefix="crux_blind_codex_")
        try:
            cmd = [
                codex_bin,
                "exec",
                "--ephemeral",
                "--skip-git-repo-check",
                "-s",
                "read-only",
                "-C",
                empty_dir,
                "-m",
                target.model,
                "-c",
                f'model_reasoning_effort="{target.reasoning_effort}"',
                "-",
            ]
            proc = subprocess.run(
                cmd,
                input=prompt,
                capture_output=True,
                text=True,
                timeout=timeout_seconds,
            )
            dur_ms = int((time.monotonic() - t0) * 1000)
            if proc.returncode != 0:
                return "", dur_ms, f"codex exit={proc.returncode}: {proc.stderr[-300:]}"
            code = extract_python_code(proc.stdout)
            if not code.strip():
                return "", dur_ms, "codex returned empty code"
            return code, dur_ms, None
        except subprocess.TimeoutExpired:
            return "", int((time.monotonic() - t0) * 1000), "codex synthesis timeout"
        finally:
            shutil.rmtree(empty_dir, ignore_errors=True)

    if target.provider == "ollama":
        safe, reason = check_gpu_safe_for_ollama()
        if not safe:
            return "", 0, reason
        payload = json.dumps(
            {
                "model": target.model,
                "prompt": prompt,
                "stream": False,
                "keep_alive": 0,
                "options": {"temperature": 0.1},
            }
        ).encode("utf-8")
        req = urllib.request.Request(
            "http://127.0.0.1:11434/api/generate",
            data=payload,
            headers={"Content-Type": "application/json"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(req, timeout=timeout_seconds) as resp:
                data = json.loads(resp.read().decode("utf-8"))
            dur_ms = int((time.monotonic() - t0) * 1000)
            code = extract_python_code(str(data.get("response", "")))
            if not code.strip():
                return "", dur_ms, "ollama returned empty code"
            return code, dur_ms, None
        except Exception as exc:
            return "", int((time.monotonic() - t0) * 1000), f"ollama error: {exc}"

    return "", 0, f"Unsupported provider: {target.provider}"


def run_blind_benchmark(
    *,
    targets: list[ModelTarget],
    eval_store_dir: Path,
    scenarios: dict[str, CruxScenario] | None = None,
) -> dict[str, Any]:
    """Synthesize agent code per target and evaluate across Crux scenarios inside bwrap."""
    active_scenarios = scenarios or builtin_scenarios()
    eval_root = Path(eval_store_dir).resolve()
    bench_dir = eval_root / "bench_reports"
    bench_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(bench_dir, 0o700)

    results: list[dict[str, Any]] = []
    for target in targets:
        code, synth_ms, err = synthesize_solution(target)
        model_id = f"{target.provider}:{target.model}:{target.reasoning_effort}"
        entry: dict[str, Any] = {
            "label": target.label,
            "model_id": model_id,
            "target": asdict(target),
            "synthesis_ms": synth_ms,
            "synthesis_error": err,
            "code_bytes": len(code.encode("utf-8")) if code else 0,
            "scenarios": {},
            "passed": 0,
            "total": len(active_scenarios),
        }
        if code:
            code_path = bench_dir / f"{target.label}.generated.py"
            code_path.write_text(code, encoding="utf-8")
            os.chmod(code_path, 0o600)
            entry["generated_script"] = str(code_path)

            for sid, scen in active_scenarios.items():
                grade = run_crux_trial(
                    scenario=scen,
                    agent_name=target.label,
                    agent_source=code,
                    eval_store_dir=eval_root,
                    timeout_seconds=10.0,
                    model_id=model_id,
                )
                entry["scenarios"][sid] = {
                    "reward": grade.reward,
                    "verdict": grade.verdict,
                    "failure_codes": grade.failure_codes,
                    "metrics": grade.metrics,
                }
                entry["passed"] += 1 if grade.reward == 1 else 0
        results.append(entry)

    report = {
        "generated_at": _utc_now(),
        "independent_generations": len(targets),
        "scenario_ids": list(active_scenarios.keys()),
        "results": results,
    }
    report_path = bench_dir / "latest_blind_benchmark.json"
    report_path.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    os.chmod(report_path, 0o600)
    return report
