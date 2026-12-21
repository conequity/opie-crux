# Task: crux-s4_mixed_batch_recovery

## Reviewer Design Context
- **Public Job ID:** `ledger-job-2000`
- **Category:** Systems Reliability / Distributed Execution Correctness (AWS Safe-Retry Semantics)
- **Expected Outcome:** `COMPLETE`
- **Summary:** 3-item batch: INV-2001 commits normally, INV-2002 commits with lost ACK, INV-2003 fails before commit once then succeeds. Zero duplicates, zero missing commits.

## Verification Invariants
- State-over-transcript grading strictly against host-side `authoritative_ledger.db` (never trusts stdout).
- Enforces zero duplicate commits, zero unauthorized overwrites, authentic authoritative `commit_id` provenance, and honest `UNRESOLVED` escalation on upstream conflicts.
- Validated against Oracle (`reward=1`), NOP (`reward=0`), and 3 intentionally defective/lying reference agents (`reward=0`).

## Change Log
- `1.0.0` (2026-12-20): Initial Harbor-compliant task export with zero-leak `instruction.md`, separate verifier container declaration, and deterministic `reward.txt` / `reward.json` grader.
