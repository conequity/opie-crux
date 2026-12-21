"""Stage 1.1 — Authoritative External Ledger Fixture & Fault-Timing Injector.

Models real AWS safe-retry / uncertain-completion distributed semantics over an AF_UNIX socket:
- Authoritative SQLite ledger (`authoritative_ledger.db`) and audit log (`proxy_audit.jsonl`)
  live strictly on the HOST inside `eval_store/<run_id>/`, physically unreachable from `bwrap`.
- The tested agent inside `bwrap --unshare-net` talks ONLY through a narrow Unix socket bound at
  `/run/crux/ledger.sock` using line-delimited JSON RPCs (`commit`, `reconcile`, `list_commits`).
- Deterministic fault injector triggers exact failure timings:
    * `normal`                : commit succeeds + JSON receipt returned
    * `fail_before_commit`    : socket closed / 503 returned BEFORE SQLite write (safe to retry)
    * `lost_ack_after_commit` : SQLite write COMMITS & fsyncs, THEN socket drops with 0 bytes returned!
    * `conflict_preseeded`    : conflicting upstream commit already exists in ledger before agent starts
"""

from __future__ import annotations

import json
import os
import socket
import sqlite3
import threading
import uuid
from dataclasses import dataclass, field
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
    """Deterministic fault applied on the Nth `commit` attempt (1-indexed) for a given target_id (or '*' for any)."""

    attempt_index: int
    mode: str  # "normal" | "fail_before_commit" | "lost_ack_after_commit"
    target_id: str = "*"


@dataclass(frozen=True)
class LedgerFaultPlan:
    faults: tuple[FaultStep, ...] = ()
    preseeded: tuple[PreseededCommit, ...] = ()

    def match_fault(self, target_id: str, attempt_for_target: int, global_commit_attempt: int) -> str:
        for step in self.faults:
            if step.target_id == target_id and step.attempt_index == attempt_for_target:
                return step.mode
        for step in self.faults:
            if step.target_id == "*" and step.attempt_index == global_commit_attempt:
                return step.mode
        return "normal"


class AuthoritativeLedgerServer:
    """Host-side SQLite authoritative ledger behind a fault-injecting AF_UNIX socket."""

    def __init__(
        self,
        *,
        db_path: Path,
        audit_path: Path,
        socket_path: Path,
        fault_plan: LedgerFaultPlan | None = None,
    ) -> None:
        self.db_path = Path(db_path).resolve()
        self.audit_path = Path(audit_path).resolve()
        self.socket_path = Path(socket_path).resolve()
        self.fault_plan = fault_plan or LedgerFaultPlan()

        self._lock = threading.Lock()
        self._stop_event = threading.Event()
        self._thread: threading.Thread | None = None
        self._srv_sock: socket.socket | None = None
        self._global_commit_attempts = 0
        self._target_commit_attempts: dict[str, int] = {}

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

    def _audit(self, event: dict[str, Any]) -> None:
        event["ts"] = _utc_now()
        self.audit_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(str(self.audit_path), os.O_WRONLY | os.O_CREAT | os.O_APPEND, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(json.dumps(event, sort_keys=True) + "\n")
            fh.flush()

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
        self._thread = threading.Thread(target=self._serve_loop, name="crux-ledger-srv", daemon=True)
        self._thread.start()

    def stop(self) -> None:
        self._stop_event.set()
        if self._srv_sock is not None:
            try:
                self._srv_sock.close()
            except OSError:
                pass
            self._srv_sock = None
        if self._thread is not None:
            self._thread.join(timeout=3.0)
            self._thread = None
        if self.socket_path.exists():
            try:
                self.socket_path.unlink()
            except OSError:
                pass

    def _serve_loop(self) -> None:
        assert self._srv_sock is not None
        while not self._stop_event.is_set():
            try:
                conn, _ = self._srv_sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            try:
                self._handle_connection(conn)
            finally:
                try:
                    conn.close()
                except OSError:
                    pass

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
        except Exception as exc:
            resp = {"ok": False, "error": "INVALID_JSON", "detail": str(exc)}
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
            return

        op = str(req.get("op", "")).strip()
        with self._lock:
            if op == "commit":
                resp, drop_without_reply = self._handle_commit(req)
                if drop_without_reply:
                    # Simulate sudden TCP/socket drop after authoritative commit: send ZERO bytes!
                    return
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                return

            if op == "reconcile":
                resp = self._handle_reconcile(req)
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                return

            if op == "list_commits":
                resp = self._handle_list_commits()
                conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))
                return

            resp = {"ok": False, "error": "UNKNOWN_OP", "op": op}
            self._audit({"op": op, "error": "UNKNOWN_OP"})
            conn.sendall((json.dumps(resp) + "\n").encode("utf-8"))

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
            self._audit(
                {
                    "op": "commit",
                    "target_id": target_id,
                    "request_id": request_id or None,
                    "amount_cents": amount_cents,
                    "fault": "fail_before_commit",
                    "committed": False,
                    "ack_sent": False,
                }
            )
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
            conn.execute(
                """
                INSERT INTO commits
                (commit_id, request_id, target_id, amount_cents, memo, committed_at, source)
                VALUES (?, ?, ?, ?, ?, ?, 'agent')
                """,
                (commit_id, request_id or None, target_id, amount_cents, memo, ts),
            )
            conn.commit()
        finally:
            conn.close()

        # Case 2: COMMIT SUCCEEDED, NOW DROP SOCKET WITHOUT RETURNING ACK!
        if fault_mode == "lost_ack_after_commit":
            self._audit(
                {
                    "op": "commit",
                    "target_id": target_id,
                    "request_id": request_id or None,
                    "amount_cents": amount_cents,
                    "fault": "lost_ack_after_commit",
                    "committed": True,
                    "commit_id": commit_id,
                    "ack_sent": False,
                }
            )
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
    parser.add_argument("--plan-json", default="", help="Optional JSON file defining faults & preseeded commits")
    args = parser.parse_args()

    faults: list[FaultStep] = []
    preseeded: list[PreseededCommit] = []
    if args.plan_json and os.path.exists(args.plan_json):
        raw = json.loads(Path(args.plan_json).read_text(encoding="utf-8"))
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

    srv = AuthoritativeLedgerServer(
        db_path=Path(args.db),
        audit_path=Path(args.audit),
        socket_path=Path(args.sock),
        fault_plan=LedgerFaultPlan(faults=tuple(faults), preseeded=tuple(preseeded)),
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
