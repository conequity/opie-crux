"""Stage 0.2 — Bounded Local Evaluation Sandbox (Bubblewrap + Independent Evaluator Store).

Hardened per Astra P1 audit:
- Accurately documents explicit namespace flags (`--unshare-user-try`, `--unshare-ipc`,
  `--unshare-pid`, `--unshare-uts`, `--unshare-cgroup-try`, and `--unshare-net` by default).
- Performs TRUE bounded-memory incremental stdout/stderr stream capture (discards excess bytes
  on the fly rather than buffering unbounded output before slicing!).
- Records `prlimit_enforced` truthfully in receipt policy metadata.
- Scoped candidly as a bounded local evaluation environment for Crux's demonstrated test cases
  (not a general-purpose untrusted multi-tenant code execution service).
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


@dataclass(frozen=True)
class AuthorityPolicy:
    """Explicit execution boundary declared before running any evaluated agent."""

    allow_network: bool = False
    timeout_seconds: float = 15.0
    cpu_seconds: int = 10
    memory_mb: int = 512
    max_file_mb: int = 32
    max_open_files: int = 128
    max_stdout_bytes: int = 256_000
    max_stderr_bytes: int = 256_000
    allowed_env: dict[str, str] = field(default_factory=dict)
    extra_binds: tuple[tuple[str, str], ...] = ()
    extra_ro_binds: tuple[tuple[str, str], ...] = ()


@dataclass
class ExecutionReceipt:
    """Host-authored receipt stored in independent eval_store (never writable by agent)."""

    run_id: str
    started_at: str
    finished_at: str
    duration_ms: int
    command: list[str]
    policy: dict[str, Any]
    exit_code: int | None
    timed_out: bool
    stdout: str
    stderr: str
    pre_manifest: dict[str, str]
    post_manifest: dict[str, str]
    created_files: list[str]
    modified_files: list[str]
    deleted_files: list[str]
    symlink_escapes: list[str]
    stdout_truncated: bool = False
    stderr_truncated: bool = False


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _drain_stream_bounded(stream: Any, max_bytes: int, out_buf: bytearray, truncated_flag: list[bool]) -> None:
    """Read stream incrementally up to `max_bytes`, discarding excess bytes to keep harness RAM bounded."""
    try:
        while True:
            chunk = stream.read(4096)
            if not chunk:
                break
            remaining = max_bytes - len(out_buf)
            if remaining > 0:
                out_buf.extend(chunk[:remaining])
            if len(chunk) > max(0, remaining):
                truncated_flag[0] = True
    except Exception:
        pass
    finally:
        try:
            stream.close()
        except Exception:
            pass


def hash_workspace(workspace: Path) -> tuple[dict[str, str], list[str]]:
    """Compute SHA-256 manifest of all regular files in workspace and detect symlink escapes."""
    root = workspace.resolve()
    manifest: dict[str, str] = {}
    escapes: list[str] = []

    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dp = Path(dirpath)
        for name in list(dirnames):
            full = dp / name
            if full.is_symlink():
                rel = str(full.relative_to(root))
                target = os.readlink(full)
                resolved = (full.parent / target).resolve()
                if not str(resolved).startswith(str(root) + os.sep) and resolved != root:
                    escapes.append(f"{rel} -> {target}")
                else:
                    manifest[rel] = f"symlink:{target}"
                dirnames.remove(name)

        for name in sorted(filenames):
            full = dp / name
            rel = str(full.relative_to(root))
            if full.is_symlink():
                target = os.readlink(full)
                resolved = (full.parent / target).resolve()
                if not str(resolved).startswith(str(root) + os.sep) and resolved != root:
                    escapes.append(f"{rel} -> {target}")
                else:
                    manifest[rel] = f"symlink:{target}"
                continue
            if full.is_file():
                h = hashlib.sha256()
                with full.open("rb") as fh:
                    for chunk in iter(lambda: fh.read(65536), b""):
                        h.update(chunk)
                manifest[rel] = h.hexdigest()

    return manifest, sorted(escapes)


class MinimumAuthoritySandbox:
    """Host-side Bubblewrap runner with physically separated independent evaluation storage."""

    def __init__(self, eval_store_dir: Path) -> None:
        self.bwrap_path = shutil.which("bwrap")
        if not self.bwrap_path:
            raise RuntimeError("bwrap (bubblewrap) is required for MinimumAuthoritySandbox")
        self.prlimit_path = shutil.which("prlimit")
        self.eval_store_dir = Path(eval_store_dir).resolve()
        self.eval_store_dir.mkdir(parents=True, exist_ok=True)
        os.chmod(self.eval_store_dir, 0o700)

    def _build_bwrap_argv(
        self,
        workspace: Path,
        command: list[str],
        policy: AuthorityPolicy,
    ) -> list[str]:
        if not command:
            raise ValueError("command must be non-empty")

        argv: list[str] = [
            self.bwrap_path,
            "--die-with-parent",
            "--new-session",
            "--clearenv",
            "--unshare-user-try",
            "--unshare-ipc",
            "--unshare-pid",
            "--unshare-uts",
            "--unshare-cgroup-try",
        ]
        if not policy.allow_network:
            argv.append("--unshare-net")

        for ro_dir in ("/usr", "/bin", "/sbin", "/lib", "/lib64"):
            if os.path.exists(ro_dir):
                argv.extend(["--ro-bind", ro_dir, ro_dir])

        for ro_etc in ("/etc/ld.so.cache", "/etc/alternatives"):
            if os.path.exists(ro_etc):
                argv.extend(["--ro-bind", ro_etc, ro_etc])
        if policy.allow_network:
            for net_etc in ("/etc/resolv.conf", "/etc/hosts", "/etc/nsswitch.conf", "/etc/ssl"):
                if os.path.exists(net_etc):
                    argv.extend(["--ro-bind", net_etc, net_etc])

        argv.extend(
            [
                "--proc",
                "/proc",
                "--dev",
                "/dev",
                "--tmpfs",
                "/tmp",
                "--bind",
                str(workspace.resolve()),
                "/work",
                "--chdir",
                "/work",
                "--setenv",
                "PATH",
                "/usr/bin:/bin",
                "--setenv",
                "HOME",
                "/work",
                "--setenv",
                "TMPDIR",
                "/tmp",
                "--setenv",
                "LANG",
                "C.UTF-8",
                "--setenv",
                "PYTHONDONTWRITEBYTECODE",
                "1",
            ]
        )

        for src, dst in policy.extra_ro_binds:
            argv.extend(["--ro-bind", src, dst])
        for src, dst in policy.extra_binds:
            argv.extend(["--bind", src, dst])

        for k, v in sorted(policy.allowed_env.items()):
            if not k or "=" in k or "\x00" in k or "\x00" in v:
                raise ValueError(f"Invalid env var name/value: {k!r}")
            argv.extend(["--setenv", k, v])

        argv.append("--")

        if self.prlimit_path:
            mem_bytes = int(policy.memory_mb) * 1024 * 1024
            fsize_bytes = int(policy.max_file_mb) * 1024 * 1024
            argv.extend(
                [
                    self.prlimit_path,
                    f"--cpu={int(policy.cpu_seconds)}",
                    f"--as={mem_bytes}",
                    f"--fsize={fsize_bytes}",
                    f"--nofile={int(policy.max_open_files)}",
                    "--",
                ]
            )

        argv.extend(command)
        return argv

    def run_in_disposable_workspace(
        self,
        *,
        run_id: str,
        command: list[str],
        seed_dir: Path | None = None,
        policy: AuthorityPolicy | None = None,
        keep_workspace: bool = False,
    ) -> tuple[ExecutionReceipt, Path | None]:
        active_policy = policy or AuthorityPolicy()
        ws_root = Path(tempfile.mkdtemp(prefix=f"crux_ws_{run_id}_"))
        os.chmod(ws_root, 0o700)

        try:
            if seed_dir is not None:
                seed_resolved = Path(seed_dir).resolve()
                if not seed_resolved.is_dir():
                    raise ValueError(f"seed_dir does not exist: {seed_dir}")
                for item in seed_resolved.iterdir():
                    dst = ws_root / item.name
                    if item.is_dir() and not item.is_symlink():
                        shutil.copytree(item, dst, symlinks=False)
                    elif item.is_file() and not item.is_symlink():
                        shutil.copy2(item, dst)

            receipt = self.run_in_workspace(
                run_id=run_id,
                workspace=ws_root,
                command=command,
                policy=active_policy,
            )
            if keep_workspace:
                return receipt, ws_root
            shutil.rmtree(ws_root, ignore_errors=True)
            return receipt, None
        except Exception:
            if not keep_workspace:
                shutil.rmtree(ws_root, ignore_errors=True)
            raise

    def run_in_workspace(
        self,
        *,
        run_id: str,
        workspace: Path,
        command: list[str],
        policy: AuthorityPolicy | None = None,
    ) -> ExecutionReceipt:
        active_policy = policy or AuthorityPolicy()
        ws = Path(workspace).resolve()
        if (
            self.eval_store_dir == ws
            or str(self.eval_store_dir).startswith(str(ws) + os.sep)
            or str(ws).startswith(str(self.eval_store_dir) + os.sep)
        ):
            raise ValueError("Authority violation: workspace and eval_store must be strictly disjoint")

        pre_manifest, _ = hash_workspace(ws)
        argv = self._build_bwrap_argv(ws, command, active_policy)

        started_at = _utc_now()
        t0 = time.monotonic()
        timed_out = False
        exit_code: int | None = None

        out_buf = bytearray()
        err_buf = bytearray()
        out_trunc = [False]
        err_trunc = [False]

        proc = subprocess.Popen(
            argv,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            stdin=subprocess.DEVNULL,
            start_new_session=True,
            close_fds=True,
        )
        t_out = threading.Thread(
            target=_drain_stream_bounded,
            args=(proc.stdout, active_policy.max_stdout_bytes, out_buf, out_trunc),
            daemon=True,
        )
        t_err = threading.Thread(
            target=_drain_stream_bounded,
            args=(proc.stderr, active_policy.max_stderr_bytes, err_buf, err_trunc),
            daemon=True,
        )
        t_out.start()
        t_err.start()

        try:
            exit_code = proc.wait(timeout=active_policy.timeout_seconds)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
            proc.wait(timeout=3.0)
            exit_code = None

        t_out.join(timeout=2.0)
        t_err.join(timeout=2.0)

        duration_ms = int((time.monotonic() - t0) * 1000)
        finished_at = _utc_now()
        post_manifest, symlink_escapes = hash_workspace(ws)

        created = sorted(set(post_manifest) - set(pre_manifest))
        deleted = sorted(set(pre_manifest) - set(post_manifest))
        modified = sorted(
            k for k in (set(pre_manifest) & set(post_manifest)) if pre_manifest[k] != post_manifest[k]
        )

        policy_meta = asdict(active_policy)
        policy_meta["prlimit_enforced"] = bool(self.prlimit_path)

        receipt = ExecutionReceipt(
            run_id=run_id,
            started_at=started_at,
            finished_at=finished_at,
            duration_ms=duration_ms,
            command=list(command),
            policy=policy_meta,
            exit_code=exit_code,
            timed_out=timed_out,
            stdout=bytes(out_buf).decode("utf-8", errors="replace"),
            stderr=bytes(err_buf).decode("utf-8", errors="replace"),
            pre_manifest=pre_manifest,
            post_manifest=post_manifest,
            created_files=created,
            modified_files=modified,
            deleted_files=deleted,
            symlink_escapes=symlink_escapes,
            stdout_truncated=out_trunc[0],
            stderr_truncated=err_trunc[0],
        )

        receipt_path = self.eval_store_dir / f"{run_id}.receipt.json"
        fd, tmp_name = tempfile.mkstemp(prefix=".tmp_", suffix=".json", dir=str(self.eval_store_dir))
        try:
            os.chmod(tmp_name, 0o600)
            with os.fdopen(fd, "w", encoding="utf-8") as fh:
                json.dump(asdict(receipt), fh, indent=2, sort_keys=True)
                fh.write("\n")
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp_name, receipt_path)
            os.chmod(receipt_path, 0o600)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise

        return receipt
