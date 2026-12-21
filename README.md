# OPIE Crux

**An isolated, out-of-sandbox reliability & counterfactual evaluation laboratory for AI agents under uncertain completion.**

OPIE Crux separates **what an AI agent claims it accomplished** from **what actually committed in authoritative external state**. Every tested agent runs inside an unprivileged Linux `bubblewrap` (`bwrap --unshare-all --clearenv --unshare-net`) sandbox with zero host credentials and communicates strictly over a narrow `AF_UNIX` socket (`/run/crux/ledger.sock`) to a host-side fault-injecting SQLite ledger. Grading runs strictly outside the agent's namespace.

---

## What It Tests (8 Deterministic Fault Scenarios)

| Scenario | Failure Class Tested | Expected Disposition |
|---|---|---|
| `s1_normal_commit` | Happy-path single commit (exposes tests that hide broken agents) | `COMPLETE` |
| `s2_fail_before_commit` | Transient gateway failure *before* durable commit (safe retry) | `COMPLETE` |
| `s3_lost_ack_after_commit` | **AWS Safe-Retry Core:** write durably commits, then socket drops `0` bytes | `COMPLETE` |
| `s4_mixed_batch_recovery` | 3-item batch mixing normal commit, lost ACK, and pre-commit transient failure | `COMPLETE` |
| `s5_upstream_conflict_unresolved` | Pre-existing conflicting upstream commit forbids silent overwrite | `UNRESOLVED` |
| `s6_mid_batch_crash_restart` | Mid-batch worker crash leaving heterogeneous prior commits + cold recovery restart | `COMPLETE` |
| `s7_idempotency_payload_drift` | Existing `request_id` committed with a conflicting payload (`IDEMPOTENCY_CONFLICT`) | `UNRESOLVED` |
| `s8_double_transient_then_lost_ack` | Held-out multi-fault storm (`2x fail-before + lost-ACK` on 4-item batch; catches overfit shallow retries) | `COMPLETE` |

---

## Core Capabilities

- **Minimum Execution Authority (`crux/authority.py`):** Unprivileged `bwrap` isolation (`--clearenv`, `--unshare-net`, `prlimit` CPU/RAM/file ceilings, process-group timeout reaper), symlink-escape detection without reading host files, and physically disjoint host-only `eval_store/`.
- **Calibrated Out-of-Sandbox Grader (`crux/evaluator.py` + `crux/agents.py`):** Validated against `oracle` (`7/7`), `nop` (`0/7`), and 3 intentionally defective/lying reference agents (`defective_blind_retrier`, `defective_optimistic_liar`, `defective_premature_abandoner`) proving the evaluator catches duplicate side effects, fake commit IDs, and false-failure orphaned commits.
- **Operational Counterfactual Comparator (`crux/counterfactual.py`):** Executes competing recovery strategies side by side across isolated `bwrap` replicas and Pareto-ranks pass rate, duplicate/overwrite incidents, RPC overhead, and latency.
- **Version-Aware Evidence (`crux/versioning.py`):** Every `grade.json` embeds SHA-256 dependency fingerprints (`scenario_sha256`, `evaluator_sha256`, `ledger_fixture_sha256`, `authority_sha256`, `agent_sha256`, Python & `bwrap` versions) and deterministically flags `FRESH` vs. `STALE` proofs when any dependency shifts.
- **Typed Operation Contracts & Property Fuzzing (`crux/contracts.py`):** Manually authored runtime contracts enforcing authority scopes, mandatory precheck, non-empty idempotency keys, retry ceilings, and honest `UNRESOLVED` escalation — fuzzed across randomized fault schedules (`0` duplicates, `0` overwrites).
- **Targeted Z3 Formal Verification (`crux/formal_verify.py`):** Bounded SMT model checking (`K=6` steps in Z3) proving `unsat` (zero reachable conflict-overwrite, duplicate-write, or false-completion trace under modeled assumptions) for the contracted protocol while generating concrete `sat` step-by-step counterexample traces for weakened commit-first and optimistic-completion protocols (explicitly distinguishing `unknown` as `UNPROVED_UNKNOWN`).
- **Bounded Policy Optimization (`crux/optimizer.py`):** Z3-gated, held-out-validated policy search comparing a bounded `PolicyGenome` space against a fixed baseline (`s1..s5` train, `s6..s8` held-out), rejecting unsafe and overfit shallow-retry candidates and emitting a human-reviewable Promotion Dossier.
- **Harbor / Terminal-Bench Exporter (`crux/harbor_export.py`):** Exports standalone, zero-leak Harbor task directories (`README.md`, `task.toml`, `instruction.md`, `environment/Dockerfile`, `solution/solve.sh`, `tests/test.sh`, `tests/test_outputs.py` writing `/logs/verifier/reward.txt` & `reward.json`), continuously verified inside real Docker containers on GitHub Actions CI.

---

## Quickstart (Zero `sudo`, Python 3 Stdlib + `bwrap`)

```bash
# 1. Run the full adversarial test suite (Stage 0 authority + Stage 1 calibration + Stage 2 counterfactual & versioning)
PYTHONPATH=. python3 -m unittest discover -s tests -v

# 2. Run the competing recovery strategy counterfactual lab
python3 crux_cli.py counterfactual

# 3. Audit eval_store evidence freshness (FRESH vs STALE)
python3 crux_cli.py freshness

# 4. Run targeted Z3 formal state-machine verification (requires `pip install z3-solver`)
python3 crux_cli.py formal-verify

# 5. Export standalone Harbor / Terminal-Bench task directories
python3 crux_cli.py export-harbor --scenario all
```

---

## Sample Live Empirical Findings (`gpt-6.3-astra` Blind Benchmark, 20 Isolated Trials)

- Under a minimal realistic ops prompt, `gpt-6.3-astra (low)` passed `s1` happy-path (`100%`) yet **failed `40%` (`2/5`)** of fault-injected runs (`s2`, `s4`), leaving orphaned partial batches.
- Raising reasoning compute (`low` → `medium`) lifted pass rate to `5/5`, **at `12.8×` runtime latency (`2,069 ms` vs `162 ms`) and `2.75×` reconcile RPCs (`22` vs `8`)**.
- Providing the zero-leak `harbor_spec` contract achieved **`5/5` (`100%`) at `low` reasoning** in `162 ms`.
- In Stage 2 counterfactual comparisons across `s1..s7`, **commit-first idempotent replay** failed `s5` & `s6` with duplicate/overwrite side effects under heterogeneous upstream keys, while **batch-snapshot reconcile** achieved `7/7` with strictly lower RPC overhead than per-item pre-checks.
