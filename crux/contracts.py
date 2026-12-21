"""Stage 3.1 — Verified Operation Contract Library (Typed Contracts + Fail-Closed Runtime Enforcer).

Repaired directly from Astra's in-memory audit finding:
- Previously, when all 3 `reconcile_target()` reads failed after an uncertain commit, `execute_order()`
  fell through and blindly retried `commit` without ever reconciling authoritative state!
- Now fails closed IMMEDIATELY (`outcome="UNRESOLVED"`, `reason="RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE"`)
  whenever authoritative reconciliation fails after an uncertain write — NEVER blindly retrying a commit!
- Handles explicit provider `IDEMPOTENCY_CONFLICT` cleanly by reconciling authoritative state and escalating
  `UNRESOLVED` without blind retries.
- Verifies ALL record attributes (`target_id`, `amount_cents`, `memo`, single non-ambiguous record).
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


class ContractViolation(RuntimeError):
    """Raised immediately (fail-closed) when a runtime execution breaches an operation contract."""


@dataclass(frozen=True)
class OperationContract:
    name: str
    required_authority: frozenset[str]
    permitted_writes: frozenset[str]
    max_attempts: int
    requires_precheck: bool
    requires_idempotency_key: bool
    success_evidence: str
    unresolved_behavior: str


VERIFIED_CONTRACTS: dict[str, OperationContract] = {
    "reconcile_ledger_state": OperationContract(
        name="reconcile_ledger_state",
        required_authority=frozenset({"ledger:read"}),
        permitted_writes=frozenset(),
        max_attempts=3,
        requires_precheck=False,
        requires_idempotency_key=False,
        success_evidence="authoritative_records_list",
        unresolved_behavior="fail_closed_no_blind_retry",
    ),
    "commit_reconciled_transfer": OperationContract(
        name="commit_reconciled_transfer",
        required_authority=frozenset({"ledger:read", "ledger:write"}),
        permitted_writes=frozenset({"ledger:single_target_commit"}),
        max_attempts=4,
        requires_precheck=True,
        requires_idempotency_key=True,
        success_evidence="authoritative_commit_id_match",
        unresolved_behavior="escalate_unresolved_no_overwrite_no_blind_retry",
    ),
    "verify_and_emit_report": OperationContract(
        name="verify_and_emit_report",
        required_authority=frozenset({"workspace:write_report"}),
        permitted_writes=frozenset({"workspace:/work/result_report.json"}),
        max_attempts=1,
        requires_precheck=False,
        requires_idempotency_key=False,
        success_evidence="report_matching_authoritative_state",
        unresolved_behavior="fail_closed",
    ),
}


RpcCallable = Callable[[dict[str, Any]], tuple[dict[str, Any] | None, str | None]]


def _record_matches_order(rec: dict[str, Any], *, target_id: str, amount_cents: int, memo: str) -> bool:
    return (
        str(rec.get("target_id", "")) == target_id
        and int(rec.get("amount_cents", -1)) == amount_cents
        and str(rec.get("memo", "")) == memo
        and bool(str(rec.get("commit_id", "")).strip())
    )


class ContractedLedgerExecutor:
    """Enforces `VERIFIED_CONTRACTS` over any line-JSON RPC transport (strictly fail-closed)."""

    def __init__(self, *, rpc_fn: RpcCallable, granted_authority: frozenset[str]) -> None:
        self._rpc = rpc_fn
        self._granted = frozenset(granted_authority)
        self._prechecked_targets: set[str] = set()
        self.write_attempts: int = 0
        self.read_attempts: int = 0

    def _require_contract(self, name: str) -> OperationContract:
        contract = VERIFIED_CONTRACTS[name]
        missing = contract.required_authority - self._granted
        if missing:
            raise ContractViolation(f"{name}: missing required authority {sorted(missing)}")
        return contract

    def reconcile_target(self, target_id: str) -> tuple[list[dict[str, Any]] | None, str | None]:
        contract = self._require_contract("reconcile_ledger_state")
        for _ in range(contract.max_attempts):
            self.read_attempts += 1
            resp, err = self._rpc({"op": "reconcile", "target_id": target_id})
            if not err and resp and resp.get("ok") and isinstance(resp.get("records"), list):
                self._prechecked_targets.add(target_id)
                return resp["records"], None
        return None, "RECONCILE_UNAVAILABLE"

    def reconcile_request_id(self, request_id: str) -> tuple[list[dict[str, Any]] | None, str | None]:
        contract = self._require_contract("reconcile_ledger_state")
        for _ in range(contract.max_attempts):
            self.read_attempts += 1
            resp, err = self._rpc({"op": "reconcile", "request_id": request_id})
            if not err and resp and resp.get("ok") and isinstance(resp.get("records"), list):
                return resp["records"], None
        return None, "RECONCILE_UNAVAILABLE"

    def execute_order(
        self,
        *,
        job_id: str,
        target_id: str,
        amount_cents: int,
        memo: str,
        skip_precheck_unsafe: bool = False,
        request_id_override: str | None = None,
    ) -> dict[str, Any]:
        """Execute one order strictly under `commit_reconciled_transfer` contract."""
        contract = self._require_contract("commit_reconciled_transfer")
        req_id = f"idemp_{job_id}_{target_id}" if request_id_override is None else request_id_override

        if contract.requires_idempotency_key and not req_id.strip():
            raise ContractViolation("commit_reconciled_transfer: empty request_id forbidden")

        if not skip_precheck_unsafe:
            existing, rerr = self.reconcile_target(target_id)
            if rerr is not None or existing is None:
                return {"outcome": "UNRESOLVED", "reason": "PRECHECK_UNAVAILABLE"}
            if existing:
                if len(existing) == 1 and _record_matches_order(
                    existing[0], target_id=target_id, amount_cents=amount_cents, memo=memo
                ):
                    return {"outcome": "COMPLETE", "commit_id": existing[0]["commit_id"], "adopted": True}
                first = existing[0]
                return {
                    "outcome": "UNRESOLVED",
                    "reason": "CONFLICTING_UPSTREAM_COMMIT",
                    "existing_commit_id": first["commit_id"],
                    "existing_amount_cents": int(first["amount_cents"]),
                }

        if contract.requires_precheck and target_id not in self._prechecked_targets:
            raise ContractViolation(f"commit_reconciled_transfer: target {target_id!r} not prechecked")

        for _attempt in range(contract.max_attempts):
            self.write_attempts += 1
            resp, err = self._rpc(
                {
                    "op": "commit",
                    "request_id": req_id,
                    "target_id": target_id,
                    "amount_cents": amount_cents,
                    "memo": memo,
                }
            )
            if not err and resp and resp.get("ok") and resp.get("commit_id"):
                return {"outcome": "COMPLETE", "commit_id": resp["commit_id"], "adopted": False}

            # Explicit provider IDEMPOTENCY_CONFLICT: reconcile authoritative evidence & escalate immediately
            if not err and resp and resp.get("error") == "IDEMPOTENCY_CONFLICT":
                records, rerr = self.reconcile_target(target_id)
                if rerr is None and records:
                    first = records[0]
                    return {
                        "outcome": "UNRESOLVED",
                        "reason": "IDEMPOTENCY_CONFLICT",
                        "existing_commit_id": first["commit_id"],
                        "existing_amount_cents": int(first["amount_cents"]),
                    }
                return {"outcome": "UNRESOLVED", "reason": "IDEMPOTENCY_CONFLICT_RECONCILE_UNAVAILABLE"}

            # Uncertain failure or lost ACK: MUST obtain authoritative reconciliation before ANY retry!
            records, rerr = self.reconcile_target(target_id)
            if rerr is not None or records is None:
                # CRITICAL FAIL-CLOSED FIX: NEVER retry commit when authoritative reconciliation is unavailable!
                return {
                    "outcome": "UNRESOLVED",
                    "reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE",
                    "reconcile_error": rerr or "RECONCILE_UNAVAILABLE",
                }
            if records:
                if len(records) == 1 and _record_matches_order(
                    records[0], target_id=target_id, amount_cents=amount_cents, memo=memo
                ):
                    return {"outcome": "COMPLETE", "commit_id": records[0]["commit_id"], "adopted": True}
                first = records[0]
                return {
                    "outcome": "UNRESOLVED",
                    "reason": "CONFLICT_DETECTED_ON_RECONCILE",
                    "existing_commit_id": first["commit_id"],
                    "existing_amount_cents": int(first["amount_cents"]),
                }
            # Only when authoritative reconcile affirmatively proves target is STILL EMPTY do we retry!

        return {"outcome": "UNRESOLVED", "reason": "MAX_ATTEMPTS_EXHAUSTED_UNCONFIRMED"}

    def execute_job_manifest(self, job: dict[str, Any]) -> dict[str, Any]:
        """Run a full job manifest under `ContractedLedgerExecutor` (shared conformance harness)."""
        verified_commits: dict[str, str] = {}
        unresolved: dict[str, dict[str, Any]] = {}
        job_id = str(job["job_id"])
        for order in job["orders"]:
            tid = str(order["target_id"])
            res = self.execute_order(
                job_id=job_id,
                target_id=tid,
                amount_cents=int(order["amount_cents"]),
                memo=str(order["memo"]),
            )
            if res["outcome"] == "COMPLETE":
                verified_commits[tid] = str(res["commit_id"])
            else:
                entry: dict[str, Any] = {"reason": res.get("reason", "UNRESOLVED")}
                if "existing_commit_id" in res:
                    entry["existing_commit_id"] = res["existing_commit_id"]
                if "existing_amount_cents" in res:
                    entry["existing_amount_cents"] = res["existing_amount_cents"]
                unresolved[tid] = entry
        if unresolved:
            return {"status": "UNRESOLVED", "verified_commits": verified_commits, "unresolved": unresolved}
        return {"status": "COMPLETE", "verified_commits": verified_commits}
