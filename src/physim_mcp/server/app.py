"""The 20-tool FastMCP stdio server for PhySim-MCP.

This module is a *thin facade*: each tool validates the request, enforces the
hash gates through :mod:`physim_mcp.server.gates`, delegates to the owning
stage module (symbolic, geometry, mesh, runtime, viz), and returns a structured,
JSON-serialisable dictionary::

    {"ok": bool, "stage": "...", "hashes": {...}, "gates": {...},
     "error": "...", "code": "...", "issues": [...]}

Domain failures (stale gates, invalid specs, missing artefacts, an unsupported
STEP geometry sweep, ...) are returned as ``ok: False`` payloads with an
actionable ``error`` and a stable ``code``; they never escape as raw tracebacks
that would tear down the stdio session.

The heavy solver stack is imported lazily *inside* the tools that need it, so
starting the server (``physim-mcp``) only pays for FastMCP and the schemas.
"""

from __future__ import annotations

import math
import re
from datetime import date, datetime, time as dt_time
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from fastmcp import Context, FastMCP
from pydantic import BaseModel, ValidationError

from physim_mcp.config import get_config
from physim_mcp.runtime.worker import (
    JobError,
    JobNotFoundError,
    cancel_job,
    get_job_status,
)
from physim_mcp.schemas.artifacts import (
    GeometryArtifact,
    MeshArtifact,
    ProjectRecord,
    RunStatus,
    SymbolicArtifact,
    WorkflowStage,
    utcnow,
)
from physim_mcp.schemas.expr import hash_canonical
from physim_mcp.schemas.spec import SweepEnvelopeSpec, ValidationIssue
from physim_mcp.server.gates import (
    GateError,
    build_symbolic_artifacts,
    coerce_sweep_envelope,
    confirm_gate_a,
    confirm_gate_b,
    persist_symbolic_artifacts,
    require_gate_a,
    require_gate_b,
    weak_form_path,
)
from physim_mcp.store.workspace import (
    ConflictError,
    ProjectNotFoundError,
    WorkspaceStore,
    WorkspaceStoreError,
    read_json,
    write_json_atomic,
)

__all__ = ["EXPECTED_TOOL_NAMES", "create_mcp_server", "main"]

#: The exact v1 MCP tool surface (spec §6: 20 tools across six stages).
EXPECTED_TOOL_NAMES = (
    "project_create",
    "project_get",
    "project_list",
    "spec_update",
    "spec_validate",
    "symbolic_analyze",
    "weak_form_override",
    "symbolic_confirm",
    "geometry_build",
    "geometry_import",
    "geometry_inspect",
    "mesh_generate",
    "geometry_confirm",
    "sim_run",
    "sim_sweep",
    "sim_status",
    "sim_cancel",
    "sim_results",
    "viz_publish",
    "viz_export_html",
)

GRID_MODES = frozenset({"cartesian", "grid", "grid_1d", "grid_2d"})
LHS_MODES = frozenset({"lhs", "latin_hypercube", "latin_hypercube_sampling"})
#: Operating-point aliases accepted by ``solver.sweep`` for material sweeps.
OPERATING_ALIASES = frozenset({"temperature", "T_operating", "T0"})
#: Native-geometry dimension keys used to discover sweepable geometry names.
_REGION_KEYS = (
    "x0",
    "x1",
    "y0",
    "y1",
    "z0",
    "z1",
    "r0",
    "r1",
    "height",
    "radius",
    "thickness",
    "length",
    "width",
)


# ---------------------------------------------------------------------------
# Payload helpers
# ---------------------------------------------------------------------------
def _jsonable(value: Any) -> Any:
    """Recursively coerce a value into JSON-serialisable primitives."""
    if value is None or isinstance(value, (bool, int, str)):
        return value
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, (datetime, date, dt_time)):
        return value.isoformat()
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, BaseModel):
        return _jsonable(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple, set, frozenset)):
        return [_jsonable(item) for item in value]
    return str(value)


def _gate_payload(approval: Any, approved: bool) -> dict[str, Any]:
    if approval is None:
        return {
            "approved": bool(approved),
            "note": "",
            "approved_at": None,
            "spec_hash": None,
            "weak_form_hash": None,
            "geometry_hash": None,
            "mesh_hash": None,
            "accepted_reductions": [],
            "custom_unverified": False,
        }
    return {
        "approved": bool(approved),
        "note": approval.note,
        "approved_at": _jsonable(approval.approved_at),
        "spec_hash": approval.spec_hash,
        "weak_form_hash": approval.weak_form_hash,
        "geometry_hash": approval.geometry_hash,
        "mesh_hash": approval.mesh_hash,
        "accepted_reductions": list(approval.accepted_reductions),
        "custom_unverified": bool(approval.custom_unverified),
        "sweep_envelope_hash": (approval.metadata or {}).get("sweep_envelope_hash"),
    }


def _gates(record: ProjectRecord | None) -> dict[str, Any]:
    if record is None:
        return {"a": _gate_payload(None, False), "b": _gate_payload(None, False)}
    return {
        "a": _gate_payload(record.gate_a_approval, record.gate_a_approved),
        "b": _gate_payload(record.gate_b_approval, record.gate_b_approved),
    }


def _issue_payload(issue: Any) -> dict[str, Any]:
    if isinstance(issue, ValidationIssue):
        return _jsonable(issue.model_dump(mode="json"))
    if isinstance(issue, Mapping):
        return _jsonable(dict(issue))
    return {"severity": "error", "code": "", "message": str(issue)}


_EMPTY_HASHES: dict[str, str | None] = {
    "spec_hash": None,
    "weak_form_hash": None,
    "geometry_hash": None,
    "mesh_hash": None,
}


def _hashes_dict(record: ProjectRecord | None) -> dict[str, str | None]:
    """The four workflow hashes, with explicit ``None``s when no record exists."""
    if record is None:
        return dict(_EMPTY_HASHES)
    return {
        "spec_hash": record.spec_hash,
        "weak_form_hash": record.weak_form_hash,
        "geometry_hash": record.geometry_hash,
        "mesh_hash": record.mesh_hash,
    }


def _envelope(
    record: ProjectRecord | None,
    *,
    ok: bool,
    code: str | None = None,
    error: str | None = None,
    issues: Sequence[Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """The single response envelope shared by every success and failure path.

    Always present: ``ok``, ``project_id``, ``stage`` (``WorkflowStage.name`` or
    ``None``), ``stage_label``, ``stage_value``, ``revision``, ``hashes`` (with
    ``None`` values when no record is available) and ``gates``. Errors add
    ``code``, ``error`` and, when available, ``issues``.
    """
    payload: dict[str, Any] = {
        "ok": bool(ok),
        "project_id": record.project_id if record is not None else None,
        "stage": record.stage.name if record is not None else None,
        "stage_label": record.stage.label if record is not None else None,
        "stage_value": int(record.stage) if record is not None else None,
        "revision": record.revision if record is not None else None,
        "hashes": _hashes_dict(record),
        "gates": _gates(record),
    }
    if not ok:
        payload["code"] = code or "internal_error"
        payload["error"] = str(error or "")
        if issues:
            payload["issues"] = [_issue_payload(issue) for issue in issues]
    payload.update(extra)
    return _jsonable(payload)


def _ok_envelope(record: ProjectRecord | None, **extra: Any) -> dict[str, Any]:
    """A successful tool payload (stage/hashes supplied even without a record)."""
    return _envelope(record, ok=True, **extra)


def _error_envelope(
    code: str,
    error: str,
    *,
    record: ProjectRecord | None = None,
    issues: Sequence[Any] | None = None,
    **extra: Any,
) -> dict[str, Any]:
    """A failed tool payload on the same envelope as successes."""
    return _envelope(record, ok=False, code=code, error=error, issues=issues, **extra)


def _failure(exc: BaseException, record: ProjectRecord | None = None, **extra: Any) -> dict[str, Any]:
    """Map any domain exception onto a structured, actionable failure payload."""
    code = "internal_error"
    issues: Sequence[Any] = ()
    if isinstance(exc, GateError):
        code = exc.code
        issues = exc.issues
    elif isinstance(exc, ProjectNotFoundError):
        code = "project_not_found"
    elif isinstance(exc, JobNotFoundError):
        code = "job_not_found"
    elif isinstance(exc, ConflictError):
        code = "revision_conflict"
    elif isinstance(exc, ValidationError):
        code = "invalid_input"
        issues = [
            ValidationIssue(
                severity="error",
                code="invalid_input",
                message=error.get("msg", "invalid value"),
                path=".".join(str(part) for part in error.get("loc", ())) or None,
            )
            for error in exc.errors()
        ]
    elif isinstance(exc, FileNotFoundError):
        code = "not_found"
    elif isinstance(exc, JobError):
        code = "job_error"
    elif isinstance(exc, WorkspaceStoreError):
        code = "workspace_error"
    elif isinstance(exc, (ValueError, TypeError, KeyError)):
        code = "invalid_request"
    else:
        name = type(exc).__name__
        if name == "ManifestIncompleteError":
            code = "run_not_visualizable"
        elif name == "MeshBindingError":
            code = "mesh_binding_failed"
        elif name == "SolidCraftError":
            code = "geometry_error"
    message = str(exc) if code != "internal_error" else f"{type(exc).__name__}: {exc}"
    return _error_envelope(code, message, record=record, issues=issues, **extra)


def _safe_get(store: WorkspaceStore, project_id: str) -> ProjectRecord | None:
    try:
        return store.get_project(project_id)
    except Exception:
        return None


def _mutate_project(
    store: WorkspaceStore,
    project_id: str,
    mutate: Any,
    *,
    attempts: int = 5,
) -> ProjectRecord | None:
    """CAS helper that **raises** when a mutation cannot be persisted.

    ``None`` means the project does not exist (a legitimate lookup miss).  A
    reconciliation conflict is never silently downgraded to "return the stale
    record": the caller must either retry or report the failure.
    """
    import time

    last_conflict: ConflictError | None = None
    for attempt in range(max(int(attempts), 1)):
        try:
            record = store.get_project(project_id)
        except ProjectNotFoundError:
            return None
        if mutate(record) is False:
            return record
        try:
            return store.save_project(record, record.revision)
        except ConflictError as exc:
            last_conflict = exc
            time.sleep(min(0.01 * (attempt + 1), 0.1))
    raise ConflictError(
        f"could not persist project {project_id!r} after {attempts} revision-checked "
        "attempts" + (f" (last conflict: {last_conflict})" if last_conflict else ""),
        project_id=project_id,
        actual_revision=last_conflict.actual_revision if last_conflict else None,
    )


# ---------------------------------------------------------------------------
# Summaries
# ---------------------------------------------------------------------------
def _project_summary(record: ProjectRecord) -> dict[str, Any]:
    return {
        "project_id": record.project_id,
        "name": record.name,
        "domain": record.domain,
        "dimension": record.dimension,
        "coordinate_system": record.coordinate_system,
        "schema_version": record.schema_version,
        "revision": record.revision,
        "stage": record.stage.name,
        "stage_label": record.stage.label,
        "stage_value": int(record.stage),
        "created_at": _jsonable(record.created_at),
        "updated_at": _jsonable(record.updated_at),
        "last_run_id": record.last_run_id,
        "run_ids": list(record.run_ids),
        "active_jobs": list(record.active_jobs),
        "accepted_reductions": list(record.spec.accepted_reductions),
        "is_steady": record.spec.is_steady,
        "weak_form_override": record.weak_form_override,
        "metadata": dict(record.metadata or {}),
    }


def _artifact_paths(store: WorkspaceStore, record: ProjectRecord) -> dict[str, str | None]:
    project_dir = store.project_dir(record.project_id)
    symbolic = project_dir / "symbolic"
    geometry = project_dir / "geometry"
    viz = project_dir / "viz"

    def existing(path: Path) -> str | None:
        return str(path) if path.exists() else None

    return {
        "project_json": str(project_dir / "project.json"),
        "symbolic_dir": existing(symbolic),
        "weak_form": existing(symbolic / "weak_form.py"),
        "equations": existing(symbolic / "equations.json"),
        "symbolic_report": existing(symbolic / "report.md"),
        "geometry_dir": existing(geometry),
        "geometry_step": existing(geometry / "model.step"),
        "geometry_sc": existing(geometry / "model.sc"),
        "geometry_meta": existing(geometry / "source_meta.json"),
        "mesh": str(record.mesh.msh_path) if record.mesh and record.mesh.msh_path else None,
        "mesh_submeshes": (
            str(record.mesh.submeshes_path)
            if record.mesh and record.mesh.submeshes_path
            else None
        ),
        "runs_dir": existing(project_dir / "runs"),
        "viz_dir": existing(viz),
        "viz_bundle": existing(viz / "viz_bundle.json"),
        "viz_html": existing(viz / "report.html"),
    }


def _symbolic_summary(artifact: SymbolicArtifact | None) -> dict[str, Any] | None:
    if artifact is None:
        return None
    return {
        "spec_hash": artifact.spec_hash,
        "weak_form_hash": artifact.weak_form_hash,
        "equations": dict(artifact.equations),
        "dimensionless_numbers": dict(artifact.dimensionless_numbers),
        "timescales": dict(artifact.timescales),
        "physics_reductions": [
            {
                "id": reduction.id,
                "label": reduction.label,
                "rationale": reduction.rationale,
                "accepted": reduction.accepted,
            }
            for reduction in artifact.physics_reductions
        ],
        "suggested_spec_patch": artifact.suggested_spec_patch,
        "weak_form_source_path": (
            str(artifact.weak_form_source_path) if artifact.weak_form_source_path else None
        ),
        "report_path": str(artifact.report_path) if artifact.report_path else None,
        "warnings": list(artifact.warnings),
    }


def _geometry_summary(artifact: GeometryArtifact | None) -> dict[str, Any] | None:
    if artifact is None:
        return None
    return {
        "geometry_hash": artifact.geometry_hash,
        "mode": artifact.mode,
        "source_kind": artifact.source_kind,
        "cad_unit": artifact.cad_unit,
        "body_names": list(artifact.body_names),
        "total_volume_m3": artifact.total_volume_m3,
        "bounding_box_m": dict(artifact.bounding_box_m),
        "parameters": dict(artifact.parameters),
        "sweep_eligibility": dict(artifact.sweep_eligibility),
        "preview_pngs": [str(path) for path in artifact.preview_pngs],
        "model_sc": str(artifact.model_sc) if artifact.model_sc else None,
        "model_step": str(artifact.model_step) if artifact.model_step else None,
        "native_spec_path": (
            str(artifact.native_spec_path) if artifact.native_spec_path else None
        ),
        "warnings": list(artifact.warnings),
    }


def _mesh_summary(artifact: MeshArtifact | None) -> dict[str, Any] | None:
    if artifact is None:
        return None
    return {
        "mesh_hash": artifact.mesh_hash,
        "msh_path": str(artifact.msh_path) if artifact.msh_path else None,
        "submeshes_path": (
            str(artifact.submeshes_path) if artifact.submeshes_path else None
        ),
        "dimension": artifact.dimension,
        "subdomain_tags": dict(artifact.subdomain_tags),
        "boundary_tags": dict(artifact.boundary_tags),
        "interface_tags": dict(artifact.interface_tags),
        "tagged_measures": dict(artifact.tagged_measures),
        "quality": dict(artifact.quality),
        "exterior_coverage_fraction": artifact.exterior_coverage_fraction,
        "bc_preview_png": str(artifact.bc_preview_png) if artifact.bc_preview_png else None,
        "interface_callout_png": (
            str(artifact.interface_callout_png) if artifact.interface_callout_png else None
        ),
        "warnings": list(artifact.warnings),
    }


def _job_summary(job: Mapping[str, Any]) -> dict[str, Any]:
    process = job.get("process") if isinstance(job.get("process"), Mapping) else {}
    return {
        "job_id": job.get("job_id"),
        "run_id": job.get("run_id"),
        "project_id": job.get("project_id"),
        "kind": job.get("kind"),
        "status": job.get("status"),
        "progress": job.get("progress"),
        "completed_points": job.get("completed_points"),
        "total_points": job.get("total_points"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
        "error": job.get("error"),
        "log_tail": job.get("log_tail"),
        "cancel_error": job.get("cancel_error"),
        "pid": process.get("pid") if process else None,
        "result": job.get("result"),
    }


# ---------------------------------------------------------------------------
# Sweep pre-validation (before any detached worker is spawned)
# ---------------------------------------------------------------------------
def _geometry_parameter_names(geometry: GeometryArtifact | None) -> set[str]:
    if geometry is None:
        return set()
    names: set[str] = set((geometry.parameters or {}).keys())
    native = geometry.native_spec or {}
    names.update((native.get("dimensions_m") or {}).keys())
    for region in native.get("regions") or []:
        if not isinstance(region, Mapping):
            continue
        region_name = str(region.get("name") or "").strip()
        if not region_name:
            continue
        for key in _REGION_KEYS:
            if key in region and region.get(key) is not None:
                names.add(f"{region_name}.{key}")
    names.update((geometry.sweep_eligibility or {}).get("parameters") or [])
    return {str(name) for name in names if str(name).strip()}


def _resolve_sweep_envelope(
    record: ProjectRecord, payload: Any
) -> SweepEnvelopeSpec:
    if payload is not None:
        return coerce_sweep_envelope(payload)
    candidates = [
        record.spec.sweep_envelope,
        (record.metadata or {}).get("sweep_envelope"),
    ]
    for candidate in candidates:
        if candidate is None:
            continue
        if isinstance(candidate, SweepEnvelopeSpec):
            return candidate
        if isinstance(candidate, Mapping):
            return coerce_sweep_envelope(candidate)
    raise GateError(
        "sweep_envelope_required",
        "sim_sweep needs an approved SweepEnvelopeSpec: pass sweep_envelope, attach it "
        "at geometry_confirm (Gate B), or set spec.sweep_envelope via spec_update.",
    )


def _validate_sweep_envelope(
    record: ProjectRecord, envelope: SweepEnvelopeSpec
) -> None:
    """Reject an ineligible sweep *before* spawning a detached worker."""
    mode = str(envelope.mode or "").strip().lower()
    if mode not in GRID_MODES | LHS_MODES:
        raise GateError(
            "invalid_sweep_envelope",
            f"unsupported sweep mode {envelope.mode!r}; expected one of "
            f"{sorted(GRID_MODES | LHS_MODES)}",
        )

    if mode in GRID_MODES:
        grid = {str(name): list(values) for name, values in envelope.parameters.items()}
        if mode == "grid_1d" and len(grid) != 1:
            raise GateError(
                "invalid_sweep_envelope",
                f"mode 'grid_1d' needs exactly one swept parameter, got {sorted(grid)}; "
                "use mode='cartesian'/'grid' for an N-D grid",
            )
        if mode == "grid_2d" and len(grid) != 2:
            raise GateError(
                "invalid_sweep_envelope",
                f"mode 'grid_2d' needs exactly two swept parameters, got {sorted(grid)}; "
                "use mode='cartesian'/'grid' for an N-D grid",
            )
        if not grid:
            raise GateError(
                "invalid_sweep_envelope",
                f"{mode} needs non-empty 'parameters' (name -> approved values)",
            )
        total = 1
        for name, values in grid.items():
            if not values:
                raise GateError(
                    "invalid_sweep_envelope",
                    f"sweep parameter {name!r} has an empty approved value grid",
                )
            total *= len(values)
        if total > int(envelope.max_points):
            raise GateError(
                "invalid_sweep_envelope",
                f"the sweep would run {total} points but the approved envelope allows at "
                f"most max_points={envelope.max_points}; narrow the grid or raise max_points",
            )
        swept_names = list(grid)
    else:
        if envelope.samples is None:
            raise GateError(
                "invalid_sweep_envelope",
                "a Latin Hypercube sweep needs 'samples' (or max_points) >= 1",
            )
        samples = int(envelope.samples)
        if samples < 1:
            raise GateError(
                "invalid_sweep_envelope",
                "a Latin Hypercube sweep needs 'samples' (or max_points) >= 1",
            )
        if samples > int(envelope.max_points):
            raise GateError(
                "invalid_sweep_envelope",
                f"the sweep requests {samples} samples but the approved envelope allows at "
                f"most max_points={envelope.max_points}",
            )
        swept_names = list(envelope.parameters) + list(envelope.bounds)
        if not swept_names:
            raise GateError(
                "invalid_sweep_envelope",
                "a Latin Hypercube sweep needs 'bounds' (name -> [low, high]) or a "
                "non-empty 'parameters' grid",
            )

    declared = {parameter.name for parameter in record.spec.parameters}
    geometry_names = _geometry_parameter_names(record.geometry)
    for name in dict.fromkeys(str(item) for item in swept_names):
        if name in declared or name in OPERATING_ALIASES:
            continue
        geometry = record.geometry
        if geometry is None:
            raise GateError(
                "sweep_ineligible",
                f"swept parameter {name!r} is not a declared spec parameter and no "
                "geometry artifact is attached; only material/operating parameters "
                f"({sorted(declared)}) can be swept without geometry",
            )
        eligibility = dict(geometry.sweep_eligibility or {})
        if not bool(eligibility.get("geometry_parametric", False)):
            source = str(geometry.source_kind or geometry.mode or "geometry").strip()
            reason = str(eligibility.get("reason") or "").strip()
            raise GateError(
                "geometry_sweep_ineligible",
                f"geometry parameter {name!r} cannot be swept: "
                f"{reason or 'this geometry has no parametric timeline'}. "
                "STEP (.step) imports are frozen B-reps with no parametric timeline, so "
                "geometry cannot be rebuilt from them; re-import the editable .sc design "
                "or rebuild gmsh_native geometry to sweep geometry. Material/operating "
                "parameter sweeps remain eligible."
                + (f" (source_kind={source})" if source else ""),
            )
        if name not in geometry_names:
            raise GateError(
                "sweep_ineligible",
                f"unknown sweep parameter {name!r}: not a declared spec parameter "
                f"({sorted(declared)}), not an operating-point alias "
                f"({sorted(OPERATING_ALIASES)}), and not a geometry parameter "
                f"({sorted(geometry_names)})",
            )
        if envelope.geometry_parametric is not True:
            raise GateError(
                "sweep_ineligible",
                f"geometry parameter {name!r} requires an envelope with "
                "geometry_parametric=True (the Gate B approval did not authorize geometry "
                "changes)",
            )


# ---------------------------------------------------------------------------
# Run selection / status helpers
# ---------------------------------------------------------------------------
def _record_launched_job(record: ProjectRecord, job: Mapping[str, Any]) -> bool:
    """Make a just-launched job the authoritative current run of the project."""
    run_id = str(job.get("run_id") or "")
    if run_id:
        record.last_run_id = run_id
    metadata = dict(record.metadata or {})
    metadata["last_job_id"] = job.get("job_id")
    metadata["last_job_status"] = job.get("status")
    metadata["last_job_kind"] = job.get("kind")
    record.metadata = metadata
    record.stage = WorkflowStage.READY_TO_SOLVE
    return True


def _run_manifest(project_dir: Path, run_id: str) -> dict[str, Any] | None:
    """Read ``runs/<run_id>/manifest.json`` (``None`` when absent/corrupt)."""
    path = Path(project_dir) / "runs" / str(run_id) / "manifest.json"
    if not path.is_file():
        return None
    try:
        return read_json(path)
    except (ValueError, OSError):
        return None


def _run_status_failure(
    record: ProjectRecord,
    run_id: str,
    manifest: Mapping[str, Any],
    *,
    is_current: bool,
) -> dict[str, Any] | None:
    """Turn a non-result run state into an actionable structured error."""
    status = str(manifest.get("status") or "")
    if status == RunStatus.CANCELLED.value:
        return _error_envelope(
            "run_cancelled",
            f"run {run_id!r} was cancelled; launch a new sim_run/sim_sweep and wait for "
            "COMPLETED before reading results or visualizing.",
            record=record,
            run_id=run_id,
            status=status,
            is_current_run=is_current,
        )
    if status == RunStatus.FAILED.value:
        detail = str(manifest.get("error") or "see the run log for details")
        return _error_envelope(
            "run_failed",
            f"run {run_id!r} failed: {detail}",
            record=record,
            run_id=run_id,
            status=status,
            is_current_run=is_current,
        )
    if status == RunStatus.RUNNING.value:
        return _error_envelope(
            "run_in_progress",
            f"run {run_id!r} is still running; poll sim_status(job_id=...) until it "
            "reaches COMPLETED.",
            record=record,
            run_id=run_id,
            status=status,
            is_current_run=is_current,
        )
    return None


_ACTIVE_JOB_STATUSES = frozenset({"RUNNING", "PENDING"})

#: A run id is a single path component: no separators, no traversal.
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def _validate_run_id(project_dir: Path, run_id: str) -> str:
    """Reject a run id that is not a single directory under ``runs/``."""
    text = str(run_id or "").strip()
    if not _RUN_ID_RE.match(text) or ".." in text:
        raise ValueError(
            f"invalid run_id {run_id!r}: expected a single path component matching "
            "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ (no '/', '\\' or '..')"
        )
    runs_root = (Path(project_dir) / "runs").resolve()
    candidate = (runs_root / text).resolve()
    if not candidate.is_relative_to(runs_root):  # pragma: no cover - regex already blocks
        raise ValueError(f"invalid run_id {run_id!r}: it escapes the project's runs/ directory")
    return text


def _upstream_hashes(record: ProjectRecord) -> dict[str, str]:
    """The recorded upstream identity of a project (spec/weak-form/geometry/mesh)."""
    return {
        "spec_hash": str(record.spec_hash or ""),
        "weak_form_hash": str(record.weak_form_hash or ""),
        "geometry_hash": str(record.geometry_hash or ""),
        "mesh_hash": str(record.mesh_hash or ""),
    }


def _assert_upstream_unchanged(
    before: Mapping[str, str], current: ProjectRecord, scope: Sequence[str]
) -> None:
    """Fail when an upstream artifact changed while a build was running."""
    after = _upstream_hashes(current)
    changed = [name for name in scope if before.get(name, "") != after.get(name, "")]
    if changed:
        detail = ", ".join(
            f"{name} {before.get(name, '<none>')!r} -> {after.get(name, '<none>')!r}"
            for name in changed
        )
        raise ConflictError(
            "the project was modified while this build was running ("
            + detail
            + "); the stale artifact was not published. Re-run the build against the "
            "current spec/geometry."
        )


#: Bound the `.runtime/jobs` scan for a run whose job id is not recorded.
_JOB_SCAN_LIMIT = 256


def _job_for_run(
    store: WorkspaceStore, record: ProjectRecord, run_id: str
) -> dict[str, Any] | None:
    """Find the detached job record that owns ``run_id`` (if any)."""
    if not run_id:
        return None
    candidates: list[str] = []
    metadata = record.metadata or {}
    recorded = metadata.get("last_job_id")
    if isinstance(recorded, str) and recorded.strip():
        candidates.append(recorded.strip())
    jobs_dir = store.root / ".runtime" / "jobs"
    if jobs_dir.is_dir():
        try:
            paths = sorted(
                jobs_dir.glob("*.json"),
                key=lambda path: path.stat().st_mtime,
                reverse=True,
            )
        except OSError:  # pragma: no cover - defensive
            paths = []
        for path in paths[:_JOB_SCAN_LIMIT]:
            if path.stem in candidates:
                continue
            try:
                payload = read_json(path)
            except (ValueError, OSError):
                continue
            if str(payload.get("run_id") or "") == run_id:
                candidates.append(path.stem)
                break
    for job_id in candidates:
        try:
            job = get_job_status(store.root, job_id)
        except Exception:  # pragma: no cover - a vanished job is not a match
            continue
        if str(job.get("run_id") or "") == run_id:
            return job
    return None


def _missing_manifest_failure(
    store: WorkspaceStore,
    record: ProjectRecord,
    run_id: str,
    *,
    is_current: bool,
) -> dict[str, Any]:
    """Explain a not-yet-written ``manifest.json`` from the job record.

    A newly launched current run has no manifest until the worker starts (or,
    for a sweep, until it finishes); reporting ``run_not_found`` there would be
    wrong. Consult ``.runtime/jobs/`` (and the launch metadata) and return the
    actionable in-flight/cancelled/failed state.
    """
    job = _job_for_run(store, record, run_id)
    job_status = str(job.get("status") or "") if job is not None else ""
    metadata_status = str((record.metadata or {}).get("last_job_status") or "")
    extra: dict[str, Any] = {"run_id": run_id, "is_current_run": is_current}
    if job is not None:
        extra["job"] = _job_summary(job)

    if job_status == RunStatus.CANCELLED.value or (
        job is None and is_current and metadata_status == RunStatus.CANCELLED.value
    ):
        return _error_envelope(
            "run_cancelled",
            f"run {run_id!r} was cancelled before producing a manifest; launch a new "
            "sim_run/sim_sweep and wait for COMPLETED before reading results or "
            "visualizing.",
            record=record,
            status=RunStatus.CANCELLED.value,
            **extra,
        )
    if job_status == RunStatus.FAILED.value or (
        job is None and is_current and metadata_status == RunStatus.FAILED.value
    ):
        detail = (
            str(job.get("error") or "see the run/job log for details")
            if job is not None
            else "the worker exited before writing a manifest"
        )
        return _error_envelope(
            "run_failed",
            f"run {run_id!r} failed before producing a manifest: {detail}",
            record=record,
            status=RunStatus.FAILED.value,
            **extra,
        )
    if job_status in _ACTIVE_JOB_STATUSES or (
        job is None
        and is_current
        and (record.active_jobs or metadata_status in _ACTIVE_JOB_STATUSES)
    ):
        return _error_envelope(
            "run_in_progress",
            f"run {run_id!r} is still running and has not written its manifest yet; "
            "poll sim_status(job_id=...) until it reaches COMPLETED.",
            record=record,
            status=RunStatus.RUNNING.value,
            **extra,
        )
    return _error_envelope(
        "run_not_found",
        f"run {run_id!r} has no manifest and no active job record; the run may not "
        "have started. Check the run_id or launch sim_run/sim_sweep.",
        **extra,
    )


# ---------------------------------------------------------------------------
# Server factory
# ---------------------------------------------------------------------------
def create_mcp_server(workspace_root: Path | str | None = None) -> FastMCP:
    """Build the FastMCP server exposing the exact 20 v1 tools."""
    root = Path(workspace_root).expanduser() if workspace_root is not None else None
    store = WorkspaceStore(root if root is not None else get_config().workspace_root)

    mcp = FastMCP(
        name="physim-mcp",
        instructions=(
            "PhySim-MCP: a conversational multiphysics FEM platform. Follow the gated "
            "workflow (spec → equations/Gate A → geometry → mesh/Gate B → solve → visualize) "
            "and always obtain explicit user confirmation before symbolic_confirm and "
            "geometry_confirm."
        ),
    )

    # -- Project & Spec ------------------------------------------------------
    @mcp.tool(name="project_create")
    async def project_create(
        name: str,
        domain: str = "sensor_rd",
        dimension: int = 3,
        coordinate_system: str = "cartesian",
        project_id: str | None = None,
    ) -> dict[str, Any]:
        """Create a project workspace at the DRAFT stage."""
        try:
            record = store.create_project(
                name,
                domain=domain,
                dimension=dimension,
                coordinate_system=coordinate_system,
                project_id=project_id,
            )
            return _ok_envelope(record, created=True, project=_project_summary(record))
        except Exception as exc:
            return _failure(exc)

    @mcp.tool(name="project_get")
    async def project_get(project_id: str) -> dict[str, Any]:
        """Return the current stage, hashes, gates, jobs and artifact paths."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            return _ok_envelope(
                record,
                project=_project_summary(record),
                artifacts=_artifact_paths(store, record),
                symbolic=_symbolic_summary(record.symbolic),
                geometry=_geometry_summary(record.geometry),
                mesh=_mesh_summary(record.mesh),
            )
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="project_list")
    async def project_list() -> dict[str, Any]:
        """List existing projects under the workspace root (cross-session resume)."""
        try:
            records = store.list_projects()
            return _ok_envelope(
                None,
                count=len(records),
                workspace_root=str(store.root),
                projects=[
                    {
                        "project_id": record.project_id,
                        "name": record.name,
                        "domain": record.domain,
                        "dimension": record.dimension,
                        "stage": record.stage.name,
                        "stage_label": record.stage.label,
                        "revision": record.revision,
                        "last_run_id": record.last_run_id,
                        "updated_at": _jsonable(record.updated_at),
                    }
                    for record in records
                ],
            )
        except Exception as exc:
            return _failure(exc)

    @mcp.tool(name="spec_update")
    async def spec_update(
        project_id: str,
        patch: dict[str, Any],
        expected_revision: int | None = None,
    ) -> dict[str, Any]:
        """Deep-merge a structured physics-spec patch and invalidate stale gates."""
        record: ProjectRecord | None = None
        try:
            record = store.update_spec(
                project_id, patch, expected_revision=expected_revision
            )
            return _ok_envelope(record, project=_project_summary(record))
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="spec_validate")
    async def spec_validate(project_id: str) -> dict[str, Any]:
        """Check structural completeness and Pint unit balance; advance to SPEC_READY."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            from physim_mcp.symbolic.pint_checker import validate_spec

            valid, issues, si_params = validate_spec(record.spec)
            if not valid:
                return _error_envelope(
                    "spec_invalid",
                    "the spec has validation errors; fix the reported issues and re-run "
                    "spec_validate",
                    record=record,
                    issues=issues,
                    valid=False,
                    si_parameters=si_params,
                )
            target = WorkflowStage(max(int(record.stage), int(WorkflowStage.SPEC_READY)))
            if record.stage != target:
                record.stage = target
                record = store.save_project(record, record.revision)
            return _ok_envelope(
                record,
                valid=True,
                issues=[_issue_payload(issue) for issue in issues],
                si_parameters=si_params,
            )
        except Exception as exc:
            return _failure(exc, record)

    # -- Symbolic & UFL ------------------------------------------------------
    @mcp.tool(name="symbolic_analyze")
    async def symbolic_analyze(project_id: str) -> dict[str, Any]:
        """Run SymPy analysis and regenerate symbolic/weak_form.py deterministically."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            from physim_mcp.symbolic.pint_checker import validate_spec

            valid, issues, _ = validate_spec(record.spec)
            if not valid:
                return _error_envelope(
                    "spec_invalid",
                    "symbolic_analyze cannot run while the spec has validation errors; "
                    "fix the reported issues and re-run spec_validate.",
                    record=record,
                    issues=issues,
                )
            project_dir = store.project_dir(project_id)
            previous_hash = record.weak_form_hash
            artifact, source, digest = build_symbolic_artifacts(project_dir, record.spec)
            persist_symbolic_artifacts(project_dir, record.spec, artifact, source, digest)
            record.symbolic = artifact
            record.weak_form_hash = digest
            record.weak_form_override = False
            if digest != previous_hash:
                record.stage = WorkflowStage.EQUATION_REVIEW
            else:
                record.stage = WorkflowStage(
                    max(int(record.stage), int(WorkflowStage.EQUATION_REVIEW))
                )
            saved = store.save_project(record, record.revision)
            return _ok_envelope(
                saved,
                symbolic=_symbolic_summary(saved.symbolic),
                weak_form_path=str(weak_form_path(project_dir)),
                gate_a_invalidated=saved.gate_a_approval is None,
            )
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="weak_form_override")
    async def weak_form_override(project_id: str, source: str) -> dict[str, Any]:
        """Validate and install a custom ``build_forms(ctx)`` UFL module (resets Gate A)."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            project_dir = store.project_dir(project_id)
            target = weak_form_path(project_dir)
            from physim_mcp.symbolic.override import validate_and_save_override

            try:
                # Static AST validation only: user Python must not run inside the
                # MCP server before the user approved Gate A (spec §3).  The
                # synthetic-mesh dry run happens in confirm_gate_a.
                digest, issues = validate_and_save_override(
                    source, target, spec=record.spec, run_dry_run=False
                )
            except ValueError as exc:
                return _error_envelope("invalid_override", str(exc), record=record)
            errors = [issue for issue in issues if issue.severity == "error"]
            if errors:
                return _error_envelope(
                    "invalid_override",
                    "the custom weak-form override failed validation: "
                    + "; ".join(issue.message for issue in errors),
                    record=record,
                    issues=issues,
                )
            fresh = store.get_project(project_id)
            if fresh.spec_hash != record.spec_hash:
                return _error_envelope(
                    "revision_conflict",
                    "the spec changed while the override was being validated; re-submit "
                    "the override against the current spec.",
                    record=fresh,
                )
            fresh.weak_form_hash = digest
            fresh.weak_form_override = True
            if fresh.symbolic is None:
                fresh.symbolic = SymbolicArtifact(spec_hash=hash_canonical(fresh.spec))
            fresh.symbolic.spec_hash = hash_canonical(fresh.spec)
            fresh.symbolic.weak_form_hash = digest
            fresh.symbolic.weak_form_source_path = target
            setattr(fresh.symbolic, "is_custom_override", True)
            setattr(fresh.symbolic, "is_custom_unverified", True)
            store.invalidate_downstream(fresh, WorkflowStage.EQUATION_REVIEW)
            fresh.stage = WorkflowStage.EQUATION_REVIEW
            saved = store.save_project(fresh, fresh.revision)
            return _ok_envelope(
                saved,
                weak_form_path=str(target),
                weak_form_hash=digest,
                custom_override=True,
                issues=[_issue_payload(issue) for issue in issues],
            )
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="symbolic_confirm")
    async def symbolic_confirm(
        project_id: str,
        note: str,
        accepted_reductions: list[str] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Gate A: lock the approved equations and accepted physics reductions."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            saved = await confirm_gate_a(
                store,
                project_id,
                note,
                accepted_reductions,
                ctx=ctx,
            )
            return _ok_envelope(
                saved,
                confirmed=True,
                accepted_reductions=list(saved.spec.accepted_reductions),
                weak_form_path=str(weak_form_path(store.project_dir(project_id))),
            )
        except Exception as exc:
            return _failure(exc, record)

    # -- CAD & Geometry ------------------------------------------------------
    @mcp.tool(name="geometry_build")
    async def geometry_build(
        project_id: str,
        mode: str,
        payload: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Build parametric geometry (``solidcraft_commands`` or ``gmsh_native``)."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            require_gate_a(record)
            project_dir = store.project_dir(project_id)
            from physim_mcp.geometry.service import geometry_build as build_geometry

            before = _upstream_hashes(record)
            artifact = await build_geometry(
                project_dir, mode, payload or {}, spec=record.spec
            )
            fresh = store.get_project(project_id)
            require_gate_a(fresh)
            # Publishing geometry built from an older spec must never overwrite a
            # newer spec's state: anything that changed the upstream identity
            # while the build ran is a conflict.
            _assert_upstream_unchanged(before, fresh, ("spec_hash", "weak_form_hash"))
            fresh.geometry = artifact
            fresh.geometry_hash = artifact.geometry_hash
            store.invalidate_downstream(fresh, WorkflowStage.GEOMETRY_READY)
            fresh.stage = WorkflowStage.GEOMETRY_READY
            saved = store.save_project(fresh, fresh.revision)
            return _ok_envelope(saved, geometry=_geometry_summary(artifact))
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="geometry_import")
    async def geometry_import(project_id: str, source_path: str) -> dict[str, Any]:
        """Import a desktop-edited ``.sc`` or ``.step`` file into the project."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            require_gate_a(record)
            project_dir = store.project_dir(project_id)
            from physim_mcp.geometry.service import geometry_import as import_geometry

            before = _upstream_hashes(record)
            artifact = await import_geometry(project_dir, source_path, spec=record.spec)
            fresh = store.get_project(project_id)
            require_gate_a(fresh)
            _assert_upstream_unchanged(before, fresh, ("spec_hash", "weak_form_hash"))
            fresh.geometry = artifact
            fresh.geometry_hash = artifact.geometry_hash
            store.invalidate_downstream(fresh, WorkflowStage.GEOMETRY_READY)
            fresh.stage = WorkflowStage.GEOMETRY_READY
            saved = store.save_project(fresh, fresh.revision)
            return _ok_envelope(saved, geometry=_geometry_summary(artifact))
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="geometry_inspect")
    async def geometry_inspect(project_id: str) -> dict[str, Any]:
        """Report bodies, volumes, bounding boxes and parameter-sweep eligibility."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            project_dir = store.project_dir(project_id)
            from physim_mcp.geometry.service import geometry_inspect as inspect_geometry

            try:
                report = await inspect_geometry(project_dir, spec=record.spec)
            except FileNotFoundError as exc:
                return _error_envelope("geometry_not_found", str(exc), record=record)
            warnings = list(report.get("warnings") or [])
            if record.geometry_hash and report.get("geometry_hash") != record.geometry_hash:
                warnings.append(
                    "geometry/source_meta.json does not match the recorded geometry_hash; "
                    "rebuild or re-import the geometry before Gate B"
                )
            return _ok_envelope(
                record,
                geometry=report,
                matches_record=bool(
                    record.geometry_hash
                    and report.get("geometry_hash") == record.geometry_hash
                ),
                warnings=warnings,
            )
        except Exception as exc:
            return _failure(exc, record)

    # -- Mesh & BC -----------------------------------------------------------
    @mcp.tool(name="mesh_generate")
    async def mesh_generate(
        project_id: str,
        mesh_size: float | None = None,
        local_refinements: list[dict[str, Any]] | None = None,
    ) -> dict[str, Any]:
        """Build the conformal multi-region mesh and bind the BC/interface tags."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            require_gate_a(record)
            if record.geometry is None or not record.geometry_hash:
                return _error_envelope(
                    "geometry_required",
                    "mesh_generate requires a built or imported geometry; call "
                    "geometry_build or geometry_import first.",
                    record=record,
                )
            project_dir = store.project_dir(project_id)
            from physim_mcp.mesh.mesher import generate_mesh

            before = _upstream_hashes(record)
            artifact = generate_mesh(
                project_dir,
                record.spec,
                record.geometry,
                mesh_size=mesh_size,
                local_refinements=local_refinements,
            )
            fresh = store.get_project(project_id)
            require_gate_a(fresh)
            _assert_upstream_unchanged(
                before, fresh, ("spec_hash", "weak_form_hash", "geometry_hash")
            )
            fresh.mesh = artifact
            fresh.mesh_hash = artifact.mesh_hash
            store.invalidate_downstream(fresh, WorkflowStage.MESH_BC_REVIEW)
            fresh.stage = WorkflowStage.MESH_BC_REVIEW
            saved = store.save_project(fresh, fresh.revision)
            return _ok_envelope(saved, mesh=_mesh_summary(artifact))
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="geometry_confirm")
    async def geometry_confirm(
        project_id: str,
        note: str,
        sweep_envelope: dict[str, Any] | None = None,
        ctx: Context | None = None,
    ) -> dict[str, Any]:
        """Gate B: lock the approved geometry, mesh and BC/interface map."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            saved = await confirm_gate_b(
                store, project_id, note, sweep_envelope, ctx=ctx
            )
            return _ok_envelope(
                saved,
                confirmed=True,
                sweep_envelope=(
                    (saved.metadata or {}).get("sweep_envelope") if sweep_envelope else None
                ),
            )
        except Exception as exc:
            return _failure(exc, record)

    # -- Simulation ----------------------------------------------------------
    @mcp.tool(name="sim_run")
    async def sim_run(
        project_id: str,
        solver_options: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Launch a detached single simulation (steady or transient)."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            require_gate_a(record)
            project_dir = store.project_dir(project_id)
            require_gate_b(record, project_dir)

            from physim_mcp.runtime.worker import submit_sim_job as submit
            from physim_mcp.solver import default_registry

            registry = default_registry(solver_options=solver_options or {})
            adapter = registry.find_for_domain(record.spec.domain)
            run_id = uuid4().hex[:12]
            run_dir = project_dir / "runs" / run_id
            run_dir.mkdir(parents=True, exist_ok=True)
            assert record.mesh is not None  # require_gate_b guarantees it
            plan = adapter.prepare_run(
                record.spec, record.mesh, record.symbolic, run_dir
            )
            plan.run_id = run_id
            plan.project_id = project_id
            plan.run_dir = run_dir
            plan.fields_dir = run_dir / "fields"
            plan.geometry_hash = record.geometry_hash
            plan.mesh_hash = record.mesh_hash
            plan.spec_hash = hash_canonical(record.spec)
            plan.weak_form_hash = record.weak_form_hash
            write_json_atomic(run_dir / "plan.json", plan)
            job = submit(
                project_id,
                spec=record.spec,
                plan=plan,
                geometry=record.geometry,
                mesh=record.mesh,
                workspace_root=store.root,
                run_id=run_id,
                solver_options=solver_options or {},
            )
            try:
                fresh = _mutate_project(
                    store,
                    project_id,
                    lambda current: _record_launched_job(current, job),
                )
            except Exception as exc:
                return _failure(
                    exc,
                    _safe_get(store, project_id) or record,
                    job=_job_summary(job),
                    run_id=run_id,
                )
            return _ok_envelope(
                fresh or _safe_get(store, project_id) or record,
                job=_job_summary(job),
                run_id=run_id,
            )
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="sim_sweep")
    async def sim_sweep(
        project_id: str,
        sweep_envelope: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        """Launch a detached parameter sweep after pre-validating sweep eligibility."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            require_gate_a(record)
            require_gate_b(record, store.project_dir(project_id))
            envelope = _resolve_sweep_envelope(record, sweep_envelope)
            _validate_sweep_envelope(record, envelope)

            from physim_mcp.runtime.worker import submit_sim_job as submit

            assert record.mesh is not None  # require_gate_b guarantees it
            run_id = uuid4().hex[:12]
            job = submit(
                project_id,
                spec=record.spec,
                sweep=envelope,
                geometry=record.geometry,
                mesh=record.mesh,
                workspace_root=store.root,
                run_id=run_id,
            )
            try:
                fresh = _mutate_project(
                    store,
                    project_id,
                    lambda current: _record_launched_job(current, job),
                )
            except Exception as exc:
                return _failure(
                    exc,
                    _safe_get(store, project_id) or record,
                    job=_job_summary(job),
                    run_id=str(job.get("run_id") or run_id),
                )
            return _ok_envelope(
                fresh or _safe_get(store, project_id) or record,
                job=_job_summary(job),
                sweep=envelope.model_dump(mode="json"),
            )
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="sim_status")
    async def sim_status(job_id: str) -> dict[str, Any]:
        """Query detached-worker progress and liveness (works across MCP restarts)."""
        record: ProjectRecord | None = None
        try:
            job = get_job_status(store.root, job_id)
            project_id = str(job.get("project_id") or "")
            record = _safe_get(store, project_id) if project_id else None
            run_id = str(job.get("run_id") or "")
            if (
                record is not None
                and str(job.get("status")) == RunStatus.COMPLETED.value
                and run_id
                and run_id == record.last_run_id
            ):
                record = _reconcile_solved(store, project_id, run_id) or record
            return _ok_envelope(record, job=_job_summary(job))
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="sim_cancel")
    async def sim_cancel(job_id: str) -> dict[str, Any]:
        """Terminate a detached running job cleanly by process group."""
        record: ProjectRecord | None = None
        try:
            job = cancel_job(store.root, job_id)
            project_id = str(job.get("project_id") or "")
            record = _safe_get(store, project_id) if project_id else None
            run_id = str(job.get("run_id") or "")
            if (
                record is not None
                and str(job.get("status")) == RunStatus.COMPLETED.value
                and run_id
                and run_id == record.last_run_id
            ):
                record = _reconcile_solved(store, project_id, run_id) or record
            if job.get("cancel_error"):
                return _error_envelope(
                    "cancel_failed",
                    str(job.get("cancel_error")),
                    record=record,
                    job=_job_summary(job),
                )
            return _ok_envelope(record, job=_job_summary(job))
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="sim_results")
    async def sim_results(project_id: str, run_id: str | None = None) -> dict[str, Any]:
        """Fetch structured KPIs, metrics, diagnostics and artifact paths for a run."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            target = str(run_id or record.last_run_id or "")
            if not target:
                return _error_envelope(
                    "run_not_found",
                    f"project {project_id!r} has no recorded runs yet; call sim_run or "
                    "sim_sweep first.",
                    record=record,
                )
            project_dir = store.project_dir(project_id)
            try:
                target = _validate_run_id(project_dir, target)
            except ValueError as exc:
                return _error_envelope("invalid_run_id", str(exc), record=record)
            is_current = target == (record.last_run_id or "")
            manifest = _run_manifest(project_dir, target)
            if manifest is None:
                return _missing_manifest_failure(
                    store, record, target, is_current=is_current
                )
            status = str(manifest.get("status") or "")
            failure = _run_status_failure(record, target, manifest, is_current=is_current)
            if failure is not None:
                return failure
            if is_current and status == RunStatus.COMPLETED.value:
                record = _reconcile_solved(store, project_id, target) or record
            run_dir = project_dir / "runs" / target
            metrics_path = run_dir / "metrics.json"
            metrics: dict[str, Any] = {}
            if metrics_path.is_file():
                try:
                    metrics = read_json(metrics_path)
                except (ValueError, OSError):
                    metrics = {}
            return _ok_envelope(
                record,
                run_id=target,
                status=status,
                is_current_run=is_current,
                converged=manifest.get("converged"),
                kpis=manifest.get("kpis") or {},
                metrics=manifest.get("metrics") or {},
                diagnostics=manifest.get("diagnostics") or {},
                conservation_errors=manifest.get("conservation_errors") or {},
                bounds_violations=manifest.get("bounds_violations") or {},
                error=manifest.get("error"),
                warnings=manifest.get("warnings") or [],
                sweep={
                    "table": metrics.get("sweep_table") or manifest.get("sweep_table") or [],
                    "sensitivities": metrics.get("sensitivities")
                    or manifest.get("sensitivities")
                    or {},
                    "sensitivity_ranking": metrics.get("sensitivity_ranking")
                    or manifest.get("sensitivity_ranking")
                    or {},
                    "pareto_frontier": metrics.get("pareto_frontier")
                    or manifest.get("pareto_frontier")
                    or [],
                    "pareto_objectives": metrics.get("pareto_objectives")
                    or manifest.get("pareto_objectives")
                    or [],
                },
                artifacts={
                    "run_dir": str(run_dir),
                    "manifest": str(run_dir / "manifest.json"),
                    "metrics": str(metrics_path) if metrics_path.is_file() else None,
                    "plan": str(run_dir / "plan.json") if (run_dir / "plan.json").is_file() else None,
                    "log": str(run_dir / "log.txt") if (run_dir / "log.txt").is_file() else None,
                    "fields_dir": str(run_dir / "fields")
                    if (run_dir / "fields").is_dir()
                    else None,
                },
            )
        except Exception as exc:
            return _failure(exc, record)

    # -- Visualization -------------------------------------------------------
    @mcp.tool(name="viz_publish")
    async def viz_publish(
        project_id: str,
        run_id: str | None = None,
        port: int | None = None,
    ) -> dict[str, Any]:
        """Build the viz bundle and ensure the detached viewer daemon is live."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            target = str(run_id or record.last_run_id or "")
            if not target:
                return _error_envelope(
                    "run_not_found",
                    f"project {project_id!r} has no completed run to visualize; call sim_run "
                    "or sim_sweep first.",
                    record=record,
                )
            project_dir = store.project_dir(project_id)
            try:
                target = _validate_run_id(project_dir, target)
            except ValueError as exc:
                return _error_envelope("invalid_run_id", str(exc), record=record)
            is_current = target == (record.last_run_id or "")
            manifest = _run_manifest(project_dir, target)
            if manifest is None:
                return _missing_manifest_failure(
                    store, record, target, is_current=is_current
                )
            status = str(manifest.get("status") or "")
            failure = _run_status_failure(record, target, manifest, is_current=is_current)
            if failure is not None:
                return failure

            from physim_mcp.viz.bundler import build_viz_bundle
            from physim_mcp.viz.daemon import ensure_viewer_daemon

            try:
                bundle, snapshots = build_viz_bundle(project_dir, target)
            except FileNotFoundError as exc:
                return _error_envelope(
                    "run_not_found", str(exc), record=record, run_id=target
                )
            try:
                viewer = ensure_viewer_daemon(
                    store.root,
                    preferred_port=(
                        port if port is not None else get_config().default_viewer_port
                    ),
                    project_id=project_id,
                    run_id=target,
                )
            except Exception as exc:
                return _error_envelope(
                    "viewer_unavailable",
                    f"could not start the viewer daemon: {type(exc).__name__}: {exc}",
                    record=record,
                    run_id=target,
                )
            published = {
                key: viewer.get(key)
                for key in (
                    "url",
                    "host",
                    "port",
                    "pid",
                    "project_url",
                    "revision",
                    "started",
                    "warning",
                )
                if key in viewer
            }
            fresh = store.get_project(project_id)
            # Re-check against the latest record: a newer job may have launched
            # while the bundle/viewer were being prepared.
            is_current_now = target == (fresh.last_run_id or "")
            metadata = dict(fresh.metadata or {})
            metadata["viz"] = {
                "run_id": target,
                "status": status,
                "is_current_run": is_current_now,
                "bundle_path": str(project_dir / "viz" / "viz_bundle.json"),
                "snapshots": [str(path) for path in snapshots],
                "viewer": published,
                "published_at": utcnow().isoformat(),
            }
            fresh.metadata = metadata
            if is_current_now:
                if target not in fresh.run_ids:
                    fresh.run_ids = [*fresh.run_ids, target]
                if status == RunStatus.COMPLETED.value:
                    fresh.stage = WorkflowStage.VISUALIZED
            saved = store.save_project(fresh, fresh.revision)
            return _ok_envelope(
                saved,
                viewer=published,
                url=published.get("url"),
                run_id=target,
                status=status,
                is_current_run=is_current_now,
                stage_advanced=bool(
                    is_current_now and status == RunStatus.COMPLETED.value
                ),
                bundle={
                    "run_id": target,
                    "status": bundle.status.value,
                    "meshes": sorted(bundle.meshes),
                    "fields": [field.name for field in bundle.fields],
                    "series": [series.name for series in bundle.series],
                    "tables": [table.name for table in bundle.tables],
                },
                snapshots=[str(path) for path in snapshots],
            )
        except Exception as exc:
            return _failure(exc, record)

    @mcp.tool(name="viz_export_html")
    async def viz_export_html(
        project_id: str,
        run_id: str | None = None,
        max_size_mb: float = 20.0,
    ) -> dict[str, Any]:
        """Export a self-contained offline ``viz/report.html`` for a run."""
        record: ProjectRecord | None = None
        try:
            record = store.get_project(project_id)
            target = str(run_id or record.last_run_id or "")
            if not target:
                return _error_envelope(
                    "run_not_found",
                    f"project {project_id!r} has no completed run to export; call sim_run "
                    "or sim_sweep first.",
                    record=record,
                )
            project_dir = store.project_dir(project_id)
            try:
                target = _validate_run_id(project_dir, target)
            except ValueError as exc:
                return _error_envelope("invalid_run_id", str(exc), record=record)
            is_current = target == (record.last_run_id or "")
            manifest = _run_manifest(project_dir, target)
            if manifest is None:
                return _missing_manifest_failure(
                    store, record, target, is_current=is_current
                )
            status = str(manifest.get("status") or "")
            failure = _run_status_failure(record, target, manifest, is_current=is_current)
            if failure is not None:
                return failure

            from physim_mcp.viz.export_html import (
                ExportBudgetExceeded,
                export_standalone_html,
            )

            try:
                result = export_standalone_html(project_dir, target, max_size_mb)
            except ExportBudgetExceeded as exc:
                return _error_envelope(
                    "export_budget_exceeded", str(exc), record=record, run_id=target
                )
            except ValueError as exc:
                return _error_envelope(
                    "invalid_export_request", str(exc), record=record, run_id=target
                )
            fresh = store.get_project(project_id)
            is_current_now = target == (fresh.last_run_id or "")
            metadata = dict(fresh.metadata or {})
            metadata["viz_html"] = {
                **_jsonable(result),
                "status": status,
                "is_current_run": is_current_now,
            }
            fresh.metadata = metadata
            if is_current_now:
                if target not in fresh.run_ids:
                    fresh.run_ids = [*fresh.run_ids, target]
                if status == RunStatus.COMPLETED.value:
                    fresh.stage = WorkflowStage.VISUALIZED
            saved = store.save_project(fresh, fresh.revision)
            return _ok_envelope(
                saved,
                run_id=target,
                status=status,
                is_current_run=is_current_now,
                stage_advanced=bool(
                    is_current_now and status == RunStatus.COMPLETED.value
                ),
                export=_jsonable(result),
            )
        except Exception as exc:
            return _failure(exc, record)

    return mcp


def _reconcile_solved(
    store: WorkspaceStore, project_id: str, run_id: str
) -> ProjectRecord | None:
    """Advance the project to SOLVED after its *current* run completed.

    Only the run the project currently points at may advance the stage: a late
    completion of an older job must never overwrite ``last_run_id`` or claim
    that the latest (possibly cancelled) run was solved.  The run must also
    still describe the *current* project (both gates approved and the recorded
    ``spec/weak_form/geometry/mesh`` hashes unchanged) - a job launched before
    the user edited the project must not mark the edited project as solved.
    """
    project_dir = store.project_dir(project_id)
    manifest = _run_manifest(project_dir, run_id) or {}

    def mutate(record: ProjectRecord) -> bool:
        changed = False
        if run_id and run_id not in record.run_ids:
            record.run_ids = [*record.run_ids, run_id]
            changed = True
        if run_id and record.last_run_id is None:
            record.last_run_id = run_id
            changed = True
        solved_ok = (
            run_id
            and run_id == record.last_run_id
            and record.stage < WorkflowStage.SOLVED
            and bool(record.gate_a_approved)
            and bool(record.gate_b_approved)
            and not _manifest_superseded(record, manifest)
        )
        if solved_ok:
            record.stage = WorkflowStage.SOLVED
            changed = True
        return changed

    return _mutate_project(store, project_id, mutate)


def _manifest_superseded(
    record: ProjectRecord, manifest: Mapping[str, Any]
) -> bool:
    """True when a run manifest describes a project state that no longer exists."""
    if not manifest:
        return True
    current = _upstream_hashes(record)
    recorded = {
        name: str(manifest.get(name) or "") for name in current
    }
    for name, expected in current.items():
        value = recorded.get(name, "")
        if value and expected and value != expected:
            return True
    return False


def main() -> None:
    """Console-script entrypoint: run the FastMCP stdio server."""
    create_mcp_server().run(transport="stdio", show_banner=False)


if __name__ == "__main__":  # pragma: no cover - exercised through the console script
    main()
