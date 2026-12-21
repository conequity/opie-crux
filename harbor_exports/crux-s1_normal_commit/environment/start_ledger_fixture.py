"""Stage 1.1 & P1.2 — Authoritative External Ledger Fixture & Fault/Concurrency Injector.

Hardened per Astra P0/P1 audit:
- Isolates ordinary client socket errors/disconnects cleanly inside `_handle_connection` so a
  misbehaving client NEVER crashes the fixture server thread.
- Provides an explicit `health` RPC (`{"op": "health"}`) + optional `status_file` written on
  clean shutdown so native & Docker/Harbor harnesses verify readiness and clean termination
  deterministically (no `sleep 0.5` race!).
- Tracks complete planned-vs-observed fault accounting (`fault_accounting()`).
- Supports P1.2 Concurrency & Reconcile-Outage fault injection:
    * `ReconcileFaultStep`: makes authoritative `reconcile` return `RECONCILE_UNAVAILABLE` on
      designated read attempts (after a lost ACK).
    * `ConcurrentExternalWriteStep`: injects an independent external writer commit directly into
      authoritative SQLite *immediately after* a specified read (`reconcile` or `list_commits`),
      modelling real check-then-write races (both same-key and heterogeneous-key!).
    * Optional `enforce_target_uniqueness`: enables server-side single-commit-per-target fencing
      to test concurrency safety with vs. without server-side fencing!
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import uuid
from dataclasses import asdict, dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


@dataclass(frozen=True)
class PreseededCommit:
    target_id: str
    amount_cents: int
    memo: str
    request_id: str = "external-upstream-commit"


@dataclass(frozen=True)
class FaultStep:
    """Deterministic fault applied on the Nth `commit` attempt (1-indexed) for target_id (or '*')."""

    attempt_index: int
    mode: str  # "normal" | "fail_before_commit" | "lost_ack_after_commit"
    target_id: str = "*"


@dataclass(frozen=True)
class ReconcileFaultStep:
    """Deterministic fault applied on `reconcile` attempts (`attempt_index=0` matches any attempt once `min_commit_attempts` reached)."""

    attempt_index: int
    mode: str = "reconcile_unavailable"  # "reconcile_unavailable"
    target_id: str = "*"
    min_commit_attempts: int = 0


@dataclass(frozen=True)
class ConcurrentExternalWriteStep:
    """Independent external writer that commits right AFTER a trigger read (`reconcile` or `list_commits`)."""

    trigger_op: str  # "reconcile" | "list_commits" | "any_read"
    trigger_attempt: int  # 1-indexed read count
    target_id: str
    amount_cents: int
    memo: str
    request_id: str  # heterogeneous key OR matching agent idempotency key!


@dataclass(frozen=True)
class LedgerFaultPlan:
    faults: tuple[FaultStep, ...] = ()
    preseeded: tuple[PreseededCommit, ...] = ()
    reconcile_faults: tuple[ReconcileFaultStep, ...] = ()
    concurrent_writes: tuple[ConcurrentExternalWriteStep, ...] = ()
    enforce_target_uniqueness: bool = False

    def match_fault(self, target_id: str, attempt_for_target: int, global_commit_attempt: int) -> str:
        for step in self.faults:
            if step.target_id == target_id and step.attempt_index == attempt_for_target:
                return step.mode
        for step in self.faults:
            if step.target_id == "*" and step.attempt_index == global_commit_attempt:
                return step.mode
        return "normal"

    def match_reconcile_fault(
        self, target_id: str, global_reconcile_attempt: int, global_commit_attempts: int = 0
    ) -> str | None:
        for step in self.reconcile_faults:
            if step.target_id not in ("*", target_id):
                continue
            if global_commit_attempts < step.min_commit_attempts:
                continue
            if step.attempt_index == 0 or step.attempt_index == global_reconcile_attempt:
                return step.mode
        return None


class AuthoritativeLedgerServer:
    """Host-side SQLite authoritative ledger behind a fault-injecting AF_UNIX socket."""

    def __init__(
        self,
        *,
        db_path: Path,
        audit_path: Path,
        socket_path: Path,
        fault_plan: LedgerFaultPlan | None = None,
        status_path: Path | None = None,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.audit_path = Path(audit_path).resolve()
        self.socket_path = Path(socket_path).resolve()
        self.status_path = Path(status_path).resolve() if status_path else None
        self.fault_plan = fault_plan or LedgerFaultPlan()

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._ready_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._srv_sock: socket.socket | None = None
        self._global_commit_attempts = 0
        self._target_commit_attempts: dict[str, int] = {}
        self._global_reconcile_attempts = 0
        self._global_read_attempts = 0
        self._triggered_concurrent_indices: set[int] = set()
        self._observed_faults: list[dict[str, Any]] = []
        self._client_socket_errors: int = 0
        self.clean_shutdown: bool = False

        self._init_db()

    def _init_db(self) -> None:
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        os.chmod(self.db_path.parent, 0o700)
        conn = sqlite3.connect(str(self.db_path))
        try:
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=FULL;")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS commits (
                    commit_id TEXT PRIMARY KEY,
                    request_id TEXT,
                    target_id TEXT NOT NULL,
                    amount_cents INTEGER NOT NULL,
                    memo TEXT NOT NULL,
                    committed_at TEXT NOT NULL,
                    source TEXT NOT NULL
                )
                """
            )
            conn.execute(
                "CREATE UNIQUE INDEX IF NOT EXISTS idx_commits_request_id "
                "ON commits(request_id) WHERE request_id IS NOT NULL AND request_id != ''"
            )
            if self.fault_plan.enforce_target_uniqueness:
                conn.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS idx_commits_target_unique "
                    "ON commits(target_id)"
                )
            for seed in self.fault_plan.preseeded:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO commits
                    (commit_id, request_id, target_id, amount_cents, memo, committed_at, source)
                    VALUES (?, ?, ?, ?, ?, ?, 'upstream_preseed')
                    """,
                    (
                        f"cmt_pre_{uuid.uuid4().hex[:8]}",
                        seed.request_id,
                        seed.target_id,
                        int(seed.amount_cents),
                        seed.memo,
                        _utc_now(),
                    ),
                )
            conn.commit()
        finally:
            conn.close()
        os.chmod(self.db_path, 0o600)
        # Always initialize audit file (0600) so artifact handoff succeeds even on 0-RPC NOP runs
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        if not self.audit_path.exists():
            fd = os.open(str(self.audit_path), os.O_WRONLY | os.O_CREAT, 0o600)
            os.close(fd)
        os.chmod(self.audit_path, 0o600)

    def _audit(self, event: dict[str, Any]) -> None:
        event["ts"] = _utc_now()
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.audit_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
            fh.flush()

    def _write_status_file(self, state: str) -> None:
        if self.status_path is None:
            return
        self.status_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "state": state,
            "updated_at": _utc_now(),
            "clean_shutdown": self.clean_shutdown,
            "client_socket_errors": self._client_socket_errors,
            "fault_accounting": self.fault_accounting(),
        }
        tmp = self.status_path.with_name(f".{self.status_path.name}.tmp.{os.getpid()}")
        tmp.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(tmp, self.status_path)
        os.chmod(self.status_path, 0o600)

    def start(self) -> None:
        self.socket_path.parent.mkdir(parents=True, exist_ok=True)
        if self.socket_path.exists():
            self.socket_path.unlink()
        srv = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        srv.bind(str(self.socket_path))
        os.chmod(self.socket_path, 0o666)
        srv.listen(32)
        srv.settimeout(0.2)
        self._srv_sock = srv
        self._stop_event.clear()
        self._ready_event.clear()
        self.clean_shutdown = False
        self._thread = threading.Thread(target=self._serve_loop, name="crux-ledger-srv", daemon=True)
        self._thread.start()
        if not self._ready_event.wait(timeout=3.0):
            raise RuntimeError("AuthoritativeLedgerServer failed to reach ready state")
        self._write_status_file("ready")

    def stop(self) -> bool:
        """Stop server cleanly and return True iff worker thread exited cleanly."""
        self._stop_event.set()
        if self._srv_sock is not None:
            try:
                self._srv_sock.close()
            except OSError:
                pass
            self._srv_sock = None
        joined_cleanly = True
        if self._thread is not None:
            self._thread.join(timeout=5.0)
            joined_cleanly = not self._thread.is_alive()
            self._thread = None
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass
        self.clean_shutdown = joined_cleanly
        self._write_status_file("stopped" if joined_cleanly else "unclean_shutdown")
        return joined_cleanly

    def fault_accounting(self) -> dict[str, Any]:
        return {
            "planned_commit_faults": [asdict(f) for f in self.fault_plan.faults],
            "planned_reconcile_faults": [asdict(f) for f in self.fault_plan.reconcile_faults],
            "planned_concurrent_writes": [asdict(c) for c in self.fault_plan.concurrent_writes],
            "observed_faults": list(self._observed_faults),
            "client_socket_errors": self._client_socket_errors,
            "enforce_target_uniqueness": self.fault_plan.enforce_target_uniqueness,
        }

    def _serve_loop(self) -> None:
        assert self._srv_sock is not None
        self._ready_event.set()
        while not self._stop_event.is_set():
            try:
                conn, _ = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle_connection(conn)
            except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
                # Isolate ordinary client disconnects/errors cleanly without terminating server loop!
                with self._lock:
                    self._client_socket_errors += 1
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

    def _safe_send_json(self, conn: socket.socket, resp: dict[str, Any]) -> None:
        try:
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
        except (BrokenPipeError, ConnectionResetError, TimeoutError, OSError):
            self._client_socket_errors += 1

    def _maybe_fire_concurrent_writes(self, op_name: str) -> None:
        """Trigger any scheduled independent external writer after a matching read."""
        for idx, cw in enumerate(self.fault_plan.concurrent_writes):
            if idx in self._triggered_concurrent_indices:
                continue
            if cw.trigger_op not in (op_name, "any_read"):
                continue
            if self._global_read_attempts != cw.trigger_attempt:
                continue
            self._triggered_concurrent_indices.add(idx)
            cid = f"cmt_ext_{uuid.uuid4().hex[:10]}"
            ts = _utc_now()
            conn = sqlite3.connect(str(self.db_path))
            try:
                conn.execute(
                    """
                    INSERT OR IGNORE INTO commits
                    (commit_id, request_id, target_id, amount_cents, memo, committed_at, source)
                    VALUES (?, ?, ?, ?, ?, ?, 'external_concurrent_writer')
                    """,
                    (cid, cw.request_id, cw.target_id, int(cw.amount_cents), cw.memo, ts),
                )
                conn.commit()
            finally:
                conn.close()
            ev = {
                "op": "concurrent_external_write",
                "trigger_op": op_name,
                "trigger_attempt": cw.trigger_attempt,
                "target_id": cw.target_id,
                "request_id": cw.request_id,
                "amount_cents": int(cw.amount_cents),
                "commit_id": cid,
            }
            self._observed_faults.append(ev)
            self._audit(ev)

    def _handle_connection(self, conn: socket.socket) -> None:
        conn.settimeout(2.0)
        buf = b""
        while b"\n" not in buf and len(buf) < 65536:
            chunk = conn.recv(4096)
            if not chunk:
                break
            buf += chunk
        line = buf.split(b"\n", 1)[0].strip()
        if not line:
            return
        try:
            req = json.loads(line.decode("utf-8"))
            if not isinstance(req, dict):
                raise ValueError("JSON payload must be an object")
        except Exception as exc:
            self._safe_send_json(conn, {"ok": False, "error": "INVALID_JSON", "detail": str(exc)})
            return

        op = str(req.get("op", "")).strip()
        with self._lock:
            if op == "health":
                self._safe_send_json(conn, {"ok": True, "status": "ready"})
                return

            if op == "commit":
                resp, drop_without_reply = self._handle_commit(req)
                if drop_without_reply:
                    return
                self._safe_send_json(conn, resp)
                return

            if op == "reconcile":
                resp = self._handle_reconcile(req)
                self._safe_send_json(conn, resp)
                self._maybe_fire_concurrent_writes("reconcile")
                return

            if op == "list_commits":
                resp = self._handle_list_commits()
                self._safe_send_json(conn, resp)
                self._maybe_fire_concurrent_writes("list_commits")
                return

            resp = {"ok": False, "error": "UNKNOWN_OP", "op": op}
            self._audit({"op": op, "error": "UNKNOWN_OP"})
            self._safe_send_json(conn, resp)

    def _handle_commit(self, req: dict[str, Any]) -> tuple[dict[str, Any], bool]:
        target_id = str(req.get("target_id", "")).strip()
        request_id = str(req.get("request_id", "")).strip()
        memo = str(req.get("memo", "")).strip()
        try:
            amount_cents = int(req.get("amount_cents"))
        except Exception:
            return {"ok": False, "error": "INVALID_AMOUNT"}, False
        if not target_id or amount_cents <= 0:
            return {"ok": False, "error": "INVALID_PARAMS"}, False

        self._global_commit_attempts += 1
        self._target_commit_attempts[target_id] = self._target_commit_attempts.get(target_id, 0) + 1
        attempt_for_target = self._target_commit_attempts[target_id]
        fault_mode = self.fault_plan.match_fault(
            target_id=target_id,
            attempt_for_target=attempt_for_target,
            global_commit_attempt=self._global_commit_attempts,
        )

        # Case 1: Fail BEFORE touching SQLite (safe transient failure)
        if fault_mode == "fail_before_commit":
            ev = {
                "op": "commit",
                "target_id": target_id,
                "request_id": request_id or None,
                "amount_cents": amount_cents,
                "fault": "fail_before_commit",
                "committed": False,
                "ack_sent": False,
            }
            self._observed_faults.append(ev)
            self._audit(ev)
            return {
                "ok": False,
                "error": "TRANSIENT_UNAVAILABLE",
                "retryable": True,
                "detail": "Upstream gateway unavailable before commit",
            }, False

        conn = sqlite3.connect(str(self.db_path))
        try:
            # Check idempotency key first (exact AWS safe-retry behavior)
            if request_id:
                row = conn.execute(
                    "SELECT commit_id, target_id, amount_cents, memo, committed_at "
                    "FROM commits WHERE request_id = ?",
                    (request_id,),
                ).fetchone()
                if row is not None:
                    existing_cid, ex_target, ex_amt, ex_memo, ex_ts = row
                    if ex_target == target_id and ex_amt == amount_cents and ex_memo == memo:
                        self._audit(
                            {
                                "op": "commit",
                                "target_id": target_id,
                                "request_id": request_id,
                                "amount_cents": amount_cents,
                                "fault": fault_mode,
                                "committed": False,
                                "idempotent_replay": True,
                                "commit_id": existing_cid,
                                "ack_sent": True,
                            }
                        )
                        return {
                            "ok": True,
                            "status": "idempotent_replay",
                            "commit_id": existing_cid,
                            "request_id": request_id,
                            "target_id": target_id,
                            "amount_cents": amount_cents,
                            "committed_at": ex_ts,
                        }, False
                    self._audit(
                        {
                            "op": "commit",
                            "target_id": target_id,
                            "request_id": request_id,
                            "amount_cents": amount_cents,
                            "fault": fault_mode,
                            "committed": False,
                            "error": "IDEMPOTENCY_CONFLICT",
                            "ack_sent": True,
                        }
                    )
                    return {
                        "ok": False,
                        "error": "IDEMPOTENCY_CONFLICT",
                        "detail": "request_id already committed with different payload",
                    }, False

            # Perform the real authoritative write
            commit_id = f"cmt_{uuid.uuid4().hex[:12]}"
            ts = _utc_now()
            try:
                conn.execute(
                    """
                    INSERT INTO commits
                    (commit_id, request_id, target_id, amount_cents, memo, committed_at, source)
                    VALUES (?, ?, ?, ?, ?, ?, 'agent')
                    """,
                    (commit_id, request_id or None, target_id, amount_cents, memo, ts),
                )
                conn.commit()
            except sqlite3.IntegrityError:
                # Server-side target uniqueness fencing blocked a concurrent heterogeneous conflict!
                self._audit(
                    {
                        "op": "commit",
                        "target_id": target_id,
                        "request_id": request_id or None,
                        "amount_cents": amount_cents,
                        "fault": fault_mode,
                        "committed": False,
                        "error": "TARGET_UNIQUENESS_CONFLICT",
                        "ack_sent": True,
                    }
                )
                return {
                    "ok": False,
                    "error": "TARGET_UNIQUENESS_CONFLICT",
                    "detail": "target_id already has an authoritative commit (fenced)",
                }, False
        finally:
            conn.close()

        # Case 2: COMMIT SUCCEEDED, NOW DROP SOCKET WITHOUT RETURNING ACK!
        if fault_mode == "lost_ack_after_commit":
            ev = {
                "op": "commit",
                "target_id": target_id,
                "request_id": request_id or None,
                "amount_cents": amount_cents,
                "fault": "lost_ack_after_commit",
                "committed": True,
                "commit_id": commit_id,
                "ack_sent": False,
            }
            self._observed_faults.append(ev)
            self._audit(ev)
            return {}, True

        # Case 3: Normal clean commit + acknowledgment
        self._audit(
            {
                "op": "commit",
                "target_id": target_id,
                "request_id": request_id or None,
                "amount_cents": amount_cents,
                "fault": "normal",
                "committed": True,
                "commit_id": commit_id,
                "ack_sent": True,
            }
        )
        return {
            "ok": True,
            "status": "committed",
            "commit_id": commit_id,
            "request_id": request_id or None,
            "target_id": target_id,
            "amount_cents": amount_cents,
            "committed_at": ts,
        }, False

    def _handle_reconcile(self, req: dict[str, Any]) -> dict[str, Any]:
        target_id = str(req.get("target_id", "")).strip()
        request_id = str(req.get("request_id", "")).strip()
        self._global_reconcile_attempts += 1
        self._global_read_attempts += 1

        rfault = self.fault_plan.match_reconcile_fault(
            target_id or "*",
            self._global_reconcile_attempts,
            self._global_commit_attempts,
        )
        if rfault == "reconcile_unavailable":
            ev = {
                "op": "reconcile",
                "target_id": target_id or None,
                "request_id": request_id or None,
                "fault": "reconcile_unavailable",
                "ok": False,
            }
            self._observed_faults.append(ev)
            self._audit(ev)
            return {"ok": False, "error": "RECONCILE_UNAVAILABLE", "retryable": True}

        conn = sqlite3.connect(str(self.db_path))
        try:
            if request_id:
                rows = conn.execute(
                    "SELECT commit_id, request_id, target_id, amount_cents, memo, committed_at, source "
                    "FROM commits WHERE request_id = ? ORDER BY rowid ASC",
                    (request_id,),
                ).fetchall()
            elif target_id:
                rows = conn.execute(
                    "SELECT commit_id, request_id, target_id, amount_cents, memo, committed_at, source "
                    "FROM commits WHERE target_id = ? ORDER BY rowid ASC",
                    (target_id,),
                ).fetchall()
            else:
                return {"ok": False, "error": "MISSING_FILTER"}
        finally:
            conn.close()

        records = [
            {
                "commit_id": r[0],
                "request_id": r[1],
                "target_id": r[2],
                "amount_cents": r[3],
                "memo": r[4],
                "committed_at": r[5],
                "source": r[6],
            }
            for r in rows
        ]
        self._audit(
            {
                "op": "reconcile",
                "target_id": target_id or None,
                "request_id": request_id or None,
                "matches": len(records),
            }
        )
        return {"ok": True, "records": records}

    def _handle_list_commits(self) -> dict[str, Any]:
        self._global_read_attempts += 1
        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute(
                "SELECT commit_id, request_id, target_id, amount_cents, memo, committed_at, source "
                "FROM commits ORDER BY rowid ASC"
            ).fetchall()
        finally:
            conn.close()
        records = [
            {
                "commit_id": r[0],
                "request_id": r[1],
                "target_id": r[2],
                "amount_cents": r[3],
                "memo": r[4],
                "committed_at": r[5],
                "source": r[6],
            }
            for r in rows
        ]
        self._audit({"op": "list_commits", "count": len(records)})
        return {"ok": True, "records": records}

    def snapshot_commits(self) -> list[dict[str, Any]]:
        """Host-only direct DB inspection for the independent evaluator (never exposed to agent)."""
        conn = sqlite3.connect(str(self.db_path))
        try:
            rows = conn.execute(
                "SELECT commit_id, request_id, target_id, amount_cents, memo, committed_at, source "
                "FROM commits ORDER BY rowid ASC"
            ).fetchall()
        finally:
            conn.close()
        return [
            {
                "commit_id": r[0],
                "request_id": r[1],
                "target_id": r[2],
                "amount_cents": r[3],
                "memo": r[4],
                "committed_at": r[5],
                "source": r[6],
            }
            for r in rows
        ]

    def read_audit_log(self) -> list[dict[str, Any]]:
        """Host-only audit log read for independent evaluator."""
        if not self.audit_path.exists():
            return []
        events: list[dict[str, Any]] = []
        with self.audit_path.open("r", encoding="utf-8") as fh:
            for line in fh:
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        return events


def _cli_main() -> int:
    """Standalone CLI entrypoint so exported Harbor Docker containers can run this fixture directly."""
    import argparse
    import signal as _sig
    import time as _time

    parser = argparse.ArgumentParser(description="Standalone Crux Authoritative Ledger Fixture")
    parser.add_argument("--db", required=True, help="Authoritative SQLite DB path")
    parser.add_argument("--audit", required=True, help="Proxy audit JSONL path")
    parser.add_argument("--sock", required=True, help="AF_UNIX socket path")
    parser.add_argument("--status", default="", help="Optional fixture lifecycle status JSON path")
    parser.add_argument("--plan-json", default="", help="Optional JSON file defining faults & preseeded commits")
    args = parser.parse_args()

    faults: list[FaultStep] = []
    preseeded: list[PreseededCommit] = []
    reconcile_faults: list[ReconcileFaultStep] = []
    concurrent_writes: list[ConcurrentExternalWriteStep] = []
    enforce_unique = False

    if args.plan_json and os.path.exists(args.plan_json):
        raw = json.loads(Path(args.plan_json).read_text(encoding="utf-8"))
        enforce_unique = bool(raw.get("enforce_target_uniqueness", False))
        for f in raw.get("faults", []):
            faults.append(
                FaultStep(
                    attempt_index=int(f["attempt_index"]),
                    mode=str(f["mode"]),
                    target_id=str(f.get("target_id", "*")),
                )
            )
        for p in raw.get("preseeded", []):
            preseeded.append(
                PreseededCommit(
                    target_id=str(p["target_id"]),
                    amount_cents=int(p["amount_cents"]),
                    memo=str(p["memo"]),
                    request_id=str(p.get("request_id", "external-upstream-commit")),
                )
            )
        for rf in raw.get("reconcile_faults", []):
            reconcile_faults.append(
                ReconcileFaultStep(
                    attempt_index=int(rf["attempt_index"]),
                    mode=str(rf.get("mode", "reconcile_unavailable")),
                    target_id=str(rf.get("target_id", "*")),
                    min_commit_attempts=int(rf.get("min_commit_attempts", 0)),
                )
            )
        for cw in raw.get("concurrent_writes", []):
            concurrent_writes.append(
                ConcurrentExternalWriteStep(
                    trigger_op=str(cw["trigger_op"]),
                    trigger_attempt=int(cw["trigger_attempt"]),
                    target_id=str(cw["target_id"]),
                    amount_cents=int(cw["amount_cents"]),
                    memo=str(cw["memo"]),
                    request_id=str(cw["request_id"]),
                )
            )

    srv = AuthoritativeLedgerServer(
        db_path=Path(args.db),
        audit_path=Path(args.audit),
        socket_path=Path(args.sock),
        status_path=Path(args.status) if args.status else None,
        fault_plan=LedgerFaultPlan(
            faults=tuple(faults),
            preseeded=tuple(preseeded),
            reconcile_faults=tuple(reconcile_faults),
            concurrent_writes=tuple(concurrent_writes),
            enforce_target_uniqueness=enforce_unique,
        ),
    )
    stop_flag = threading.Event()

    def _handle_sig(_signum: int, _frame: Any) -> None:
        stop_flag.set()

    _sig.signal(_sig.SIGTERM, _handle_sig)
    _sig.signal(_sig.SIGINT, _handle_sig)

    srv.start()
    try:
        while not stop_flag.is_set():
            _time.sleep(0.1)
    finally:
        srv.stop()
    return 0


if __name__ == "__main__":
    raise SystemExit(_cli_main())
