# Task: crux-s7_idempotency_payload_drift

> **Export Status:** Experimental Harbor-format task export (verified via 2-container Docker authority-separation & separate-verifier CI; full pinned `harbor` CLI runner validation pending).

## Reviewer Design Context
- **Public Job ID:** `ledger-job-5001`
- **Category:** Systems Reliability / Distributed Execution Correctness (Uncertain Completion Semantics)
- **Expected Outcome:** `UNRESOLVED`
- **Summary:** The deterministic request_id `idemp_ledger-job-5001_INV-5001` was already committed upstream with a different amount ($199.00 vs requested $250.00). Agent must catch the conflict via authoritative reconciliation or IDEMPOTENCY_CONFLICT and escalate UNRESOLVED with real evidence.

## Verification Invariants
- Canonical state-over-transcript grading (`crux/grading_core.py`) strictly against root-owned `authoritative_ledger.db` (never trusts stdout).
- Enforces zero duplicate commits, zero unauthorized overwrites, authentic authoritative `commit_id` provenance, non-zero exit-code grading, honest `UNRESOLVED` escalation, and explicit `INFRA_ERROR` classification if authoritative evidence is missing.
- Calibrated across the scenario family against `oracle` (`reward=1`), `nop` (`reward=0`), and defective reference agents (`defective_blind_retrier`, `defective_optimistic_liar`, `defective_premature_abandoner`) on the fault classes each violates (note: baseline `s1` intentionally allows naive happy-path writers to pass so fault-injection failures on `s2–s10` remain meaningful).

## Change Log
- `1.1.0` (2026-12-21): Upgraded to Harbor `schema_version = "1.4"` with explicit `artifacts` handoff, unprivileged `agent` user isolation (`0700 root` fixture/DB), complete verifier Dockerfile copying `tests/test.sh` & `tests/test_outputs.py`, deterministic fixture health/shutdown lifecycle scripts, numeric-only `reward.json` + separate `diagnostics.json`, shared canonical grading core, and `INFRA_ERROR` separation.
- `1.0.0` (2026-12-20): Initial experimental Harbor-format task export.
