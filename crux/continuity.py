"""Stage 0.1 — Lean 4-Field Human Continuity & Explicit Silence.

Strictly obeys Astra's red-line:
- Single explicit undertaking record with 4 core fields:
  current_objective, success_condition, last_established_fact, next_experiment.
- Explicit voluntary silence/resume state (always preserves consequential alerts).
- Compact 3-line ready-to-resume cue (curing attention residue without bloating into an orchestrator).
- Lightweight weekly Economic Reality Check & post-investigation Flow Reality Check append-only logs.
- Atomic 0600 local JSON storage, zero external dependencies, zero OPIE production touch.
"""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

DEFAULT_STATE_DIR = Path(__file__).resolve().parent.parent / "state"


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _ensure_private_dir(path: Path) -> None:
    path.mkdir(parents=True, exist_ok=True)
    os.chmod(path, 0o700)


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(payload, fh, indent=2, sort_keys=True)
            fh.write("\n")
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
        os.chmod(path, 0o600)
    except Exception:
        if os.path.exists(tmp_name):
            os.unlink(tmp_name)
        raise


def _append_jsonl_private(path: Path, record: dict[str, Any]) -> None:
    _ensure_private_dir(path.parent)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND
    fd = os.open(str(path), flags, 0o600)
    try:
        os.chmod(path, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(record, sort_keys=True) + "\n")
            fh.flush()
            os.fsync(fh.fileno())
    except Exception:
        raise


class ContinuityStore:
    """Minimal, honest human continuity record + silence flag."""

    def __init__(self, state_dir: Path | None = None) -> None:
        self.state_dir = Path(state_dir) if state_dir is not None else DEFAULT_STATE_DIR
        self.undertaking_path = self.state_dir / "active_undertaking.json"
        self.econ_log_path = self.state_dir / "economic_reality_checks.jsonl"
        self.flow_log_path = self.state_dir / "flow_reality_checks.jsonl"

    def load(self) -> dict[str, Any]:
        if not self.undertaking_path.exists():
            return {
                "current_objective": "",
                "success_condition": "",
                "last_established_fact": "",
                "next_experiment": "",
                "silenced": False,
                "silence_reason": "",
                "consequential_alerts_preserved": True,
                "updated_at": None,
            }
        with self.undertaking_path.open("r", encoding="utf-8") as fh:
            return json.load(fh)

    def set_undertaking(
        self,
        *,
        current_objective: str | None = None,
        success_condition: str | None = None,
        last_established_fact: str | None = None,
        next_experiment: str | None = None,
    ) -> dict[str, Any]:
        data = self.load()
        if current_objective is not None:
            data["current_objective"] = current_objective.strip()
        if success_condition is not None:
            data["success_condition"] = success_condition.strip()
        if last_established_fact is not None:
            data["last_established_fact"] = last_established_fact.strip()
        if next_experiment is not None:
            data["next_experiment"] = next_experiment.strip()
        data["consequential_alerts_preserved"] = True
        data["updated_at"] = _utc_now()
        _atomic_write_json(self.undertaking_path, data)
        return data

    def set_silence(self, silenced: bool, reason: str = "") -> dict[str, Any]:
        data = self.load()
        data["silenced"] = bool(silenced)
        data["silence_reason"] = reason.strip() if silenced else ""
        data["consequential_alerts_preserved"] = True
        data["updated_at"] = _utc_now()
        _atomic_write_json(self.undertaking_path, data)
        return data

    def ready_to_resume_cue(self) -> str:
        """Return a tight 3-line resumption cue (never a bloated recap)."""
        data = self.load()
        obj = data.get("current_objective") or "(no active objective set)"
        fact = data.get("last_established_fact") or "(no established fact recorded yet)"
        nxt = data.get("next_experiment") or "(no next experiment staged)"
        goal = data.get("success_condition") or "(success condition unspecified)"
        mode = "SILENT (consequential alerts only)" if data.get("silenced") else "OPEN"
        return (
            f"Objective [{mode}]: {obj} — done when: {goal}\n"
            f"Established: {fact}\n"
            f"Next move: {nxt}"
        )

    def log_economic_check(
        self,
        *,
        money_received_usd: float,
        paid_work_secured: int,
        independent_acceptances: int,
        useful_buyer_conversations: int,
        hours_engineering: float,
        hours_commercial: float,
        new_maintenance_obligations: str = "",
        notes: str = "",
    ) -> dict[str, Any]:
        entry = {
            "timestamp": _utc_now(),
            "money_received_usd": round(float(money_received_usd), 2),
            "paid_work_secured": int(paid_work_secured),
            "independent_acceptances": int(independent_acceptances),
            "useful_buyer_conversations": int(useful_buyer_conversations),
            "hours_engineering": round(float(hours_engineering), 2),
            "hours_commercial": round(float(hours_commercial), 2),
            "new_maintenance_obligations": new_maintenance_obligations.strip(),
            "notes": notes.strip(),
        }
        _append_jsonl_private(self.econ_log_path, entry)
        return entry

    def log_flow_check(
        self,
        *,
        investigation: str,
        enjoyed_mastering: str,
        interrupted_mastery: str,
        pursue_again: str,
        delegate_forever: str,
    ) -> dict[str, Any]:
        entry = {
            "timestamp": _utc_now(),
            "investigation": investigation.strip(),
            "enjoyed_mastering": enjoyed_mastering.strip(),
            "interrupted_mastery": interrupted_mastery.strip(),
            "pursue_again": pursue_again.strip(),
            "delegate_forever": delegate_forever.strip(),
        }
        _append_jsonl_private(self.flow_log_path, entry)
        return entry
