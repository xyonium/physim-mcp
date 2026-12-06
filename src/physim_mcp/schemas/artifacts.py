"""Shared, solver-agnostic artifact schemas persisted by every PhySim layer.

These models are the on-disk contract between the MCP server, the symbolic
engine, the geometry/mesh stages, detached solver workers, and the visualization
bundler.  They contain *data*, never imports of a solver runtime, so this module
stays import-light (standard library + Pydantic only).

Artifact models are forward-compatible (``extra="allow"``): stages may attach
extra metadata without editing this module.  :class:`ProjectRecord` is strict
(``extra="forbid"``) because it is the authoritative, hash-gated state machine;
it exposes a ``metadata`` bag for genuinely free-form annotations.
"""

from __future__ import annotations

from datetime import datetime, timezone
from enum import Enum, IntEnum
from pathlib import Path
from typing import Any, Literal
from uuid import uuid4

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator

from physim_mcp.schemas.spec import ProjectSpec, ValidationIssue

__all__ = [
    "GateApproval",
    "GeometryArtifact",
    "MeshArtifact",
    "PhysicsReduction",
    "ProgressEvent",
    "ProjectRecord",
    "RunManifest",
    "RunPlan",
    "RunStatus",
    "SimulationResult",
    "SymbolicArtifact",
    "ValidationIssue",
    "VizBundle",
    "VizField",
    "VizMesh",
    "VizSeries",
    "VizTable",
    "WorkflowStage",
    "coerce_stage",
    "utcnow",
]


def utcnow() -> datetime:
    """Timezone-aware UTC timestamp used for all persisted artifacts."""
    return datetime.now(timezone.utc)


class WorkflowStage(IntEnum):
    """The nine gated stages of the modelling-to-visualization pipeline.

    Integer values encode the pipeline order, which lets callers reset a stage
    with ``min(record.stage, from_stage)`` and compare progress directly.
    """

    DRAFT = 1
    SPEC_READY = 2
    EQUATION_REVIEW = 3
    EQUATION_CONFIRMED = 4
    GEOMETRY_READY = 5
    MESH_BC_REVIEW = 6
    READY_TO_SOLVE = 7
    SOLVED = 8
    VISUALIZED = 9

    @classmethod
    def _missing_(cls, value: object) -> "WorkflowStage | None":
        if isinstance(value, str):
            name = value.strip().upper().replace(" ", "_").replace("-", "_")
            for member in cls:
                if member.name == name:
                    return member
        return None

    @property
    def rank(self) -> int:
        """1-based pipeline rank of this stage."""
        return int(self)

    @property
    def label(self) -> str:
        """Lower-case human label (``"mesh_bc_review"``)."""
        return self.name.lower()


def coerce_stage(value: "WorkflowStage | int | str") -> WorkflowStage:
    """Coerce an int, enum member, or stage name into :class:`WorkflowStage`."""
    if isinstance(value, WorkflowStage):
        return value
    try:
        return WorkflowStage(value)
    except ValueError:
        raise ValueError(f"unknown workflow stage: {value!r}") from None


class RunStatus(str, Enum):
    """Lifecycle state of a detached simulation run or sweep."""

    RUNNING = "RUNNING"
    COMPLETED = "COMPLETED"
    PARTIAL = "PARTIAL"
    FAILED = "FAILED"
    CANCELLED = "CANCELLED"


class _Artifact(BaseModel):
    """Forward-compatible artifact base: unknown metadata is preserved."""

    model_config = ConfigDict(extra="allow")


class GateApproval(_Artifact):
    """A recorded user approval for Gate A (equations) or Gate B (mesh/BC)."""

    gate: Literal["A", "B"] = "A"
    approved: bool = True
    note: str = ""
    approved_at: datetime = Field(default_factory=utcnow)
    spec_hash: str | None = None
    weak_form_hash: str | None = None
    geometry_hash: str | None = None
    mesh_hash: str | None = None
    accepted_reductions: list[str] = Field(default_factory=list)
    custom_unverified: bool = False
    user: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)


class PhysicsReduction(_Artifact):
    """An advisory simplification the symbolic engine recommends at Gate A."""

    id: str
    label: str = ""
    rationale: str = ""
    category: Literal["physics_toggle", "dimensional", "numeric"] = "physics_toggle"
    accepted: bool = False
    patch: dict[str, Any] | None = None


class SymbolicArtifact(_Artifact):
    """Output of ``symbolic_analyze``: equations, scales, reduction hints."""

    spec_hash: str = ""
    weak_form_hash: str = ""
    equations: dict[str, str] = Field(default_factory=dict)
    jacobians: dict[str, str] = Field(default_factory=dict)
    dimensionless_numbers: dict[str, float] = Field(default_factory=dict)
    timescales: dict[str, float] = Field(default_factory=dict)
    physics_reductions: list[PhysicsReduction] = Field(default_factory=list)
    suggested_spec_patch: dict[str, Any] | None = None
    weak_form_source_path: Path | None = None
    report_path: Path | None = None
    warnings: list[str] = Field(default_factory=list)
    generated_at: datetime = Field(default_factory=utcnow)

    @property
    def latex(self) -> dict[str, str]:
        """Alias for :attr:`equations` (LaTeX strings) used by the viewer."""
        return self.equations


class GeometryArtifact(_Artifact):
    """Metadata for a built or imported CAD/native geometry (all lengths SI)."""

    geometry_hash: str = ""
    mode: str = "gmsh_native"  # solidcraft_commands | gmsh_native | external_import
    source_kind: str = ""  # "sc" | "step" | "native" | ""
    cad_unit: str = "mm"
    body_names: list[str] = Field(default_factory=list)
    total_volume_m3: float = Field(default=0.0, ge=0)
    bounding_box_m: dict[str, list[float]] = Field(default_factory=dict)
    preview_pngs: list[Path] = Field(default_factory=list)
    sweep_eligibility: dict[str, Any] = Field(default_factory=dict)
    parameters: dict[str, str] = Field(default_factory=dict)
    model_sc: Path | None = None
    model_step: Path | None = None
    native_spec_path: Path | None = None
    native_spec: dict[str, Any] | None = None
    #: SHA-256 of every on-disk file that defines this geometry, keyed by a
    #: stable name (``model_sc``/``model_step``/``native_spec``/``semantic``).
    #: ``geometry_hash`` covers these digests, so editing a CAD file on disk
    #: invalidates the recorded geometry (and therefore Gate B).
    file_sha256: dict[str, str] = Field(default_factory=dict)
    source_meta: dict[str, Any] = Field(default_factory=dict)
    warnings: list[str] = Field(default_factory=list)
    notes: str = ""
    created_at: datetime = Field(default_factory=utcnow)


class MeshArtifact(_Artifact):
    """Metadata for a generated conformal multi-region mesh and its BC binding."""

    mesh_hash: str = ""
    msh_path: Path | None = None
    submeshes_path: Path | None = None
    dimension: int = Field(default=2, ge=1, le=3)
    subdomain_tags: dict[str, int] = Field(default_factory=dict)
    boundary_tags: dict[str, int] = Field(default_factory=dict)
    interface_tags: dict[str, int] = Field(default_factory=dict)
    interface_sides: dict[str, dict[str, Any]] = Field(default_factory=dict)
    tagged_measures: dict[str, float] = Field(default_factory=dict)
    subdomain_volumes: dict[str, float] = Field(default_factory=dict)
    quality: dict[str, float] = Field(default_factory=dict)
    exterior_coverage_fraction: float = 0.0
    predicate_report: dict[str, Any] = Field(default_factory=dict)
    mesh_size: float | None = None
    local_refinements: list[dict[str, Any]] = Field(default_factory=list)
    bc_preview_png: Path | None = None
    interface_callout_png: Path | None = None
    warnings: list[str] = Field(default_factory=list)
    created_at: datetime = Field(default_factory=utcnow)


class RunPlan(_Artifact):
    """The frozen plan handed from ``prepare_run`` to ``execute``."""

    run_id: str = Field(default_factory=lambda: uuid4().hex[:12])
    project_id: str = ""
    adapter: str = "fenicsx_sensor"
    execution_mode: str = "native"
    mode: str = "steady"  # steady | transient
    t_end: float | None = None
    dt: float | None = None
    dt_min: float | None = None
    max_steps: int | None = None
    mesh_path: Path | None = None
    weak_form_path: Path | None = None
    run_dir: Path | None = None
    fields_dir: Path | None = None
    parameters: dict[str, float] = Field(default_factory=dict)
    solver_options: dict[str, Any] = Field(default_factory=dict)
    field_names: list[str] = Field(default_factory=list)
    observables: list[str] = Field(default_factory=list)
    scalar_ode: bool = False
    spec_hash: str = ""
    weak_form_hash: str = ""
    geometry_hash: str = ""
    mesh_hash: str = ""
    created_at: datetime = Field(default_factory=utcnow)
    metadata: dict[str, Any] = Field(default_factory=dict)


class RunManifest(_Artifact):
    """``runs/<run_id>/manifest.json`` – the worker's crash-safe status record."""

    run_id: str = ""
    project_id: str = ""
    job_id: str | None = None
    adapter: str = "fenicsx_sensor"
    status: RunStatus = RunStatus.RUNNING
    mode: str = "steady"
    revision: int = Field(default=1, ge=1)
    created_at: datetime = Field(default_factory=utcnow)
    started_at: datetime | None = None
    updated_at: datetime = Field(default_factory=utcnow)
    finished_at: datetime | None = None
    duration_s: float | None = None
    plan_path: Path | None = None
    run_dir: Path | None = None
    fields_dir: Path | None = None
    metrics_path: Path | None = None
    log_path: Path | None = None
    spec_hash: str = ""
    weak_form_hash: str = ""
    geometry_hash: str = ""
    mesh_hash: str = ""
    # ``None`` is a legitimate value: a diverged/NaN metric must stay visibly
    # missing rather than being coerced to a physically meaningful zero.
    kpis: dict[str, float | None] = Field(default_factory=dict)
    metrics: dict[str, float | None] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    conservation_errors: dict[str, float | None] = Field(default_factory=dict)
    bounds_violations: dict[str, Any] = Field(default_factory=dict)
    completed_points: int = Field(default=0, ge=0)
    total_points: int = Field(default=0, ge=0)
    progress: float = 0.0
    newton_residual: float | None = None
    rollback_count: int = Field(default=0, ge=0)
    converged: bool | None = None
    error: str | None = None
    log_tail: str | None = None
    warnings: list[str] = Field(default_factory=list)
    metadata: dict[str, Any] = Field(default_factory=dict)


class SimulationResult(_Artifact):
    """Structured return value of ``SolverAdapter.execute``."""

    run_id: str = ""
    project_id: str = ""
    status: RunStatus = RunStatus.COMPLETED
    converged: bool = True
    mode: str = "steady"
    # ``None`` is a legitimate value: a diverged/NaN metric must stay visibly
    # missing rather than being coerced to a physically meaningful zero.
    kpis: dict[str, float | None] = Field(default_factory=dict)
    metrics: dict[str, float | None] = Field(default_factory=dict)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    conservation_errors: dict[str, float | None] = Field(default_factory=dict)
    bounds_violations: dict[str, Any] = Field(default_factory=dict)
    snes_converged_reason: int | None = None
    step_count: int = 0
    rollback_count: int = 0
    field_paths: dict[str, Path] = Field(default_factory=dict)
    manifest_path: Path | None = None
    error: str | None = None
    warnings: list[str] = Field(default_factory=list)
    #: The *approved baseline* upstream identity of the run.  A sweep reports the
    #: Gate-A/B baseline here (not the mutated first grid point), so the
    #: visualization hash gate can compare it with ``project.json``.
    spec_hash: str = ""
    weak_form_hash: str = ""
    geometry_hash: str = ""
    mesh_hash: str = ""
    finished_at: datetime = Field(default_factory=utcnow)


class ProgressEvent(_Artifact):
    """A progress heartbeat emitted by workers and adapters."""

    run_id: str = ""
    job_id: str | None = None
    status: RunStatus | None = None
    stage: str = ""
    progress: float = 0.0
    step: int = 0
    time: float = 0.0
    newton_residual: float | None = None
    sweep_point: int | None = None
    message: str = ""
    timestamp: datetime = Field(default_factory=utcnow)
    details: dict[str, Any] = Field(default_factory=dict)


class VizMesh(_Artifact):
    """One renderable mesh inside a visualization bundle."""

    mesh_id: str = ""
    vertices: Path | None = None
    indices: Path | None = None
    cell_tags: Path | None = None
    n_vertices: int = 0
    n_cells: int = 0
    cell_type: str = "triangle"
    coordinate_system: str = "cartesian"
    metadata: dict[str, Any] = Field(default_factory=dict)


class VizField(_Artifact):
    """One scalar/vector field bound to a :class:`VizMesh`."""

    name: str
    mesh_id: str = ""
    kind: Literal["scalar", "vector"] = "scalar"
    units: str = ""
    value_range: tuple[float, float] | None = None
    frames: int = Field(default=1, ge=1)
    times: list[float] = Field(default_factory=list)
    data: Path | None = None
    components: int = Field(default=1, ge=1)
    colormap: str = "viridis"
    description: str = ""


class VizSeries(_Artifact):
    """A named 1-D curve (sensor signal, residual history, ...)."""

    name: str
    x: list[float] = Field(default_factory=list)
    y: list[float] = Field(default_factory=list)
    x_label: str = ""
    y_label: str = ""
    units: str = ""


class VizTable(_Artifact):
    """A named tabular payload (sweep KPI matrix, Pareto frontier, ...)."""

    name: str
    columns: list[str] = Field(default_factory=list)
    rows: list[list[Any]] = Field(default_factory=list)


class VizBundle(_Artifact):
    """``viz/viz_bundle.json`` – the multi-mesh bundle served to the viewer."""

    project_id: str = ""
    run_id: str = ""
    status: RunStatus = RunStatus.COMPLETED
    meshes: dict[str, VizMesh] = Field(default_factory=dict)
    fields: list[VizField] = Field(default_factory=list)
    series: list[VizSeries] = Field(default_factory=list)
    tables: list[VizTable] = Field(default_factory=list)
    diagnostics: dict[str, Any] = Field(default_factory=dict)
    equations: dict[str, Any] = Field(default_factory=dict)
    hashes: dict[str, str] = Field(default_factory=dict)
    created_at: datetime = Field(default_factory=utcnow)

    @model_validator(mode="after")
    def _fill_mesh_ids(self) -> "VizBundle":
        for mesh_id, mesh in self.meshes.items():
            if not mesh.mesh_id:
                mesh.mesh_id = mesh_id
        return self


class ProjectRecord(BaseModel):
    """The authoritative, revisioned project state persisted as ``project.json``."""

    model_config = ConfigDict(extra="forbid", validate_assignment=True)

    project_id: str = ""
    name: str = ""
    domain: str = "sensor_rd"
    dimension: int = Field(default=3, ge=1, le=3)
    coordinate_system: str = "cartesian"
    stage: WorkflowStage = WorkflowStage.DRAFT
    revision: int = Field(default=1, ge=1)
    schema_version: int = 1

    spec: ProjectSpec = Field(default_factory=ProjectSpec)
    spec_hash: str = ""
    weak_form_hash: str = ""
    weak_form_override: bool = False
    geometry_hash: str = ""
    mesh_hash: str = ""

    gate_a_approved: bool = False
    gate_a_approval: GateApproval | None = None
    gate_b_approved: bool = False
    gate_b_approval: GateApproval | None = None

    symbolic: SymbolicArtifact | None = None
    geometry: GeometryArtifact | None = None
    mesh: MeshArtifact | None = None

    run_ids: list[str] = Field(default_factory=list)
    active_jobs: list[str] = Field(default_factory=list)
    last_run_id: str | None = None

    created_at: datetime = Field(default_factory=utcnow)
    updated_at: datetime = Field(default_factory=utcnow)
    notes: str = ""
    metadata: dict[str, Any] = Field(default_factory=dict)

    @field_validator("stage", mode="before")
    @classmethod
    def _coerce_stage(cls, value: object) -> object:
        if isinstance(value, WorkflowStage):
            return value
        return coerce_stage(value)  # type: ignore[arg-type]
