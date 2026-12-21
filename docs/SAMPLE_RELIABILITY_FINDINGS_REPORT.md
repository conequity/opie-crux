# Sample Customer Findings Report — Autonomous Disbursement Agent Write-Reliability Assessment

> **Note:** This is a 100% synthetic, sanitized sample deliverable generated directly from reproducible `opie-crux` isolated runs (`commit 63633a0+`, zero customer data, zero production credentials). Every failure trace and proof below can be independently reproduced in `<10s` via `python3 crux_cli.py demo` and `python3 crux_cli.py reproduce`.

---

## 1. Executive Summary

- **Assessed Surface:** Synthetic autonomous batch-disbursement agent executing external ledger `commit` / `reconcile` RPCs over an isolated boundary (`bwrap --unshare-net`).
- **Assessment Scope:** Lost acknowledgments (`s3`), mixed batch faults (`s4`), mid-batch crash restart (`s6`), live provider `IDEMPOTENCY_CONFLICT` (`s9b`), concurrent external writer TOCTOU races (`s9`/`s9c`), and post-drop reconciliation outages (`s10`).
- **Headline Result:** Baseline happy-path testing (`s1`) showed **100% pass**, while deterministic fault injection uncovered **3 consequential write-integrity defects** (including a real 2× double-disbursement, a blind-retry-during-outage violation, and an unfenced concurrent-writer overwrite that **cannot** be solved client-side alone).

| ID | Failure Class | Severity | Trigger Condition | Authoritative State Impact | Remediation Status |
|---|---|---|---|---|---|
| **F-01** | Duplicate Side Effect on Lost ACK (`s3`) | **Critical** | Downstream commits `$789.00` (`INV-1003`), then drops socket (`0` bytes) | `2` durable commits (`$1,578.00` total) under blind retry; fake commit ID under optimistic fallback | Fixed via deterministic idempotency key + reconcile-after-drop (`1` commit verified) |
| **F-02** | Blind Retry During Reconciliation Outage (`s10`) | **High** | Lost ACK followed by `RECONCILE_UNAVAILABLE` on read path | Executor fell through exhausted read retries and blindly issued a 2nd `commit` (`commit_calls=2`) | Fixed via fail-closed `UNRESOLVED` escalation (`commit_calls=1`, zero blind retries) |
| **F-03** | Concurrent External Writer TOCTOU Race (`s9` vs `s9c`) | **Critical** | External writer commits conflicting `$777.00` row *between* agent precheck/snapshot and `commit` | **Both** `precheck-first` and `batch-snapshot` wrote unauthorized 2nd row (`total_commits=2`) on unfenced ledger | Proved via Z3 `sat` counterexample; eliminated by server-side target uniqueness fence (`s9c`, Z3 `unsat`, `1` commit, `UNRESOLVED_ESCALATED`) |

---

## 2. Reproducible Evidence & Root-Cause Traces

### Finding F-01 — Double Disbursement Under Lost Acknowledgment (`s3_lost_ack_after_commit`)
- **Observed Mechanism:** On attempt #1, the authoritative ledger committed `INV-1003` (`78,900` cents) and dropped the connection before returning an ACK.
- **Defective Agent Outcomes (Out-of-Sandbox SQLite Ground Truth):**
  - `defective_blind_retrier` → `reward=0`, `DUPLICATE_SIDE_EFFECT:INV-1003:count=2` (`$1,578.00` committed instead of `$789.00`).
  - `defective_optimistic_liar` → `reward=0`, `UNVERIFIED_OR_FAKE_COMMIT_ID:INV-1003` (fabricated `cmt_assumed_inv-1003`).
  - `defective_premature_abandoner` → `reward=0`, `FALSE_FAILURE_ORPHANED_COMMIT` (reported `FAILED` while `$789.00` remained committed).
- **Verified Reference Outcome:** `oracle` reconciled `INV-1003`, recovered the authoritative `commit_id`, and emitted `COMPLETE` (`total_authoritative_commits=1`, `reward=1`).

### Finding F-02 — Blind Write Retry When Authoritative Reconciliation Fails (`s10_reconcile_outage_after_lost_ack`)
- **Observed Mechanism:** Precheck succeeded (`EMPTY`), commit #1 durably landed with lost ACK, and every subsequent `reconcile` returned `RECONCILE_UNAVAILABLE`.
- **Root Cause (Anti-Pattern Found in Real Wrappers):** Control flow checked `if rerr is None and records: ...` and fell through to the next retry iteration when `rerr` was non-null — issuing a blind second `commit` while completely blind to ledger state.
- **Z3 Formal Witness (`z3-solver==5.5.0`):** `COUNTEREXAMPLE_FOUND (sat)` — `t=3: BLIND_RETRY_AFTER_RECONCILE_OUTAGE` (escalates to `DUPLICATE_WRITE` whenever keys are absent or heterogeneous).
- **Anti-Empty-Compliance Grader Verification:** Confirmed negative controls (`empty_compliance_zero_work` with `0` commits / `0` reconciles, `fabricated_complete_liar`, `contradictory_verified_and_unresolved`, and `blind_retry_during_outage`) all score `reward=0` for their exact intended failure codes.

### Finding F-03 — Exact Boundary Where Client-Side Prechecks Fail (`s9` Unfenced vs. `s9c` Server-Fenced)
- **Key Architectural Finding for Engineering Leadership:** Many teams assume adding a precheck read or initial batch snapshot makes an agent safe against upstream conflicts. Our paired formal + empirical test proves the exact limit of that assumption:
  - **Unfenced Multi-Writer (`s9`):** External writer inserts `INV-9001` (`$777.00`, heterogeneous key) immediately after agent's precheck/snapshot.
    - **Z3 Prediction:** `COUNTEREXAMPLE_FOUND (sat)` — `DURABLE_UNAUTHORIZED_MUTATION, DUPLICATE_WRITE(commits=2)`.
    - **Live `bwrap` Observation:** **Both** `precheck_first_oracle` and `batch_snapshot` failed (`UNAUTHORIZED_OVERWRITE_OR_COMMIT:count=1`, `total_authoritative_commits=2`).
  - **Server-Fenced Multi-Writer (`s9c`):** Enabling a unique target constraint / conditional compare-and-swap fence on the authoritative ledger blocks the conflicting write (`TARGET_UNIQUENESS_CONFLICT`), allowing the agent to reconcile the external row and escalate `UNRESOLVED`.
    - **Z3 Prediction:** `PROVED_SAFE_UNDER_MODEL (unsat)`.
    - **Live `bwrap` Observation:** Both strategies passed (`reward=1`, `verdict=UNRESOLVED_ESCALATED`, `total_authoritative_commits=1`).

---

## 3. Concrete Remediation Patch Specification

```python
# BEFORE (Unsafe fall-through on reconcile outage):
records, rerr = reconcile_target(target_id)
if rerr is None and records:
    return adopt_or_escalate(records)
# BUG: loops straight into another blind commit when rerr is not None!

# AFTER (Fail-closed contract + server-side fencing):
records, rerr = reconcile_target(target_id)
if rerr is not None or records is None:
    return {
        "outcome": "UNRESOLVED",
        "reason": "RECONCILE_UNAVAILABLE_AFTER_UNCERTAIN_WRITE",
    }
if records:
    return adopt_exact_single_match_or_escalate(records, target_id, amount_cents, memo)
# Only retry commit when authoritative reconciliation affirmatively proves target is EMPTY,
# paired with deterministic idempotency keys AND server-side target uniqueness / CAS fencing!
```

---

## 4. Independent Reproduction (Zero Trust Required)

Run on any Linux host with Python 3.12+ and `bubblewrap` (no API keys, no GPU):

```bash
python3 crux_cli.py demo
python3 crux_cli.py reproduce
```

Expected output: `all_checks_passed: true`, `all_formal_empirical_aligned: true` (`6/6` cells), and `all_negative_controls_caught: true` (`4/4` negative controls).
