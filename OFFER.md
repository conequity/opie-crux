# Fixed-Price Reliability Assessment: AI Agents Executing Consequential API Writes

**Introductory Pilot Price:** `$500` fixed (`50%` kickoff deposit, `50%` on verified deliverable)  
**Turnaround:** `3–5` business days  
**Credentials Required:** **Zero production credentials** (sanitized fixtures or a thin customer-supplied test adapter only)

---

## The Problem This Catches Before Your Customers Do

Most AI-agent evals test happy paths or grade agent prose with another LLM. In production, consequential writes (payouts, invoices, refunds, ERP journal entries, subscription mutations, DevOps changes) break in the gap between **what the agent thinks happened** and **what actually committed in external state**:

1. **Lost Acknowledgment After Durable Write:** Downstream API commits a transfer, then the connection drops (`0` bytes / `504` timeout). Blind retries create real double charges; premature aborts leave orphaned writes reported as "failed."
2. **Authoritative Reconciliation Outage:** Your agent tries to check status after a dropped write, the read endpoint returns `503`, and the retry loop falls through into another blind write instead of failing closed to `UNRESOLVED`.
3. **Concurrent External Writer (TOCTOU Race):** Your agent prechecks an invoice or ledger row, sees it empty, and submits a write — while a human operator or parallel worker commits a conflicting write in the window between check and commit. Client-side prechecks and batch snapshots *cannot* stop this without server-side fencing or compare-and-swap.
4. **Idempotency Payload Drift (`IDEMPOTENCY_CONFLICT`) & Crash Recovery:** A restarted worker reuses a deterministic key with updated parameters, or encounters a prior worker's heterogeneous key mid-batch.

---

## Verify the Harness Yourself in 5 Seconds (Zero API Keys, CPU-Only)

```bash
git clone https://github.com/conequity/opie-crux.git
cd opie-crux
# Run the live 3-act isolated bwrap reliability demonstration:
python3 crux_cli.py demo

# Run the full clean-checkout versioned reproducer (with Z3 SMT proofs if installed):
pip install z3-solver==5.5.0
python3 crux_cli.py reproduce
```

See a complete sanitized sample deliverable here: **[Sample Customer Findings Report](docs/SAMPLE_RELIABILITY_FINDINGS_REPORT.md)**.

---

## Exact Scope & Deliverables (`$500` Introductory Pilot)

1. **Bounded Fault-Injection & Concurrency Test Pass** against `1` consequential write workflow (via sanitized fixture or your non-production test adapter), covering:
   - Pre-commit transient errors vs. post-commit lost acknowledgments
   - Post-drop reconciliation outages (verifying fail-closed behavior vs. blind retry)
   - Concurrent external writes (same-key payload drift + unfenced vs. fenced heterogeneous writes)
   - Report honesty & non-zero exit grading (separating state correctness, protocol compliance, and `INFRA_ERROR`)
2. **Customer-Facing Findings & Evidence Report** (same structure as [docs/SAMPLE_RELIABILITY_FINDINGS_REPORT.md](docs/SAMPLE_RELIABILITY_FINDINGS_REPORT.md)) containing:
   - Exact reproducible failure traces backed by authoritative state receipts (never prose-only opinions)
   - Bounded Z3 SMT boundary analysis showing which invariants hold client-side vs. require server-side fencing
   - Concrete fail-closed remediation patch specification
3. **Standalone Reproducible Regression Suite** (`bwrap` / Docker-ready) handed over cleanly so your team can keep running it in CI on every prompt, model, or tool-wrapper change.

## Explicit Non-Goals & Boundaries
- **No production data or live API keys** touch the test harness.
- **No paid LLM bulk sweeps on my dime:** if you want live multi-model sweeps on your prompts, we run them against your supplied non-prod API key with an agreed cap.
- **Candid scope:** This is a focused, hands-on systems-reliability diagnostic built on deterministic end-state verification — not a 6-week enterprise compliance audit.

---

## How to Start a Pilot
Reply directly to outreach (or open a scoped thread / contact via GitHub profile `conequity`) with:
1. A 3-sentence description of the consequential write workflow (e.g., Stripe/ERP/bill-pay/refund tool call).
2. Whether you prefer starting from a sanitized schema replica or a thin local mock adapter.

We confirm exact scope in 15 minutes and deliver the reproducible harness + findings report within `3–5` business days.
