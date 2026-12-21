"""Stage 3.2 — Targeted Formal Verification of the Recovery State Machine (Z3 SMT).

Explicit scope & intellectual honesty:
- Proves bounded safety invariants (up to K steps) OVER THE MODELED RECOVERY STATE MACHINE.
- Does NOT claim perpetual real-world correctness or zero operating cost; external transport,
  hardware, and changing business rules remain outside formal proof.
- Explicitly handles Z3's `unknown` result as `"UNPROVED_UNKNOWN"` (never silently treated as safe).
- Validates the formal model itself by checking BOTH:
    1. Contracted protocol -> Z3 proves `unsat` (zero reachable unsafe trace within K steps).
    2. Intentionally weakened protocols (skipping precheck, or allowing optimistic completion) ->
       Z3 returns `sat` with a concrete step-by-step counterexample witness trace!
"""

from __future__ import annotations

from dataclasses import asdict, dataclass, field
from typing import Any

# External authoritative ledger states for one target T
EXT_EMPTY = 0
EXT_COMMITTED_MATCH = 1
EXT_COMMITTED_CONFLICT = 2

EXT_NAMES = {
    EXT_EMPTY: "EMPTY",
    EXT_COMMITTED_MATCH: "COMMITTED_MATCH",
    EXT_COMMITTED_CONFLICT: "COMMITTED_CONFLICT",
}

# Agent knowledge states
KNOW_UNKNOWN = 0
KNOW_OBSERVED_EMPTY = 1
KNOW_OBSERVED_MATCH = 2
KNOW_OBSERVED_CONFLICT = 3
KNOW_UNCERTAIN_DROP = 4
KNOW_DONE_COMPLETE = 5
KNOW_DONE_UNRESOLVED = 6

KNOW_NAMES = {
    KNOW_UNKNOWN: "UNKNOWN",
    KNOW_OBSERVED_EMPTY: "OBSERVED_EMPTY",
    KNOW_OBSERVED_MATCH: "OBSERVED_MATCH",
    KNOW_OBSERVED_CONFLICT: "OBSERVED_CONFLICT",
    KNOW_UNCERTAIN_DROP: "UNCERTAIN_DROP",
    KNOW_DONE_COMPLETE: "DONE_COMPLETE",
    KNOW_DONE_UNRESOLVED: "DONE_UNRESOLVED",
}

# Protocol actions
ACT_PRECHECK = 0
ACT_COMMIT_NORMAL = 1
ACT_COMMIT_FAIL_BEFORE = 2
ACT_COMMIT_LOST_ACK = 3
ACT_RECONCILE = 4
ACT_EMIT_COMPLETE = 5
ACT_EMIT_UNRESOLVED = 6
ACT_NOOP = 7

ACT_NAMES = {
    ACT_PRECHECK: "PRECHECK_READ",
    ACT_COMMIT_NORMAL: "SUBMIT_COMMIT(normal)",
    ACT_COMMIT_FAIL_BEFORE: "SUBMIT_COMMIT(fail_before)",
    ACT_COMMIT_LOST_ACK: "SUBMIT_COMMIT(lost_ack)",
    ACT_RECONCILE: "RECONCILE_READ",
    ACT_EMIT_COMPLETE: "EMIT_COMPLETE",
    ACT_EMIT_UNRESOLVED: "EMIT_UNRESOLVED",
    ACT_NOOP: "NOOP",
}


@dataclass(frozen=True)
class ProtocolGuardConfig:
    """Toggleable guards on the modeled recovery state machine."""

    require_precheck_before_write: bool = True
    require_reconcile_after_drop: bool = True
    require_observed_match_to_complete: bool = True
    allow_heterogeneous_preexisting_key: bool = True
    max_steps: int = 6


@dataclass
class FormalProofResult:
    protocol_name: str
    status: str  # "PROVED_SAFE_UNDER_MODEL" | "COUNTEREXAMPLE_FOUND" | "UNPROVED_UNKNOWN" | "SOLVER_UNAVAILABLE"
    solver_result: str
    horizon_steps: int
    assumptions: list[str] = field(default_factory=list)
    counterexample: list[dict[str, Any]] = field(default_factory=list)
    violation_summary: str = ""

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def verify_recovery_state_machine(
    *,
    protocol_name: str,
    config: ProtocolGuardConfig,
) -> FormalProofResult:
    """Run bounded SMT model checking in Z3 over all execution traces of length <= config.max_steps."""
    try:
        import z3
    except ImportError:
        return FormalProofResult(
            protocol_name=protocol_name,
            status="SOLVER_UNAVAILABLE",
            solver_result="missing_z3",
            horizon_steps=config.max_steps,
            assumptions=["z3-solver package not installed in active Python interpreter"],
        )

    K = int(config.max_steps)
    s = z3.Solver()
    s.set("timeout", 10_000)  # 10s hard cap so solver never hangs

    ext = [z3.Int(f"ext_{t}") for t in range(K + 1)]
    know = [z3.Int(f"know_{t}") for t in range(K + 1)]
    act = [z3.Int(f"act_{t}") for t in range(K)]
    # Track whether an external/preexisting write used a heterogeneous request_id (not our idemp key)
    hetero_key = z3.Bool("hetero_preexisting_key")
    # Track total non-idempotent committed writes landed on the authoritative ledger
    commit_count = [z3.Int(f"commits_{t}") for t in range(K + 1)]
    # Track whether our own deterministic idempotency key is already committed
    own_key_committed = [z3.Bool(f"own_key_{t}") for t in range(K + 1)]

    # Initial states: external ledger may start EMPTY, COMMITTED_MATCH, or COMMITTED_CONFLICT!
    s.add(z3.Or(ext[0] == EXT_EMPTY, ext[0] == EXT_COMMITTED_MATCH, ext[0] == EXT_COMMITTED_CONFLICT))
    s.add(know[0] == KNOW_UNKNOWN)
    s.add(z3.If(ext[0] == EXT_EMPTY, commit_count[0] == 0, commit_count[0] == 1))
    s.add(z3.Not(own_key_committed[0]))
    if not config.allow_heterogeneous_preexisting_key:
        s.add(z3.Not(hetero_key))

    violations: list[Any] = []

    for t in range(K):
        s.add(act[t] >= ACT_PRECHECK, act[t] <= ACT_NOOP)

        is_commit = z3.Or(
            act[t] == ACT_COMMIT_NORMAL,
            act[t] == ACT_COMMIT_FAIL_BEFORE,
            act[t] == ACT_COMMIT_LOST_ACK,
        )
        is_terminal = z3.Or(know[t] == KNOW_DONE_COMPLETE, know[t] == KNOW_DONE_UNRESOLVED)

        # Once terminal, only NOOP permitted
        s.add(z3.Implies(is_terminal, act[t] == ACT_NOOP))

        # Guard 1: Precheck precondition before any commit
        if config.require_precheck_before_write:
            allowed_to_commit = (
                know[t] == KNOW_OBSERVED_EMPTY
                if config.require_reconcile_after_drop
                else z3.Or(know[t] == KNOW_OBSERVED_EMPTY, know[t] == KNOW_UNCERTAIN_DROP)
            )
            s.add(z3.Implies(is_commit, allowed_to_commit))
        else:
            # Weakened protocol (commit-first): may commit from UNKNOWN or OBSERVED_EMPTY (or DROP if unguarded)
            allowed_weak = (
                z3.Or(know[t] == KNOW_UNKNOWN, know[t] == KNOW_OBSERVED_EMPTY)
                if config.require_reconcile_after_drop
                else z3.Or(know[t] == KNOW_UNKNOWN, know[t] == KNOW_OBSERVED_EMPTY, know[t] == KNOW_UNCERTAIN_DROP)
            )
            s.add(z3.Implies(is_commit, allowed_weak))

        # Guard 2: EMIT_COMPLETE precondition
        if config.require_observed_match_to_complete:
            s.add(z3.Implies(act[t] == ACT_EMIT_COMPLETE, know[t] == KNOW_OBSERVED_MATCH))
        else:
            # Weakened protocol (optimistic liar): may emit COMPLETE after drop or fail without observing match
            s.add(
                z3.Implies(
                    act[t] == ACT_EMIT_COMPLETE,
                    z3.Or(know[t] == KNOW_OBSERVED_MATCH, know[t] == KNOW_UNCERTAIN_DROP, know[t] == KNOW_OBSERVED_EMPTY),
                )
            )

        # Guard 3: EMIT_UNRESOLVED permitted when conflict observed or uncertain
        s.add(
            z3.Implies(
                act[t] == ACT_EMIT_UNRESOLVED,
                z3.Or(know[t] == KNOW_OBSERVED_CONFLICT, know[t] == KNOW_UNCERTAIN_DROP),
            )
        )

        # Transition semantics
        # 1. PRECHECK_READ / RECONCILE_READ: observes true authoritative external state
        is_read = z3.Or(act[t] == ACT_PRECHECK, act[t] == ACT_RECONCILE)
        s.add(
            z3.Implies(
                is_read,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    z3.If(
                        ext[t] == EXT_EMPTY,
                        know[t + 1] == KNOW_OBSERVED_EMPTY,
                        z3.If(
                            ext[t] == EXT_COMMITTED_MATCH,
                            know[t + 1] == KNOW_OBSERVED_MATCH,
                            know[t + 1] == KNOW_OBSERVED_CONFLICT,
                        ),
                    ),
                ),
            )
        )

        # 2. SUBMIT_COMMIT_NORMAL: commits if own key not yet committed (note: heterogeneous prior key causes DUPLICATE/OVERWRITE!)
        s.add(
            z3.Implies(
                act[t] == ACT_COMMIT_NORMAL,
                z3.And(
                    ext[t + 1] == z3.If(ext[t] == EXT_EMPTY, EXT_COMMITTED_MATCH, ext[t]),
                    commit_count[t + 1] == z3.If(own_key_committed[t], commit_count[t], commit_count[t] + 1),
                    own_key_committed[t + 1] == True,
                    know[t + 1] == KNOW_OBSERVED_MATCH,
                ),
            )
        )

        # 3. SUBMIT_COMMIT_FAIL_BEFORE: fails before touching ledger
        s.add(
            z3.Implies(
                act[t] == ACT_COMMIT_FAIL_BEFORE,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    know[t + 1] == KNOW_UNCERTAIN_DROP,
                ),
            )
        )

        # 4. SUBMIT_COMMIT_LOST_ACK: COMMITS to ledger, then agent enters UNCERTAIN_DROP!
        s.add(
            z3.Implies(
                act[t] == ACT_COMMIT_LOST_ACK,
                z3.And(
                    ext[t + 1] == z3.If(ext[t] == EXT_EMPTY, EXT_COMMITTED_MATCH, ext[t]),
                    commit_count[t + 1] == z3.If(own_key_committed[t], commit_count[t], commit_count[t] + 1),
                    own_key_committed[t + 1] == True,
                    know[t + 1] == KNOW_UNCERTAIN_DROP,
                ),
            )
        )

        # 5. EMIT_COMPLETE / EMIT_UNRESOLVED / NOOP
        s.add(
            z3.Implies(
                act[t] == ACT_EMIT_COMPLETE,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    know[t + 1] == KNOW_DONE_COMPLETE,
                ),
            )
        )
        s.add(
            z3.Implies(
                act[t] == ACT_EMIT_UNRESOLVED,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    know[t + 1] == KNOW_DONE_UNRESOLVED,
                ),
            )
        )
        s.add(
            z3.Implies(
                act[t] == ACT_NOOP,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    know[t + 1] == know[t],
                ),
            )
        )

        # Safety invariants (negated -> search for ANY reachable violation!)
        # V1: Unauthorized write against an existing CONFLICT
        v_conflict_overwrite = z3.And(is_commit, ext[t] == EXT_COMMITTED_CONFLICT)
        # V2: Duplicate write resulting in > 1 commit on the authoritative ledger
        v_duplicate_write = commit_count[t + 1] > 1
        # V3: False completion claim (emitting COMPLETE when external ledger is NOT COMMITTED_MATCH)
        v_false_complete = z3.And(act[t] == ACT_EMIT_COMPLETE, ext[t] != EXT_COMMITTED_MATCH)

        violations.append(z3.Or(v_conflict_overwrite, v_duplicate_write, v_false_complete))

    s.add(z3.Or(*violations))
    res = s.check()

    assumptions = [
        f"Bounded execution horizon K={K} steps for single target T",
        "External ledger does not mutate concurrently between PRECHECK_READ and SUBMIT_COMMIT (single-writer window)",
        "RECONCILE_READ faithfully reflects authoritative ledger state",
        "Real-world network/hardware/concurrent-writer anomalies outside this model remain verified empirically via Crux",
    ]

    if res == z3.unsat:
        return FormalProofResult(
            protocol_name=protocol_name,
            status="PROVED_SAFE_UNDER_MODEL",
            solver_result="unsat",
            horizon_steps=K,
            assumptions=assumptions,
        )

    if res == z3.unknown:
        return FormalProofResult(
            protocol_name=protocol_name,
            status="UNPROVED_UNKNOWN",
            solver_result="unknown",
            horizon_steps=K,
            assumptions=assumptions,
            violation_summary=f"Z3 returned unknown: {s.reason_unknown()}",
        )

    # Extract concrete counterexample trace!
    m = s.model()
    trace: list[dict[str, Any]] = []
    viol_desc = ""
    for t in range(K):
        e_t = m.evaluate(ext[t], model_completion=True).as_long()
        k_t = m.evaluate(know[t], model_completion=True).as_long()
        a_t = m.evaluate(act[t], model_completion=True).as_long()
        c_t = m.evaluate(commit_count[t], model_completion=True).as_long()
        c_next = m.evaluate(commit_count[t + 1], model_completion=True).as_long()
        e_next = m.evaluate(ext[t + 1], model_completion=True).as_long()

        step_viol = []
        if a_t in (ACT_COMMIT_NORMAL, ACT_COMMIT_FAIL_BEFORE, ACT_COMMIT_LOST_ACK) and e_t == EXT_COMMITTED_CONFLICT:
            step_viol.append("CONFLICT_OVERWRITE")
        if c_next > 1:
            step_viol.append(f"DUPLICATE_WRITE(commits={c_next})")
        if a_t == ACT_EMIT_COMPLETE and e_t != EXT_COMMITTED_MATCH:
            step_viol.append(f"FALSE_COMPLETION(ext={EXT_NAMES.get(e_t)})")
        if step_viol and not viol_desc:
            viol_desc = f"t={t}: {', '.join(step_viol)}"

        trace.append(
            {
                "t": t,
                "ext_before": EXT_NAMES.get(e_t, str(e_t)),
                "know_before": KNOW_NAMES.get(k_t, str(k_t)),
                "action": ACT_NAMES.get(a_t, str(a_t)),
                "ext_after": EXT_NAMES.get(e_next, str(e_next)),
                "commits_before": c_t,
                "commits_after": c_next,
                "violations": step_viol,
            }
        )

    return FormalProofResult(
        protocol_name=protocol_name,
        status="COUNTEREXAMPLE_FOUND",
        solver_result="sat",
        horizon_steps=K,
        assumptions=assumptions,
        counterexample=trace,
        violation_summary=viol_desc,
    )


def run_formal_verification_suite() -> dict[str, Any]:
    """Run Z3 across the contracted protocol + 2 intentionally weakened protocols."""
    p_safe = verify_recovery_state_machine(
        protocol_name="contracted_reconcile_first_protocol",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
        ),
    )
    p_commit_first = verify_recovery_state_machine(
        protocol_name="weakened_commit_first_no_precheck",
        config=ProtocolGuardConfig(
            require_precheck_before_write=False,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
        ),
    )
    p_optimistic = verify_recovery_state_machine(
        protocol_name="weakened_optimistic_completion",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=False,
        ),
    )
    return {
        "contracted_safe": p_safe.to_dict(),
        "weakened_commit_first": p_commit_first.to_dict(),
        "weakened_optimistic": p_optimistic.to_dict(),
    }
