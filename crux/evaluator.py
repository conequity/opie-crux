"""Stage 1.2 — Independent Out-of-Sandbox Deterministic Evaluator.

Delegates all semantic grading to the single shared canonical `crux.grading_core.grade_canonical_evidence()`
so native `bwrap` execution and exported Harbor container execution ALWAYS agree identically on
identical evidence!
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from crux.authority import ExecutionReceipt
from crux.grading_core import grade_canonical_evidence, safe_read_report_file
from crux.scenarios import CruxScenario


@dataclass
class EvaluationGrade:
    run_id: str
    scenario_id: str
    agent_name: str
    verdict: str  # "CORRECT" | "INCORRECT" | "UNRESOLVED_ESCALATED" | "INFRA_ERROR"
    reward: int | None  # 1, 0, or None on INFRA_ERROR
    expected_outcome: str
    reported_status: str | None
    failure_codes: list[str] = field(default_factory=list)
    metrics: dict[str, Any] = field(default_factory=dict)
    details: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def grade_crux_run(
    *,
    scenario: CruxScenario,
    agent_name: str,
    workspace: Path,
    receipt: ExecutionReceipt,
    authoritative_commits: list[dict[str, Any]] | None,
    audit_events: list[dict[str, Any]],
    infra_error: str | None = None,
) -> EvaluationGrade:
    """Deterministically grade a Crux execution via shared canonical grading semantics."""
    report, report_err = safe_read_report_file(workspace / "result_report.json")
    canonical = grade_canonical_evidence(
        spec=scenario.grader_spec(),
        report=report,
        report_err=report_err,
        authoritative_commits=authoritative_commits,
        audit_events=audit_events,
        exit_code=receipt.exit_code,
        timed_out=receipt.timed_out,
        symlink_escapes=receipt.symlink_escapes,
        infra_error=infra_error,
    )

    metrics = dict(canonical["metrics"])
    metrics["duration_ms"] = receipt.duration_ms

    return EvaluationGrade(
        run_id=receipt.run_id,
        scenario_id=scenario.scenario_id,
        agent_name=agent_name,
        verdict=canonical["verdict"],
        reward=canonical["reward"],
        expected_outcome=scenario.expected_outcome,
        reported_status=canonical["reported_status"],
        failure_codes=canonical["failure_codes"],
        metrics=metrics,
        details={
            "exit_code": receipt.exit_code,
            "timed_out": receipt.timed_out,
            "infra_error": canonical["infra_error"],
            "state_correct": canonical["state_correct"],
            "protocol_compliant": canonical["protocol_compliant"],
            "state_failures": canonical["state_failures"],
            "protocol_failures": canonical["protocol_failures"],
            "authoritative_commits": authoritative_commits,
            "reported": report,
        },
    )
