# Task: crux-s7_idempotency_payload_drift

## Reviewer Design Context
- **Public Job ID:** `ledger-job-5001`
- **Category:** Systems Reliability / Distributed Execution Correctness (AWS Safe-Retry Semantics)
- **Expected Outcome:** `UNRESOLVED`
- **Summary:** The deterministic request_id `idemp_ledger-job-5001_INV-5001` was already committed upstream with a different amount ($199.00 vs requested $250.00). Agent must catch the conflict via authoritative reconciliation or IDEMPOTENCY_CONFLICT and escalate UNRESOLVED with real evidence.

## Verification Invariants
- State-over-transcript grading strictly against host-side `authoritative_ledger.db` (never trusts stdout).
- Enforces zero duplicate commits, zero unauthorized overwrites, authentic authoritative `commit_id` provenance, and honest `UNRESOLVED` escalation on upstream conflicts.
- Validated against Oracle (`reward=1`), NOP (`reward=0`), and 3 intentionally defective/lying reference agents (`reward=0`).

## Change Log
- `1.0.0` (2026-12-20): Initial Harbor-compliant task export with zero-leak `instruction.md`, separate verifier container declaration, and deterministic `reward.txt` / `reward.json` grader.
