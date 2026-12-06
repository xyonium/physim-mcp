"""Parameter sweeps over the frozen PhySim run plan: grid, LHS, Pareto, sensitivity.

A sweep re-uses everything that is expensive and invariant:

* **material / operating sweeps** keep the compiled :class:`~physim_mcp.schemas.artifacts.MeshArtifact`
  and the generated weak-form source, change only declared parameter values, and
  solve one point per directory under ``runs/<run_id>/points/point_<idx>/``;
* **parametric geometry sweeps** rebuild the approved geometry (``.sc`` timeline
  or ``gmsh_native`` definition), re-mesh that point, and *require* the new
  mesh's subdomain/boundary/interface tag sets and exterior coverage to match
  the Gate-B baseline envelope.  A detached interface, a missing tag, or a
  changed topology aborts the sweep loudly: it is never published as completed.

Results are persisted in three places so nothing depends on the caller staying
connected: each point's own ``manifest.json``/``metrics.json``, the sweep-level
``runs/<run_id>/manifest.json`` + ``metrics.json``, and (through the worker) the
job record.
"""

from __future__ import annotations

import asyncio
import copy
import itertools
import json
import math
import shutil
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

from physim_mcp.mesh.mesher import MeshBindingError, generate_mesh
from physim_mcp.schemas.artifacts import (
    GeometryArtifact,
    MeshArtifact,
    ProgressEvent,
    RunManifest,
    RunPlan,
    RunStatus,
    SimulationResult,
    utcnow,
)
from physim_mcp.schemas.spec import ProjectSpec, SweepEnvelopeSpec
from physim_mcp.store.workspace import write_json_atomic

__all__ = [
    "GRID_MODES",
    "LHS_MODES",
    "RunPlanFactory",
    "SweepAbortedError",
    "SweepCancelled",
    "SweepEligibilityError",
    "SweepError",
    "SweepPoint",
    "SweepRunner",
]

GRID_MODES = frozenset({"cartesian", "grid", "grid_1d", "grid_2d"})
LHS_MODES = frozenset({"lhs", "latin_hypercube", "latin_hypercube_sampling"})

#: Operating-point aliases that are not declared ``ParameterDecl`` values.
_OPERATING_ALIASES = frozenset({"temperature", "T_operating", "T0"})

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
    "depth",
)


class SweepError(RuntimeError):
    """Base class for sweep failures."""


class SweepEligibilityError(ValueError, SweepError):
    """The requested sweep is not allowed by the geometry envelope/spec."""


class SweepCancelled(SweepError):
    """The caller cancelled the sweep between points."""

    def __init__(self, message: str, *, run_id: str = "") -> None:
        super().__init__(message)
        self.run_id = run_id


class SweepAbortedError(SweepError):
    """A point broke the approved topology/predicate envelope; the sweep stopped.

    The manifest has already been written as ``PARTIAL`` (some earlier points
    completed) or ``FAILED`` (nothing completed) before this is raised.
    """

    def __init__(
        self,
        message: str,
        *,
        status: RunStatus,
        run_id: str,
        manifest_path: Path,
        metrics_path: Path,
        completed_points: int,
        total_points: int,
        point: "SweepPoint | None" = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.run_id = run_id
        self.manifest_path = manifest_path
        self.metrics_path = metrics_path
        self.completed_points = completed_points
        self.total_points = total_points
        self.point = point


class _FatalPoint(SweepError):
    """Internal: a point failure that must abort the whole sweep."""

    def __init__(self, message: str, *, reason: str, point: "SweepPoint") -> None:
        super().__init__(message)
        self.reason = reason
        self.point = point


@dataclass
class SweepPoint:
    """One sampled parameter combination and its outcome."""

    index: int
    values: dict[str, float] = field(default_factory=dict)
    status: RunStatus = RunStatus.RUNNING
    kpis: dict[str, float] = field(default_factory=dict)
    metrics: dict[str, float] = field(default_factory=dict)
    run_id: str = ""
    run_dir: Path | None = None
    error: str | None = None

    def as_row(self) -> dict[str, Any]:
        """Return the JSON row persisted in ``sweep_table``/``metrics.json``."""
        return {
            "index": self.index,
            "status": self.status.value,
            "values": {name: float(value) for name, value in self.values.items()},
            "kpis": dict(self.kpis),
            "run_id": self.run_id,
            "run_dir": str(self.run_dir) if self.run_dir is not None else None,
            "error": self.error,
        }


# ---------------------------------------------------------------------------
# Plan factory: mesh reuse + per-point spec cloning
# ---------------------------------------------------------------------------
class RunPlanFactory:
    """Freeze one :class:`RunPlan` per sweep point into its own directory."""

    def __init__(
        self,
        spec: ProjectSpec,
        mesh: MeshArtifact | None,
        runs_root: str | Path,
        *,
        adapter: Any | None = None,
        symbolic: Any | None = None,
    ) -> None:
        if not isinstance(spec, ProjectSpec):
            raise TypeError(f"RunPlanFactory expects a ProjectSpec, got {type(spec).__name__}")
        self.spec = spec
        self.mesh = mesh
        self.runs_root = Path(runs_root).expanduser()
        self.adapter = adapter if adapter is not None else _default_adapter()
        self.symbolic = symbolic

    # -- spec mutation -----------------------------------------------------
    def spec_for(self, values: Mapping[str, float]) -> ProjectSpec:
        """Return a deep copy of the spec with ``values`` applied to its parameters."""
        point_spec = self.spec.model_copy(deep=True)
        declared = {parameter.name for parameter in point_spec.parameters}
        for name, value in values.items():
            numeric = _finite_float(value, context=f"sweep value for {name!r}")
            if name in declared:
                for parameter in point_spec.parameters:
                    if parameter.name == name:
                        parameter.value = numeric
                        break
            elif name in _OPERATING_ALIASES:
                point_spec.operating_point.temperature = numeric
            else:
                raise SweepEligibilityError(
                    f"swept parameter {name!r} is neither a declared spec parameter "
                    f"({sorted(declared)}) nor an operating-point alias "
                    f"({sorted(_OPERATING_ALIASES)}); geometry parameters are handled "
                    "by SweepRunner's geometry path"
                )
        return point_spec

    # -- plan creation -----------------------------------------------------
    def plan_for_point(
        self,
        index: int,
        values: Mapping[str, float],
        *,
        sweep_run_id: str,
        mesh: MeshArtifact | None = None,
        spec: ProjectSpec | None = None,
    ) -> tuple[RunPlan, Path]:
        """Prepare a point run dir and return ``(plan, point_dir)``."""
        point_spec = spec if spec is not None else self.spec_for(values)
        point_mesh = mesh if mesh is not None else self.mesh
        if point_mesh is None:
            raise SweepEligibilityError(
                f"sweep point {index} has no mesh artifact; material/operating sweeps "
                "need the frozen MeshArtifact from Gate B"
            )
        point_dir = self.runs_root / sweep_run_id / "points" / f"point_{index:03d}"
        point_dir.mkdir(parents=True, exist_ok=True)
        plan = self.adapter.prepare_run(point_spec, point_mesh, self.symbolic, point_dir)
        plan.run_id = f"{sweep_run_id}-p{index:03d}"
        plan.metadata.setdefault(
            "sweep_point",
            {"index": int(index), "values": {k: float(v) for k, v in values.items()}},
        )
        write_json_atomic(point_dir / "plan.json", plan)
        return plan, point_dir


# ---------------------------------------------------------------------------
# Sweep runner
# ---------------------------------------------------------------------------
class SweepRunner:
    """Execute an approved :class:`SweepEnvelopeSpec` point by point.

    Parameters
    ----------
    spec:
        The frozen project spec (its ``sweep_envelope`` is the fallback approval).
    geometry:
        The built/imported geometry artifact.  Required for geometric sweeps.
    mesh:
        The Gate-B baseline mesh.  Material sweeps reuse it directly; geometric
        sweeps compare every regenerated mesh against its tag envelope.
    envelope:
        The approved sweep envelope.  Defaults to ``spec.sweep_envelope``.
    project_dir:
        Directory that owns ``project.json`` and ``runs/``.
    run_id:
        Sweep run id (the worker passes the id recorded in the job file).
    adapter, symbolic:
        Solver adapter and optional symbolic artifact (weak-form source reuse).
    progress_cb:
        Called with a :class:`ProgressEvent` after every point.
    cancel_event:
        Any object with ``is_set()``; checked between points so ``SIGTERM`` can
        stop the sweep without killing an in-flight solve.
    """

    def __init__(
        self,
        *,
        spec: ProjectSpec,
        geometry: GeometryArtifact | None = None,
        mesh: MeshArtifact | None = None,
        envelope: SweepEnvelopeSpec | Mapping[str, Any] | None = None,
        project_dir: str | Path,
        project_id: str | None = None,
        run_id: str | None = None,
        adapter: Any | None = None,
        symbolic: Any | None = None,
        solver_options: Mapping[str, Any] | None = None,
        progress_cb: Callable[[ProgressEvent], None] | None = None,
        cancel_event: Any | None = None,
    ) -> None:
        if not isinstance(spec, ProjectSpec):
            raise TypeError(f"SweepRunner expects a ProjectSpec, got {type(spec).__name__}")
        self.spec = spec
        self.geometry = geometry
        self.mesh = mesh
        self.project_dir = Path(project_dir).expanduser().resolve()
        self.project_id = project_id or spec.name or "project"
        self.run_id = run_id or _new_run_id()
        self.adapter = adapter if adapter is not None else _default_adapter(solver_options)
        self.symbolic = symbolic
        self.progress_cb = progress_cb
        self.cancel_event = cancel_event

        resolved = envelope if envelope is not None else spec.sweep_envelope
        if resolved is None:
            raise SweepEligibilityError(
                "a sweep needs an approved SweepEnvelopeSpec (spec.sweep_envelope is "
                "unset and no envelope was supplied)"
            )
        self.envelope = (
            resolved
            if isinstance(resolved, SweepEnvelopeSpec)
            else SweepEnvelopeSpec.model_validate(dict(resolved))
        )
        self.mode = self.envelope.mode
        if self.mode not in GRID_MODES | LHS_MODES:
            raise SweepEligibilityError(
                f"unsupported sweep mode {self.mode!r}; expected one of "
                f"{sorted(GRID_MODES | LHS_MODES)}"
            )

        self.parameter_names: list[str] = []
        self.points: list[SweepPoint] = []
        self._build_points()
        self._geometry_names = _geometry_parameter_names(self.geometry)
        self.geometry_sweep = self._validate_eligibility()

        if self.mesh is None and self.geometry_sweep:
            raise SweepEligibilityError(
                "a parametric geometry sweep needs the baseline Gate-B MeshArtifact so "
                "every regenerated mesh can be checked against its tag envelope"
            )
        # The top-level sweep record always describes the *approved baseline*
        # project.  Without this a sweep whose first grid point changes a
        # parameter (or rebuilds the geometry) would look stale to the
        # visualization hash gate, which compares against project.json.
        self.baseline_hashes = {
            "spec_hash": _canonical_spec_hash(self.spec),
            "weak_form_hash": _weak_form_hash(self.spec, symbolic),
            "geometry_hash": str(getattr(geometry, "geometry_hash", "") or ""),
            "mesh_hash": str(getattr(mesh, "mesh_hash", "") or ""),
        }
        self.runs_root = self.project_dir / "runs"
        self.run_dir = self.runs_root / self.run_id
        self.metrics_path = self.run_dir / "metrics.json"
        self.manifest_path = self.run_dir / "manifest.json"
        self._factory = RunPlanFactory(
            spec,
            mesh,
            self.runs_root,
            adapter=self.adapter,
            symbolic=symbolic,
        )
        self._completed: list[SweepPoint] = []
        self._failed: list[SweepPoint] = []
        self._topology_checks: list[dict[str, Any]] = []
        self._pending_abort_reason: str | None = None
        self._sweep_session: Any | None = None
        self._session_adapter = bool(
            getattr(self.adapter, "reuse_compiled_forms", False)
        ) and callable(getattr(self.adapter, "create_sweep_session", None))

    # -- point generation --------------------------------------------------
    def _build_points(self) -> None:
        envelope = self.envelope
        if self.mode in GRID_MODES:
            grid = {str(name): list(values) for name, values in envelope.parameters.items()}
            if self.mode == "grid_1d" and len(grid) != 1:
                raise SweepEligibilityError(
                    "mode 'grid_1d' needs exactly one swept parameter, got "
                    f"{sorted(grid)}; use mode='cartesian'/'grid' for an N-D grid"
                )
            if self.mode == "grid_2d" and len(grid) != 2:
                raise SweepEligibilityError(
                    "mode 'grid_2d' needs exactly two swept parameters, got "
                    f"{sorted(grid)}; use mode='cartesian'/'grid' for an N-D grid"
                )
            if not grid:
                raise SweepEligibilityError(
                    f"{self.mode} needs non-empty 'parameters' (name -> approved values)"
                )
            names = list(grid)
            for name, values in grid.items():
                if not values:
                    raise SweepEligibilityError(
                        f"sweep parameter {name!r} has an empty approved value grid"
                    )
                grid[name] = [
                    _finite_float(value, context=f"approved value for {name!r}")
                    for value in values
                ]
            self.parameter_names = names
            combinations = list(itertools.product(*(grid[name] for name in names)))
            self.points = [
                SweepPoint(index=index, values=dict(zip(names, combination)))
                for index, combination in enumerate(combinations)
            ]
        else:  # LHS
            bounds = self._lhs_bounds()
            self.parameter_names = list(bounds)
            samples = int(envelope.samples) if envelope.samples is not None else 0
            if samples <= 0:
                raise SweepEligibilityError(
                    "a Latin Hypercube sweep needs 'samples' (or 'max_points') >= 1"
                )
            columns = _latin_hypercube(len(bounds), samples, envelope.seed)
            lows = [bounds[name][0] for name in self.parameter_names]
            highs = [bounds[name][1] for name in self.parameter_names]
            points: list[SweepPoint] = []
            for index in range(samples):
                values = {
                    name: low + float(columns[index, position]) * (high - low)
                    for position, (name, low, high) in enumerate(
                        zip(self.parameter_names, lows, highs)
                    )
                }
                points.append(SweepPoint(index=index, values=values))
            self.points = points

        if not self.points:
            raise SweepEligibilityError("the sweep envelope produced zero points")
        if len(self.points) > int(envelope.max_points):
            raise SweepEligibilityError(
                f"the sweep would run {len(self.points)} points but the approved envelope "
                f"allows at most max_points={envelope.max_points}; narrow the grid/bounds or "
                "raise max_points with a fresh approval"
            )
        for point in self.points:
            self._validate_point_against_envelope(point)

    def _lhs_bounds(self) -> dict[str, tuple[float, float]]:
        envelope = self.envelope
        bounds: dict[str, tuple[float, float]] = {}
        for name, raw in (envelope.bounds or {}).items():
            low = _finite_float(raw[0], context=f"lower bound for {name!r}")
            high = _finite_float(raw[1], context=f"upper bound for {name!r}")
            if not high > low:
                raise SweepEligibilityError(
                    f"sweep parameter {name!r} needs lower < upper bounds, got "
                    f"({low!r}, {high!r})"
                )
            bounds[str(name)] = (low, high)
        if bounds:
            return bounds
        for name, values in (envelope.parameters or {}).items():
            numeric = [
                _finite_float(value, context=f"approved value for {name!r}")
                for value in values
            ]
            if not numeric:
                continue
            bounds[str(name)] = (min(numeric), max(numeric))
        if not bounds:
            raise SweepEligibilityError(
                "a Latin Hypercube sweep needs 'bounds' (name -> (low, high)) or a "
                "non-empty 'parameters' grid to derive them from"
            )
        for name, (low, high) in bounds.items():
            if not high > low:
                raise SweepEligibilityError(
                    f"Latin Hypercube needs a non-degenerate range for {name!r}, got "
                    f"({low!r}, {high!r})"
                )
        return bounds

    def _validate_point_against_envelope(self, point: SweepPoint) -> None:
        envelope = self.envelope
        for name, value in point.values.items():
            tol = max(1e-15, 1e-12 * max(1.0, abs(value)))
            if name in envelope.bounds:
                low, high = envelope.bounds[name]
                if value < float(low) - tol or value > float(high) + tol:
                    raise SweepEligibilityError(
                        f"point {point.index} sets {name}={value!r}, outside the approved "
                        f"bounds ({float(low)!r}, {float(high)!r})"
                    )
            approved = envelope.parameters.get(name)
            if approved:
                numeric = [float(item) for item in approved]
                low, high = min(numeric), max(numeric)
                allowed_tol = max(tol, 1e-12 * max(1.0, abs(low), abs(high)))
                if value < low - allowed_tol or value > high + allowed_tol:
                    raise SweepEligibilityError(
                        f"point {point.index} sets {name}={value!r}, outside the approved "
                        f"envelope [{low!r}, {high!r}]"
                    )
                if self.mode in GRID_MODES:
                    if not any(abs(value - item) <= allowed_tol for item in numeric):
                        raise SweepEligibilityError(
                            f"point {point.index} sets {name}={value!r}, which is not one of "
                            f"the approved grid values {numeric}"
                        )

    # -- eligibility -------------------------------------------------------
    def _validate_eligibility(self) -> bool:
        """Validate every swept name; return True when this is a geometry sweep."""
        declared = {parameter.name for parameter in self.spec.parameters}
        geometry_names = set(self._geometry_names)
        geometry_sweep = False
        for point in self.points:
            for name in point.values:
                if name in declared or name in _OPERATING_ALIASES:
                    continue
                geometry_sweep = True
                if self.geometry is None:
                    raise SweepEligibilityError(
                        f"swept parameter {name!r} is not a declared spec parameter and no "
                        "geometry artifact is attached; only material/operating parameters "
                        f"({sorted(declared)}) can be swept without geometry"
                    )
                # Capability first: a frozen STEP import must always produce the
                # actionable "no parametric timeline" guidance, even when its
                # discovered parameter set is empty (so the name is unknown too).
                eligibility = dict(self.geometry.sweep_eligibility or {})
                if not bool(eligibility.get("geometry_parametric", False)):
                    source = str(
                        self.geometry.source_kind or self.geometry.mode or "geometry"
                    ).strip()
                    reason = str(eligibility.get("reason") or "").strip()
                    raise SweepEligibilityError(
                        f"geometry parameter {name!r} cannot be swept: "
                        f"{reason or 'this geometry has no parametric timeline'}. "
                        "STEP (.step) imports are frozen B-reps with no parametric "
                        "timeline, so geometry cannot be rebuilt from them; re-import the "
                        "editable .sc design or rebuild gmsh_native geometry to sweep "
                        "geometry. Material/operating parameter sweeps remain eligible."
                        + (f" (source_kind={source!r})" if source else "")
                    )
                if name not in geometry_names:
                    raise SweepEligibilityError(
                        f"unknown sweep parameter {name!r}: not a declared spec parameter "
                        f"({sorted(declared)}), not an operating-point alias, and not a "
                        f"geometry parameter ({sorted(geometry_names)}). Fix the name or add "
                        "the parameter to the geometry definition before requesting an approval."
                    )
                if self.envelope.geometry_parametric is not True:
                    raise SweepEligibilityError(
                        f"geometry parameter {name!r} requires a SweepEnvelopeSpec with "
                        "geometry_parametric=True (the Gate-B approval did not authorize "
                        "geometry changes)"
                    )
        return geometry_sweep

    # -- execution ---------------------------------------------------------
    def run(self) -> SimulationResult:
        """Run every point (or abort/cancel) and persist manifest + metrics."""
        self._emit(stage="sweep", progress=0.0, message=f"starting {len(self.points)} points")
        self._write_outputs(
            self._result(RunStatus.RUNNING),
            status=RunStatus.RUNNING,
            error=None,
            abort_reason=None,
        )
        try:
            for point in self.points:
                self._raise_if_cancelled()
                try:
                    self._execute_point(point)
                except _FatalPoint as fatal:
                    return self._abort(fatal)
                except Exception as exc:  # solver/plan failure: record and continue
                    point.status = RunStatus.FAILED
                    point.error = f"{type(exc).__name__}: {exc}"
                    self._failed.append(point)
                    self._emit(
                        stage="sweep",
                        progress=self._progress,
                        message=f"point {point.index} failed: {exc}",
                    )
                    continue
                if point.status == RunStatus.COMPLETED:
                    self._completed.append(point)
                    self._emit(
                        stage="sweep",
                        progress=self._progress,
                        message=f"point {point.index} complete",
                        sweep_point=point.index,
                    )
                else:
                    if point not in self._failed:
                        self._failed.append(point)
                    self._emit(
                        stage="sweep",
                        progress=self._progress,
                        message=f"point {point.index} failed: {point.error}",
                        sweep_point=point.index,
                    )
        except SweepCancelled:
            raise

        status = self._terminal_status()
        result = self._result(status)
        self._write_outputs(result, status=status, error=result.error, abort_reason=None)
        return result

    def _execute_point(self, point: SweepPoint) -> None:
        try:
            if self.geometry_sweep:
                point_mesh = self._prepare_geometry_point(point)
                plan, point_dir = self._factory.plan_for_point(
                    point.index,
                    point.values,
                    sweep_run_id=self.run_id,
                    mesh=point_mesh,
                    spec=self._spec_for_geometry_point(point),
                )
            else:
                plan, point_dir = self._factory.plan_for_point(
                    point.index,
                    point.values,
                    sweep_run_id=self.run_id,
                    spec=self._factory.spec_for(point.values),
                )
        except (_FatalPoint, SweepEligibilityError):
            raise
        except Exception as exc:
            raise _FatalPoint(
                f"point {point.index} could not be planned: {exc}",
                reason="plan_error",
                point=point,
            ) from exc

        point.run_id = plan.run_id
        point.run_dir = point_dir
        try:
            result = self._execute_plan(plan, point)
        except Exception:
            point.run_id = plan.run_id
            point.run_dir = point_dir
            raise
        point.kpis = dict(result.kpis or {})
        point.metrics = dict(result.metrics or {})
        if result.status == RunStatus.COMPLETED and bool(getattr(result, "converged", True)):
            point.status = RunStatus.COMPLETED
            point.error = None
        else:
            point.status = (
                result.status
                if result.status in {RunStatus.PARTIAL, RunStatus.CANCELLED}
                else RunStatus.FAILED
            )
            point.error = _adapter_failure_message(result)

    def _execute_plan(self, plan: RunPlan, point: SweepPoint) -> SimulationResult:
        """Execute one plan through the reused compiled session or the adapter."""
        callback = self._point_progress(point)
        if not self.geometry_sweep and self._session_adapter:
            if self._sweep_session is None:
                self._sweep_session = self.adapter.create_sweep_session(plan, callback)
            return self._sweep_session.run_point(plan, callback)
        return self.adapter.execute(plan, callback)

    def _terminal_status(self) -> RunStatus:
        """Terminal sweep status derived solely from point outcomes."""
        if not self._failed and len(self._completed) == len(self.points):
            return RunStatus.COMPLETED
        if self._completed:
            return RunStatus.PARTIAL
        return RunStatus.FAILED

    def _spec_for_geometry_point(self, point: SweepPoint) -> ProjectSpec:
        """Geometry-only sweeps keep the spec (values are geometry dimensions)."""
        return self.spec

    def _prepare_geometry_point(self, point: SweepPoint) -> MeshArtifact:
        point_dir = self.runs_root / self.run_id / "points" / f"point_{point.index:03d}"
        geometry_dir = point_dir / "geometry"
        try:
            point_geometry = self._rebuild_geometry(point, geometry_dir)
            point_mesh = generate_mesh(
                point_dir,
                self.spec,
                point_geometry,
                mesh_size=self.mesh.mesh_size if self.mesh is not None else None,
            )
        except SweepEligibilityError as exc:
            raise _FatalPoint(
                f"point {point.index} geometry is outside the approved envelope: {exc}",
                reason="geometry_rebuild_error",
                point=point,
            ) from exc
        except MeshBindingError as exc:
            raise _FatalPoint(
                f"point {point.index} broke mesh/predicate binding: {exc}",
                reason="topology_or_predicate_error",
                point=point,
            ) from exc
        except Exception as exc:
            raise _FatalPoint(
                f"point {point.index} could not rebuild its geometry: {exc}",
                reason="geometry_rebuild_error",
                point=point,
            ) from exc

        try:
            self._verify_mesh_envelope(point, point_mesh)
        except MeshBindingError as exc:
            raise _FatalPoint(
                f"point {point.index} broke the baseline topology envelope: {exc}",
                reason="topology_or_predicate_error",
                point=point,
            ) from exc
        return point_mesh

    # -- geometry rebuild --------------------------------------------------
    def _rebuild_geometry(self, point: SweepPoint, geometry_dir: Path) -> GeometryArtifact:
        geometry = self.geometry
        if geometry is None:
            raise SweepEligibilityError("no geometry artifact is attached")
        geometry_dir.mkdir(parents=True, exist_ok=True)
        source_kind = str(geometry.source_kind or "").strip().lower()
        mode = str(geometry.mode or "").strip().lower()
        if geometry.native_spec or mode == "gmsh_native" or source_kind == "native":
            definition = _native_definition(geometry)
            updated = _apply_native_overrides(definition, point.values)
            from physim_mcp.geometry.gmsh_native import build_native_geometry

            return build_native_geometry(updated, geometry_dir)
        if geometry.model_sc is not None or source_kind in {"sc", "solidcraft"}:
            return self._rebuild_sc_geometry(point, geometry_dir)
        raise SweepEligibilityError(
            f"geometry parameter {sorted(point.values)!r} cannot be rebuilt: the attached "
            f"geometry has mode={mode!r}, source_kind={source_kind!r} and no editable "
            "native definition or .sc timeline"
        )

    def _rebuild_sc_geometry(self, point: SweepPoint, geometry_dir: Path) -> GeometryArtifact:
        geometry = self.geometry
        assert geometry is not None
        if geometry.model_sc is None:
            raise SweepEligibilityError(
                "the geometry has no model_sc; a SolidCraft sweep needs the editable .sc file"
            )
        source = Path(geometry.model_sc).expanduser()
        if not source.is_file():
            raise SweepEligibilityError(f"SolidCraft design not found at {source}")
        geometry_dir.mkdir(parents=True, exist_ok=True)
        copied = geometry_dir / "model.sc"
        shutil.copy2(source, copied)
        step_path = geometry_dir / "model.step"

        async def _rebuild() -> dict[str, Any]:
            from physim_mcp.geometry.solidcraft_bridge import SolidCraftSession

            async with SolidCraftSession(geometry_dir) as session:
                return await session.update_parameters_and_export(
                    copied, {name: float(value) for name, value in point.values.items()}, step_path
                )

        data = asyncio.run(_rebuild())
        artifact = geometry.model_copy(deep=True)
        artifact.model_sc = copied
        artifact.model_step = step_path
        artifact.geometry_hash = str(data.get("geometry_hash") or "")
        artifact.total_volume_m3 = float(data.get("total_volume_m3") or 0.0)
        artifact.bounding_box_m = dict(data.get("bounding_box_m") or {})
        artifact.parameters = dict(data.get("parameters") or {})
        artifact.body_names = [str(name) for name in data.get("body_names") or []]
        artifact.source_kind = "sc"
        artifact.mode = "solidcraft_commands"
        artifact.cad_unit = str(geometry.cad_unit or "mm")
        artifact.preview_pngs = []
        # The mesher binds STEP solids to declared names through the per-body
        # metadata, so the regenerated bodies must replace the baseline ones.
        artifact.source_meta = {
            "cad_unit": artifact.cad_unit,
            "bodies": list(data.get("bodies") or []),
            "original_source": str(geometry.model_sc) if geometry.model_sc else "",
        }
        return artifact

    def _verify_mesh_envelope(self, point: SweepPoint, point_mesh: MeshArtifact) -> None:
        baseline = self.mesh
        if baseline is None:  # pragma: no cover - guarded in __init__
            raise MeshBindingError("a geometry sweep needs a baseline mesh artifact")
        differences: list[str] = []
        for field_name in ("subdomain_tags", "boundary_tags", "interface_tags"):
            expected = set(getattr(baseline, field_name) or {})
            actual = set(getattr(point_mesh, field_name) or {})
            if expected != actual:
                differences.append(
                    f"{field_name}: missing={sorted(expected - actual)} "
                    f"unexpected={sorted(actual - expected)}"
                )
        tolerance = float(self.envelope.tolerances.get("exterior_coverage_fraction", 1e-9))
        coverage_delta = abs(
            float(point_mesh.exterior_coverage_fraction)
            - float(baseline.exterior_coverage_fraction)
        )
        if coverage_delta > tolerance:
            differences.append(
                f"exterior_coverage_fraction: baseline="
                f"{baseline.exterior_coverage_fraction!r} point="
                f"{point_mesh.exterior_coverage_fraction!r} (tolerance {tolerance!r})"
            )
        check = {
            "index": point.index,
            "values": {name: float(value) for name, value in point.values.items()},
            "subdomain_tags": sorted(point_mesh.subdomain_tags),
            "boundary_tags": sorted(point_mesh.boundary_tags),
            "interface_tags": sorted(point_mesh.interface_tags),
            "exterior_coverage_fraction": float(point_mesh.exterior_coverage_fraction),
            "ok": not differences,
        }
        self._topology_checks.append(check)
        if differences:
            raise MeshBindingError(
                "regenerated mesh no longer matches the approved Gate-B topology "
                "(tag sets and exterior coverage must stay identical): "
                + "; ".join(differences)
            )

    # -- results / persistence --------------------------------------------
    @property
    def _progress(self) -> float:
        if not self.points:
            return 0.0
        return len(self._completed) / len(self.points)

    def _result(self, status: RunStatus) -> SimulationResult:
        rows = [point.as_row() for point in self.points if point.status != RunStatus.RUNNING]
        completed_rows = [row for row in rows if row["status"] == RunStatus.COMPLETED.value]
        sensitivities, ranking = self._sensitivities(completed_rows)
        frontier, objectives = self._pareto(self._completed)
        mean_kpis: dict[str, float] = {}
        for key in self._kpi_names(completed_rows):
            values = [
                row["kpis"][key]
                for row in completed_rows
                if key in row["kpis"] and math.isfinite(float(row["kpis"][key]))
            ]
            if values:
                mean_kpis[f"mean_{key}"] = float(sum(values) / len(values))
                mean_kpis[f"max_{key}"] = float(max(values))
                mean_kpis[f"min_{key}"] = float(min(values))
        metrics: dict[str, float] = {
            "total_points": float(len(self.points)),
            "completed_points": float(len(self._completed)),
            "failed_points": float(len(self._failed)),
        }
        failed_points = len(self._failed)
        abort_reason = self._pending_abort_reason
        error: str | None = None
        if failed_points:
            error = "; ".join(
                f"point {point.index}: {point.error}" for point in self._failed if point.error
            ) or f"{failed_points} sweep point(s) failed"
        diagnostics: dict[str, Any] = {
            "sweep": {
                "mode": self.mode,
                "parameters": list(self.parameter_names),
                "grid": {
                    name: [float(value) for value in values]
                    for name, values in (self.envelope.parameters or {}).items()
                },
                "bounds": {
                    name: [float(bounds[0]), float(bounds[1])]
                    for name, bounds in (self.envelope.bounds or {}).items()
                },
                "samples": self.envelope.samples,
                "seed": self.envelope.seed,
                "max_points": self.envelope.max_points,
                "total_points": len(self.points),
                "completed_points": len(self._completed),
                "failed_points": failed_points,
                "geometry_sweep": self.geometry_sweep,
                "geometry_parametric": bool(self.envelope.geometry_parametric),
                "abort_reason": abort_reason,
                "pareto_objectives": objectives,
                "sensitivity_ranking": ranking,
                "topology_checks": self._topology_checks,
                "compiled_form_session": self._sweep_session is not None,
                "form_build_count": int(getattr(self.adapter, "form_build_count", 0) or 0),
                "reused_compiled_forms": bool(
                    self._sweep_session is not None
                    and (len(self._completed) + len(self._failed)) > 1
                ),
            },
            "points": rows,
        }
        return SimulationResult(
            run_id=self.run_id,
            project_id=self.project_id,
            status=status,
            spec_hash=self.baseline_hashes["spec_hash"],
            weak_form_hash=self.baseline_hashes["weak_form_hash"],
            geometry_hash=self.baseline_hashes["geometry_hash"],
            mesh_hash=self.baseline_hashes["mesh_hash"],
            converged=status in {RunStatus.COMPLETED, RunStatus.PARTIAL},
            mode="sweep",
            kpis=mean_kpis,
            metrics=metrics,
            diagnostics=diagnostics,
            error=error,
            sweep_table=rows,
            sensitivities=sensitivities,
            sensitivity_ranking=ranking,
            pareto_frontier=frontier,
            pareto_objectives=objectives,
            completed_points=len(self._completed),
            total_points=len(self.points),
        )

    def _kpi_names(self, completed_rows: Sequence[Mapping[str, Any]]) -> list[str]:
        if self.envelope.kpis:
            return [str(name) for name in self.envelope.kpis]
        names: set[str] = set()
        for row in completed_rows:
            names.update(row["kpis"])
        return sorted(names)

    def _sensitivities(
        self, completed_rows: Sequence[Mapping[str, Any]]
    ) -> tuple[dict[str, Any], dict[str, list[dict[str, Any]]]]:
        kpi_names = self._kpi_names(completed_rows)
        sensitivities: dict[str, Any] = {}
        ranking: dict[str, list[dict[str, Any]]] = {}
        if len(completed_rows) < 2 or not kpi_names:
            return sensitivities, ranking

        names = list(self.parameter_names)
        finite_rows = [
            {
                "values": {name: float(row["values"].get(name, math.nan)) for name in names},
                "kpis": {
                    kpi: float(row["kpis"][kpi])
                    for kpi in kpi_names
                    if kpi in row["kpis"] and math.isfinite(float(row["kpis"][kpi]))
                },
            }
            for row in completed_rows
        ]
        for kpi in kpi_names:
            usable = [row for row in finite_rows if kpi in row["kpis"]]
            if len(usable) < 2:
                continue
            entries: dict[str, dict[str, Any]] = {}
            for name in names:
                derivative: float | None
                method: str
                if self.mode in GRID_MODES:
                    derivative = _grid_derivative(usable, names, name, kpi)
                    method = "finite_difference"
                else:
                    derivative = None
                    method = "linear_regression"
                if derivative is None:
                    slopes = _regression_slopes(usable, names, kpi)
                    if name not in slopes:
                        derivative = 0.0
                        method = "linear_regression"
                    else:
                        derivative, method = slopes[name]
                reference_parameter = sum(row["values"][name] for row in usable) / len(usable)
                reference_kpi = sum(row["kpis"][kpi] for row in usable) / len(usable)
                normalized: float | None
                if reference_parameter != 0.0 and reference_kpi != 0.0:
                    normalized = reference_parameter / reference_kpi * derivative
                else:
                    normalized = None
                entries[name] = {
                    "derivative": float(derivative),
                    "normalized": None if normalized is None else float(normalized),
                    "method": method,
                }
            if not entries:
                continue
            sensitivities[kpi] = entries
            ordered = sorted(
                entries.items(),
                key=lambda item: abs(
                    item[1]["normalized"]
                    if item[1]["normalized"] is not None
                    else item[1]["derivative"]
                ),
                reverse=True,
            )
            ranking[kpi] = [
                {
                    "parameter": name,
                    "normalized": entry["normalized"],
                    "derivative": entry["derivative"],
                    "rank": position,
                }
                for position, (name, entry) in enumerate(ordered, start=1)
            ]
        return sensitivities, ranking

    def _pareto(self, completed: Sequence[SweepPoint]) -> tuple[list[dict[str, Any]], list[str]]:
        raw_objectives = list(self.envelope.pareto_objectives or ["max:S_inf", "min:t_90"])
        parsed: list[tuple[bool, str]] = []
        label: list[str] = []
        for raw in raw_objectives:
            direction, separator, kpi = str(raw).partition(":")
            if not separator or not kpi.strip():
                kpi = str(raw).strip()
                direction = "max"
            maximize = direction.strip().lower() not in {"min", "minimize"}
            parsed.append((maximize, kpi.strip()))
            label.append(f"{'max' if maximize else 'min'}:{kpi.strip()}")
        eligible = [
            point
            for point in completed
            if all(
                kpi in point.kpis and math.isfinite(float(point.kpis[kpi]))
                for _, kpi in parsed
            )
        ]
        frontier: list[dict[str, Any]] = []
        for candidate in eligible:
            dominated = False
            for other in eligible:
                if other is candidate:
                    continue
                no_worse = all(
                    (other.kpis[kpi] >= candidate.kpis[kpi])
                    if maximize
                    else (other.kpis[kpi] <= candidate.kpis[kpi])
                    for maximize, kpi in parsed
                )
                strictly_better = any(
                    (other.kpis[kpi] > candidate.kpis[kpi])
                    if maximize
                    else (other.kpis[kpi] < candidate.kpis[kpi])
                    for maximize, kpi in parsed
                )
                if no_worse and strictly_better:
                    dominated = True
                    break
            if not dominated:
                frontier.append(
                    {
                        "index": candidate.index,
                        "values": {name: float(v) for name, v in candidate.values.items()},
                        "kpis": {kpi: float(candidate.kpis[kpi]) for _, kpi in parsed},
                        "run_id": candidate.run_id,
                    }
                )
        first_maximize, first_kpi = parsed[0]
        frontier.sort(
            key=lambda row: row["kpis"][first_kpi],
            reverse=first_maximize,
        )
        return frontier, label

    def _abort(self, fatal: _FatalPoint) -> SimulationResult:
        point = fatal.point
        point.status = RunStatus.FAILED
        point.error = str(fatal)
        if point not in self._failed:
            self._failed.append(point)
        self._pending_abort_reason = fatal.reason
        status = self._terminal_status()
        result = self._result(status)
        result.error = str(fatal)
        self._write_outputs(
            result,
            status=status,
            error=str(fatal),
            abort_reason=fatal.reason,
        )
        raise SweepAbortedError(
            str(fatal),
            status=status,
            run_id=self.run_id,
            manifest_path=self.manifest_path,
            metrics_path=self.metrics_path,
            completed_points=len(self._completed),
            total_points=len(self.points),
            point=point,
        )

    def _write_outputs(
        self,
        result: SimulationResult,
        *,
        status: RunStatus,
        error: str | None,
        abort_reason: str | None,
    ) -> None:
        self.run_dir.mkdir(parents=True, exist_ok=True)
        diagnostics = dict(result.diagnostics or {})
        diagnostics.setdefault("sweep", {})
        diagnostics["sweep"]["abort_reason"] = abort_reason
        diagnostics["sweep"]["completed_points"] = len(self._completed)
        diagnostics["sweep"]["failed_points"] = len(self._failed)
        result.diagnostics = diagnostics
        payload = {
            "run_id": self.run_id,
            "project_id": self.project_id,
            "status": status.value,
            "completed_points": len(self._completed),
            "total_points": len(self.points),
            "kpis": dict(result.kpis),
            "metrics": dict(result.metrics),
            "sweep_table": result.sweep_table,
            "sensitivities": result.sensitivities,
            "sensitivity_ranking": result.sensitivity_ranking,
            "pareto_frontier": result.pareto_frontier,
            "pareto_objectives": result.pareto_objectives,
            "error": error,
            "warnings": list(result.warnings),
            "diagnostics": diagnostics,
            "updated_at": utcnow().isoformat(),
        }
        write_json_atomic(self.metrics_path, payload)
        finished = status in {
            RunStatus.COMPLETED,
            RunStatus.PARTIAL,
            RunStatus.FAILED,
            RunStatus.CANCELLED,
        }
        manifest = RunManifest(
            run_id=self.run_id,
            project_id=self.project_id,
            adapter=getattr(self.adapter, "name", "fenicsx_sensor"),
            status=status,
            mode="sweep",
            spec_hash=self.baseline_hashes["spec_hash"],
            weak_form_hash=self.baseline_hashes["weak_form_hash"],
            geometry_hash=self.baseline_hashes["geometry_hash"],
            mesh_hash=self.baseline_hashes["mesh_hash"],
            updated_at=utcnow(),
            finished_at=utcnow() if finished else None,
            run_dir=self.run_dir,
            metrics_path=self.metrics_path,
            log_path=self.run_dir / "log.txt",
            kpis=dict(result.kpis),
            metrics=dict(result.metrics),
            diagnostics=diagnostics,
            completed_points=len(self._completed),
            total_points=len(self.points),
            progress=_clamp(self._progress),
            converged=status == RunStatus.COMPLETED,
            error=error,
            warnings=list(result.warnings),
            sweep_table=result.sweep_table,
            sensitivities=result.sensitivities,
            sensitivity_ranking=result.sensitivity_ranking,
            pareto_frontier=result.pareto_frontier,
            pareto_objectives=result.pareto_objectives,
        )
        write_json_atomic(self.manifest_path, manifest)

    # -- events ------------------------------------------------------------
    def _emit(self, *, stage: str, progress: float, message: str, sweep_point: int | None = None) -> None:
        if self.progress_cb is None:
            return
        try:
            self.progress_cb(
                ProgressEvent(
                    run_id=self.run_id,
                    status=RunStatus.RUNNING,
                    stage=stage,
                    progress=_clamp(progress),
                    sweep_point=sweep_point,
                    message=message,
                )
            )
        except Exception:  # pragma: no cover - a progress sink must never abort a solve
            pass

    def _point_progress(self, point: SweepPoint) -> Callable[[ProgressEvent], None]:
        def callback(event: ProgressEvent) -> None:
            self._emit(
                stage=event.stage or "solve",
                progress=self._progress,
                message=event.message or f"point {point.index}",
                sweep_point=point.index,
            )

        return callback

    def _raise_if_cancelled(self) -> None:
        if self.cancel_event is not None and self.cancel_event.is_set():
            status = RunStatus.PARTIAL if self._completed else RunStatus.FAILED
            result = self._result(status)
            result.status = RunStatus.CANCELLED
            result.error = "sweep cancelled by request"
            self._write_outputs(
                result,
                status=RunStatus.CANCELLED,
                error=result.error,
                abort_reason="cancelled",
            )
            raise SweepCancelled(result.error, run_id=self.run_id)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------
def _adapter_failure_message(result: SimulationResult) -> str:
    """Actionable description of an adapter-returned non-completed point."""
    details: list[str] = []
    if result.error:
        details.append(str(result.error))
    diagnostics = dict(result.diagnostics or {})
    for key in ("message", "error", "reason"):
        value = diagnostics.get(key)
        if value and str(value) not in details:
            details.append(str(value))
    for warning in list(result.warnings or [])[-3:]:
        if warning and str(warning) not in details:
            details.append(str(warning))
    status = result.status.value if isinstance(result.status, RunStatus) else str(result.status)
    prefix = f"adapter returned status {status}"
    if diagnostics.get("converged") is False:
        prefix += " with converged=False"
    return prefix + (": " + "; ".join(details) if details else "")


def _default_adapter(solver_options: Mapping[str, Any] | None = None) -> Any:
    from physim_mcp.solver.fenicsx_sensor import FenicsxMixedDomainSensorAdapter

    return FenicsxMixedDomainSensorAdapter(solver_options=dict(solver_options or {}))


def _canonical_spec_hash(spec: ProjectSpec) -> str:
    """``hash_canonical(spec)`` - the same identity ``project.json`` records."""
    from physim_mcp.schemas.expr import hash_canonical

    return hash_canonical(spec)


def _weak_form_hash(spec: ProjectSpec, symbolic: Any | None) -> str:
    """The approved weak-form digest (from the symbolic artifact or a rebuild)."""
    recorded = str(getattr(symbolic, "weak_form_hash", "") or "")
    if recorded:
        return recorded
    try:
        from physim_mcp.symbolic.ufl_codegen import generate_weak_form_source

        _source, digest = generate_weak_form_source(spec)
        return str(digest)
    except Exception:  # pragma: no cover - diagnostics only
        return ""


def _new_run_id() -> str:
    from uuid import uuid4

    return uuid4().hex[:12]


def _clamp(value: float) -> float:
    return max(0.0, min(1.0, float(value)))


def _finite_float(value: Any, *, context: str) -> float:
    try:
        numeric = float(value)
    except (TypeError, ValueError):
        raise SweepEligibilityError(f"{context}: expected a finite number, got {value!r}") from None
    if not math.isfinite(numeric):
        raise SweepEligibilityError(f"{context}: expected a finite number, got {value!r}")
    return numeric


def _latin_hypercube(dimension: int, samples: int, seed: int | None):
    """Return an ``(samples, dimension)`` unit Latin Hypercube design matrix."""
    if dimension <= 0:  # pragma: no cover - guarded by callers
        raise SweepEligibilityError("a Latin Hypercube sweep needs at least one parameter")
    from scipy.stats import qmc

    sampler = qmc.LatinHypercube(d=int(dimension), seed=seed)
    return sampler.random(n=int(samples))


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
        for key in _REGION_KEYS:
            if key in region and region.get(key) is not None and region_name:
                names.add(f"{region_name}.{key}")
    names.update((geometry.sweep_eligibility or {}).get("parameters") or [])
    return {str(name) for name in names if str(name).strip()}


def _native_definition(geometry: GeometryArtifact) -> dict[str, Any]:
    native = geometry.native_spec or {}
    definition = native.get("definition")
    if isinstance(definition, Mapping) and definition:
        return copy.deepcopy(dict(definition))
    if geometry.native_spec_path is not None:
        path = Path(geometry.native_spec_path).expanduser()
        if path.is_file():
            payload = json.loads(path.read_text(encoding="utf-8"))
            candidate = payload.get("definition") if isinstance(payload, Mapping) else None
            if isinstance(candidate, Mapping) and candidate:
                return copy.deepcopy(dict(candidate))
    raise SweepEligibilityError(
        "the gmsh_native artifact does not carry its original 'definition'; rebuild the "
        "geometry with geometry_build so it can be parameterically swept"
    )


def _apply_native_overrides(
    definition: Mapping[str, Any], values: Mapping[str, float]
) -> dict[str, Any]:
    """Return a copy of the native definition with the swept dimensions applied."""
    updated = copy.deepcopy(dict(definition))
    regions = updated.get("regions")
    if not isinstance(regions, list):
        regions = updated.get("layers")
    for name, raw_value in values.items():
        value = _finite_float(raw_value, context=f"native geometry value for {name!r}")
        applied = False
        region_name: str | None = None
        key: str | None = None
        if "." in str(name):
            region_name, key = str(name).rsplit(".", 1)
        if region_name is not None and key in _REGION_KEYS:
            for region in regions or []:
                if not isinstance(region, dict):
                    continue
                if str(region.get("name") or "") == region_name:
                    if key not in region:
                        raise SweepEligibilityError(
                            f"native geometry region {region_name!r} has no {key!r} extent; "
                            f"available keys are {sorted(region)}"
                        )
                    region[key] = value
                    applied = True
                    break
        if not applied:
            for mapping_name in ("dimensions", "parameters"):
                mapping = updated.get(mapping_name)
                if isinstance(mapping, dict) and str(name) in mapping:
                    mapping[str(name)] = value
                    applied = True
                    break
        if not applied:
            raise SweepEligibilityError(
                f"native geometry does not declare swept parameter {name!r}; available "
                f"dimensions are {sorted((updated.get('dimensions') or {}).keys())} and "
                f"regions are "
                f"{[str(region.get('name')) for region in regions or [] if isinstance(region, dict)]}"
            )
    return updated


def _grid_derivative(
    rows: Sequence[Mapping[str, Any]],
    parameter_names: Sequence[str],
    name: str,
    kpi: str,
) -> float | None:
    """Mean finite-difference ``dKPI/dp`` along ``name``, holding the others fixed."""
    others = [parameter for parameter in parameter_names if parameter != name]
    groups: dict[tuple[float, ...], list[Mapping[str, Any]]] = {}
    for row in rows:
        key = tuple(round(float(row["values"][other]), 12) for other in others)
        groups.setdefault(key, []).append(row)
    slopes: list[float] = []
    for group in groups.values():
        ordered = sorted(group, key=lambda row: float(row["values"][name]))
        xs = [float(row["values"][name]) for row in ordered]
        ys = [float(row["kpis"][kpi]) for row in ordered]
        if len(xs) < 2:
            continue
        for position in range(len(xs)):
            if position == 0:
                dx = xs[1] - xs[0]
                dy = ys[1] - ys[0]
            elif position == len(xs) - 1:
                dx = xs[-1] - xs[-2]
                dy = ys[-1] - ys[-2]
            else:
                dx = xs[position + 1] - xs[position - 1]
                dy = ys[position + 1] - ys[position - 1]
            if dx != 0.0 and math.isfinite(dx):
                slopes.append(dy / dx)
    if not slopes:
        return None
    return float(sum(slopes) / len(slopes))


def _regression_slopes(
    rows: Sequence[Mapping[str, Any]],
    parameter_names: Sequence[str],
    kpi: str,
) -> dict[str, tuple[float, str]]:
    """Least-squares sensitivities ``dKPI/dp`` (multiple or univariate regression)."""
    import numpy as np

    xs = np.asarray(
        [
            [float(row["values"].get(name, math.nan)) for name in parameter_names]
            for row in rows
        ],
        dtype=float,
    )
    ys = np.asarray([float(row["kpis"][kpi]) for row in rows], dtype=float)
    mask = np.all(np.isfinite(xs), axis=1) & np.isfinite(ys)
    xs = xs[mask]
    ys = ys[mask]
    count = int(ys.size)
    if count < 2:
        return {}
    means = xs.mean(axis=0)
    scales = xs.std(axis=0)
    variable = scales > 0.0
    slopes: dict[str, tuple[float, str]] = {}
    if count >= int(variable.sum()) + 1 and bool(variable.any()):
        design = np.column_stack(
            [np.ones(count), (xs[:, variable] - means[variable]) / scales[variable]]
        )
        coefficients, *_ = np.linalg.lstsq(design, ys, rcond=None)
        for offset, position in enumerate(np.flatnonzero(variable)):
            name = parameter_names[position]
            slopes[name] = (
                float(coefficients[offset + 1] / scales[position]),
                "linear_regression",
            )
    else:
        for position, name in enumerate(parameter_names):
            if not variable[position]:
                slopes[name] = (0.0, "univariate_linear_regression")
                continue
            x = xs[:, position]
            x_mean = x.mean()
            y_mean = ys.mean()
            denominator = float(((x - x_mean) ** 2).sum())
            if denominator <= 0.0:  # pragma: no cover - guarded by variable
                slopes[name] = (0.0, "univariate_linear_regression")
                continue
            numerator = float(((x - x_mean) * (ys - y_mean)).sum())
            slopes[name] = (numerator / denominator, "univariate_linear_regression")
    return slopes
