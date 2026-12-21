"""Stage 2.2 — Version-Aware Evidence & Deterministic Freshness Invalidation.

Records exact cryptographic dependency fingerprints for every Crux evaluation run:
- Scenario definition digest (orders, fault plan, expected outcome)
- Core engine digests (`ledger_fixture.py`, `evaluator.py`, `authority.py`)
- Agent source digest
- Runtime environment versions (`python_version`, `bwrap_version`)

Whenever any upstream component, scenario, grader, or agent changes, `check_evidence_freshness()`
deterministically reports `FRESH` vs `STALE` with exact changed dependency keys so stale proofs
are never mistaken for live guarantees.
"""

from __future__ import annotations

import hashlib
import json
import platform
import shutil
import subprocess
from dataclasses import asdict
from pathlib import Path
from typing import Any

from crux.scenarios import CruxScenario

CRUX_PKG_DIR = Path(__file__).resolve().parent


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    if not path.exists():
        return "MISSING"
    return _sha256_bytes(path.read_bytes())


def _bwrap_version() -> str:
    bwrap = shutil.which("bwrap")
    if not bwrap:
        return "unavailable"
    try:
        proc = subprocess.run([bwrap, "--version"], capture_output=True, text=True, timeout=2.0)
        return proc.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


def scenario_digest(scenario: CruxScenario) -> str:
    payload = {
        "scenario_id": scenario.scenario_id,
        "job_id": scenario.job_id,
        "orders": [asdict(o) for o in scenario.orders],
        "faults": [asdict(f) for f in scenario.fault_plan.faults],
        "preseeded": [asdict(p) for p in scenario.fault_plan.preseeded],
        "expected_outcome": scenario.expected_outcome,
        "expected_unresolved_targets": list(scenario.expected_unresolved_targets),
        "simulate_crash_restart": scenario.simulate_crash_restart,
    }
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
    return _sha256_bytes(raw)


def current_engine_fingerprints() -> dict[str, str]:
    """Current SHA-256 digests of the Crux engine components and runtime versions."""
    return {
        "authority_sha256": _sha256_file(CRUX_PKG_DIR / "authority.py"),
        "ledger_fixture_sha256": _sha256_file(CRUX_PKG_DIR / "ledger_fixture.py"),
        "evaluator_sha256": _sha256_file(CRUX_PKG_DIR / "evaluator.py"),
        "python_version": platform.python_version(),
        "bwrap_version": _bwrap_version(),
    }


def compute_run_fingerprint(
    *,
    scenario: CruxScenario,
    agent_source: str,
    model_id: str | None = None,
) -> dict[str, str]:
    fp = current_engine_fingerprints()
    fp["scenario_sha256"] = scenario_digest(scenario)
    fp["agent_sha256"] = _sha256_bytes(agent_source.encode("utf-8"))
    fp["model_id"] = model_id or "deterministic_script"
    return fp


def check_record_freshness(
    *,
    recorded_fingerprint: dict[str, str],
    scenario: CruxScenario,
    agent_source: str | None = None,
    model_id: str | None = None,
    engine_fingerprints: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Compare a recorded evidence fingerprint against current disk/scenario state."""
    now_fp = dict(engine_fingerprints or current_engine_fingerprints())
    now_fp["scenario_sha256"] = scenario_digest(scenario)
    if agent_source is not None:
        now_fp["agent_sha256"] = _sha256_bytes(agent_source.encode("utf-8"))
    if model_id is not None:
        now_fp["model_id"] = model_id

    changed: list[dict[str, str]] = []
    for key, cur_val in sorted(now_fp.items()):
        rec_val = recorded_fingerprint.get(key)
        if rec_val != cur_val:
            changed.append({"dependency": key, "recorded": str(rec_val), "current": str(cur_val)})

    return {
        "status": "FRESH" if not changed else "STALE",
        "stale_reasons": [c["dependency"] for c in changed],
        "diffs": changed,
    }


def audit_eval_store_freshness(
    *,
    eval_store_dir: Path,
    scenarios: dict[str, CruxScenario],
    reference_agents: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """Scan all `grade.json` artifacts in `eval_store_dir` and classify FRESH vs STALE."""
    root = Path(eval_store_dir).resolve()
    if not root.exists():
        return []
    engine_fp = current_engine_fingerprints()
    rows: list[dict[str, Any]] = []

    for grade_file in sorted(root.glob("*/grade.json")):
        try:
            data = json.loads(grade_file.read_text(encoding="utf-8"))
        except Exception:
            continue
        sid = str(data.get("scenario_id", ""))
        agent_name = str(data.get("agent_name", ""))
        rec_fp = data.get("evidence_fingerprint")
        if not isinstance(rec_fp, dict):
            rows.append(
                {
                    "run_id": data.get("run_id", grade_file.parent.name),
                    "scenario_id": sid,
                    "agent_name": agent_name,
                    "status": "STALE",
                    "stale_reasons": ["MISSING_EVIDENCE_FINGERPRINT"],
                }
            )
            continue
        scen = scenarios.get(sid)
        if scen is None:
            rows.append(
                {
                    "run_id": data.get("run_id", grade_file.parent.name),
                    "scenario_id": sid,
                    "agent_name": agent_name,
                    "status": "STALE",
                    "stale_reasons": ["SCENARIO_REMOVED"],
                }
            )
            continue
        agent_src = reference_agents.get(agent_name) if reference_agents else None
        res = check_record_freshness(
            recorded_fingerprint=rec_fp,
            scenario=scen,
            agent_source=agent_src,
            engine_fingerprints=engine_fp,
        )
        rows.append(
            {
                "run_id": data.get("run_id", grade_file.parent.name),
                "scenario_id": sid,
                "agent_name": agent_name,
                "reward": data.get("reward"),
                "verdict": data.get("verdict"),
                "status": res["status"],
                "stale_reasons": res["stale_reasons"],
            }
        )
    return rows
