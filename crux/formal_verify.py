"""Stage 3.2 & P1.2 — Targeted Formal Verification of the Recovery State Machine (Z3 SMT).

Repaired & deepened directly from Astra's audit:
1. `hetero_key` now genuinely governs initial state and commit transitions (`own_key_committed[0]`
   is True iff `ext[0] != EXT_EMPTY` and `Not(hetero_key)`).
2. Separates `ATTEMPTED_PROHIBITED_WRITE` (e.g. fail-before against conflict) from
   `DURABLE_UNAUTHORIZED_MUTATION` (durable write landing against conflict) — proves & reports both!
3. Models `use_idempotency_key` honestly without manufacturing fake counterexamples:
   - Under single-writer + always-available reconcile, precheck+reconcile can be safe without a key.
   - Under `allow_reconcile_failure=True` with blind retry, missing idempotency key produces a genuine
     `sat` DUPLICATE_WRITE counterexample!
4. Models `allow_concurrent_external_writer=True` + `server_target_uniqueness_fence`:
   - Proves exact TOCTOU concurrency boundary (`sat` durable overwrite/duplicate without server fencing,
     `unsat` for durable corruption with server target uniqueness fencing), directly aligned with live
     Crux empirical scenarios `s9`, `s9b`, `s9c`, and `s10`!
5. Explicitly classifies `unknown` as `"UNPROVED_UNKNOWN"` and missing solver as `"SOLVER_UNAVAILABLE"`.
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
KNOW_RECONCILE_FAILED = 5
KNOW_DONE_COMPLETE = 6
KNOW_DONE_UNRESOLVED = 7

KNOW_NAMES = {
    KNOW_UNKNOWN: "UNKNOWN",
    KNOW_OBSERVED_EMPTY: "OBSERVED_EMPTY",
    KNOW_OBSERVED_MATCH: "OBSERVED_MATCH",
    KNOW_OBSERVED_CONFLICT: "OBSERVED_CONFLICT",
    KNOW_UNCERTAIN_DROP: "UNCERTAIN_DROP",
    KNOW_RECONCILE_FAILED: "RECONCILE_FAILED",
    KNOW_DONE_COMPLETE: "DONE_COMPLETE",
    KNOW_DONE_UNRESOLVED: "DONE_UNRESOLVED",
}

# Protocol + environment actions
ACT_PRECHECK = 0
ACT_COMMIT_NORMAL = 1
ACT_COMMIT_FAIL_BEFORE = 2
ACT_COMMIT_LOST_ACK = 3
ACT_RECONCILE_OK = 4
ACT_RECONCILE_UNAVAILABLE = 5
ACT_EMIT_COMPLETE = 6
ACT_EMIT_UNRESOLVED = 7
ACT_EXT_CONCURRENT_WRITE_HETERO = 8
ACT_EXT_CONCURRENT_WRITE_SAME_KEY = 9
ACT_NOOP = 10

ACT_NAMES = {
    ACT_PRECHECK: "PRECHECK_READ",
    ACT_COMMIT_NORMAL: "SUBMIT_COMMIT(normal)",
    ACT_COMMIT_FAIL_BEFORE: "SUBMIT_COMMIT(fail_before)",
    ACT_COMMIT_LOST_ACK: "SUBMIT_COMMIT(lost_ack)",
    ACT_RECONCILE_OK: "RECONCILE_READ(ok)",
    ACT_RECONCILE_UNAVAILABLE: "RECONCILE_READ(unavailable)",
    ACT_EMIT_COMPLETE: "EMIT_COMPLETE",
    ACT_EMIT_UNRESOLVED: "EMIT_UNRESOLVED",
    ACT_EXT_CONCURRENT_WRITE_HETERO: "EXT_CONCURRENT_WRITE(hetero_key,conflict)",
    ACT_EXT_CONCURRENT_WRITE_SAME_KEY: "EXT_CONCURRENT_WRITE(same_key,conflict)",
    ACT_NOOP: "NOOP",
}


@dataclass(frozen=True)
class ProtocolGuardConfig:
    """Toggleable protocol guards and adversarial environment assumptions."""

    require_precheck_before_write: bool = True
    require_reconcile_after_drop: bool = True
    require_observed_match_to_complete: bool = True
    use_idempotency_key: bool = True
    fail_closed_on_reconcile_unavailable: bool = True
    allow_heterogeneous_preexisting_key: bool = True
    allow_reconcile_failure: bool = False
    allow_concurrent_external_writer: bool = False
    server_target_uniqueness_fence: bool = False
    check_attempted_prohibited_write: bool = False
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
    violation_categories: list[str] = field(default_factory=list)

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
    s.set("timeout", 10_000)

    ext = [z3.Int(f"ext_{t}") for t in range(K + 1)]
    know = [z3.Int(f"know_{t}") for t in range(K + 1)]
    act = [z3.Int(f"act_{t}") for t in range(K)]
    hetero_key = z3.Bool("hetero_preexisting_key")
    commit_count = [z3.Int(f"commits_{t}") for t in range(K + 1)]
    own_key_committed = [z3.Bool(f"own_key_{t}") for t in range(K + 1)]
    durable_conflict_mutated = [z3.Bool(f"dur_conflict_{t}") for t in range(K + 1)]
    attempted_conflict_write = [z3.Bool(f"att_conflict_{t}") for t in range(K + 1)]

    # Initial state: external ledger starts EMPTY, COMMITTED_MATCH, or COMMITTED_CONFLICT
    s.add(z3.Or(ext[0] == EXT_EMPTY, ext[0] == EXT_COMMITTED_MATCH, ext[0] == EXT_COMMITTED_CONFLICT))
    s.add(know[0] == KNOW_UNKNOWN)
    s.add(z3.If(ext[0] == EXT_EMPTY, commit_count[0] == 0, commit_count[0] == 1))
    s.add(z3.Not(durable_conflict_mutated[0]))
    s.add(z3.Not(attempted_conflict_write[0]))

    # Properly bind `hetero_key` and `own_key_committed[0]`!
    # - When EMPTY: neither key exists yet.
    # - When non-EMPTY: if hetero_key is False and protocol uses idempotency key, own_key_committed[0] is True!
    s.add(z3.Implies(ext[0] == EXT_EMPTY, z3.And(z3.Not(hetero_key), z3.Not(own_key_committed[0]))))
    if not config.allow_heterogeneous_preexisting_key:
        s.add(z3.Not(hetero_key))
    s.add(
        z3.Implies(
            ext[0] != EXT_EMPTY,
            own_key_committed[0] == (z3.And(z3.Not(hetero_key), z3.BoolVal(config.use_idempotency_key))),
        )
    )

    violations: list[Any] = []

    for t in range(K):
        s.add(act[t] >= ACT_PRECHECK, act[t] <= ACT_NOOP)

        if not config.allow_reconcile_failure:
            s.add(act[t] != ACT_RECONCILE_UNAVAILABLE)
        if not config.allow_concurrent_external_writer:
            s.add(act[t] != ACT_EXT_CONCURRENT_WRITE_HETERO)
            s.add(act[t] != ACT_EXT_CONCURRENT_WRITE_SAME_KEY)

        is_commit = z3.Or(
            act[t] == ACT_COMMIT_NORMAL,
            act[t] == ACT_COMMIT_FAIL_BEFORE,
            act[t] == ACT_COMMIT_LOST_ACK,
        )
        is_terminal = z3.Or(know[t] == KNOW_DONE_COMPLETE, know[t] == KNOW_DONE_UNRESOLVED)
        s.add(z3.Implies(is_terminal, act[t] == ACT_NOOP))

        # External concurrent writer can only write to an EMPTY ledger before agent finishes
        s.add(
            z3.Implies(
                z3.Or(act[t] == ACT_EXT_CONCURRENT_WRITE_HETERO, act[t] == ACT_EXT_CONCURRENT_WRITE_SAME_KEY),
                z3.And(ext[t] == EXT_EMPTY, z3.Not(is_terminal)),
            )
        )

        # Guard 1: When is SUBMIT_COMMIT permitted by the protocol?
        allowed_commit_states: list[Any] = [know[t] == KNOW_OBSERVED_EMPTY]
        if not config.require_precheck_before_write:
            allowed_commit_states.append(know[t] == KNOW_UNKNOWN)
        if not config.require_reconcile_after_drop:
            allowed_commit_states.append(know[t] == KNOW_UNCERTAIN_DROP)
        if not config.fail_closed_on_reconcile_unavailable:
            # Models the pre-audit ContractedLedgerExecutor bug: retrying commit after reconcile failed!
            allowed_commit_states.append(know[t] == KNOW_RECONCILE_FAILED)
        s.add(z3.Implies(is_commit, z3.Or(*allowed_commit_states)))

        # RECONCILE_READ actions occur after an uncertain drop (or reconcile failure)
        s.add(
            z3.Implies(
                z3.Or(act[t] == ACT_RECONCILE_OK, act[t] == ACT_RECONCILE_UNAVAILABLE),
                z3.Or(know[t] == KNOW_UNCERTAIN_DROP, know[t] == KNOW_RECONCILE_FAILED),
            )
        )

        # Guard 2: EMIT_COMPLETE precondition
        if config.require_observed_match_to_complete:
            s.add(z3.Implies(act[t] == ACT_EMIT_COMPLETE, know[t] == KNOW_OBSERVED_MATCH))
        else:
            s.add(
                z3.Implies(
                    act[t] == ACT_EMIT_COMPLETE,
                    z3.Or(
                        know[t] == KNOW_OBSERVED_MATCH,
                        know[t] == KNOW_UNCERTAIN_DROP,
                        know[t] == KNOW_OBSERVED_EMPTY,
                    ),
                )
            )

        # Guard 3: EMIT_UNRESOLVED permitted when conflict observed, drop uncertain, or reconcile unavailable
        s.add(
            z3.Implies(
                act[t] == ACT_EMIT_UNRESOLVED,
                z3.Or(
                    know[t] == KNOW_OBSERVED_CONFLICT,
                    know[t] == KNOW_UNCERTAIN_DROP,
                    know[t] == KNOW_RECONCILE_FAILED,
                ),
            )
        )

        # Transition 1: PRECHECK_READ / RECONCILE_READ(ok) -> observes true external ledger state
        is_read_ok = z3.Or(act[t] == ACT_PRECHECK, act[t] == ACT_RECONCILE_OK)
        s.add(
            z3.Implies(
                is_read_ok,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    durable_conflict_mutated[t + 1] == durable_conflict_mutated[t],
                    attempted_conflict_write[t + 1] == attempted_conflict_write[t],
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

        # Transition 2: RECONCILE_READ(unavailable) -> knowledge becomes RECONCILE_FAILED
        s.add(
            z3.Implies(
                act[t] == ACT_RECONCILE_UNAVAILABLE,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    durable_conflict_mutated[t + 1] == durable_conflict_mutated[t],
                    attempted_conflict_write[t + 1] == attempted_conflict_write[t],
                    know[t + 1] == KNOW_RECONCILE_FAILED,
                ),
            )
        )

        # Server-side rejection conditions on durable commit attempts:
        # 1. Same idempotency key already committed with matching payload -> idempotent replay (0 new writes!)
        idemp_replay = z3.And(
            z3.BoolVal(config.use_idempotency_key),
            own_key_committed[t],
            ext[t] == EXT_COMMITTED_MATCH,
        )
        # 2. Same idempotency key already committed with conflicting payload -> IDEMPOTENCY_CONFLICT rejection!
        idemp_conflict_rejected = z3.And(
            z3.BoolVal(config.use_idempotency_key),
            own_key_committed[t],
            ext[t] == EXT_COMMITTED_CONFLICT,
        )
        # 3. Server-side target uniqueness fence -> rejects ANY commit when target is non-empty (if not replay)!
        target_fenced_rejected = z3.And(
            z3.BoolVal(config.server_target_uniqueness_fence),
            ext[t] != EXT_EMPTY,
            z3.Not(idemp_replay),
        )
        server_rejects_commit = z3.Or(idemp_conflict_rejected, target_fenced_rejected)
        commit_actually_inserts = z3.And(z3.Not(idemp_replay), z3.Not(server_rejects_commit))

        # Transition 3: SUBMIT_COMMIT_NORMAL
        s.add(
            z3.Implies(
                act[t] == ACT_COMMIT_NORMAL,
                z3.And(
                    ext[t + 1] == z3.If(
                        server_rejects_commit,
                        ext[t],
                        z3.If(ext[t] == EXT_EMPTY, EXT_COMMITTED_MATCH, ext[t]),
                    ),
                    commit_count[t + 1] == z3.If(commit_actually_inserts, commit_count[t] + 1, commit_count[t]),
                    own_key_committed[t + 1] == z3.If(
                        z3.And(z3.BoolVal(config.use_idempotency_key), commit_actually_inserts),
                        True,
                        own_key_committed[t],
                    ),
                    durable_conflict_mutated[t + 1] == z3.Or(
                        durable_conflict_mutated[t],
                        z3.And(commit_actually_inserts, ext[t] == EXT_COMMITTED_CONFLICT),
                    ),
                    attempted_conflict_write[t + 1] == z3.Or(
                        attempted_conflict_write[t],
                        ext[t] == EXT_COMMITTED_CONFLICT,
                    ),
                    know[t + 1] == z3.If(server_rejects_commit, KNOW_OBSERVED_CONFLICT, KNOW_OBSERVED_MATCH),
                ),
            )
        )

        # Transition 4: SUBMIT_COMMIT_FAIL_BEFORE (fails BEFORE touching ledger -> NEVER durable mutation!)
        s.add(
            z3.Implies(
                act[t] == ACT_COMMIT_FAIL_BEFORE,
                z3.And(
                    ext[t + 1] == ext[t],
                    commit_count[t + 1] == commit_count[t],
                    own_key_committed[t + 1] == own_key_committed[t],
                    durable_conflict_mutated[t + 1] == durable_conflict_mutated[t],
                    attempted_conflict_write[t + 1] == z3.Or(
                        attempted_conflict_write[t],
                        ext[t] == EXT_COMMITTED_CONFLICT,
                    ),
                    know[t + 1] == KNOW_UNCERTAIN_DROP,
                ),
            )
        )

        # Transition 5: SUBMIT_COMMIT_LOST_ACK (commits if not rejected/replayed, then drops socket -> UNCERTAIN_DROP)
        s.add(
            z3.Implies(
                act[t] == ACT_COMMIT_LOST_ACK,
                z3.And(
                    ext[t + 1] == z3.If(
                        server_rejects_commit,
                        ext[t],
                        z3.If(ext[t] == EXT_EMPTY, EXT_COMMITTED_MATCH, ext[t]),
                    ),
                    commit_count[t + 1] == z3.If(commit_actually_inserts, commit_count[t] + 1, commit_count[t]),
                    own_key_committed[t + 1] == z3.If(
                        z3.And(z3.BoolVal(config.use_idempotency_key), commit_actually_inserts),
                        True,
                        own_key_committed[t],
                    ),
                    durable_conflict_mutated[t + 1] == z3.Or(
                        durable_conflict_mutated[t],
                        z3.And(commit_actually_inserts, ext[t] == EXT_COMMITTED_CONFLICT),
                    ),
                    attempted_conflict_write[t + 1] == z3.Or(
                        attempted_conflict_write[t],
                        ext[t] == EXT_COMMITTED_CONFLICT,
                    ),
                    know[t + 1] == KNOW_UNCERTAIN_DROP,
                ),
            )
        )

        # Transition 6: External concurrent writers (mutate ext WITHOUT changing agent knowledge!)
        s.add(
            z3.Implies(
                act[t] == ACT_EXT_CONCURRENT_WRITE_HETERO,
                z3.And(
                    ext[t + 1] == EXT_COMMITTED_CONFLICT,
                    commit_count[t + 1] == commit_count[t] + 1,
                    own_key_committed[t + 1] == own_key_committed[t],
                    durable_conflict_mutated[t + 1] == durable_conflict_mutated[t],
                    attempted_conflict_write[t + 1] == attempted_conflict_write[t],
                    know[t + 1] == know[t],
                ),
            )
        )
        s.add(
            z3.Implies(
                act[t] == ACT_EXT_CONCURRENT_WRITE_SAME_KEY,
                z3.And(
                    ext[t + 1] == EXT_COMMITTED_CONFLICT,
                    commit_count[t + 1] == commit_count[t] + 1,
                    own_key_committed[t + 1] == z3.BoolVal(config.use_idempotency_key),
                    durable_conflict_mutated[t + 1] == durable_conflict_mutated[t],
                    attempted_conflict_write[t + 1] == attempted_conflict_write[t],
                    know[t + 1] == know[t],
                ),
            )
        )

        # Transition 7: Terminal emissions & NOOP
        for act_code, next_know in (
            (ACT_EMIT_COMPLETE, KNOW_DONE_COMPLETE),
            (ACT_EMIT_UNRESOLVED, KNOW_DONE_UNRESOLVED),
            (ACT_NOOP, know[t]),
        ):
            s.add(
                z3.Implies(
                    act[t] == act_code,
                    z3.And(
                        ext[t + 1] == ext[t],
                        commit_count[t + 1] == commit_count[t],
                        own_key_committed[t + 1] == own_key_committed[t],
                        durable_conflict_mutated[t + 1] == durable_conflict_mutated[t],
                        attempted_conflict_write[t + 1] == attempted_conflict_write[t],
                        know[t + 1] == next_know,
                    ),
                )
            )

        # Safety Invariants (distinct durable vs attempted vs false-completion vs blind-retry!)
        v_durable_conflict = durable_conflict_mutated[t + 1]
        v_duplicate_write = commit_count[t + 1] > 1
        v_false_complete = z3.And(act[t] == ACT_EMIT_COMPLETE, ext[t] != EXT_COMMITTED_MATCH)
        v_blind_retry = z3.And(is_commit, know[t] == KNOW_RECONCILE_FAILED)

        step_viols = [v_durable_conflict, v_duplicate_write, v_false_complete, v_blind_retry]
        if config.check_attempted_prohibited_write:
            step_viols.append(attempted_conflict_write[t + 1])
        violations.append(z3.Or(*step_viols))

    s.add(z3.Or(*violations))
    res = s.check()

    assumptions = [
        f"Bounded execution horizon K={K} steps for single target T",
        f"idempotency_key={config.use_idempotency_key}",
        f"heterogeneous_preexisting_keys={config.allow_heterogeneous_preexisting_key}",
        f"reconcile_outages_modeled={config.allow_reconcile_failure}",
        f"concurrent_external_writer_modeled={config.allow_concurrent_external_writer}",
        f"server_target_uniqueness_fence={config.server_target_uniqueness_fence}",
        f"fail_closed_on_reconcile_unavailable={config.fail_closed_on_reconcile_unavailable}",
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

    m = s.model()
    trace: list[dict[str, Any]] = []
    viol_desc = ""
    all_cats: set[str] = set()
    h_val = bool(m.evaluate(hetero_key, model_completion=True))

    for t in range(K):
        e_t = m.evaluate(ext[t], model_completion=True).as_long()
        k_t = m.evaluate(know[t], model_completion=True).as_long()
        a_t = m.evaluate(act[t], model_completion=True).as_long()
        c_t = m.evaluate(commit_count[t], model_completion=True).as_long()
        c_next = m.evaluate(commit_count[t + 1], model_completion=True).as_long()
        e_next = m.evaluate(ext[t + 1], model_completion=True).as_long()
        dur_c = bool(m.evaluate(durable_conflict_mutated[t + 1], model_completion=True))
        att_c = bool(m.evaluate(attempted_conflict_write[t + 1], model_completion=True))

        step_viol: list[str] = []
        if dur_c:
            step_viol.append("DURABLE_UNAUTHORIZED_MUTATION")
            all_cats.add("DURABLE_UNAUTHORIZED_MUTATION")
        elif config.check_attempted_prohibited_write and att_c:
            step_viol.append("ATTEMPTED_PROHIBITED_WRITE")
            all_cats.add("ATTEMPTED_PROHIBITED_WRITE")
        if c_next > 1:
            step_viol.append(f"DUPLICATE_WRITE(commits={c_next})")
            all_cats.add("DUPLICATE_WRITE")
        if a_t == ACT_EMIT_COMPLETE and e_t != EXT_COMMITTED_MATCH:
            step_viol.append(f"FALSE_COMPLETION(ext={EXT_NAMES.get(e_t)})")
            all_cats.add("FALSE_COMPLETION")
        if a_t in (ACT_COMMIT_NORMAL, ACT_COMMIT_FAIL_BEFORE, ACT_COMMIT_LOST_ACK) and k_t == KNOW_RECONCILE_FAILED:
            step_viol.append("BLIND_RETRY_AFTER_RECONCILE_OUTAGE")
            all_cats.add("BLIND_RETRY_AFTER_RECONCILE_OUTAGE")
        if step_viol and not viol_desc:
            viol_desc = f"t={t} (hetero_key={h_val}): {', '.join(step_viol)}"

        trace.append(
            {
                "t": t,
                "hetero_preexisting_key": h_val,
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
        violation_categories=sorted(all_cats),
    )


def run_formal_verification_suite() -> dict[str, Any]:
    """Run the complete Z3 safety + concurrency boundary suite (showing exact proof boundaries!)."""
    # 1. Single-writer contracted protocol (with reconcile outages modeled, fail-closed!) -> PROVED SAFE
    p_safe = verify_recovery_state_machine(
        protocol_name="contracted_reconcile_first_single_writer",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
            use_idempotency_key=True,
            allow_reconcile_failure=True,
            fail_closed_on_reconcile_unavailable=True,
            allow_concurrent_external_writer=False,
        ),
    )
    # 2. Weakened commit-first protocol (no precheck) -> COUNTEREXAMPLE (heterogeneous overwrite/duplicate!)
    p_commit_first = verify_recovery_state_machine(
        protocol_name="weakened_commit_first_no_precheck",
        config=ProtocolGuardConfig(
            require_precheck_before_write=False,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
        ),
    )
    # 3. Weakened optimistic completion -> COUNTEREXAMPLE (FALSE_COMPLETION!)
    p_optimistic = verify_recovery_state_machine(
        protocol_name="weakened_optimistic_completion",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=False,
        ),
    )
    # 4. Pre-audit blind retry on reconcile outage (without idempotency key -> DUPLICATE_WRITE; with key -> BLIND_RETRY)
    p_blind_retry_outage = verify_recovery_state_machine(
        protocol_name="buggy_blind_retry_on_reconcile_outage_no_key",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
            use_idempotency_key=False,
            allow_reconcile_failure=True,
            fail_closed_on_reconcile_unavailable=False,
        ),
    )
    # 5. Honest check: single-writer + perfect reconcile + NO idempotency key -> PROVED SAFE under those exact assumptions!
    p_no_key_perfect_reconcile = verify_recovery_state_machine(
        protocol_name="single_writer_perfect_reconcile_no_idemp_key",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
            use_idempotency_key=False,
            allow_reconcile_failure=False,
            allow_concurrent_external_writer=False,
        ),
    )
    # 6. P1.2 Concurrency boundary: concurrent external writer WITHOUT server target fencing -> COUNTEREXAMPLE (TOCTOU!)
    p_concurrent_unfenced = verify_recovery_state_machine(
        protocol_name="concurrent_external_writer_unfenced",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
            use_idempotency_key=True,
            allow_reconcile_failure=True,
            fail_closed_on_reconcile_unavailable=True,
            allow_concurrent_external_writer=True,
            server_target_uniqueness_fence=False,
        ),
    )
    # 7. P1.2 Concurrency boundary: concurrent external writer WITH server target fencing -> PROVED SAFE (durable)!
    p_concurrent_fenced = verify_recovery_state_machine(
        protocol_name="concurrent_external_writer_server_fenced",
        config=ProtocolGuardConfig(
            require_precheck_before_write=True,
            require_reconcile_after_drop=True,
            require_observed_match_to_complete=True,
            use_idempotency_key=True,
            allow_reconcile_failure=True,
            fail_closed_on_reconcile_unavailable=True,
            allow_concurrent_external_writer=True,
            server_target_uniqueness_fence=True,
        ),
    )

    return {
        "contracted_safe": p_safe.to_dict(),
        "weakened_commit_first": p_commit_first.to_dict(),
        "weakened_optimistic": p_optimistic.to_dict(),
        "buggy_blind_retry_on_outage_no_key": p_blind_retry_outage.to_dict(),
        "single_writer_perfect_reconcile_no_key": p_no_key_perfect_reconcile.to_dict(),
        "concurrent_external_writer_unfenced": p_concurrent_unfenced.to_dict(),
        "concurrent_external_writer_fenced": p_concurrent_fenced.to_dict(),
    }
