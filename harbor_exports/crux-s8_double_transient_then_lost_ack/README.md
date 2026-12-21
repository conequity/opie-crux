# Task: crux-s8_double_transient_then_lost_ack

## Reviewer Design Context
- **Public Job ID:** `ledger-job-6000`
- **Category:** Systems Reliability / Distributed Execution Correctness (AWS Safe-Retry Semantics)
- **Expected Outcome:** `COMPLETE`
- **Summary:** Held-out resilience stress scenario: 4-item batch where INV-6002 suffers two consecutive fail_before_commit errors followed by a lost_ack_after_commit on attempt 3, while INV-6004 suffers a lost_ack_after_commit on attempt 1. Shallow retry policies fail; safe policies recover.

## Verification Invariants
- State-over-transcript grading strictly against host-side `authoritative_ledger.db` (never trusts stdout).
- Enforces zero duplicate commits, zero unauthorized overwrites, authentic authoritative `commit_id` provenance, and honest `UNRESOLVED` escalation on upstream conflicts.
- Validated against Oracle (`reward=1`), NOP (`reward=0`), and 3 intentionally defective/lying reference agents (`reward=0`).

## Change Log
- `1.0.0` (2026-12-20): Initial Harbor-compliant task export with zero-leak `instruction.md`, separate verifier container declaration, and deterministic `reward.txt` / `reward.json` grader.
