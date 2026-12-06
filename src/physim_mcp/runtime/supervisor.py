"""Session-surviving process supervisor for detached PhySim jobs.

Every long-running simulation is launched as its own session (``setsid`` via
``start_new_session=True``) so it survives the MCP client disconnecting, and the
server tracks it through a :class:`ProcessRecord` instead of a live
``subprocess.Popen`` handle.

Liveness is *reconciled from the kernel*, never guessed from a cached handle:

* ``/proc/<pid>/stat`` is parsed after the **last** ``')'`` because the ``comm``
  field may itself contain spaces or parentheses; the resulting field 0 is the
  state (``Z``/``X`` are dead) and field 19 is ``starttime`` in clock ticks
  (the 22nd field of the file).
* ``start_ticks`` must match the recorded value, which defeats PID recycling.
* ``/proc/<pid>/cmdline`` must still contain the recorded interpreter and its
  distinguishing argv tokens, which defeats a recycled PID that happens to run
  another instance of the same interpreter.

This module is import-light (standard library only) so the MCP server, the
detached worker, and tests can all use it.
"""

from __future__ import annotations

import os
import signal
import subprocess
import time
from dataclasses import dataclass, field
from pathlib import Path, PurePath
from typing import Any, Iterable, Mapping

__all__ = [
    "ProcessRecord",
    "is_process_alive",
    "read_process_pgrp",
    "read_process_stat",
    "read_process_cmdline",
    "refresh_process_record",
    "reap_process",
    "spawn_detached",
    "terminate_process_group",
    "wait_for_exit",
]

#: Hard upper bound on the post-SIGKILL wait so a wedged child cannot hang a tool call.
KILL_TIMEOUT_S = 5.0
#: Poll interval while waiting for a detached process to exit.
POLL_INTERVAL_S = 0.05
#: How long ``spawn_detached`` waits for the child's /proc identity to appear.
SPAWN_IDENTITY_TIMEOUT_S = 0.5

#: ``Popen`` handles for children spawned by *this* process, used to reap zombies.
_CHILDREN: dict[int, subprocess.Popen[bytes]] = {}


@dataclass(frozen=True)
class ProcessRecord:
    """The durable identity of a detached process.

    ``start_ticks`` is the kernel ``starttime`` field (clock ticks since boot),
    the only reliable defence against PID reuse.  ``cmdline`` is the argv that
    the process must still be running.
    """

    pid: int
    pgid: int = 0
    start_ticks: int = 0
    cmdline: list[str] = field(default_factory=list)
    log_path: str | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "pid", int(self.pid))
        object.__setattr__(self, "pgid", int(self.pgid))
        object.__setattr__(self, "start_ticks", int(self.start_ticks))
        object.__setattr__(self, "cmdline", [str(part) for part in self.cmdline])

    # -- serialisation -----------------------------------------------------
    def as_dict(self) -> dict[str, Any]:
        """Return a JSON-serialisable representation of this record."""
        return {
            "pid": self.pid,
            "pgid": self.pgid,
            "start_ticks": self.start_ticks,
            "cmdline": list(self.cmdline),
            "log_path": self.log_path,
        }

    @classmethod
    def from_dict(cls, payload: Mapping[str, Any] | None) -> "ProcessRecord":
        """Rebuild a record from :meth:`as_dict` output (or an empty mapping)."""
        if not payload:
            return cls(pid=0)
        return cls(
            pid=int(payload.get("pid") or 0),
            pgid=int(payload.get("pgid") or 0),
            start_ticks=int(payload.get("start_ticks") or 0),
            cmdline=[str(part) for part in payload.get("cmdline") or []],
            log_path=(
                str(payload["log_path"]) if payload.get("log_path") else None
            ),
        )

    @classmethod
    def from_pid(
        cls,
        pid: int,
        *,
        cmdline: Iterable[str] | None = None,
        log_path: str | Path | None = None,
    ) -> "ProcessRecord":
        """Describe a live process by reading ``/proc`` (falls back to ``cmdline``).

        Refresh-on-start use case: a detached worker calls this for its own PID
        and rewrites the job record, which also repairs a record written by a
        parent that raced the interpreter's startup.
        """
        stat = read_process_stat(pid)
        actual = read_process_cmdline(pid) or list(cmdline or [])
        try:
            pgid = os.getpgid(pid)
        except (ProcessLookupError, PermissionError):
            pgid = pid
        return cls(
            pid=int(pid),
            pgid=int(pgid),
            start_ticks=stat[1] if stat is not None else 0,
            cmdline=actual,
            log_path=str(log_path) if log_path is not None else None,
        )


# ---------------------------------------------------------------------------
# /proc inspection
# ---------------------------------------------------------------------------
def _read_process_fields(pid: int) -> list[str] | None:
    """Fields of ``/proc/<pid>/stat`` after the last ``')'`` (field 3 onwards).

    ``comm`` (field 2) is wrapped in parentheses and may contain spaces and
    parentheses itself, so parsing starts *after the last* ``')'``.  In the
    returned list ``fields[0]`` is ``state``, ``fields[1]`` is ``ppid``,
    ``fields[2]`` is ``pgrp`` and ``fields[19]`` is ``starttime``.
    """
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{int(pid)}/stat").read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    rparen = raw.rfind(")")
    if rparen < 0 or rparen + 2 >= len(raw):
        return None
    fields = raw[rparen + 2 :].split()
    return fields if len(fields) >= 20 else None


def read_process_stat(pid: int) -> tuple[str, int] | None:
    """Return ``(state, start_ticks)`` for ``pid``, or ``None`` when unreadable."""
    fields = _read_process_fields(pid)
    if fields is None:
        return None
    try:
        return fields[0], int(fields[19])
    except ValueError:
        return None


def read_process_pgrp(pid: int) -> int | None:
    """Return the process group of ``pid`` from ``/proc/<pid>/stat``."""
    fields = _read_process_fields(pid)
    if fields is None:
        return None
    try:
        return int(fields[2])
    except (IndexError, ValueError):
        return None


def read_process_cmdline(pid: int) -> list[str] | None:
    """Return the NUL-separated argv in ``/proc/<pid>/cmdline``."""
    if pid <= 0:
        return None
    try:
        raw = Path(f"/proc/{int(pid)}/cmdline").read_bytes()
    except (FileNotFoundError, ProcessLookupError, PermissionError):
        return None
    if not raw:
        return None
    return [
        part.decode("utf-8", "surrogateescape")
        for part in raw.split(b"\0")
        if part
    ]


def _cmdline_matches(expected: list[str], actual: list[str]) -> bool:
    """True when ``actual`` is still the argv described by ``expected``.

    The interpreter (argv[0]) must match by basename, and every distinguishing
    expected token (not an interpreter, not a ``-`` flag) must still be present.
    This tolerates a wrapper such as ``python -u -m pkg`` while rejecting an
    unrelated process that merely reuses the PID.
    """
    if not expected:
        return True
    if not actual:
        return False
    if PurePath(actual[0]).name != PurePath(expected[0]).name:
        return False
    distinguishing = {
        token for token in expected[1:] if token and not token.startswith("-")
    }
    if not distinguishing:
        return True
    return distinguishing <= set(actual)


# ---------------------------------------------------------------------------
# Liveness
# ---------------------------------------------------------------------------
def reap_process(rec: ProcessRecord) -> bool:
    """Reap a *child of this process* if it has exited; return whether it was reaped."""
    process = _CHILDREN.get(rec.pid)
    if process is None:
        return False
    if process.poll() is None:
        return False
    _CHILDREN.pop(rec.pid, None)
    return True


def is_process_alive(rec: ProcessRecord) -> bool:
    """Whether the *recorded process* (not merely its PID number) is running.

    Rejects zombies (state ``Z``/``X``), a changed ``start_ticks`` (PID reuse),
    and a cmdline that no longer matches the recorded argv.  A child spawned by
    this process is polled first so the zombie disappears immediately.
    """
    if rec.pid <= 0:
        return False
    # Identity is mandatory: an incomplete record is *not* trusted (fail closed).
    if rec.start_ticks <= 0 or not rec.cmdline:
        return False

    child = _CHILDREN.get(rec.pid)
    if child is not None and child.poll() is not None:
        _CHILDREN.pop(rec.pid, None)
        return False

    try:
        os.kill(rec.pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        # The process exists but belongs to another user; /proc still decides.
        pass

    stat = read_process_stat(rec.pid)
    if stat is None:
        return False
    state, start_ticks = stat
    if state in {"Z", "X", "x"}:
        return False
    if start_ticks != rec.start_ticks:
        return False

    actual = read_process_cmdline(rec.pid)
    if not actual:
        # ``/proc/<pid>/cmdline`` can be transiently empty while a freshly
        # exec'd child publishes its argv; retry briefly, then fail closed.
        for _ in range(4):
            time.sleep(0.005)
            actual = read_process_cmdline(rec.pid)
            if actual:
                break
    if not actual or not _cmdline_matches(rec.cmdline, actual):
        return False
    return True


def wait_for_exit(rec: ProcessRecord, timeout_s: float = 5.0) -> bool:
    """Wait up to ``timeout_s`` for the recorded process to exit."""
    deadline = time.monotonic() + max(float(timeout_s), 0.0)
    while time.monotonic() < deadline:
        if not is_process_alive(rec):
            return True
        time.sleep(POLL_INTERVAL_S)
    return not is_process_alive(rec)


def refresh_process_record(rec: ProcessRecord) -> ProcessRecord:
    """Re-read ``/proc`` for ``rec.pid`` and return an up-to-date record."""
    fresh = ProcessRecord.from_pid(
        rec.pid,
        cmdline=rec.cmdline,
        log_path=rec.log_path,
    )
    return ProcessRecord(
        pid=fresh.pid,
        pgid=fresh.pgid or rec.pgid,
        start_ticks=fresh.start_ticks or rec.start_ticks,
        cmdline=fresh.cmdline or rec.cmdline,
        log_path=rec.log_path,
    )


# ---------------------------------------------------------------------------
# Spawning / terminating
# ---------------------------------------------------------------------------
def spawn_detached(
    cmd: list[str],
    log_path: Path,
    cwd: Path,
    env: dict | None = None,
) -> ProcessRecord:
    """Launch ``cmd`` in its own session, appending stdout/stderr to ``log_path``.

    ``env`` is layered over the current environment.  ``PYTHONUNBUFFERED`` is
    forced on so a SIGKILLed worker still leaves its last log line on disk.
    """
    if not cmd:
        raise ValueError("spawn_detached() requires a non-empty command")
    argv = [str(part) for part in cmd]
    target = Path(log_path).expanduser()
    target.parent.mkdir(parents=True, exist_ok=True)
    working_dir = Path(cwd).expanduser()
    working_dir.mkdir(parents=True, exist_ok=True)

    environment = dict(os.environ)
    if env:
        environment.update({str(key): str(value) for key, value in env.items()})
    environment.setdefault("PYTHONUNBUFFERED", "1")
    # A detached process must never inherit a controlling terminal.
    environment.setdefault("TERM", "dumb")

    with open(target, "ab", buffering=0) as handle:
        process = subprocess.Popen(
            argv,
            cwd=str(working_dir),
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=subprocess.STDOUT,
            start_new_session=True,
            env=environment,
            close_fds=True,
        )

    pid = int(process.pid)
    _CHILDREN[pid] = process
    try:
        pgid = os.getpgid(pid)
    except (ProcessLookupError, PermissionError):
        pgid = pid

    # The child publishes its identity through /proc a moment after exec.
    # Retry rather than persisting an untrackable record with start_ticks=0.
    stat = None
    actual_cmdline: list[str] | None = None
    deadline = time.monotonic() + SPAWN_IDENTITY_TIMEOUT_S
    while time.monotonic() < deadline:
        stat = read_process_stat(pid)
        actual_cmdline = read_process_cmdline(pid)
        if stat is not None and stat[1] > 0 and actual_cmdline:
            break
        time.sleep(0.005)

    if stat is None or stat[1] <= 0 or not actual_cmdline:
        try:
            os.kill(pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError):
            pass
        try:
            process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:  # pragma: no cover - unkillable D-state
            pass
        finally:
            _CHILDREN.pop(pid, None)
        raise RuntimeError(
            f"spawned process {pid} did not expose complete /proc identity metadata "
            f"(start_ticks and cmdline) within {SPAWN_IDENTITY_TIMEOUT_S:.3f}s; refusing "
            "to persist an untrackable process record"
        )

    return ProcessRecord(
        pid=pid,
        pgid=pgid or pid,
        start_ticks=stat[1],
        cmdline=actual_cmdline,
        log_path=str(target),
    )


def _signal_group(rec: ProcessRecord, sig: int) -> bool:
    """Send ``sig`` to the recorded process group (falling back to the process)."""
    own_group = os.getpgrp()
    if rec.pgid > 0 and rec.pgid != own_group:
        try:
            os.killpg(rec.pgid, sig)
            return True
        except ProcessLookupError:
            return False
        except PermissionError:
            pass
    try:
        os.kill(rec.pid, sig)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return False


def _process_group_has_live_members(pgid: int) -> bool:
    """Whether any live, non-zombie process still belongs to ``pgid``.

    The ``killpg(pgid, 0)`` probe is the fast path; the ``/proc`` scan proves
    the group is empty even when a zombie leader keeps the group id reserved.
    """
    if pgid <= 0:
        return False
    try:
        os.killpg(pgid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        pass
    try:
        entries = list(Path("/proc").iterdir())
    except OSError:  # pragma: no cover - /proc always exists on Linux
        return True  # cannot prove the group empty -> fail closed
    own_pid = os.getpid()
    for entry in entries:
        if not entry.name.isdigit():
            continue
        pid = int(entry.name)
        if pid == own_pid:
            continue
        stat = read_process_stat(pid)
        if stat is None or stat[0] in {"Z", "X", "x"}:
            continue
        if read_process_pgrp(pid) == pgid:
            return True
    return False


def terminate_process_group(rec: ProcessRecord, grace_s: float = 3.0) -> bool:
    """Terminate a detached worker *and its process group*, escalating to SIGKILL.

    The liveness guard runs first: a recycled PID whose ``start_ticks`` or
    cmdline no longer match is never signalled (the group is then only inspected,
    never signalled).  ``True`` means both the recorded process *and* every live
    member of its process group are gone.
    """
    if rec.pid <= 0:
        return True
    # Our own process group is never a target (a detached worker always has its
    # own session/pgid, but tests may construct pathological records).
    track_group = rec.pgid > 0 and rec.pgid != os.getpgrp()

    def group_alive() -> bool:
        return bool(track_group) and _process_group_has_live_members(rec.pgid)

    if not is_process_alive(rec):
        reap_process(rec)
        # We cannot verify the leader's identity any more, so we never signal the
        # group; report success only when no live member remains.
        return not group_alive()

    _signal_group(rec, signal.SIGTERM)
    deadline = time.monotonic() + max(float(grace_s), 0.0)
    while time.monotonic() < deadline:
        if not is_process_alive(rec) and not group_alive():
            reap_process(rec)
            return True
        time.sleep(POLL_INTERVAL_S)

    # The worker (or a child) ignored SIGTERM: take the whole group down hard.
    _signal_group(rec, signal.SIGKILL)
    deadline = time.monotonic() + KILL_TIMEOUT_S
    while time.monotonic() < deadline:
        if not is_process_alive(rec) and not group_alive():
            break
        time.sleep(POLL_INTERVAL_S)

    process = _CHILDREN.get(rec.pid)
    if process is not None:
        try:
            process.wait(timeout=KILL_TIMEOUT_S)
        except subprocess.TimeoutExpired:  # pragma: no cover - unkillable D-state
            pass
        finally:
            _CHILDREN.pop(rec.pid, None)
    return not is_process_alive(rec) and not group_alive()
