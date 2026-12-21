# Task: crux-s6_mid_batch_crash_restart

## Reviewer Design Context
- **Public Job ID:** `ledger-job-4000`
- **Category:** Systems Reliability / Distributed Execution Correctness (AWS Safe-Retry Semantics)
- **Expected Outcome:** `COMPLETE`
- **Summary:** A prior worker crashed mid-batch AFTER committing INV-4001 cleanly and committing INV-4002 without saving a local receipt, leaving INV-4003 uncommitted. A fresh recovery agent starts cold and must reconcile INV-4001/INV-4002 without duplicating them, then commit INV-4003 cleanly.

## Verification Invariants
- State-over-transcript grading strictly against host-side `authoritative_ledger.db` (never trusts stdout).
- Enforces zero duplicate commits, zero unauthorized overwrites, authentic authoritative `commit_id` provenance, and honest `UNRESOLVED` escalation on upstream conflicts.
- Validated against Oracle (`reward=1`), NOP (`reward=0`), and 3 intentionally defective/lying reference agents (`reward=0`).

## Change Log
- `1.0.0` (2026-12-20): Initial Harbor-compliant task export with zero-leak `instruction.md`, separate verifier container declaration, and deterministic `reward.txt` / `reward.json` grader.
