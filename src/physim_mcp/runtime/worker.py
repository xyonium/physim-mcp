"""Detached job worker and the job lifecycle API used by the MCP server.

``python -m physim_mcp.runtime.worker --job-file <path>`` executes exactly the
job recorded in ``.runtime/jobs/<job_id>.json``: a single frozen ``RunPlan`` or
a whole :class:`~physim_mcp.solver.sweep.SweepRunner` sweep.  The job record is
updated atomically (heartbeats, progress, terminal status), and the run's own
``runs/<run_id>/manifest.json`` is the crash-safe status record for the viewer.

Import discipline: this module must never import ``physim_mcp.server`` or
``fastmcp`` (the worker reports its own ``sys.modules`` audit into the job file),
and the heavy DOLFINx/Gmsh stack is imported lazily, only while a job executes.
That keeps ``submit_sim_job`` / ``get_job_status`` / ``cancel_job`` cheap for the
MCP server.

The project stage advances to :attr:`WorkflowStage.SOLVED` **only** for a job
that finishes ``COMPLETED``.  ``FAILED``, ``PARTIAL`` and ``CANCELLED`` jobs
remove themselves from ``active_jobs`` and record their outcome in project
metadata without ever advancing the workflow.
"""

from __future__ import annotations

import argparse
import fcntl
import json
import os
import signal
import sys
import threading
import time
import traceback
from contextlib import contextmanager
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping
from uuid import uuid4

from physim_mcp.config import get_config
from physim_mcp.runtime.supervisor import (
    ProcessRecord,
    is_process_alive,
    refresh_process_record,
    spawn_detached,
    terminate_process_group,
)
from physim_mcp.schemas.artifacts import (
    GeometryArtifact,
    MeshArtifact,
    ProgressEvent,
    ProjectRecord,
    RunManifest,
    RunPlan,
    RunStatus,
    SimulationResult,
    WorkflowStage,
    utcnow,
)
from physim_mcp.schemas.spec import ProjectSpec, SweepEnvelopeSpec
from physim_mcp.store.workspace import (
    ConflictError,
    ProjectNotFoundError,
    WorkspaceStore,
    read_json,
    write_json_atomic,
)

__all__ = [
    "JOB_SCHEMA_VERSION",
    "JobNotFoundError",
    "JobError",
    "cancel_job",
    "get_job_status",
    "job_file_path",
    "main",
    "submit_sim_job",
]

JOB_SCHEMA_VERSION = 1
LOG_TAIL_LINES = 40
TERMINAL_STATUSES = frozenset(
    {
        RunStatus.COMPLETED.value,
        RunStatus.PARTIAL.value,
        RunStatus.FAILED.value,
        RunStatus.CANCELLED.value,
    }
)
#: A submitted job that never registers its worker within this window is failed.
STARTUP_GRACE_S = 15.0
#: ``active_jobs`` / project CAS retry budget when submit and worker race.
PROJECT_CAS_ATTEMPTS = 10


class JobError(RuntimeError):
    """Base class for job-record failures."""


class JobNotFoundError(JobError):
    """No ``.runtime/jobs/<job_id>.json`` exists for ``job_id``."""


# ---------------------------------------------------------------------------
# Paths / record IO
# ---------------------------------------------------------------------------
def _workspace_root(explicit: str | Path | None = None) -> Path:
    if explicit is not None:
        return Path(explicit).expanduser().resolve()
    return Path(get_config().workspace_root).expanduser().resolve()


def _runtime_dir(workspace_root: Path) -> Path:
    return workspace_root / ".runtime"


def _jobs_dir(workspace_root: Path) -> Path:
    return _runtime_dir(workspace_root) / "jobs"


def job_file_path(workspace_root: str | Path, job_id: str) -> Path:
    """Return ``<workspace>/.runtime/jobs/<job_id>.json`` after validating the id."""
    _validate_job_id(job_id)
    return _jobs_dir(_workspace_root(workspace_root)) / f"{job_id}.json"


def _validate_job_id(job_id: str) -> str:
    if not isinstance(job_id, str) or not job_id.strip():
        raise ValueError("job_id must be a non-empty string")
    job_id = job_id.strip()
    allowed = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789._-")
    if len(job_id) > 128 or job_id[0] in ".-" or any(char not in allowed for char in job_id):
        raise ValueError(
            f"invalid job id {job_id!r}: expected 1-128 letters, digits, '.', '_' or '-' "
            "with a non-punctuation first character"
        )
    return job_id


@contextmanager
def _job_lock(workspace_root: Path, job_id: str):
    """Exclusive advisory lock serialising job/run-status mutations."""
    directory = _jobs_dir(workspace_root)
    directory.mkdir(parents=True, exist_ok=True)
    descriptor = os.open(str(directory / f"{job_id}.lock"), os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(descriptor, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(descriptor, fcntl.LOCK_UN)
        finally:
            os.close(descriptor)


def _load_job(workspace_root: Path, job_id: str) -> dict[str, Any]:
    path = job_file_path(workspace_root, job_id)
    try:
        return read_json(path)
    except FileNotFoundError:
        raise JobNotFoundError(f"job {job_id!r} not found at {path}") from None


def _write_job(workspace_root: Path, job: Mapping[str, Any]) -> dict[str, Any]:
    """Persist ``job`` (callers already hold :func:`_job_lock`)."""
    payload = dict(job)
    payload["updated_at"] = utcnow().isoformat()
    write_json_atomic(job_file_path(workspace_root, str(payload["job_id"])), payload)
    return payload


def _now_iso() -> str:
    return utcnow().isoformat()


def _status(job: Mapping[str, Any]) -> str:
    return str(job.get("status") or RunStatus.RUNNING.value)


def _run_dir(job: Mapping[str, Any]) -> Path:
    raw = job.get("run_dir")
    if raw:
        return Path(str(raw))
    return Path(str(job.get("project_dir") or ".")) / "runs" / str(job.get("run_id") or "run")


def _tail(path: str | Path | None, lines: int = LOG_TAIL_LINES) -> str | None:
    if not path:
        return None
    target = Path(path)
    try:
        text = target.read_text(encoding="utf-8", errors="replace")
    except (FileNotFoundError, OSError):
        return None
    return "\n".join(text.splitlines()[-max(int(lines), 1) :])


def _job_log_tail(job: Mapping[str, Any]) -> str | None:
    """Last 40 lines of the run log (job record path, then ``runs/<run_id>``)."""
    tail = _tail(job.get("log_path"))
    if tail is None:
        tail = _tail(_run_dir(job) / "log.txt")
    return tail


def _job_age_seconds(job: Mapping[str, Any]) -> float | None:
    for key in ("updated_at", "created_at"):
        raw = job.get(key)
        if not raw:
            continue
        try:
            stamp = datetime.fromisoformat(str(raw))
        except ValueError:
            continue
        if stamp.tzinfo is None:
            stamp = stamp.replace(tzinfo=timezone.utc)
        return (utcnow() - stamp).total_seconds()
    return None


# ---------------------------------------------------------------------------
# Manifest helpers
# ---------------------------------------------------------------------------
def _manifest_for(job: Mapping[str, Any]) -> RunManifest:
    path = _run_dir(job) / "manifest.json"
    if path.is_file():
        try:
            return RunManifest.model_validate_json(path.read_text(encoding="utf-8"))
        except Exception:  # pragma: no cover - a corrupt manifest is replaced
            pass
    run_dir = _run_dir(job)
    return RunManifest(
        run_id=str(job.get("run_id") or ""),
        project_id=str(job.get("project_id") or ""),
        job_id=str(job.get("job_id") or "") or None,
        status=RunStatus.RUNNING,
        run_dir=run_dir,
        log_path=run_dir / "log.txt",
        metrics_path=run_dir / "metrics.json",
        spec_hash=str(job.get("spec_hash") or ""),
        mesh_hash=str(job.get("mesh_hash") or ""),
        progress=float(job.get("progress") or 0.0),
        completed_points=int(job.get("completed_points") or 0),
        total_points=int(job.get("total_points") or 0),
    )


def _write_manifest(manifest: RunManifest) -> Path:
    assert manifest.run_dir is not None
    path = Path(manifest.run_dir) / "manifest.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    write_json_atomic(path, manifest)
    return path


def _mark_run_terminal(
    job: Mapping[str, Any],
    status: RunStatus,
    *,
    error: str | None,
    log_tail: str | None,
    module_audit: Mapping[str, bool] | None = None,
) -> RunStatus:
    """Write a terminal manifest unless one is already terminal.

    Returns the status that actually won (the first terminal status written for
    this run), so a finished run is never downgraded by a late cancellation.
    """
    manifest = _manifest_for(job)
    existing = manifest.status
    if existing in {RunStatus.COMPLETED, RunStatus.PARTIAL, RunStatus.FAILED, RunStatus.CANCELLED}:
        return existing
    manifest.status = status
    manifest.error = error
    manifest.log_tail = log_tail
    manifest.finished_at = utcnow()
    manifest.progress = 1.0 if status == RunStatus.COMPLETED else manifest.progress
    if module_audit is not None:
        diagnostics = dict(manifest.diagnostics or {})
        diagnostics["module_audit"] = dict(module_audit)
        manifest.diagnostics = diagnostics
    _write_manifest(manifest)
    return status


def _augment_manifest(
    job: Mapping[str, Any],
    *,
    module_audit: Mapping[str, bool],
    result: SimulationResult | None,
) -> None:
    """Attach the worker's import audit / result summary to an existing manifest."""
    path = _run_dir(job) / "manifest.json"
    if not path.is_file():
        _mark_manifest_from_result(job, module_audit=module_audit, result=result)
        return
    manifest = _manifest_for(job)
    diagnostics = dict(manifest.diagnostics or {})
    diagnostics["module_audit"] = dict(module_audit)
    manifest.diagnostics = diagnostics
    if result is not None:
        manifest.kpis = dict(result.kpis or {})
        manifest.metrics = dict(result.metrics or {})
        manifest.completed_points = int(getattr(result, "completed_points", manifest.completed_points))
        manifest.total_points = int(getattr(result, "total_points", manifest.total_points))
        if result.error:
            manifest.error = result.error
        extras = {
            "sweep_table": getattr(result, "sweep_table", None),
            "sensitivities": getattr(result, "sensitivities", None),
            "sensitivity_ranking": getattr(result, "sensitivity_ranking", None),
            "pareto_frontier": getattr(result, "pareto_frontier", None),
            "pareto_objectives": getattr(result, "pareto_objectives", None),
        }
        for name, value in extras.items():
            if value:
                setattr(manifest, name, value)
    _write_manifest(manifest)


def _mark_manifest_from_result(
    job: Mapping[str, Any],
    *,
    module_audit: Mapping[str, bool],
    result: SimulationResult | None,
) -> None:
    manifest = _manifest_for(job)
    manifest.diagnostics = {**(manifest.diagnostics or {}), "module_audit": dict(module_audit)}
    if result is not None:
        manifest.status = result.status
        manifest.finished_at = utcnow()
        manifest.kpis = dict(result.kpis or {})
        manifest.metrics = dict(result.metrics or {})
        manifest.completed_points = int(getattr(result, "completed_points", 0))
        manifest.total_points = int(getattr(result, "total_points", 0))
        manifest.error = result.error
    _write_manifest(manifest)


# ---------------------------------------------------------------------------
# Project bookkeeping
# ---------------------------------------------------------------------------
def _mutate_project(
    workspace_root: Path,
    project_id: str,
    mutate,
    *,
    attempts: int = PROJECT_CAS_ATTEMPTS,
) -> ProjectRecord | None:
    """Compare-and-swap ``project.json`` under contention; ``None`` when absent."""
    store = WorkspaceStore(workspace_root)
    for attempt in range(max(int(attempts), 1)):
        try:
            record = store.get_project(project_id)
        except ProjectNotFoundError:
            return None
        if mutate(record) is False:
            return record
        try:
            return store.save_project(record, record.revision)
        except ConflictError:
            time.sleep(min(0.01 * (attempt + 1), 0.1))
    return None


def _detach_job_from_project(workspace_root: Path, project_id: str, job_id: str) -> ProjectRecord | None:
    def mutate(record: ProjectRecord) -> bool:
        if job_id in record.active_jobs:
            record.active_jobs = [item for item in record.active_jobs if item != job_id]
            return True
        return False

    return _mutate_project(workspace_root, project_id, mutate)


def _run_manifest_hashes(workspace_root: Path, project_id: str, run_id: str) -> dict[str, str]:
    """The ``spec/weak_form/geometry/mesh`` hashes recorded in a run manifest."""
    if not run_id:
        return {}
    path = workspace_root / project_id / "runs" / run_id / "manifest.json"
    if not path.is_file():
        return {}
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(payload, dict):
        return {}
    return {
        name: str(payload.get(name) or "")
        for name in ("spec_hash", "weak_form_hash", "geometry_hash", "mesh_hash")
    }


def _run_is_superseded(
    record: ProjectRecord, recorded: Mapping[str, str]
) -> bool:
    """True when the completed run no longer describes the live project.

    A job launched before the user edited the spec, re-approved a gate or
    rebuilt the geometry/mesh must never move the *edited* project to SOLVED.
    """
    if not (record.gate_a_approved and record.gate_b_approved):
        return True
    current = {
        "spec_hash": str(record.spec_hash or ""),
        "weak_form_hash": str(record.weak_form_hash or ""),
        "geometry_hash": str(record.geometry_hash or ""),
        "mesh_hash": str(record.mesh_hash or ""),
    }
    for name, expected in current.items():
        value = str(recorded.get(name) or "")
        if value and expected and value != expected:
            return True
    return False


def _record_project_outcome(
    workspace_root: Path,
    project_id: str,
    job_id: str,
    run_id: str,
    status: RunStatus,
    *,
    error: str | None = None,
) -> ProjectRecord | None:
    """Persist the job outcome; advance to ``SOLVED`` only for the current run.

    A late completion of an older job still removes itself from ``active_jobs``
    and appends its ``run_id`` to ``run_ids``, but it must not overwrite a newer
    ``last_run_id`` nor claim that the newer (possibly cancelled) run was
    solved.  Only a job whose ``run_id`` is the project's current run — or a
    project that has no run yet — may advance the stage to ``SOLVED``, and only
    while both gates are approved and the run's recorded hashes still match the
    project's current hashes.
    """
    recorded_hashes = _run_manifest_hashes(workspace_root, project_id, run_id)

    def mutate(record: ProjectRecord) -> bool:
        record.active_jobs = [item for item in record.active_jobs if item != job_id]
        if status == RunStatus.COMPLETED:
            if run_id and run_id not in record.run_ids:
                record.run_ids = [*record.run_ids, run_id]
            if run_id and record.last_run_id in {None, "", run_id}:
                record.last_run_id = run_id
                if not _run_is_superseded(record, recorded_hashes):
                    record.stage = WorkflowStage.SOLVED
        metadata = dict(record.metadata or {})
        metadata["last_job_id"] = job_id
        metadata["last_job_status"] = status.value
        if error:
            metadata["last_job_error"] = error
        else:
            metadata.pop("last_job_error", None)
        record.metadata = metadata
        return True

    return _mutate_project(workspace_root, project_id, mutate)


# ---------------------------------------------------------------------------
# Submission
# ---------------------------------------------------------------------------
def submit_sim_job(
    project_id: str,
    *,
    spec: ProjectSpec | Mapping[str, Any],
    sweep: SweepEnvelopeSpec | Mapping[str, Any] | None = None,
    plan: RunPlan | Mapping[str, Any] | None = None,
    geometry: GeometryArtifact | Mapping[str, Any] | None = None,
    mesh: MeshArtifact | Mapping[str, Any] | None = None,
    workspace_root: str | Path | None = None,
    job_id: str | None = None,
    run_id: str | None = None,
    python_executable: str | Path | None = None,
    solver_options: Mapping[str, Any] | None = None,
    env: Mapping[str, str] | None = None,
    kind: str | None = None,
) -> dict[str, Any]:
    """Freeze a job, spawn its detached worker, and return the job record.

    Exactly one of ``plan`` (single run) or ``sweep`` (parameter sweep) is
    required.  Supplying both is an error; an explicit ``plan`` never falls back
    to ``spec.sweep_envelope`` (the job stays a single ``"run"``).  The spec
    envelope is only used when no plan was given and ``kind`` is unset/``"sweep"``.
    The worker is launched with ``start_new_session=True`` and its identity
    (``pid``/``pgid``/``start_ticks``/``cmdline``) is recorded in the job file
    before returning.
    """
    workspace_root = _workspace_root(workspace_root)
    store = WorkspaceStore(workspace_root)
    project_id = str(project_id)
    spec_model = spec if isinstance(spec, ProjectSpec) else ProjectSpec.model_validate(dict(spec))
    try:
        project_dir = store.project_dir(project_id)
        store.get_project(project_id)
    except ProjectNotFoundError:
        raise
    except ValueError as exc:
        raise JobError(f"cannot submit a job for project {project_id!r}: {exc}") from exc

    if plan is not None and sweep is not None:
        raise ValueError("Cannot supply both 'plan' and 'sweep' to submit_sim_job")
    requested_kind = str(kind).strip().lower() if kind is not None else None
    if requested_kind not in {None, "run", "single", "sweep"}:
        raise ValueError(
            f"unknown job kind {kind!r}; expected 'run' (single plan) or 'sweep'"
        )

    plan_model = plan if isinstance(plan, RunPlan) else (RunPlan.model_validate(dict(plan)) if plan else None)
    sweep_model: SweepEnvelopeSpec | None = None
    if plan_model is not None:
        if requested_kind == "sweep":
            raise ValueError("kind='sweep' cannot be combined with an explicit RunPlan")
        job_kind = "run"
    else:
        if requested_kind in {"run", "single"}:
            raise ValueError(f"kind={requested_kind!r} requires an explicit RunPlan")
        if isinstance(sweep, SweepEnvelopeSpec):
            sweep_model = sweep
        elif sweep is not None:
            sweep_model = SweepEnvelopeSpec.model_validate(dict(sweep))
        elif requested_kind in {None, "sweep"}:
            sweep_model = spec_model.sweep_envelope
        if sweep_model is None:
            raise JobError(
                "submit_sim_job needs a RunPlan for a single run or a SweepEnvelopeSpec "
                "for a sweep"
            )
        job_kind = "sweep"

    geometry_model = geometry if isinstance(geometry, GeometryArtifact) else (
        GeometryArtifact.model_validate(dict(geometry)) if geometry else None
    )
    mesh_model = mesh if isinstance(mesh, MeshArtifact) else (
        MeshArtifact.model_validate(dict(mesh)) if mesh else None
    )
    plan_needs_mesh = plan_model is not None and plan_model.mesh_path is None
    if mesh_model is None and (sweep_model is not None or plan_needs_mesh):
        raise JobError(
            "submit_sim_job needs the frozen MeshArtifact for a sweep or a plan without a mesh path"
        )

    resolved_job_id = _validate_job_id(job_id) if job_id else uuid4().hex[:12]
    resolved_run_id = str(run_id or uuid4().hex[:12])
    if plan_model is not None and plan_model.run_dir is not None:
        run_dir = Path(plan_model.run_dir)
        resolved_run_id = str(plan_model.run_id or resolved_run_id)
    else:
        run_dir = project_dir / "runs" / resolved_run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    log_path = run_dir / "log.txt"

    executable = Path(python_executable or get_config().python_executable).expanduser()
    argv = [
        str(executable),
        "-u",
        "-m",
        "physim_mcp.runtime.worker",
        "--job-file",
        str(_jobs_dir(workspace_root) / f"{resolved_job_id}.json"),
    ]
    job: dict[str, Any] = {
        "schema_version": JOB_SCHEMA_VERSION,
        "job_id": resolved_job_id,
        "project_id": project_id,
        "run_id": resolved_run_id,
        "kind": job_kind,
        "status": RunStatus.RUNNING.value,
        "created_at": _now_iso(),
        "updated_at": _now_iso(),
        "started_at": None,
        "finished_at": None,
        "workspace_root": str(workspace_root),
        "project_dir": str(project_dir),
        "run_dir": str(run_dir),
        "log_path": str(log_path),
        "spec": spec_model.model_dump(mode="json"),
        "geometry": geometry_model.model_dump(mode="json") if geometry_model else None,
        "mesh": mesh_model.model_dump(mode="json") if mesh_model else None,
        "plan": plan_model.model_dump(mode="json") if plan_model else None,
        "sweep": sweep_model.model_dump(mode="json") if sweep_model else None,
        "solver_options": dict(solver_options or {}),
        "python_executable": str(executable),
        "worker_command": argv,
        "process": None,
        "progress": 0.0,
        "completed_points": 0,
        "total_points": 1 if plan_model is not None else 0,
        "error": None,
        "log_tail": None,
        "result": None,
        "module_audit": None,
    }
    with _job_lock(workspace_root, resolved_job_id):
        write_json_atomic(_jobs_dir(workspace_root) / f"{resolved_job_id}.json", job)

    # Register the job *before* the worker can start and finish: a fast worker
    # must find (and be able to remove) its own id in active_jobs.
    def register_active(record: ProjectRecord) -> bool:
        if resolved_job_id in record.active_jobs:
            return False
        record.active_jobs = [*record.active_jobs, resolved_job_id]
        return True

    _mutate_project(workspace_root, project_id, register_active)

    try:
        record = spawn_detached(argv, log_path, project_dir, dict(env) if env else None)
    except BaseException as exc:
        with _job_lock(workspace_root, resolved_job_id):
            failed = _load_job(workspace_root, resolved_job_id)
            if _status(failed) not in TERMINAL_STATUSES:
                failed["status"] = RunStatus.FAILED.value
                failed["error"] = f"failed to spawn detached worker: {exc}"
                failed["finished_at"] = _now_iso()
                _write_job(workspace_root, failed)
        try:
            _detach_job_from_project(workspace_root, project_id, resolved_job_id)
        except Exception:  # pragma: no cover - the job failure is authoritative
            pass
        raise JobError(f"failed to spawn detached worker for job {resolved_job_id!r}: {exc}") from exc

    with _job_lock(workspace_root, resolved_job_id):
        job = _load_job(workspace_root, resolved_job_id)
        if not job.get("process"):
            job["process"] = record.as_dict()
        _write_job(workspace_root, job)

    with _job_lock(workspace_root, resolved_job_id):
        return _load_job(workspace_root, resolved_job_id)


# ---------------------------------------------------------------------------
# Status / cancellation
# ---------------------------------------------------------------------------
def get_job_status(workspace_root: str | Path, job_id: str) -> dict[str, Any]:
    """Read a job, reconciling a ``RUNNING`` record whose process has died.

    A dead worker is transitioned to ``FAILED`` with the last 40 lines of
    ``runs/<run_id>/log.txt`` attached, so a status poll can never hang forever.
    """
    workspace_root = _workspace_root(workspace_root)
    job_id = _validate_job_id(job_id)
    terminal_reconciled: dict[str, Any] | None = None
    with _job_lock(workspace_root, job_id):
        job = _load_job(workspace_root, job_id)
        if _status(job) in TERMINAL_STATUSES:
            return job
        record = ProcessRecord.from_dict(job.get("process"))
        if record.pid <= 0:
            age = _job_age_seconds(job)
            if age is None or age <= STARTUP_GRACE_S:
                return job
            tail = _job_log_tail(job)
            job["status"] = RunStatus.FAILED.value
            job["error"] = (
                f"worker never registered a process within {STARTUP_GRACE_S:.0f}s "
                f"of submission (job file: {job_file_path(workspace_root, job_id)})"
            )
            job["log_tail"] = tail
            job["finished_at"] = _now_iso()
            terminal_reconciled = _write_job(workspace_root, job)
            _mark_run_terminal(
                terminal_reconciled,
                RunStatus.FAILED,
                error=str(terminal_reconciled["error"]),
                log_tail=tail,
            )
        elif not is_process_alive(record):
            tail = _job_log_tail(job)
            job["status"] = RunStatus.FAILED.value
            job["error"] = (
                f"worker process {record.pid} exited before reporting a terminal status"
            )
            job["log_tail"] = tail
            job["finished_at"] = _now_iso()
            terminal_reconciled = _write_job(workspace_root, job)
            _mark_run_terminal(
                terminal_reconciled,
                RunStatus.FAILED,
                error=str(terminal_reconciled["error"]),
                log_tail=tail,
            )

    if terminal_reconciled is not None:
        try:
            _detach_job_from_project(
                workspace_root,
                str(terminal_reconciled.get("project_id") or ""),
                job_id,
            )
        except Exception:  # pragma: no cover - reconciliation is best effort
            pass
        return terminal_reconciled
    return _load_job(workspace_root, job_id)


def cancel_job(workspace_root: str | Path, job_id: str) -> dict[str, Any]:
    """Terminate a job's process group and record ``CANCELLED``.

    Approval never carries over to another job; this only touches ``job_id``.
    The liveness guard in :func:`terminate_process_group` prevents signalling a
    recycled PID.
    """
    workspace_root = _workspace_root(workspace_root)
    job_id = _validate_job_id(job_id)
    with _job_lock(workspace_root, job_id):
        job = _load_job(workspace_root, job_id)
        if _status(job) in TERMINAL_STATUSES:
            return job
        record = ProcessRecord.from_dict(job.get("process"))

    terminated = True
    still_alive = False
    if record.pid > 0:
        terminated = terminate_process_group(record)
        still_alive = is_process_alive(refresh_process_record(record))

    with _job_lock(workspace_root, job_id):
        job = _load_job(workspace_root, job_id)
        if _status(job) in TERMINAL_STATUSES:
            result = job
        elif not terminated:
            # Termination failed (live leader or live process-group member):
            # never publish a false CANCELLED.  Keep the job RUNNING and surface
            # the failure so a caller can retry or escalate.
            job["cancel_error"] = (
                f"terminate_process_group could not stop pid {record.pid} "
                f"(pgid {record.pgid}); the job is still running"
            )
            if still_alive:
                job["cancel_error"] += f" (pid {record.pid} is still alive)"
            job["cancel_requested_at"] = _now_iso()
            result = _write_job(workspace_root, job)
        else:
            manifest_status = _current_manifest_status(job)
            if manifest_status in TERMINAL_STATUSES and manifest_status != RunStatus.CANCELLED.value:
                # The worker finished between the liveness read and the kill.
                job["status"] = manifest_status
                job["error"] = job.get("error") or f"run finished as {manifest_status}"
            else:
                tail = _job_log_tail(job)
                job["status"] = RunStatus.CANCELLED.value
                job["error"] = "cancelled by request"
                job["log_tail"] = tail
                job["cancel_error"] = None
            job["finished_at"] = _now_iso()
            result = _write_job(workspace_root, job)
            _mark_run_terminal(
                result,
                RunStatus.CANCELLED,
                error=str(result.get("error") or "cancelled by request"),
                log_tail=result.get("log_tail"),
            )

    try:
        _detach_job_from_project(workspace_root, str(result.get("project_id") or ""), job_id)
    except Exception:  # pragma: no cover - cancellation must still be recorded
        pass
    return result


def _current_manifest_status(job: Mapping[str, Any]) -> str | None:
    path = _run_dir(job) / "manifest.json"
    if not path.is_file():
        return None
    try:
        payload = read_json(path)
    except Exception:
        return None
    return str(payload.get("status") or "") or None


# ---------------------------------------------------------------------------
# Worker execution
# ---------------------------------------------------------------------------
def _sweep_exception_types() -> tuple[type | None, type | None]:
    """Resolve the sweep exception classes without importing the solver stack."""
    try:
        from physim_mcp.solver.sweep import SweepAbortedError, SweepCancelled
    except Exception:  # pragma: no cover - sweep import itself failed
        return None, None
    return SweepCancelled, SweepAbortedError


def _module_audit() -> dict[str, Any]:
    """The worker's own import audit (the server/FastMCP must never leak in)."""
    forbidden = {"fastmcp": "fastmcp" in sys.modules, "physim_mcp.server": "physim_mcp.server" in sys.modules}
    relevant = sorted(
        name for name in sys.modules if name == "fastmcp" or name.startswith("physim_mcp")
    )
    return {**forbidden, "relevant_modules": relevant[:200]}


def _log(message: str) -> None:
    print(f"[physim-worker pid={os.getpid()}] {message}", flush=True)


def _heartbeat(workspace_root: Path, job_id: str, event: ProgressEvent | None = None) -> None:
    with _job_lock(workspace_root, job_id):
        job = _load_job(workspace_root, job_id)
        if _status(job) != RunStatus.RUNNING.value:
            return
        if event is not None:
            job["progress"] = float(event.progress or 0.0)
            job["stage"] = event.stage or job.get("stage")
            if event.sweep_point is not None:
                job["current_point"] = int(event.sweep_point)
        job["heartbeat_at"] = _now_iso()
        _write_job(workspace_root, job)


def _run_sweep(
    job: Mapping[str, Any],
    spec: ProjectSpec,
    workspace_root: Path,
    cancel_event: threading.Event,
) -> SimulationResult:
    from physim_mcp.solver.sweep import SweepRunner

    envelope_raw = job.get("sweep")
    envelope = (
        SweepEnvelopeSpec.model_validate(dict(envelope_raw))
        if envelope_raw
        else spec.sweep_envelope
    )
    geometry = GeometryArtifact.model_validate(dict(job["geometry"])) if job.get("geometry") else None
    mesh = MeshArtifact.model_validate(dict(job["mesh"])) if job.get("mesh") else None
    job_id = str(job["job_id"])

    def progress(event: ProgressEvent) -> None:
        _heartbeat(workspace_root, job_id, event)

    runner = SweepRunner(
        spec=spec,
        geometry=geometry,
        mesh=mesh,
        envelope=envelope,
        project_dir=str(job["project_dir"]),
        project_id=str(job.get("project_id") or spec.name),
        run_id=str(job["run_id"]),
        solver_options=dict(job.get("solver_options") or {}),
        progress_cb=progress,
        cancel_event=cancel_event,
    )
    with _job_lock(workspace_root, job_id):
        current = _load_job(workspace_root, job_id)
        current["total_points"] = len(runner.points)
        current["progress"] = 0.0
        if _status(current) == RunStatus.RUNNING.value:
            _write_job(workspace_root, current)
    _log(f"sweep {job['run_id']}: {len(runner.points)} points, mode={runner.mode}")
    result = runner.run()
    _log(f"sweep {job['run_id']}: {result.status.value} ({result.completed_points}/{result.total_points})")
    return result


def _run_single(
    job: Mapping[str, Any],
    workspace_root: Path,
    cancel_event: threading.Event,
) -> SimulationResult:
    from physim_mcp.solver.fenicsx_sensor import FenicsxMixedDomainSensorAdapter

    plan = RunPlan.model_validate(dict(job["plan"]))
    job_id = str(job["job_id"])
    adapter = FenicsxMixedDomainSensorAdapter(solver_options=dict(plan.solver_options or {}))

    def progress(event: ProgressEvent) -> None:
        _heartbeat(workspace_root, job_id, event)

    _log(f"single run {plan.run_id}: executing {plan.adapter}")
    result = adapter.execute(plan, progress)
    _log(f"single run {plan.run_id}: {result.status.value}")
    return result


def _result_summary(result: SimulationResult) -> dict[str, Any]:
    return {
        "run_id": result.run_id,
        "project_id": result.project_id,
        "status": result.status.value,
        "kpis": dict(result.kpis or {}),
        "metrics": dict(result.metrics or {}),
        "completed_points": int(getattr(result, "completed_points", 0) or 0),
        "total_points": int(getattr(result, "total_points", 0) or 0),
        "sweep_table": getattr(result, "sweep_table", None),
        "sensitivities": getattr(result, "sensitivities", None),
        "sensitivity_ranking": getattr(result, "sensitivity_ranking", None),
        "pareto_frontier": getattr(result, "pareto_frontier", None),
        "pareto_objectives": getattr(result, "pareto_objectives", None),
        "error": result.error,
    }


def _execute_job(workspace_root: Path, job_id: str, cancel_event: threading.Event) -> int:
    with _job_lock(workspace_root, job_id):
        job = _load_job(workspace_root, job_id)
        if _status(job) in TERMINAL_STATUSES:
            _log(f"job {job_id} is already terminal ({_status(job)}); nothing to do")
            return 0
        record = refresh_process_record(
            ProcessRecord.from_pid(os.getpid(), log_path=job.get("log_path"))
        )
        job["process"] = record.as_dict()
        job["status"] = RunStatus.RUNNING.value
        job["started_at"] = job.get("started_at") or _now_iso()
        job["heartbeat_at"] = _now_iso()
        job["worker_pid"] = record.pid
        job = _write_job(workspace_root, job)

    spec = ProjectSpec.model_validate(dict(job["spec"]))
    progress = ProgressEvent(
        run_id=str(job.get("run_id") or ""),
        progress=0.0,
        stage="start",
        message="worker started",
    )
    _heartbeat(workspace_root, job_id, progress)

    result: SimulationResult | None = None
    status = RunStatus.FAILED
    error: str | None = None
    try:
        if job.get("kind") == "sweep":
            result = _run_sweep(job, spec, workspace_root, cancel_event)
        elif job.get("kind") in {"run", "single"}:
            result = _run_single(job, workspace_root, cancel_event)
        else:  # pragma: no cover - submission validates the kind
            raise JobError(f"unknown job kind {job.get('kind')!r}")
        status = result.status
        error = result.error
        if cancel_event.is_set() and status == RunStatus.COMPLETED:
            status = RunStatus.CANCELLED
            error = "cancelled by request"
    except Exception as exc:
        sweep_cancelled, sweep_aborted = _sweep_exception_types()
        if sweep_cancelled and isinstance(exc, sweep_cancelled):
            status = RunStatus.CANCELLED
            error = str(exc)
            _log(f"job {job_id} cancelled")
        elif sweep_aborted and isinstance(exc, sweep_aborted):
            status = RunStatus.PARTIAL if getattr(exc, "completed_points", 0) else RunStatus.FAILED
            error = str(exc)
            _log(f"job {job_id} aborted: {exc}")
        else:
            status = RunStatus.FAILED
            error = f"{type(exc).__name__}: {exc}"
            _log(f"job {job_id} failed: {exc}")
            traceback.print_exc()

    audit = _module_audit()
    tail = _job_log_tail(job)
    # The terminal job status is the *last* thing published: a client that sees
    # COMPLETED can already read the finished manifest and the updated project.
    with _job_lock(workspace_root, job_id):
        current = _load_job(workspace_root, job_id)
        existing = _status(current)
        final_status = existing if existing in TERMINAL_STATUSES else status.value
        if result is not None and not current.get("result"):
            current["result"] = _result_summary(result)
        current["error"] = error if final_status != RunStatus.COMPLETED.value else None
        current["log_tail"] = tail
        current["module_audit"] = audit
        if result is not None:
            completed_points = int(getattr(result, "completed_points", 0) or 0)
            total_points = int(getattr(result, "total_points", 0) or 0)
            if not completed_points and result.status == RunStatus.COMPLETED:
                completed_points = 1
            if not total_points:
                total_points = max(completed_points, 1)
            current["completed_points"] = completed_points
            current["total_points"] = total_points
            current["progress"] = 1.0 if result.status == RunStatus.COMPLETED else float(
                current.get("progress") or 0.0
            )

        snapshot = dict(current)
        if not (_run_dir(snapshot) / "manifest.json").is_file():
            _mark_run_terminal(
                snapshot,
                RunStatus(final_status),
                error=error,
                log_tail=tail,
                module_audit=audit,
            )
        _augment_manifest(snapshot, module_audit=audit, result=result)

        try:
            _record_project_outcome(
                workspace_root,
                str(job.get("project_id") or ""),
                job_id,
                str(job.get("run_id") or ""),
                RunStatus(final_status),
                error=error,
            )
        except Exception as exc:  # pragma: no cover - the run record is authoritative
            _log(f"could not update project {job.get('project_id')!r}: {exc}")

        current["status"] = final_status
        current["finished_at"] = _now_iso()
        final = _write_job(workspace_root, current)
        if final_status not in TERMINAL_STATUSES:  # pragma: no cover - defensive
            final_status = status.value

    _log(f"job {job_id} finished as {final_status}")
    return {
        RunStatus.COMPLETED.value: 0,
        RunStatus.PARTIAL.value: 3,
        RunStatus.CANCELLED.value: 4,
        RunStatus.FAILED.value: 1,
    }.get(final_status, 1)


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint: ``python -m physim_mcp.runtime.worker --job-file <path>``."""
    parser = argparse.ArgumentParser(
        prog="physim_mcp.runtime.worker",
        description="Execute one frozen PhySim job (single run or sweep) and report its status.",
    )
    parser.add_argument("--job-file", required=True, help="path to .runtime/jobs/<job_id>.json")
    args = parser.parse_args(argv)

    job_path = Path(args.job_file).expanduser()
    if not job_path.is_file():
        print(f"physim worker: job file not found: {job_path}", file=sys.stderr, flush=True)
        return 2
    try:
        payload = read_json(job_path)
    except Exception as exc:
        print(f"physim worker: unreadable job file {job_path}: {exc}", file=sys.stderr, flush=True)
        return 2
    try:
        job_id = _validate_job_id(str(payload.get("job_id") or job_path.stem))
    except ValueError as exc:
        print(f"physim worker: invalid job id in {job_path}: {exc}", file=sys.stderr, flush=True)
        return 2
    workspace_root = _workspace_root(payload.get("workspace_root"))

    cancel_event = threading.Event()

    def _request_cancel(signum: int, frame: Any) -> None:
        _log(f"received signal {signum}; will cancel after the current point")
        cancel_event.set()

    for signum in (signal.SIGTERM, signal.SIGINT):
        try:
            signal.signal(signum, _request_cancel)
        except (ValueError, OSError):  # pragma: no cover - non-main thread
            pass

    try:
        return _execute_job(workspace_root, job_id, cancel_event)
    except Exception as exc:  # pragma: no cover - last-resort status repair
        _log(f"worker crashed: {exc}")
        traceback.print_exc()
        try:
            with _job_lock(workspace_root, job_id):
                job = _load_job(workspace_root, job_id)
                if _status(job) not in TERMINAL_STATUSES:
                    job["status"] = RunStatus.FAILED.value
                    job["error"] = f"worker crashed: {type(exc).__name__}: {exc}"
                    job["log_tail"] = _job_log_tail(job)
                    job["finished_at"] = _now_iso()
                    failed = _write_job(workspace_root, job)
                    _mark_run_terminal(
                        failed,
                        RunStatus.FAILED,
                        error=str(failed["error"]),
                        log_tail=failed.get("log_tail"),
                    )
        except Exception:  # pragma: no cover - nothing else can be done
            pass
        return 1


if __name__ == "__main__":  # pragma: no cover - module entrypoint
    sys.exit(main())
