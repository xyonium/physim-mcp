"""DOLFINx >= 0.10 full mixed-domain sensor solver (``fenicsx_sensor``).

The adapter owns the complete numerical lifecycle of a ``sensor_rd`` project:
mesh -> mixed-domain topology -> generated weak forms -> PETSc SNES -> field
archives + metrics.  It is the flagship execution path behind Tasks 8-10.

Three solve paths are selected automatically:

``nonlinear_problem``
    Every residual block reduces to a single UFL form (all of its terms share
    one integration domain) and there are no scalar ODE blocks.  The system is
    handed to :class:`dolfinx.fem.petsc.NonlinearProblem` with ``kind="mpi"``
    and ``entity_maps`` - the least surprising, best-tested path.

``snes_multi_term``
    At least one block mixes integration domains (section 4: a surface species
    with ``D_s > 0`` integrates ``dx`` on a facet submesh *plus* the parent
    ``dS`` reaction).  FFCx cannot compile one form spanning two meshes, so a
    dedicated PETSc ``SNES`` assembles every compiled term (and every
    ``ufl.derivative`` term) into a monolithic ghosted PETSc vector/matrix.

``snes_scalar``
    The model has 1D 0D-point surface species (``ScalarODEBlock``).  Their
    coverage values become extra PETSc unknowns owned by rank 0; the residual
    and Jacobian rows come from the generated closures (exact flux/rate terms,
    central differences for the couplings), and every bulk trace at the point is
    a pre-computed linear functional of the dofs (exact Lagrange weights).

Monolithic numbering
    Block ``i`` keeps its natural DOLFINx dof numbering; the *global* index of a
    dof is remapped so that each rank owns one contiguous range (block dof ->
    owner rank -> ``rank_offset[owner] + position``).  That is what lets PETSc
    treat the mixed-space system as an ordinary contiguous AIJ matrix while the
    assembly code can still use ``getValuesCSR`` of the per-block matrices.
    Scalar unknowns are appended after the vector dofs and owned by rank 0.

Physics/robustness rules:

* strict convergence: ``snes.getConvergedReason() > 0``, finite residual norm
  and finite solution arrays, otherwise the step is rejected;
* adaptive timestep halving with a complete state snapshot (unknowns,
  previous-step values, scalar blocks, ``t``/``dt`` constants) up to
  ``max_halvings`` (default 5); unrecoverable failure raises
  :class:`SolverNotConvergedError`;
* bounds violations (``c < -tol``, ``theta < -tol``, ``theta > 1 + tol``) are
  reported, never clipped;
* bulk + surface mass balances and thermal energy diagnostics are assembled
  from ``FormBundle.conservation_terms`` plus the scalar blocks, and every
  global reduction uses ``MPI.COMM_WORLD.allreduce`` so serial and MPI runs
  agree to machine precision.

Outputs (Task 9/10 contract)::

    <run_dir>/fields/fields_manifest.json
    <run_dir>/fields/<mesh_key>.npz    points / cells / cell_tags / times /
                                       values__<field>  (frames x vertices)
    <run_dir>/fields/scalars.npz       times / values__<scalar field>
    <run_dir>/metrics.json
    <run_dir>/manifest.json
"""

from __future__ import annotations

import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Sequence

import numpy as np
import ufl

import dolfinx
import dolfinx.fem
import dolfinx.fem.petsc
import dolfinx.geometry
import dolfinx.mesh
from mpi4py import MPI
from petsc4py import PETSc

from physim_mcp.schemas.artifacts import (
    MeshArtifact,
    ProgressEvent,
    RunManifest,
    RunPlan,
    RunStatus,
    SimulationResult,
    SymbolicArtifact,
    utcnow,
)
from physim_mcp.schemas.expr import (
    AddExpr,
    CallExpr,
    ConstExpr,
    Expr,
    MulExpr,
    PowExpr,
    SymbolExpr,
    TraceExpr,
    hash_canonical,
)
from physim_mcp.schemas.spec import ProjectSpec, ValidationIssue
from physim_mcp.solver.protocol import FormBundle, FormContext, ScalarODEBlock
from physim_mcp.solver.submeshes import (
    MixedDomainTopology,
    RegionSubmesh,
    SurfaceSubmesh,
    build_mixed_domain_topology,
    build_topology_from_mesh,
)
from physim_mcp.symbolic.pint_checker import (
    _constant_value,
    collect_si_parameters,
    parameter_value_to_si,
)
from physim_mcp.symbolic.ufl_codegen import generate_weak_form_source, load_weak_form_module

__all__ = [
    "CompiledSweepSession",
    "DEFAULT_SOLVER_OPTIONS",
    "FenicsxMixedDomainSensorAdapter",
    "SolverNotConvergedError",
]

#: Default PETSc/robustness options; every key is overridable per run.
DEFAULT_SOLVER_OPTIONS: dict[str, Any] = {
    "snes_type": "newtonls",
    "snes_linesearch_type": "bt",
    "snes_rtol": 1.0e-12,
    "snes_atol": 1.0e-14,
    "snes_max_it": 50,
    "ksp_type": "preonly",
    "pc_type": "lu",
    "pc_factor_mat_solver_type": "mumps",
    "max_halvings": 5,
    "bounds_tolerance": 1.0e-9,
}

#: Options consumed by this adapter rather than forwarded to PETSc.
_ADAPTER_OPTIONS = frozenset(
    {
        "max_halvings",
        "bounds_tolerance",
        "dt_min",
        "max_steps",
        "area_scale",
        "initial_dt",
        "refinement_check",
        "write_fields",
    }
)

_THERMAL_ALIASES = ("T", "temperature")


class SolverNotConvergedError(RuntimeError):
    """Raised when a steady solve or every adaptive transient attempt fails."""

    def __init__(
        self,
        message: str,
        *,
        run_id: str = "",
        mode: str = "",
        diagnostics: dict[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.run_id = run_id
        self.mode = mode
        self.diagnostics = dict(diagnostics or {})


# ---------------------------------------------------------------------------
# UFL helpers
# ---------------------------------------------------------------------------

_UFL_UNARY = {
    "exp": ufl.exp,
    "log": ufl.ln,
    "sqrt": ufl.sqrt,
    "sin": ufl.sin,
    "cos": ufl.cos,
    "tan": ufl.tan,
    "sinh": ufl.sinh,
    "cosh": ufl.cosh,
    "tanh": ufl.tanh,
}

_COORDINATE_INDEX = {"x": 0, "y": 1, "z": 2, "r": 0}


def _expr_to_ufl(
    expr: Expr,
    *,
    mesh: Any,
    params: dict[str, Any],
    field_map: dict[str, Any] | None = None,
    path: str = "expression",
) -> Any:
    """Lower an expression tree to UFL (initial data, Dirichlet values)."""
    if isinstance(expr, ConstExpr):
        return float(expr.value)
    if isinstance(expr, SymbolExpr):
        name = expr.name
        if field_map and name in field_map:
            return field_map[name]
        if name in params:
            value = params[name]
            return value if not isinstance(value, (int, float)) else float(value)
        if name in _COORDINATE_INDEX:
            return ufl.SpatialCoordinate(mesh)[_COORDINATE_INDEX[name]]
        if name in ("t", "time"):
            return 0.0
        if name in _THERMAL_ALIASES and "T_operating" in params:
            value = params["T_operating"]
            return value if not isinstance(value, (int, float)) else float(value)
        if name == "pi":
            return ufl.pi
        raise ValueError(f"cannot evaluate symbol {name!r} at {path}")
    if isinstance(expr, AddExpr):
        total: Any = 0.0
        for argument in expr.args:
            total = total + _expr_to_ufl(
                argument, mesh=mesh, params=params, field_map=field_map, path=path
            )
        return total
    if isinstance(expr, MulExpr):
        product: Any = 1.0
        for argument in expr.args:
            product = product * _expr_to_ufl(
                argument, mesh=mesh, params=params, field_map=field_map, path=path
            )
        return product
    if isinstance(expr, PowExpr):
        base = _expr_to_ufl(expr.base, mesh=mesh, params=params, field_map=field_map, path=path)
        exponent = _expr_to_ufl(
            expr.exponent, mesh=mesh, params=params, field_map=field_map, path=path
        )
        return base**exponent
    if isinstance(expr, CallExpr):
        arguments = [
            _expr_to_ufl(argument, mesh=mesh, params=params, field_map=field_map, path=path)
            for argument in expr.args
        ]
        if expr.func == "abs":
            return abs(arguments[0])
        if expr.func in ("min", "max"):
            reducer = ufl.min_value if expr.func == "min" else ufl.max_value
            result = arguments[0]
            for argument in arguments[1:]:
                result = reducer(result, argument)
            return result
        function = _UFL_UNARY.get(expr.func)
        if function is None:  # pragma: no cover - schema rejects unknown functions
            raise ValueError(f"unsupported function {expr.func!r} at {path}")
        return function(arguments[0])
    if isinstance(expr, TraceExpr):
        if field_map and expr.field in field_map:
            value = field_map[expr.field]
            return value(expr.side) if callable(value) else value
        raise ValueError(f"cannot evaluate trace({expr.field!r}) at {path}")
    raise ValueError(f"cannot evaluate expression kind {type(expr).__name__} at {path}")


def _integration_domain(term: Any) -> int | None:
    """Identity of the single integration domain of a UFL form (-1 = several)."""
    try:
        domains = list(term.subdomain_data().keys())
    except Exception:  # pragma: no cover - defensive
        domains = list(term.ufl_domains())
    if not domains:
        return None
    return id(domains[0]) if len(domains) == 1 else -1


def _petsc_options(options: dict[str, Any]) -> dict[str, Any]:
    return {key: value for key, value in options.items() if key not in _ADAPTER_OPTIONS}


# ---------------------------------------------------------------------------
# Monolithic layout
# ---------------------------------------------------------------------------


@dataclass
class _Block:
    """One vector unknown inside the monolithic layout."""

    name: str
    n_owned: int
    n_ghost: int
    owned_off: int
    ghost_off: int
    owned_global: np.ndarray  # block-global dof ids of the owned dofs
    ghost_global: np.ndarray  # block-global dof ids of the ghost dofs
    owner_rank: int


@dataclass
class _Layout:
    """Monolithic numbering with one contiguous dof range per rank."""

    names: list[str]
    blocks: list[_Block]
    n_scalar: int
    rank_offset: np.ndarray  # (n_ranks + 1,) mono offset of each rank's owned dofs
    scalar_global: int
    total: int
    owned_size: int
    local_size: int
    ghosts: np.ndarray  # mono ids of the ghost entries, in local-array order
    comm: MPI.Comm
    _starts: dict[str, np.ndarray] = field(default_factory=dict)
    _within: dict[str, np.ndarray] = field(default_factory=dict)

    def mono(self, name: str, dofs: np.ndarray) -> np.ndarray:
        """Map block-global dof ids of block ``name`` to monolithic ids."""
        dofs = np.asarray(dofs, dtype=np.int64)
        if dofs.size == 0:
            return np.empty(0, dtype=np.int64)
        starts = self._starts[name]
        owner = np.searchsorted(starts, dofs, side="right") - 1
        within = self._within[name][owner] + (dofs - starts[owner])
        return self.rank_offset[owner] + within

    def scalar_mono(self, index: int) -> int:
        return self.scalar_global + index

    @classmethod
    def build(cls, run: "_MixedDomainRun") -> "_Layout":
        comm = run.comm
        names = [block.unknown_name for block in run.bundle.residual_blocks]
        sizes = {
            name: int(run.spaces[name].dofmap.index_map.size_local) for name in names
        }
        globals_ = {
            name: int(run.spaces[name].dofmap.index_map.size_global) for name in names
        }
        all_sizes = comm.allgather(sizes)
        n_ranks = comm.size
        # per-rank cumulative dof counts giving each rank a contiguous mono range
        within = {name: np.zeros(n_ranks, dtype=np.int64) for name in names}
        rank_owned = np.zeros(n_ranks, dtype=np.int64)
        for rank in range(n_ranks):
            running = 0
            for name in names:
                within[name][rank] = running
                running += all_sizes[rank][name]
            rank_owned[rank] = running
        rank_owned[0] += int(run.n_scalar)
        rank_offset = np.zeros(n_ranks + 1, dtype=np.int64)
        rank_offset[1:] = np.cumsum(rank_owned)

        blocks: list[_Block] = []
        ghost_id_chunks: list[np.ndarray] = []
        for name in names:
            space = run.spaces[name]
            imap = space.dofmap.index_map
            bs = int(space.dofmap.index_map_bs)
            if bs != 1:  # pragma: no cover - all sensor fields are scalar
                raise NotImplementedError("mixed-domain monolithic layout assumes scalar blocks")
            n_owned = int(imap.size_local)
            n_ghost = int(imap.num_ghosts)
            r0 = int(imap.local_range[0])
            owned_global = r0 + np.arange(n_owned, dtype=np.int64)
            ghost_global = np.asarray(imap.ghosts, dtype=np.int64)
            blocks.append(
                _Block(
                    name=name,
                    n_owned=n_owned,
                    n_ghost=n_ghost,
                    owned_off=0,
                    ghost_off=0,
                    owned_global=owned_global,
                    ghost_global=ghost_global,
                    owner_rank=comm.rank,
                )
            )
            ghost_id_chunks.append(ghost_global)
        owned_total = int(sum(block.n_owned for block in blocks))
        ghost_total = int(sum(block.n_ghost for block in blocks))
        owned_cursor = 0
        ghost_cursor = owned_total
        for block in blocks:
            block.owned_off = owned_cursor
            owned_cursor += block.n_owned
            block.ghost_off = ghost_cursor
            ghost_cursor += block.n_ghost
        n_scalar = int(run.n_scalar)
        scalar_owned = n_scalar if comm.rank == 0 else 0
        scalar_ghost = n_scalar if comm.rank != 0 else 0
        owned_size = owned_total + scalar_owned
        #: owned entries + ghost entries (``Vec.localForm()`` layout)
        local_size = owned_size + ghost_total + scalar_ghost
        # The scalar unknowns live at the *end* of rank 0's contiguous range.
        scalar_global = int(rank_offset[0]) + (int(rank_owned[0]) - n_scalar)

        layout = cls(
            names=names,
            blocks=blocks,
            n_scalar=n_scalar,
            rank_offset=rank_offset,
            scalar_global=scalar_global,
            total=int(rank_offset[-1]),
            owned_size=owned_size,
            local_size=local_size,
            ghosts=np.empty(0, dtype=np.int64),
            comm=comm,
        )
        starts: dict[str, np.ndarray] = {}
        within_table: dict[str, np.ndarray] = {}
        for name in names:
            local_range = np.zeros(n_ranks + 1, dtype=np.int64)
            running = 0
            for rank in range(n_ranks):
                local_range[rank] = running
                running += all_sizes[rank][name]
            local_range[n_ranks] = running
            if running != globals_[name]:  # pragma: no cover - index map invariant
                raise RuntimeError(
                    f"inconsistent global dof count for block {name!r}: "
                    f"{running} != {globals_[name]}"
                )
            starts[name] = local_range
            within_table[name] = within[name]
        layout._starts = starts
        layout._within = within_table
        ghost_mono = [
            layout.mono(name, chunk) for name, chunk in zip(names, ghost_id_chunks)
        ]
        ghost_parts = list(ghost_mono)
        if scalar_ghost:
            ghost_parts.append(np.arange(scalar_global, scalar_global + n_scalar, dtype=np.int64))
        layout.ghosts = (
            np.concatenate(ghost_parts) if ghost_parts else np.empty(0, dtype=np.int64)
        )
        return layout

    def owned_mono(self) -> np.ndarray:
        """Mono ids of every owned dof in local-array order."""
        parts = []
        for block in self.blocks:
            parts.append(
                self.rank_offset[self.comm.rank]
                + self._within[block.name][self.comm.rank]
                + np.arange(block.n_owned, dtype=np.int64)
            )
        if self.n_scalar and self.comm.rank == 0:
            parts.append(np.arange(self.scalar_global, self.scalar_global + self.n_scalar, dtype=np.int64))
        return np.concatenate(parts) if parts else np.empty(0, dtype=np.int64)

    def ghost_total(self) -> int:
        """Number of ghost dofs of the vector blocks."""
        return int(sum(block.n_ghost for block in self.blocks))

    def scalar_local_position(self, index: int) -> int:
        """Position of scalar unknown ``index`` in the local (owned+ghost) array."""
        if self.comm.rank == 0:
            return self.owned_size - self.n_scalar + index
        return self.owned_size + self.ghost_total() + index

    def owned_bc_dofs(self, block_index: int, bc: Any) -> np.ndarray:
        """Mono ids of the *owned* dofs constrained by ``bc`` in one block."""
        block = self.blocks[block_index]
        dofs = _bc_dofs(bc)
        constrained, _pos = _bc_dof_indices(bc)
        owned_dofs = set(int(value) for value in np.asarray(constrained, dtype=np.int64))
        owned = np.asarray(
            [dof for dof in dofs if int(dof) < block.n_owned and int(dof) in owned_dofs],
            dtype=np.int64,
        )
        return self.mono(block.name, block.owned_global[owned])


# ---------------------------------------------------------------------------
# Point functionals
# ---------------------------------------------------------------------------


@dataclass
class _PointFunctional:
    """Exact point value of a Lagrange function as a linear functional."""

    field: str
    coordinate: tuple[float, ...]
    global_dofs: np.ndarray
    weights: np.ndarray
    local_weights: np.ndarray

    def value(self, function: Any, comm: MPI.Comm) -> float:
        return float(comm.allreduce(float(np.dot(self.local_weights, function.x.array)), op=MPI.SUM))


# ---------------------------------------------------------------------------
# Run state
# ---------------------------------------------------------------------------


@dataclass
class _StepOutcome:
    converged: bool
    reason: int
    residual_norm: float
    iterations: int


class _MeshGroup:
    """One output mesh plus the fields living on it."""

    def __init__(
        self,
        key: str,
        kind: str,
        mesh: Any,
        region: str = "",
        domains: tuple[str, ...] = (),
    ) -> None:
        self.key = key
        self.kind = kind
        self.mesh = mesh
        self.region = region
        self.domains = domains
        self.fields: list[str] = []


class _MixedDomainRun:
    """All mutable state of one ``execute`` call (identical on every rank)."""

    def __init__(
        self,
        plan: RunPlan,
        spec: ProjectSpec,
        mesh_artifact: MeshArtifact,
        options: dict[str, Any],
        comm: MPI.Comm,
        progress_cb: Callable[[ProgressEvent], None],
        mesh_input: tuple[Any, Any, Any] | None = None,
        form_build_cb: Callable[[], None] | None = None,
    ) -> None:
        self.plan = plan
        self.mesh_input = mesh_input
        self._form_build_cb = form_build_cb
        self.spec = spec
        self.mesh_artifact = mesh_artifact
        self.options = options
        self.comm = comm
        self.rank = comm.rank
        self.progress_cb = progress_cb
        self.run_id = plan.run_id
        self.mode = plan.mode
        self.dt = float(plan.dt) if plan.dt else 1.0
        self.t_end = float(plan.t_end) if plan.t_end else 0.0
        self.dt_min = float(plan.dt_min) if plan.dt_min else max(self.dt * 1.0e-6, 1.0e-300)
        self.max_halvings = int(options.get("max_halvings", 5))
        self.warnings: list[str] = []
        self.time = 0.0
        self.step_count = 0
        self._solve_counter = 0
        self._petsc_prefix = self._make_petsc_prefix()
        self._frame_times: list[float] = []
        self._frame_values: dict[str, list[np.ndarray]] = {}
        self._dof_extrema: dict[str, tuple[float, float]] = {}
        self._scalar_history: dict[str, list[float]] = {}
        self._observable_history: list[dict[str, float]] = []
        self._conservation_history: list[dict[str, float]] = []
        self._balance_raw: dict[str, float] = {}
        self._balance_scale: dict[str, float] = {}
        self._step_records: list[dict[str, Any]] = []
        self._rollbacks: list[dict[str, Any]] = []
        self._last_reason: int | None = None
        self._last_residual: float | None = None
        self._mesh_groups: dict[str, _MeshGroup] = {}
        self._field_mesh: dict[str, str] = {}
        self.refinement: dict[str, Any] = {"performed": False, "reason": "not evaluated"}
        self._theta_now: dict[str, float] = {}
        self._theta_prev: dict[str, float] = {}
        self._setup()

    # -- material/operating sweep point reuse ----------------------------
    def reset_for_point(
        self,
        plan: RunPlan,
        progress_cb: Callable[[ProgressEvent], None] | None = None,
    ) -> None:
        """Re-target this *compiled* run at a new sweep point and reset its state.

        The topology, spaces, ``FormContext``, ``FormBundle`` and PETSc solver are
        reused unchanged; only live ``fem.Constant`` values (updated by the
        calling session), initial conditions, histories and time are reset.
        """
        self.plan = plan
        self.run_id = plan.run_id
        self.mode = plan.mode
        self.dt = float(plan.dt) if plan.dt else 1.0
        self.t_end = float(plan.t_end) if plan.t_end else 0.0
        self.dt_min = float(plan.dt_min) if plan.dt_min else max(self.dt * 1.0e-6, 1.0e-300)
        if progress_cb is not None:
            self.progress_cb = progress_cb
        self.time = 0.0
        self.step_count = 0
        self.warnings = []
        self._frame_times = []
        self._frame_values = {}
        self._dof_extrema = {}
        self._observable_history = []
        self._conservation_history = []
        self._balance_raw = {}
        self._balance_scale = {}
        self._step_records = []
        self._rollbacks = []
        self._last_reason = None
        self._last_residual = None
        self.refinement = {"performed": False, "reason": "not evaluated"}
        if getattr(self, "scalar_couplings", None):
            self._scalar_history = {
                coupling["block"].name: [] for coupling in self.scalar_couplings
            }
            for coupling in self.scalar_couplings:
                # gamma_max is captured in the coupling descriptor, not only in
                # the Constant, so refresh it when the sweep changes it.
                coupling["gamma_max"] = self._gamma_max(coupling["block"])
            self._theta_now = {}
            self._theta_prev = {}
            self._initialise_scalars()
        self.dt_constant.value = self.dt
        self._set_time(0.0)
        self._initialise_fields()

    # -- deterministic PETSc option prefix -------------------------------
    def _make_petsc_prefix(self) -> str:
        """PETSc options prefix that is identical on every rank.

        A ``uuid4()`` generated per rank made the SNES options DB disagree
        between ranks; the prefix is now derived from the (rank-independent)
        plan run id plus a per-solve counter that advances identically because
        every rank builds the same solver sequence.
        """
        counter = int(self._solve_counter)
        self._solve_counter = counter + 1
        prefix = f"physim_{_sanitize_prefix(self.run_id)}_{counter}_"
        gathered = list(self.comm.allgather(prefix))
        if len(set(gathered)) != 1:  # pragma: no cover - structural guard
            raise RuntimeError(
                f"PETSc option prefixes differ across MPI ranks: {gathered}"
            )
        return prefix

    # -- setup -----------------------------------------------------------
    def _setup(self) -> None:
        self._emit("setup", progress=0.05, message="building mixed-domain topology")
        if self.mesh_input is not None:
            mesh, cell_tags, facet_tags = self.mesh_input
            self.topology: MixedDomainTopology = build_topology_from_mesh(
                mesh, cell_tags, facet_tags, self.mesh_artifact, self.spec, self.comm
            )
        else:
            if self.plan.mesh_path is None:
                raise ValueError("RunPlan.mesh_path is required")
            self.topology = build_mixed_domain_topology(
                self.plan.mesh_path, self.mesh_artifact, self.spec, self.comm
            )
        self.mesh = self.topology.mesh
        self._build_spaces()
        self._build_context()
        self._build_bundle()
        self.n_scalar = len(self.bundle.scalar_ode_blocks)
        self._build_scalar_couplings()
        self._classify_solver_path()
        self._emit("setup", progress=0.15, message=f"using the {self.solver_path} path")

    def _thermal_active(self) -> bool:
        reductions = {str(item).strip().lower() for item in self.spec.accepted_reductions}
        return bool(self.spec.thermal.enabled) and "isothermal" not in reductions

    def _build_spaces(self) -> None:
        self.spaces: dict[str, Any] = {}
        self.functions: dict[str, Any] = {}
        self.prev_functions: dict[str, Any] = {}
        self.test_functions: dict[str, Any] = {}
        for field_spec in self.spec.bulk_fields:
            region = self.topology.region(field_spec.domains)
            space = dolfinx.fem.functionspace(
                region.mesh, ("Lagrange", int(field_spec.element_degree))
            )
            self._register_field(field_spec.name, space, self._group_for_region(region))
        if self._thermal_active():
            region = self.topology.region(self.spec.thermal.domains)
            space = dolfinx.fem.functionspace(region.mesh, ("Lagrange", 1))
            self._register_field("T", space, self._group_for_region(region))
        if self.spec.dimension >= 2:
            for field_spec in self.spec.surface_fields:
                surface = self.topology.surfaces.get(field_spec.interface)
                if surface is None:
                    raise ValueError(
                        f"no facet submesh was built for surface field {field_spec.name!r} "
                        f"(region {field_spec.interface!r})"
                    )
                space = dolfinx.fem.functionspace(
                    surface.mesh, ("Lagrange", int(field_spec.element_degree))
                )
                self._register_field(field_spec.name, space, self._group_for_surface(surface))

    def _register_field(self, name: str, space: Any, group: _MeshGroup) -> None:
        function = dolfinx.fem.Function(space, name=name)
        previous = dolfinx.fem.Function(space, name=f"{name}_n")
        self.spaces[name] = space
        self.functions[name] = function
        self.prev_functions[name] = previous
        self.test_functions[name] = ufl.TestFunction(space)
        group = self._mesh_groups.setdefault(group.key, group)
        group.fields.append(name)
        self._field_mesh[name] = group.key

    def _group_for_region(self, region: RegionSubmesh) -> _MeshGroup:
        if region.is_parent:
            return _MeshGroup(key="parent", kind="parent", mesh=region.mesh)
        return _MeshGroup(
            key=f"region[{region.key}]",
            kind="region",
            mesh=region.mesh,
            domains=tuple(region.domains),
        )

    def _group_for_surface(self, surface: SurfaceSubmesh) -> _MeshGroup:
        return _MeshGroup(
            key=f"{surface.kind}[{surface.region}]",
            kind="surface",
            mesh=surface.mesh,
            region=surface.region,
        )

    def _build_context(self) -> None:
        mesh = self.mesh
        # Every Constant is created from the canonical SI value of its declared
        # parameter.  Use the raw ``parameter.value`` here and a spec that says
        # ``D_A = 1 mm^2/s`` would be solved as 1 m^2/s.
        si_values = collect_si_parameters(self.spec)
        constant_names = {parameter.name for parameter in self.spec.parameters}
        constant_names.update(
            field.gamma_max.name
            for field in self.spec.surface_fields
            if field.gamma_max is not None
        )
        constant_names.add("T_operating")
        self.params: dict[str, Any] = {
            name: dolfinx.fem.Constant(mesh, np.float64(float(si_values[name])))
            for name in sorted(constant_names)
            if name in si_values
        }
        self.params.setdefault("t", dolfinx.fem.Constant(mesh, np.float64(0.0)))
        self.point_scalars: dict[str, Any] = {}
        for field_spec in self.spec.surface_fields:
            if self.spec.dimension == 1:
                initial = _constant_value(field_spec.initial_value)
                self.point_scalars[field_spec.name] = dolfinx.fem.Constant(
                    mesh, np.float64(float(initial if initial is not None else 0.0))
                )
        self.dt_constant = dolfinx.fem.Constant(mesh, np.float64(self.dt))
        self.context = FormContext(
            mesh=mesh,
            submeshes=dict(self.topology.submeshes),
            entity_maps=list(self.topology.entity_maps),
            cell_tags=self.topology.cell_tags,
            facet_tags=self.topology.facet_tags,
            dx_parent=self.topology.dx_parent,
            ds_parent=self.topology.ds_parent,
            dS_interfaces=dict(self.topology.dS_interfaces),
            dx_surfaces=dict(self.topology.dx_surfaces),
            spaces=self.spaces,
            functions=self.functions,
            prev_functions=self.prev_functions,
            test_functions=self.test_functions,
            params=self.params,
            dt=self.dt_constant,
            coordinate_system=self.spec.coordinate_system,
            area_scale=self._area_scale(),
            is_steady=self.mode == "steady",
            point_scalar_values=self.point_scalars,
            cell_tag_ids=dict(self.topology.cell_tag_ids),
            facet_tag_ids=dict(self.topology.facet_tag_ids),
        )
        self._initialise_fields()

    def _area_scale(self) -> float:
        """Cross-section area applied to 1D integrands (m^2)."""
        configured = self.options.get("area_scale")
        if configured is not None:
            return float(configured)
        # ``analyze_symbolic`` proposes ``observable_scaling["area_scale"]`` for
        # the 1D reduction; honouring it is what makes the suggested patch work
        # without also hand-editing characteristic_scales.
        scaling = self.spec.observable_scaling.get("area_scale")
        if isinstance(scaling, (int, float)) and not isinstance(scaling, bool):
            if float(scaling) > 0.0:
                return float(scaling)
        area = self.spec.characteristic_scales.area
        return float(area) if area is not None else 1.0

    def _initialise_fields(self) -> None:
        for field_spec in self.spec.bulk_fields:
            self._apply_initial(self.functions[field_spec.name], field_spec.initial_value)
        if self._thermal_active():
            self._apply_initial(self.functions["T"], self.spec.thermal.initial_value)
        if self.spec.dimension >= 2:
            for field_spec in self.spec.surface_fields:
                self._apply_initial(self.functions[field_spec.name], field_spec.initial_value)
        for function in self.functions.values():
            function.x.scatter_forward()
        self._sync_previous()

    def _apply_initial(self, function: Any, expression: Expr) -> None:
        constant = self._numeric_value(expression)
        if constant is not None:
            function.x.array[:] = float(constant)
            return
        value = _expr_to_ufl(
            expression,
            mesh=function.function_space.mesh,
            params=self.params,
            path="initial_value",
        )
        points = function.function_space.element.interpolation_points
        if callable(points):  # pragma: no cover - older basix spells it as a method
            points = points()
        function.interpolate(dolfinx.fem.Expression(value, points))

    def _numeric_value(self, expression: Expr) -> float | None:
        """Evaluate an initial/BC expression that has no spatial dependence."""
        params = {
            name: float(getattr(value, "value", value)) for name, value in self.params.items()
        }
        try:
            value = _expr_to_ufl(
                expression, mesh=self.mesh, params=params, path="initial_value"
            )
        except ValueError:
            return None
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
        return None

    def _sync_previous(self) -> None:
        for name, function in self.functions.items():
            self.prev_functions[name].x.array[:] = function.x.array

    def _build_bundle(self) -> None:
        if self.plan.weak_form_path is None:
            raise ValueError("RunPlan.weak_form_path is required")
        builder = load_weak_form_module(Path(self.plan.weak_form_path))
        if self._form_build_cb is not None:
            self._form_build_cb()
        self.bundle: FormBundle = builder(self.context)
        if not self.bundle.residual_blocks:
            raise ValueError("the generated weak form contains no residual blocks")
        self.bcs = list(self.bundle.bcs) + self._supplementary_dirichlet_bcs()
        self.entity_maps = list(self.bundle.entity_maps) or list(self.topology.entity_maps)

    # -- supplementary Dirichlet conditions ------------------------------
    def _supplementary_dirichlet_bcs(self) -> list[Any]:
        """BCs the generated module cannot build (submesh-restricted spaces).

        A codim-0 (region) submesh has no parent facet tags it can locate dofs
        from, so those Dirichlet conditions are built here.  Parameter-driven and
        spatially varying values (``"c_bulk * (1 + x)"``) are interpolated into a
        ``fem.Function`` and registered in :attr:`_dirichlet_field_updates` so a
        sweep or a transient step re-interpolates them from the live constants.
        """
        bcs: list[Any] = []
        self._dirichlet_field_updates: list[Any] = []
        fdim = self.topology.tdim - 1
        for bc_spec in self.spec.bcs:
            if bc_spec.kind != "dirichlet":
                continue
            field_name = "T" if bc_spec.field in _THERMAL_ALIASES else bc_spec.field
            space = getattr(self, "spaces", {}).get(field_name) or getattr(
                self, "spaces", {}
            ).get(bc_spec.field)
            if space is None:
                raise ValueError(
                    f"Dirichlet BC references unknown field {bc_spec.field!r} "
                    f"(known fields: {sorted(getattr(self, 'spaces', {}))})"
                )
            if space.mesh is self.mesh:
                # The generated _make_dirichlet (parent mesh) owns this one.
                continue
            region = self._region_for_space(space)
            if region is None or not region.boundary_facets:
                raise ValueError(
                    f"Dirichlet BC on {bc_spec.boundary!r} for {bc_spec.field!r} "
                    "targets a submesh whose facets cannot be mapped back to the "
                    "parent mesh"
                )
            tag = self.topology.facet_tag_ids.get(bc_spec.boundary)
            if tag is None:
                raise ValueError(
                    f"Dirichlet BC region {bc_spec.boundary!r} is not bound to a "
                    f"facet tag (bound: {sorted(self.topology.facet_tag_ids)})"
                )
            parent_facets = np.flatnonzero(self.topology.facet_tag_values == int(tag))
            sub_facets = np.asarray(
                sorted(
                    region.boundary_facets[int(facet)]
                    for facet in parent_facets
                    if int(facet) in region.boundary_facets
                ),
                dtype=np.int32,
            )
            if sub_facets.size == 0:
                raise ValueError(
                    f"Dirichlet BC region {bc_spec.boundary!r} matches zero facets "
                    f"of submesh {region.key!r}; the declared predicate selects no "
                    "boundary of this mesh"
                )
            dofs = dolfinx.fem.locate_dofs_topological(space, fdim, sub_facets)
            value = _constant_value(bc_spec.expr)
            if value is not None:
                bcs.append(dolfinx.fem.dirichletbc(float(value), dofs, space))
                continue
            ufl_value = _expr_to_ufl(
                bc_spec.expr,
                mesh=space.mesh,
                params=self.params,
                path=f"bcs:{bc_spec.boundary}",
            )
            function = dolfinx.fem.Function(space)
            points = space.element.interpolation_points
            if callable(points):
                points = points()
            expression = dolfinx.fem.Expression(ufl_value, points)
            function.interpolate(expression)
            self._dirichlet_field_updates.append((function, expression, space))
            # ``V=None`` means "the value's own space", which is exactly the
            # submesh space here; passing V explicitly breaks on the Function
            # overload in DOLFINx >= 0.11.
            bcs.append(dolfinx.fem.dirichletbc(function, dofs))
        return bcs

    def _refresh_dirichlet_updates(self) -> None:
        """Re-interpolate parametric/spatial Dirichlet values after a change."""
        context = getattr(self, "context", None)
        if context is None:
            return
        for function, expression in getattr(context, "dirichlet_updates", ()) or ():
            function.interpolate(expression)
        for function, expression, _space in getattr(
            self, "_dirichlet_field_updates", ()
        ) or ():
            function.interpolate(expression)

    def _region_for_space(self, space: Any) -> RegionSubmesh | None:
        for region in self.topology.region_submeshes.values():
            if region.mesh is space.mesh:
                return region
        return None

    # -- scalar blocks ---------------------------------------------------
    def _build_scalar_couplings(self) -> None:
        self.scalar_couplings: list[dict[str, Any]] = []
        self.point_functionals: dict[tuple[str, float], _PointFunctional] = {}
        for index, block in enumerate(self.bundle.scalar_ode_blocks):
            coupling: dict[str, Any] = {
                "block": block,
                "theta_index": index,
                "gamma_max": self._gamma_max(block),
                "functionals": {},
                "dependent_blocks": [],
            }
            # ``position: "min"/"max"`` and internal ``between: [A, B]``
            # predicates carry no numeric coordinate in the spec; the exact 0D
            # point is resolved from the mesh's own facet tags.
            coordinate = self._resolve_point_coordinate(
                block.interface, float(block.point_coord)
            )
            coupling["point_coord"] = coordinate
            for name, space in self.spaces.items():
                functional = self._point_functional(name, space, coordinate)
                if functional is not None:
                    coupling["functionals"][name] = functional
            for block_index, residual_block in enumerate(self.bundle.residual_blocks):
                for term in residual_block.terms:
                    if self._term_uses_point_scalar(term, block.name):
                        coupling["dependent_blocks"].append(block_index)
                        break
            self.scalar_couplings.append(coupling)
            self._scalar_history[block.name] = []
            self._theta_now[block.name] = 0.0
            self._theta_prev[block.name] = 0.0
        self._initialise_scalars()

    def _gamma_max(self, block: ScalarODEBlock) -> float:
        if block.gamma_max_param is None:
            return 1.0
        constant = self.params.get(block.gamma_max_param)
        if constant is None:
            raise KeyError(
                f"scalar block {block.name!r} references gamma_max parameter "
                f"{block.gamma_max_param!r}, which is not declared"
            )
        return float(getattr(constant, "value", constant))

    def _term_uses_point_scalar(self, term: Any, name: str) -> bool:
        constant = self.point_scalars.get(name)
        if constant is None:
            return False
        return any(candidate is constant for candidate in term.constants())

    def _initialise_scalars(self) -> None:
        for coupling in self.scalar_couplings:
            block = coupling["block"]
            field_spec = next(
                (item for item in self.spec.surface_fields if item.name == block.name), None
            )
            initial = 0.0
            if field_spec is not None:
                value = _constant_value(field_spec.initial_value)
                if value is not None:
                    initial = float(value)
            self._theta_now[block.name] = initial
            self._theta_prev[block.name] = initial
        self._sync_point_scalars([self._theta_now[name] for name in self._theta_names()])

    def _theta_names(self) -> list[str]:
        return [coupling["block"].name for coupling in self.scalar_couplings]

    def _theta_values(self) -> list[float]:
        return [self._theta_now[name] for name in self._theta_names()]

    def _sync_point_scalars(self, thetas: Sequence[float]) -> None:
        for name, value in zip(self._theta_names(), thetas):
            constant = self.point_scalars.get(name)
            if constant is not None:
                constant.value = float(value)

    def _resolve_point_coordinate(self, region: str, fallback: float) -> float:
        """Exact 1D coordinate of a point boundary/interface from the mesh tags.

        A 1D mesh tags its 0D end points and internal interfaces as facets, so
        the physical coordinate of ``region`` is a property of the mesh, not of
        the (possibly symbolic) spec predicate.  Resolving it here makes the
        standard ``{"type": "plane", "axis": "x", "position": "max"}`` and
        ``between: [A, B]`` predicates work without a non-standard point hint.
        """
        if self.spec.dimension != 1:
            return float(fallback)
        tag = self.topology.facet_tag_ids.get(region)
        if tag is None:
            return float(fallback)
        entities = np.flatnonzero(self.topology.facet_tag_values == int(tag))
        coordinates = _vertex_coordinates(self.mesh)
        if coordinates.size == 0:  # pragma: no cover - empty mesh
            return float(fallback)
        values = (
            np.asarray(coordinates[entities, 0], dtype=float)
            if entities.size
            else np.empty(0, dtype=float)
        )
        # The owning rank of a 1D end point is a single rank, so the tag may
        # match nothing locally while matching exactly one vertex globally.  The
        # resolution must therefore be an *identical* collective on every rank.
        local_min = float(values.min()) if values.size else math.inf
        local_max = float(values.max()) if values.size else -math.inf
        count = int(self.comm.allreduce(int(values.size), op=MPI.SUM))
        low = float(self.comm.allreduce(local_min, op=MPI.MIN))
        high = float(self.comm.allreduce(local_max, op=MPI.MAX))
        if count == 0 or not math.isfinite(low) or not math.isfinite(high):
            raise ValueError(
                f"region {region!r} is bound to facet tag {int(tag)} but matches no "
                "mesh entity; the declared predicate selects no point of this mesh"
            )
        if abs(high - low) > 1.0e-12 * max(1.0, abs(high)):
            raise ValueError(
                f"region {region!r} matches {count} points spanning x=[{low}, {high}]; "
                "a 0D point value requires exactly one coordinate"
            )
        return float(0.5 * (low + high))

    def _point_functional(
        self, name: str, space: Any, coordinate: float
    ) -> _PointFunctional | None:
        """Exact point value of ``name`` as a linear functional of the dofs.

        The containing cell is owned by exactly one rank, so that rank computes
        the Lagrange weights and broadcasts them.  Every rank then keeps only the
        weights of *its own* dofs, which makes the subsequent
        ``allreduce``-based point value both exact and free of double counting
        (and keeps every collective call on all ranks).
        """
        cache_key = (str(name), round(float(coordinate), 12))
        cached = self.point_functionals.get(cache_key)
        if cached is not None:
            return cached
        mesh = space.mesh
        tdim = int(mesh.topology.dim)
        gdim = int(mesh.geometry.dim)
        point = np.zeros((1, 3))
        point[0, 0] = float(coordinate)
        # Creating a Function allocates a PETSc ghosted vector (collective), so
        # it must happen on every rank - not only on the rank that owns the point.
        scratch = dolfinx.fem.Function(space)
        tree = dolfinx.geometry.bb_tree(mesh, tdim)
        candidates = dolfinx.geometry.compute_collisions_points(tree, point)
        colliding = dolfinx.geometry.compute_colliding_cells(mesh, candidates, point)
        n_owned_cells = int(mesh.topology.index_map(tdim).size_local)
        local_cell: int | None = None
        for candidate in colliding.links(0):
            if 0 <= int(candidate) < n_owned_cells:
                local_cell = int(candidate)
                break
        owner = int(
            self.comm.allreduce(
                self.rank if local_cell is not None else self.comm.size, op=MPI.MIN
            )
        )
        if owner >= self.comm.size:
            raise ValueError(
                f"point {coordinate!r} for field {name!r} is not inside the mesh; "
                "check the declared point/interface coordinate"
            )
        payload: tuple[np.ndarray, np.ndarray, int] | None = None
        if self.rank == owner and local_cell is not None:
            dofmap = space.dofmap
            cell_dofs = np.asarray(dofmap.cell_dofs(local_cell), dtype=np.int64)
            weights = np.zeros(cell_dofs.size, dtype=float)
            eval_point = point[0:1, :]
            eval_cell = np.asarray([local_cell], dtype=np.int32)
            for index, dof in enumerate(cell_dofs):
                scratch.x.array[:] = 0.0
                scratch.x.array[int(dof)] = 1.0
                weights[index] = float(
                    np.asarray(scratch.eval(eval_point, eval_cell)).reshape(-1)[0]
                )
            payload = (
                _global_dofs(space.dofmap.index_map, cell_dofs),
                weights,
                local_cell,
            )
        global_dofs, weights, cell = self.comm.bcast(payload, root=owner)
        index_map = space.dofmap.index_map
        n_local = int(index_map.size_local)
        r0 = int(index_map.local_range[0])
        local_weights = np.zeros(n_local + int(index_map.num_ghosts), dtype=float)
        for global_dof, weight in zip(np.asarray(global_dofs), np.asarray(weights)):
            local = int(global_dof) - r0
            if 0 <= local < n_local:  # ghost dofs are counted by their owner
                local_weights[local] += float(weight)
        functional = _PointFunctional(
            field=name,
            coordinate=tuple(float(value) for value in point[0, :gdim]),
            global_dofs=np.asarray(global_dofs, dtype=np.int64),
            weights=np.asarray(weights, dtype=float),
            local_weights=local_weights,
        )
        self.point_functionals[cache_key] = functional
        return functional

    # -- scalar closure evaluation ---------------------------------------
    def _scalar_values(self, thetas: Sequence[float]) -> dict[str, dict[str, Any]]:
        """Point values for *each* scalar block, keyed by block name.

        The generated closures look fields up by plain name, so a single shared
        dict would let a block that samples the field at another coordinate
        overwrite this block's value (two species at two points then read the
        same location).
        """
        base = [float(value) for value in thetas]
        return {
            coupling["block"].name: self._scalar_values_for(coupling, base)
            for coupling in self.scalar_couplings
        }

    def _scalar_values_for(
        self, coupling: dict[str, Any], thetas: Sequence[float]
    ) -> dict[str, Any]:
        values: dict[str, Any] = {}
        for name, functional in coupling["functionals"].items():
            value = functional.value(self.functions[name], self.comm)
            values[name] = value
            values[f"{name}__plus"] = value
            values[f"{name}__minus"] = value
        for name, value in zip(self._theta_names(), thetas):
            values[name] = float(value)
        return values

    def _scalar_flux(self, values: dict[str, Any], coupling: dict[str, Any]) -> float:
        block = coupling["block"]
        flux = float(block.flux_plus_fn(values))
        if block.flux_minus_fn is not None:
            flux += float(block.flux_minus_fn(values))
        return flux

    def _scalar_storage_scale(self, coupling: dict[str, Any]) -> float:
        return coupling["gamma_max"] if coupling["block"].representation == "coverage" else 1.0

    def _scalar_residual_with_values(
        self,
        coupling: dict[str, Any],
        values: dict[str, Any],
        thetas: Sequence[float],
    ) -> float:
        """Scalar-block residual from an already evaluated ``values`` dict."""
        block = coupling["block"]
        index = coupling["theta_index"]
        rate = float(block.rate_fn(values))
        flux = self._scalar_flux(values, coupling)
        scale = self._scalar_storage_scale(coupling)
        storage = 0.0
        if self.mode != "steady":
            storage = (
                scale
                * (float(thetas[index]) - float(self._theta_prev[block.name]))
                / float(self.dt_constant.value)
            )
        return float(storage - (scale * rate + flux))

    def _scalar_residual(
        self,
        coupling: dict[str, Any],
        thetas: Sequence[float],
        overrides: dict[str, float] | None = None,
    ) -> float:
        values = self._scalar_values_for(coupling, thetas)
        if overrides:
            values.update(overrides)
        return self._scalar_residual_with_values(coupling, values, thetas)

    def _scalar_jacobian_block(
        self, thetas: Sequence[float]
    ) -> tuple[np.ndarray, list[dict[str, float]]]:
        """Full ``dF_row_i / dtheta_j`` block plus per-row point-field derivatives.

        Every scalar row is differentiated with respect to every scalar unknown
        (competitive adsorption couples ``theta_1`` and ``theta_2``), and the
        coupling of each row to the point value of every bulk field is returned
        so the caller can insert the dense column entries.
        """
        base = [float(value) for value in thetas]
        n_scalar = len(self.scalar_couplings)
        matrix = np.zeros((n_scalar, n_scalar), dtype=float)
        values_base = self._scalar_values(base)
        for column in range(n_scalar):
            step = 1.0e-7 * max(1.0, abs(base[column]))
            plus = list(base)
            plus[column] += step
            minus = list(base)
            minus[column] -= step
            values_plus = self._scalar_values(plus)
            values_minus = self._scalar_values(minus)
            for row, coupling in enumerate(self.scalar_couplings):
                block_name = coupling["block"].name
                high = self._scalar_residual_with_values(
                    coupling, values_plus[block_name], plus
                )
                low = self._scalar_residual_with_values(
                    coupling, values_minus[block_name], minus
                )
                matrix[row, column] = (high - low) / (2.0 * step)
        field_derivatives: list[dict[str, float]] = []
        for coupling in self.scalar_couplings:
            derivatives: dict[str, float] = {}
            row_values = values_base[coupling["block"].name]
            for name in coupling["functionals"]:
                value = float(row_values.get(name, 0.0))
                delta = 1.0e-7 * max(1.0, abs(value))
                high = self._scalar_residual_with_values(
                    coupling,
                    {**row_values, name: value + delta, f"{name}__plus": value + delta,
                     f"{name}__minus": value + delta},
                    base,
                )
                low = self._scalar_residual_with_values(
                    coupling,
                    {**row_values, name: value - delta, f"{name}__plus": value - delta,
                     f"{name}__minus": value - delta},
                    base,
                )
                derivatives[name] = (high - low) / (2.0 * delta)
            field_derivatives.append(derivatives)
        return matrix, field_derivatives

    # -- solver selection ------------------------------------------------
    def _classify_solver_path(self) -> None:
        multi_domain = False
        single_term = True
        for block in self.bundle.residual_blocks:
            domains = {_integration_domain(term) for term in block.terms}
            if len(domains) > 1 or -1 in domains:
                multi_domain = True
            if len(block.terms) != 1:
                single_term = False
        on_parent = all(space.mesh is self.mesh for space in self.spaces.values())
        if self.n_scalar:
            self.solver_path = "snes_scalar"
        elif multi_domain or not single_term or not on_parent:
            # Multi-term blocks, submesh-restricted arguments and interior-facet
            # surface species all need the per-term assembly path: FFCx cannot
            # compile one form spanning several meshes, and UFL rejects
            # unrestricted Arguments of a facet-submesh space on ``dS``.
            self.solver_path = "snes_multi_term"
        else:
            self.solver_path = "nonlinear_problem"
        self.solver = self._make_solver()

    def _make_solver(self) -> Any:
        if self.solver_path == "nonlinear_problem":
            return _StandardNonlinearProblem(self)
        return _MonolithicSnesSolver(self)

    # -- state helpers ---------------------------------------------------
    def _set_time(self, time: float) -> None:
        self.time = float(time)
        self.context.set_param("t", float(time))
        self._refresh_dirichlet_updates()

    def _snapshot(self) -> dict[str, Any]:
        return {
            "functions": {name: function.x.array.copy() for name, function in self.functions.items()},
            "previous": {
                name: function.x.array.copy() for name, function in self.prev_functions.items()
            },
            "theta": dict(self._theta_now),
            "theta_previous": dict(self._theta_prev),
            "time": self.time,
            "dt": float(self.dt_constant.value),
        }

    def _restore(self, state: dict[str, Any]) -> None:
        for name, array in state["functions"].items():
            self.functions[name].x.array[:] = array
            self.functions[name].x.scatter_forward()
        for name, array in state["previous"].items():
            self.prev_functions[name].x.array[:] = array
            self.prev_functions[name].x.scatter_forward()
        self._theta_now.update(state["theta"])
        self._theta_prev.update(state["theta_previous"])
        self.dt_constant.value = float(state["dt"])
        self._set_time(state["time"])
        self._sync_point_scalars(self._theta_values())

    def _accept(self) -> None:
        for name, function in self.functions.items():
            function.x.scatter_forward()
            self.prev_functions[name].x.array[:] = function.x.array
        self._theta_prev.update(self._theta_now)
        self._sync_point_scalars(self._theta_values())

    # -- diagnostics -----------------------------------------------------
    def _assemble(self, expr: Any) -> float:
        local = dolfinx.fem.assemble_scalar(
            dolfinx.fem.form(expr, entity_maps=list(self.entity_maps))
        )
        return float(self.comm.allreduce(local, op=MPI.SUM))

    def _observable_value(self, entry: dict[str, Any]) -> float:
        scale = float(entry.get("scale") or 1.0)
        measure = entry.get("measure")
        if measure is None:
            field_name = str(entry.get("field", ""))
            if field_name in self._theta_now:
                # A 0D scalar-block species *is* a point value.
                return scale * float(self._theta_now[field_name])
            coordinate = self._resolve_point_coordinate(
                str(entry.get("region") or ""), float(entry.get("point_coord") or 0.0)
            )
            space = self.spaces.get(field_name)
            if space is None:
                return 0.0
            functional = self._point_functional(field_name, space, coordinate)
            if functional is None:
                return 0.0
            return scale * functional.value(self.functions[field_name], self.comm)
        value = self._assemble(entry["expr"] * measure)
        if entry.get("average"):
            normalization = entry.get("normalization")
            if normalization is not None:
                value /= float(normalization)
            else:
                # ``expr`` already carries the geometry weight (2*pi*r for
                # axisymmetric, the cross-section area for 1D), so the region
                # measure must be integrated with the same weight.
                reference = self._assemble(self._geometry_weight(measure) * measure)
                if abs(reference) > 0.0:
                    value /= reference
        return scale * value

    def _geometry_weight(self, measure: Any) -> Any:
        """Geometry weight matching the generated integrands of ``measure``."""
        if self.spec.dimension == 1:
            # 1D integrands already carry the cross-section area; a summed
            # multi-domain measure has no single ``ufl_domain()`` either.
            return float(self.context.area_scale)
        if self.context.coordinate_system != "axisymmetric":
            return 1.0
        domain = self._measure_domain(measure)
        if domain is None:  # pragma: no cover - defensive
            return 1.0
        return 2.0 * ufl.pi * ufl.SpatialCoordinate(domain)[0]

    @staticmethod
    def _measure_domain(measure: Any) -> Any | None:
        """Return the UFL domain of a ``Measure`` or summed ``MeasureSum``."""
        ufl_domain = getattr(measure, "ufl_domain", None)
        if callable(ufl_domain):
            return ufl_domain()
        for part in getattr(measure, "_measures", ()) or ():
            candidate = getattr(part, "ufl_domain", None)
            if callable(candidate):
                domain = candidate()
                if domain is not None:
                    return domain
        return None

    def _bcs_by_field(self) -> dict[str, list[Any]]:
        grouped: dict[str, list[Any]] = {}
        for bc in self.bcs or ():
            space = getattr(bc, "function_space", None)
            if space is None:
                continue
            for name, candidate in self.spaces.items():
                if _same_space(space, candidate):
                    grouped.setdefault(name, []).append(bc)
                    break
        return grouped

    def _dirichlet_reaction_fluxes(self) -> dict[str, float]:
        """Exact discrete reaction flux through every essential boundary.

        A Dirichlet BC constrains a dof instead of solving its row, so the
        boundary exchange it represents is invisible to the weak-form fluxes.
        At convergence every free row is zero, hence the residual summed over
        the *constrained* rows equals the net exchange (with the outward-positive
        convention ``delta_storage + dt*sum(flux) - dt*reaction == 0``).
        """
        grouped = self._bcs_by_field()
        if not grouped:
            return {}
        fluxes: dict[str, float] = {}
        for name, bcs in grouped.items():
            space = self.spaces.get(name)
            blocks = [
                block
                for block in self.bundle.residual_blocks
                if block.unknown_name == name
            ]
            if space is None or not blocks:
                continue
            dofs: set[int] = set()
            for bc in bcs:
                dofs.update(int(dof) for dof in np.asarray(_bc_dofs(bc)).reshape(-1))
            if not dofs:
                continue
            index_map = space.dofmap.index_map
            n_local = int(index_map.size_local)
            vector = dolfinx.fem.petsc.create_vector(space)
            try:
                with vector.localForm() as local:
                    local.array[:] = 0.0
                for block in blocks:
                    for term in block.terms:
                        dolfinx.fem.petsc.assemble_vector(
                            vector,
                            dolfinx.fem.form(
                                term, entity_maps=list(self.entity_maps)
                            ),
                        )
                vector.ghostUpdate(
                    PETSc.InsertMode.ADD_VALUES, PETSc.ScatterMode.REVERSE
                )
                vector.ghostUpdate(
                    PETSc.InsertMode.INSERT_VALUES, PETSc.ScatterMode.FORWARD
                )
                array = np.asarray(vector.array, dtype=float)
                total = float(
                    sum(array[dof] for dof in dofs if 0 <= dof < n_local)
                )
            finally:
                vector.destroy()
            total = float(self.comm.allreduce(total, op=MPI.SUM))
            prefix = "thermal" if name == "T" else f"bulk_{name}"
            fluxes[f"{prefix}_flux_dirichlet"] = -total
        return fluxes

    def _conservation_values(self) -> dict[str, float]:
        values: dict[str, float] = {}
        for key, expr in (self.bundle.conservation_terms or {}).items():
            try:
                values[key] = self._assemble(expr)
            except Exception as error:  # pragma: no cover - diagnostics only
                self.warnings.append(f"conservation diagnostic {key!r} failed: {error}")
        try:
            values.update(self._dirichlet_reaction_fluxes())
        except Exception as error:  # pragma: no cover - diagnostics only
            self.warnings.append(f"Dirichlet reaction flux failed: {error}")
        if self.scalar_couplings:
            area = float(self.context.area_scale)
            thetas = self._theta_values()
            for coupling in self.scalar_couplings:
                rich = self._scalar_values_for(coupling, thetas)
                block = coupling["block"]
                scale = self._scalar_storage_scale(coupling)
                theta = float(self._theta_now[block.name])
                values[f"surface_{block.name}_inventory"] = scale * theta * area
                rate = float(block.rate_fn(rich))
                values[f"surface_{block.name}_flux"] = -self._scalar_flux(rich, coupling) * area
                values[f"surface_{block.name}_reaction"] = scale * rate * area
        return values

    def _field_statistics(self) -> tuple[dict[str, dict[str, float]], dict[str, dict[str, Any]]]:
        """Per-field extrema plus the bounds audit.

        ``bounds_violations[...]["violated"]`` (and ``negative``/``above_one``)
        are based on the **run-wide** extrema, so a transient excursion that
        recovers before the end of the run is still reported.  ``final_min`` /
        ``final_max`` keep describing the last accepted state.
        """
        stats: dict[str, dict[str, float]] = {}
        violations: dict[str, dict[str, Any]] = {}
        tolerance = float(self.options.get("bounds_tolerance", 1e-9))
        coverage_fields = {
            field_spec.name
            for field_spec in self.spec.surface_fields
            if field_spec.representation == "coverage"
        }
        for name, function in self.functions.items():
            values = np.asarray(function.x.array, dtype=float)
            local_min = float(values.min()) if values.size else math.inf
            local_max = float(values.max()) if values.size else -math.inf
            final_min = float(self.comm.allreduce(local_min, op=MPI.MIN))
            final_max = float(self.comm.allreduce(local_max, op=MPI.MAX))
            index_map = function.function_space.dofmap.index_map
            n_owned = int(index_map.size_local) * int(
                function.function_space.dofmap.index_map_bs
            )
            owned = values[:n_owned]  # ghosts must never be double counted
            total = float(
                self.comm.allreduce(float(owned.sum()) if owned.size else 0.0, op=MPI.SUM)
            )
            count = int(self.comm.allreduce(int(owned.size), op=MPI.SUM))
            run_min, run_max = self._dof_extrema.get(name, (final_min, final_max))
            stats[name] = {
                "final_min": final_min,
                "final_max": final_max,
                "final_mean": total / count if count else 0.0,
                "run_min": float(run_min),
                "run_max": float(run_max),
            }
            negative = float(run_min) < -tolerance
            above_one = name in coverage_fields and float(run_max) > 1.0 + tolerance
            violations[name] = {
                "field": name,
                "kind": "coverage" if name in coverage_fields else "concentration",
                "final_min": final_min,
                "final_max": final_max,
                "run_min": float(run_min),
                "run_max": float(run_max),
                "tolerance": tolerance,
                "negative": bool(negative),
                "above_one": bool(above_one),
                "final_negative": bool(final_min < -tolerance),
                "final_above_one": bool(
                    name in coverage_fields and final_max > 1.0 + tolerance
                ),
                "violated": bool(negative or above_one),
            }
        for name, values in self._scalar_history.items():
            if not values:
                continue
            final = float(values[-1])
            run_min = float(min(values))
            run_max = float(max(values))
            stats[name] = {
                "final_min": final,
                "final_max": final,
                "final_mean": final,
                "run_min": run_min,
                "run_max": run_max,
            }
            coverage = name in coverage_fields
            negative = run_min < -tolerance
            above_one = coverage and run_max > 1.0 + tolerance
            violations[name] = {
                "field": name,
                "kind": "coverage" if coverage else "concentration",
                "final_min": final,
                "final_max": final,
                "run_min": run_min,
                "run_max": run_max,
                "tolerance": tolerance,
                "negative": bool(negative),
                "above_one": bool(above_one),
                "final_negative": bool(final < -tolerance),
                "final_above_one": bool(coverage and final > 1.0 + tolerance),
                "violated": bool(negative or above_one),
            }
        for name, frames in self._frame_values.items():
            if name in stats or not frames:
                continue
            concatenated = np.concatenate([np.asarray(frame) for frame in frames])
            if concatenated.size:
                stats[name] = {
                    "final_min": float(concatenated[-len(frames[-1]):].min()),
                    "final_max": float(concatenated[-len(frames[-1]):].max()),
                    "final_mean": float(np.mean(frames[-1])),
                    "run_min": float(concatenated.min()),
                    "run_max": float(concatenated.max()),
                }
        return stats, violations

    def _observables(self) -> dict[str, float]:
        return {
            name: float(self._observable_value(entry))
            for name, entry in self.bundle.observables.items()
        }

    def _accumulate_balance(self, dt: float) -> None:
        """Add one accepted step's discrete balance using *that step's* dt.

        Adaptive halving means ``dt`` changes during a run, so the balance has to
        be accumulated step by step instead of multiplying the final flux by a
        single timestep.
        """
        history = self._conservation_history
        if len(history) < 2:
            return
        previous, current = history[-2], history[-1]
        for key, value in current.items():
            parsed = _parse_conservation_key(key)
            if parsed is None:
                continue
            species, kind = parsed
            if kind == "inventory":
                delta = float(value) - float(previous.get(key, 0.0))
                self._balance_raw[species] = self._balance_raw.get(species, 0.0) + delta
                self._balance_scale[species] = (
                    self._balance_scale.get(species, 0.0)
                    + abs(float(previous.get(key, 0.0)))
                    + abs(float(value))
                )
            elif kind == "flux":
                contribution = float(dt) * float(value)
                self._balance_raw[species] = self._balance_raw.get(species, 0.0) + contribution
                self._balance_scale[species] = (
                    self._balance_scale.get(species, 0.0) + abs(contribution)
                )
            else:  # reaction
                contribution = -float(dt) * float(value)
                self._balance_raw[species] = self._balance_raw.get(species, 0.0) + contribution
                self._balance_scale[species] = (
                    self._balance_scale.get(species, 0.0) + abs(contribution)
                )

    def _record_frame(self) -> None:
        self._frame_times.append(float(self.time))
        for name, function in self.functions.items():
            group = self._mesh_groups[self._field_mesh[name]]
            self._frame_values.setdefault(name, []).append(
                self._vertex_values(function, group)
            )
            # Run-wide extrema over the *dofs* (not just the vertices), which is
            # what the bounds audit must use: a P2 interior dof can violate a
            # bound that no vertex shows.
            values = np.asarray(function.x.array, dtype=float)
            low = float(values.min()) if values.size else math.inf
            high = float(values.max()) if values.size else -math.inf
            low = float(self.comm.allreduce(low, op=MPI.MIN))
            high = float(self.comm.allreduce(high, op=MPI.MAX))
            previous = self._dof_extrema.get(name, (math.inf, -math.inf))
            self._dof_extrema[name] = (min(previous[0], low), max(previous[1], high))
        for coupling in self.scalar_couplings:
            name = coupling["block"].name
            self._scalar_history[name].append(float(self._theta_now[name]))
        self._observable_history.append(self._observables())
        self._conservation_history.append(self._conservation_values())

    def _vertex_values(self, function: Any, group: _MeshGroup) -> np.ndarray:
        mesh = group.mesh
        tdim = int(mesh.topology.dim)
        vertex_map = mesh.topology.index_map(0)
        n_vertices = int(vertex_map.size_local) + int(vertex_map.num_ghosts)
        if n_vertices == 0:
            return np.empty(0, dtype=float)
        coordinates = _vertex_coordinates(mesh)
        mesh.topology.create_connectivity(tdim, 0)
        cell_vertices = mesh.topology.connectivity(tdim, 0)
        cell_map = mesh.topology.index_map(tdim)
        vertex_to_cell = np.full(n_vertices, -1, dtype=np.int32)
        for cell in range(int(cell_map.size_local + cell_map.num_ghosts)):
            for vertex in cell_vertices.links(cell):
                if vertex < n_vertices and vertex_to_cell[vertex] < 0:
                    vertex_to_cell[vertex] = cell
        usable = np.flatnonzero(vertex_to_cell >= 0)
        values = np.zeros(n_vertices, dtype=float)
        if usable.size:
            # ``Function.eval`` always wants three coordinates, even for 1D/2D meshes.
            points = np.zeros((usable.size, 3), dtype=coordinates.dtype)
            points[:, : coordinates.shape[1]] = coordinates[usable]
            evaluated = function.eval(points, vertex_to_cell[usable].astype(np.int32))
            values[usable] = np.asarray(evaluated).reshape(usable.size, -1)[:, 0]
        return values

    # -- progress --------------------------------------------------------
    def _emit(self, stage: str, **kwargs: Any) -> None:
        if self.rank != 0:
            return
        try:
            self.progress_cb(ProgressEvent(run_id=self.run_id, stage=stage, **kwargs))
        except Exception:  # pragma: no cover - a bad callback must not stop a solve
            self.warnings.append("progress callback raised; continuing")

    # -- execution -------------------------------------------------------
    def execute(self) -> SimulationResult:
        try:
            if self.mode == "steady":
                self._solve_steady()
            else:
                self._solve_transient()
        except SolverNotConvergedError as error:
            self._write_failure_manifest(error)
            raise
        except Exception as error:  # noqa: BLE001 - the manifest must always be written
            failure = SolverNotConvergedError(
                f"simulation failed: {type(error).__name__}: {error}",
                run_id=self.run_id,
                mode=self.mode,
                diagnostics={
                    "converged": False,
                    "solver_path": self.solver_path,
                    "steps": self._step_records,
                    "rollbacks": self._rollbacks,
                    "exception": type(error).__name__,
                    "message": str(error),
                },
            )
            self._write_failure_manifest(failure)
            raise failure from error
        self.refinement = self._refinement_check()
        return self._finish()

    def _solve_steady(self) -> None:
        self._emit("steady", progress=0.2, message="solving steady state")
        outcome = self.solver.solve()
        self.step_count = 1
        self._last_reason = outcome.reason
        self._last_residual = outcome.residual_norm
        self._step_records.append(
            {
                "step": 0,
                "time": 0.0,
                "dt": None,
                "converged": outcome.converged,
                "reason": outcome.reason,
                "residual_norm": outcome.residual_norm,
                "iterations": outcome.iterations,
            }
        )
        if not outcome.converged:
            raise SolverNotConvergedError(
                f"steady solve did not converge (SNES reason {outcome.reason}, "
                f"residual {outcome.residual_norm!r})",
                run_id=self.run_id,
                mode=self.mode,
                diagnostics=self._failure_diagnostics(outcome),
            )
        self._accept()
        self._record_frame()

    def _solve_transient(self) -> None:
        self._record_frame()
        time = 0.0
        dt = self.dt
        step = 0
        max_steps = int(self.options.get("max_steps") or self.plan.max_steps or 10_000_000)
        self._emit("transient", progress=0.2, step=0, time=0.0, message="starting transient solve")
        while time < self.t_end - 1.0e-12 * max(1.0, self.t_end):
            if step >= max_steps:
                # A run that stops before t_end is *not* a successful run.
                raise SolverNotConvergedError(
                    f"Transient solve hit max_steps={max_steps} at t={time:.6g} before "
                    f"t_end={self.t_end:.6g}",
                    run_id=self.run_id,
                    mode=self.mode,
                    diagnostics={
                        "converged": False,
                        "snes_converged_reason": self._last_reason,
                        "newton_residual": self._last_residual,
                        "solver_path": self.solver_path,
                        "steps": self._step_records,
                        "rollbacks": self._rollbacks,
                        "max_steps": max_steps,
                        "reached_time": float(time),
                        "t_end": float(self.t_end),
                    },
                )
            dt_step = min(dt, self.t_end - time)
            halvings = 0
            while True:
                snapshot = self._snapshot()
                self.dt_constant.value = dt_step
                self._set_time(time + dt_step)
                self._sync_previous()
                outcome = self.solver.solve()
                if outcome.converged:
                    break
                self._restore(snapshot)
                halvings += 1
                self._rollbacks.append(
                    {
                        "step": step,
                        "time": time,
                        "rejected_dt": dt_step,
                        "halvings": halvings,
                        "reason": outcome.reason,
                        "residual_norm": outcome.residual_norm,
                    }
                )
                self._emit(
                    "rollback",
                    progress=min(0.2 + 0.7 * (time / self.t_end if self.t_end else 0.0), 0.95),
                    step=step,
                    time=time,
                    message=f"step rejected (reason {outcome.reason}); halving dt",
                    details={"rejected_dt": dt_step, "halvings": halvings},
                )
                dt_step *= 0.5
                if halvings > self.max_halvings or dt_step < self.dt_min:
                    raise SolverNotConvergedError(
                        f"transient step {step} at t={time:g} did not converge after "
                        f"{halvings} halvings (last reason {outcome.reason}, "
                        f"residual {outcome.residual_norm!r}, dt={dt_step:g})",
                        run_id=self.run_id,
                        mode=self.mode,
                        diagnostics=self._failure_diagnostics(outcome),
                    )
            self.dt_constant.value = dt_step
            self._set_time(time + dt_step)
            self._accept()
            time += dt_step
            step += 1
            self.step_count = step
            self._last_reason = outcome.reason
            self._last_residual = outcome.residual_norm
            self._step_records.append(
                {
                    "step": step,
                    "time": time,
                    "dt": dt_step,
                    "converged": outcome.converged,
                    "reason": outcome.reason,
                    "residual_norm": outcome.residual_norm,
                    "iterations": outcome.iterations,
                    "halvings": halvings,
                }
            )
            self._record_frame()
            self._accumulate_balance(dt_step)
            self._emit(
                "transient",
                progress=min(0.2 + 0.7 * (time / self.t_end if self.t_end else 1.0), 0.95),
                step=step,
                time=time,
                newton_residual=outcome.residual_norm,
                message=f"accepted step {step} (dt={dt_step:g})",
            )
            dt = min(self.dt, dt_step * 2.0) if dt_step < dt else self.dt

    def _failure_diagnostics(self, outcome: _StepOutcome) -> dict[str, Any]:
        return {
            "converged": False,
            "snes_converged_reason": outcome.reason,
            "newton_residual": outcome.residual_norm,
            "solver_path": self.solver_path,
            "steps": self._step_records,
            "rollbacks": self._rollbacks,
        }

    # -- reporting -------------------------------------------------------
    def _species_balances(self) -> tuple[dict[str, float], dict[str, float], dict[str, float]]:
        """Discrete ``delta_storage + dt*flux - dt*reaction`` per species."""
        raw_by_species = dict(self._balance_raw)
        scale_by_species = dict(self._balance_scale)
        balances: dict[str, float] = {}
        for species, raw in raw_by_species.items():
            balances[species] = raw / max(scale_by_species.get(species, 0.0), 1.0e-300)
        mass = [species for species in raw_by_species if not species.startswith("thermal")]
        if mass:
            total_raw = sum(raw_by_species[species] for species in mass)
            total_scale = sum(scale_by_species.get(species, 0.0) for species in mass)
            balances["total_inventory_balance"] = total_raw / max(total_scale, 1.0e-300)
        return balances, raw_by_species, scale_by_species

    # -- spatial averages used by the sensor KPIs ------------------------
    def _measure_for_domains(self, domains: Sequence[str]) -> Any | None:
        names = [str(name) for name in domains if str(name).strip()]
        if not names:
            return self.topology.dx_parent
        measure = None
        for name in names:
            tag = self.topology.cell_tag_ids.get(name)
            if tag is None:
                continue
            part = self.topology.dx_parent(int(tag))
            measure = part if measure is None else measure + part
        return measure

    def _average_over(self, function: Any, measure: Any) -> float | None:
        """Spatial average of ``function`` over ``measure`` (weighted)."""
        weight = self._geometry_weight(measure)
        area = self._assemble(ufl.as_ufl(1.0) * weight * measure)
        if abs(area) <= 0.0:
            return None
        return self._assemble(function * weight * measure) / area

    def _surface_average(self, name: str) -> float | None:
        """``θ̄_k`` = ∫θ_k dΓ / |Γ_k| for a mesh surface species."""
        function = self.functions.get(name)
        if function is None:
            return None
        field_spec = next(
            (item for item in self.spec.surface_fields if item.name == name), None
        )
        region = field_spec.interface if field_spec is not None else name
        measure = self.topology.dS_interfaces.get(region)
        if measure is None:
            surface = self.topology.surfaces.get(region)
            if surface is None:
                return None
            measure = surface.dx
        return self._average_over(function, measure)

    def _volume_average(self, name: str) -> float | None:
        """``c̄_k`` = ∫c_k dΩ / |Ω_k| for a bulk field."""
        function = self.functions.get(name)
        field_spec = next(
            (item for item in self.spec.bulk_fields if item.name == name), None
        )
        if function is None or field_spec is None:
            return None
        measure = self._measure_for_domains(field_spec.domains)
        if measure is None:
            return None
        return self._average_over(function, measure)

    def _surface_species_names(self) -> list[str]:
        return [
            field_spec.name
            for field_spec in self.spec.surface_fields
            if field_spec.name in self.functions or field_spec.name in self._scalar_history
        ]

    # -- KPI helpers -----------------------------------------------------
    @staticmethod
    def _time_at_fraction(
        series: np.ndarray, times: Sequence[float], fraction: float
    ) -> float | None:
        """Time the series first reaches ``fraction`` of its total excursion.

        Returns ``None`` when the series is flat (``|ΔS| <= 1e-15``) or never
        reaches the threshold - a response time must never be invented.
        """
        if series.size < 2:
            return None
        initial = float(series[0])
        change = float(series[-1]) - initial
        if abs(change) <= 1.0e-15:
            return None
        target = initial + fraction * change
        sign = 1.0 if change > 0.0 else -1.0
        reached = (series - target) * sign >= 0.0
        if not bool(reached.any()):
            return None
        first = int(np.argmax(reached))
        if first == 0:
            return float(times[0])
        low, high = float(series[first - 1]), float(series[first])
        t_low, t_high = float(times[first - 1]), float(times[first])
        if high == low:
            return t_high
        return float(t_low + (target - low) / (high - low) * (t_high - t_low))

    @staticmethod
    def _recovery_time(series: np.ndarray, times: Sequence[float]) -> float | None:
        """Time to fall back within 10 % of the baseline after the peak.

        ``None`` when the signal never leaves the baseline or never recovers
        (e.g. a monotonic rise to equilibrium has no recovery phase).
        """
        if series.size < 2:
            return None
        initial = float(series[0])
        deviations = np.abs(series - initial)
        peak_index = int(np.argmax(deviations))
        if peak_index >= series.size - 1:
            return None
        deviation = float(series[peak_index]) - initial
        if abs(deviation) <= 1.0e-15:
            return None
        target = initial + 0.1 * deviation
        sign = 1.0 if deviation > 0.0 else -1.0
        tail = series[peak_index:]
        recovered = np.flatnonzero((tail - target) * sign <= 0.0)
        if not recovered.size:
            return None
        first = peak_index + int(recovered[0])
        if first == 0:
            return float(times[0])
        low, high = float(series[first - 1]), float(series[first])
        t_low, t_high = float(times[first - 1]), float(times[first])
        if high == low:
            return t_high
        return float(t_low + (target - low) / (high - low) * (t_high - t_low))

    def _scalar_jacobian_diagnostics(self) -> dict[str, Any]:
        """The converged scalar Jacobian block (row i = dF_i/dtheta_j)."""
        if not self.scalar_couplings:
            return {}
        matrix, _derivatives = self._scalar_jacobian_block(self._theta_values())
        return {
            "names": [coupling["block"].name for coupling in self.scalar_couplings],
            "matrix": [[float(value) for value in row] for row in matrix],
        }

    def _run_kpis(self, metrics: dict[str, float]) -> tuple[dict[str, float], dict[str, Any]]:
        """Sensor KPIs plus the diagnostics explaining which ones are undefined."""
        kpis: dict[str, float] = {}
        details: dict[str, Any] = {}
        unavailable: list[str] = []
        history = self._observable_history
        times = list(self._frame_times)
        primary: str | None = None
        for name, entry in self.bundle.observables.items():
            if entry.get("kind") == "boundary_flux":
                primary = name
                break
        if primary is None and history and history[0]:
            primary = next(iter(history[0]))
        scalar_primary: str | None = None
        if primary is None and self._scalar_history:
            scalar_primary = next(iter(self._scalar_history))
        for name in (history[0] if history else {}):
            series = np.asarray([record.get(name, math.nan) for record in history], dtype=float)
            if series.size == 0 or not np.all(np.isfinite(series)):
                continue
            initial = float(series[0])
            final = float(series[-1])
            peak_index = int(np.argmax(np.abs(series - initial)))
            kpis[f"{name}_initial"] = initial
            kpis[f"{name}_final"] = final
            kpis[f"{name}_delta"] = final - initial
            kpis[f"{name}_peak"] = float(series[peak_index])
            t90 = self._time_at_fraction(series, times, 0.9)
            if t90 is None:
                unavailable.append(f"{name}_t90")
            else:
                kpis[f"{name}_t90"] = t90
            recovery = self._recovery_time(series, times)
            if recovery is None:
                unavailable.append(f"{name}_recovery_time")
            else:
                kpis[f"{name}_recovery_time"] = recovery
        # 0D point species: the scalar trace is the sensor signal, so it gets the
        # same response-time treatment as an observable.
        for name, values in self._scalar_history.items():
            if len(values) < 2:
                unavailable.append(f"scalar_{name}_t90")
                continue
            series = np.asarray(values, dtype=float)
            frame_times = times[: series.size]
            initial = float(series[0])
            final = float(series[-1])
            kpis[f"scalar_{name}_initial"] = initial
            kpis[f"scalar_{name}_final"] = final
            kpis[f"scalar_{name}_delta"] = final - initial
            kpis[f"scalar_{name}_peak"] = float(series[int(np.argmax(np.abs(series - initial)))])
            t90 = self._time_at_fraction(series, frame_times, 0.9)
            if t90 is None:
                unavailable.append(f"scalar_{name}_t90")
            else:
                kpis[f"scalar_{name}_t90"] = t90
            recovery = self._recovery_time(series, frame_times)
            if recovery is None:
                unavailable.append(f"scalar_{name}_recovery_time")
            else:
                kpis[f"scalar_{name}_recovery_time"] = recovery
        # Surface coverage means: 1D 0D-point species and 2D/3D facet species.
        theta_bar: dict[str, float] = {}
        for name in self._surface_species_names():
            if name in self._scalar_history and self._scalar_history[name]:
                value = float(self._scalar_history[name][-1])
            else:
                value = self._surface_average(name)
            if value is None:
                unavailable.append(f"theta_bar_{name}")
                continue
            theta_bar[name] = float(value)
            kpis[f"theta_bar_{name}"] = float(value)
        thermal_frames = self._frame_values.get("T", [])
        if thermal_frames:
            initial = float(np.mean(thermal_frames[0])) if thermal_frames[0].size else 0.0
            peaks = [float(np.max(frame)) for frame in thermal_frames if frame.size]
            if peaks:
                kpis["peak_delta_T_max"] = max(peaks) - initial
        # Selectivity: pairwise ratios across surfaces, bulk species and signals.
        selectivity: dict[str, float] = {}
        names = list(theta_bar)
        for left in range(len(names)):
            for right in range(left + 1, len(names)):
                denominator = theta_bar[names[right]]
                if abs(denominator) > 0.0:
                    selectivity[f"surface:{names[left]}_over_{names[right]}"] = (
                        theta_bar[names[left]] / denominator
                    )
        bulk_means: dict[str, float] = {}
        for field_spec in self.spec.bulk_fields:
            value = self._volume_average(field_spec.name)
            if value is not None:
                bulk_means[field_spec.name] = float(value)
        bulk_names = list(bulk_means)
        for left in range(len(bulk_names)):
            for right in range(left + 1, len(bulk_names)):
                denominator = bulk_means[bulk_names[right]]
                if abs(denominator) > 0.0:
                    selectivity[f"bulk:{bulk_names[left]}_over_{bulk_names[right]}"] = (
                        bulk_means[bulk_names[left]] / denominator
                    )
        signal_names = [
            name
            for name in (history[-1] if history else {})
            if f"{name}_final" in kpis
        ]
        for left in range(len(signal_names)):
            for right in range(left + 1, len(signal_names)):
                denominator = kpis[f"{signal_names[right]}_final"]
                if abs(denominator) > 0.0:
                    selectivity[f"signal:{signal_names[left]}_over_{signal_names[right]}"] = (
                        kpis[f"{signal_names[left]}_final"] / denominator
                    )
        if selectivity:
            kpis["selectivity"] = next(iter(selectivity.values()))
        if scalar_primary is not None:
            kpis["S_inf"] = kpis.get(f"scalar_{scalar_primary}_final", math.nan)
            for source, target in (
                (f"scalar_{scalar_primary}_t90", "t_90"),
                (f"scalar_{scalar_primary}_recovery_time", "recovery_time"),
            ):
                if source in kpis:
                    kpis[target] = kpis[source]
                else:
                    unavailable.append(target)
        if primary is not None:
            kpis["S_inf"] = kpis.get(f"{primary}_final", math.nan)
            if f"{primary}_t90" in kpis:
                kpis["t_90"] = kpis[f"{primary}_t90"]
            else:
                unavailable.append("t_90")
            if f"{primary}_recovery_time" in kpis:
                kpis["recovery_time"] = kpis[f"{primary}_recovery_time"]
            else:
                unavailable.append("recovery_time")
        kpis.update(
            {name: value for name, value in metrics.items() if name.startswith("observable_")}
        )
        details["unavailable_kpis"] = sorted(set(unavailable))
        details["selectivity_ratios"] = {
            name: float(value) for name, value in selectivity.items()
        }
        details["theta_bar"] = theta_bar
        details["bulk_means"] = bulk_means
        cleaned = {
            key: float(value)
            for key, value in kpis.items()
            if isinstance(value, (int, float)) and math.isfinite(float(value))
        }
        return cleaned, details

    def _finish(self) -> SimulationResult:
        balances, raw_balances, _scales = self._species_balances()
        stats, violations = self._field_statistics()
        observables = self._observable_history[-1] if self._observable_history else {}
        conservation_terms = self._conservation_history[-1] if self._conservation_history else {}
        metrics: dict[str, float] = {
            f"observable_{name}": float(value) for name, value in observables.items()
        }
        metrics.update({f"field_{name}_min": block["final_min"] for name, block in stats.items()})
        metrics.update({f"field_{name}_max": block["final_max"] for name, block in stats.items()})
        metrics.update({f"conservation_{name}": value for name, value in raw_balances.items()})
        energy: dict[str, float] = {}
        if "thermal_inventory" in conservation_terms:
            initial = float(self._conservation_history[0].get("thermal_inventory", 0.0))
            final = float(conservation_terms["thermal_inventory"])
            energy = {
                "thermal_inventory_initial": initial,
                "thermal_inventory_final": final,
                "thermal_inventory_change": final - initial,
                "relative_change": (final - initial) / abs(initial) if initial else 0.0,
            }
            metrics["thermal_inventory_final"] = final
        kpis, kpi_details = self._run_kpis(metrics)
        diagnostics: dict[str, Any] = {
            # Generated-module notes (e.g. whether an essential BC made the
            # species balance an open system).
            **dict(getattr(self.bundle, "diagnostics", {}) or {}),
            "solver_path": self.solver_path,
            "solver": {
                "petsc_options": _petsc_options(self.options),
                "last_converged_reason": self._last_reason,
                "last_residual_norm": self._last_residual,
            },
            "steps": self._step_records,
            "rollbacks": self._rollbacks,
            "observables": self._observable_history,
            "observable_times": list(self._frame_times),
            "scalar_blocks": {
                coupling["block"].name: {
                    "final": float(self._theta_now[coupling["block"].name]),
                    "initial": float(self._scalar_history[coupling["block"].name][0])
                    if self._scalar_history.get(coupling["block"].name)
                    else float(self._theta_now[coupling["block"].name]),
                    "representation": coupling["block"].representation,
                    "gamma_max": float(coupling["gamma_max"]),
                    "point_coord": float(
                        coupling.get("point_coord", coupling["block"].point_coord)
                    ),
                    "interface": coupling["block"].interface,
                }
                for coupling in self.scalar_couplings
            },
            "field_stats": stats,
            "bounds_violations": violations,
            "geometry": {
                "coordinate_system": self.spec.coordinate_system,
                "area_scale": float(self.context.area_scale),
            },
            "conservation_terms": conservation_terms,
            "conservation_history": self._conservation_history,
            "energy": energy,
            "interfaces": {
                name: {
                    "plus_domain": interface.plus_domain,
                    "minus_domain": interface.minus_domain,
                    "facets": int(interface.facets.size),
                    "swapped_facets": int(interface.swapped),
                }
                for name, interface in self.topology.interfaces.items()
            },
            "regions": {
                key: {"domains": list(region.domains), "on_parent": region.is_parent}
                for key, region in self.topology.region_submeshes.items()
            },
            "mesh": {
                "msh_path": str(self.plan.mesh_path) if self.plan.mesh_path else "",
                "dimension": self.topology.dimension,
                "n_cells": int(
                    self.comm.allreduce(
                        int(self.mesh.topology.index_map(self.topology.tdim).size_local),
                        op=MPI.SUM,
                    )
                ),
                "n_vertices": int(
                    self.comm.allreduce(
                        int(self.mesh.topology.index_map(0).size_local), op=MPI.SUM
                    )
                ),
                "cell_tags": dict(self.topology.cell_tag_ids),
                "facet_tags": dict(self.topology.facet_tag_ids),
            },
            "scalar_jacobian": self._scalar_jacobian_diagnostics(),
            "selectivity_ratios": kpi_details["selectivity_ratios"],
            "kpi_details": kpi_details,
            "refinement_check": self.refinement,
            "warnings": list(self.warnings),
        }
        field_paths = self._gather_and_write_fields()
        if self.rank == 0:
            metrics_path = Path(self.plan.run_dir or ".") / "metrics.json"
            metrics_path.parent.mkdir(parents=True, exist_ok=True)
            payload = {
                "run_id": self.run_id,
                "project_id": self.plan.project_id,
                "mode": self.mode,
                "status": RunStatus.COMPLETED.value,
                "kpis": kpis,
                "metrics": metrics,
                "conservation_errors": balances,
                "bounds_violations": violations,
                "diagnostics": diagnostics,
            }
            metrics_path.write_text(
                json.dumps(payload, indent=2, sort_keys=True, default=str) + "\n",
                encoding="utf-8",
            )
        self.comm.barrier()
        result = SimulationResult(
            run_id=self.run_id,
            project_id=self.plan.project_id,
            status=RunStatus.COMPLETED,
            converged=True,
            mode=self.mode,
            kpis=kpis,
            metrics=metrics,
            diagnostics=diagnostics,
            conservation_errors=balances,
            bounds_violations=violations,
            snes_converged_reason=self._last_reason,
            step_count=self.step_count,
            rollback_count=len(self._rollbacks),
            field_paths=field_paths,
            manifest_path=None,
            warnings=list(self.warnings),
        )
        result.manifest_path = self._write_manifest(RunStatus.COMPLETED, converged=True, result=result)
        self._emit("done", progress=1.0, message="run complete")
        return result

    def _write_failure_manifest(self, error: SolverNotConvergedError) -> None:
        if self.rank != 0:
            return
        run_dir = Path(self.plan.run_dir or ".")
        run_dir.mkdir(parents=True, exist_ok=True)
        diagnostics = dict(error.diagnostics)
        diagnostics.setdefault("warnings", list(self.warnings))
        manifest = RunManifest(
            run_id=self.run_id,
            project_id=self.plan.project_id,
            adapter=self.plan.adapter,
            status=RunStatus.FAILED,
            mode=self.mode,
            updated_at=utcnow(),
            finished_at=utcnow(),
            run_dir=run_dir,
            fields_dir=Path(self.plan.fields_dir or (run_dir / "fields")),
            spec_hash=self.plan.spec_hash,
            weak_form_hash=self.plan.weak_form_hash,
            mesh_hash=self.plan.mesh_hash,
            diagnostics=diagnostics,
            progress=0.0,
            rollback_count=len(self._rollbacks),
            converged=False,
            error=str(error),
            warnings=list(self.warnings),
        )
        (run_dir / "manifest.json").write_text(
            manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
        )

    def _write_manifest(
        self,
        status: RunStatus,
        *,
        converged: bool,
        result: SimulationResult,
    ) -> Path:
        run_dir = Path(self.plan.run_dir or ".")
        manifest_path = run_dir / "manifest.json"
        if self.rank != 0:
            return manifest_path
        run_dir.mkdir(parents=True, exist_ok=True)
        manifest = RunManifest(
            run_id=self.run_id,
            project_id=self.plan.project_id,
            adapter=self.plan.adapter,
            status=status,
            mode=self.mode,
            updated_at=utcnow(),
            finished_at=utcnow(),
            plan_path=run_dir / "plan.json" if (run_dir / "plan.json").is_file() else None,
            run_dir=run_dir,
            fields_dir=Path(self.plan.fields_dir or (run_dir / "fields")),
            metrics_path=run_dir / "metrics.json",
            spec_hash=self.plan.spec_hash,
            weak_form_hash=self.plan.weak_form_hash,
            geometry_hash=self.plan.geometry_hash,
            mesh_hash=self.plan.mesh_hash,
            kpis=result.kpis,
            metrics=result.metrics,
            diagnostics=result.diagnostics,
            conservation_errors=result.conservation_errors,
            bounds_violations=result.bounds_violations,
            completed_points=1,
            total_points=1,
            progress=1.0 if status == RunStatus.COMPLETED else 0.0,
            newton_residual=self._last_residual,
            rollback_count=len(self._rollbacks),
            converged=converged,
            warnings=list(self.warnings),
        )
        manifest_path.write_text(manifest.model_dump_json(indent=2) + "\n", encoding="utf-8")
        return manifest_path

    # -- optional two-level mesh refinement check ------------------------
    def _refinement_check(self) -> dict[str, Any]:
        """Re-solve the same model on a uniformly refined mesh (opt-in).

        Controlled by ``solver_options["refinement_check"]``.  The refined mesh
        is built in memory: ``dolfinx.mesh.refine`` supplies the parent cell *and*
        parent facet maps (1D..3D), so both tag arrays are transferred with
        ``dolfinx.mesh.transfer_meshtag``.  In 1D DOLFINx cannot compute parent
        facets, so facet (point) tags are transferred geometrically instead - a
        refined point lies on exactly one parent point.  The return value is a
        plain report; a skipped or failed check never fails the run.
        """
        if not bool(self.options.get("refinement_check")):
            return {
                "performed": False,
                "reason": "disabled (set solver_options['refinement_check']=True)",
            }
        try:
            mesh_input = self._refined_mesh_input()
        except Exception as error:  # pragma: no cover - defensive
            return {"performed": False, "reason": f"refinement failed: {error}"}
        sub_plan = self.plan.model_copy(deep=False)
        run_dir = Path(self.plan.run_dir or ".")
        sub_plan.run_id = f"{self.run_id}-refined"
        sub_plan.run_dir = run_dir / "refinement_check"
        sub_plan.fields_dir = sub_plan.run_dir / "fields"
        sub_plan.solver_options = {
            **self.options,
            "refinement_check": False,
            "write_fields": False,
        }
        sub_plan.metadata = dict(self.plan.metadata)
        Path(sub_plan.run_dir).mkdir(parents=True, exist_ok=True)
        try:
            sub_run = _MixedDomainRun(
                plan=sub_plan,
                spec=self.spec,
                mesh_artifact=self.mesh_artifact,
                options={**self.options, "refinement_check": False, "write_fields": False},
                comm=self.comm,
                progress_cb=lambda event: None,
                mesh_input=mesh_input,
            )
            sub_result = sub_run.execute()
        except Exception as error:  # pragma: no cover - defensive
            return {"performed": False, "reason": f"refined solve failed: {error}"}
        reference = self._observable_history[-1] if self._observable_history else {}
        candidate = {}
        for record in reversed(sub_result.diagnostics.get("observables", [])):
            if record:
                candidate = record
                break
        changes: dict[str, float] = {}
        for name, value in reference.items():
            other = candidate.get(name)
            if other is None or not math.isfinite(value) or not math.isfinite(other):
                continue
            scale = max(abs(value), abs(other), 1.0e-300)
            changes[name] = abs(other - value) / scale
        return {
            "performed": True,
            "levels": 2,
            "refined_cells": int(sub_result.diagnostics["mesh"].get("n_cells", 0)),
            "observables": {name: float(candidate[name]) for name in changes},
            "reference_observables": {name: float(reference[name]) for name in changes},
            "relative_change": changes,
            "max_relative_change": max(changes.values()) if changes else 0.0,
        }

    def _refined_mesh_input(self) -> tuple[Any, Any, Any]:
        """Uniformly refine the parent mesh once and transfer both tag arrays."""
        import dolfinx.mesh

        mesh = self.mesh
        tdim = int(mesh.topology.dim)
        mesh.topology.create_connectivity(tdim, tdim - 1)
        if tdim >= 2:
            # ``refine`` splits edges: it needs the edge index map and (in 3D)
            # the cell-edge connectivity to be present on the parent mesh.
            mesh.topology.create_entities(1)
            mesh.topology.create_connectivity(tdim, 1)
            mesh.topology.create_connectivity(1, 0)
        if tdim == 1:
            # DOLFINx cannot compute parent facets in 1D; facets are points, so
            # the geometric transfer below is exact.
            refined, parent_cell, _parent_facet = dolfinx.mesh.refine(mesh, None)
            parent_facet = None
        else:
            refined, parent_cell, parent_facet = dolfinx.mesh.refine(
                mesh, None, option=dolfinx.mesh.RefinementOption.parent_cell_and_facet
            )
        refined.topology.create_connectivity(tdim, tdim - 1)
        refined.topology.create_connectivity(tdim - 1, tdim)
        cell_tags = dolfinx.mesh.transfer_meshtag(
            self.topology.cell_tags, refined, np.asarray(parent_cell, dtype=np.int32)
        )
        if tdim == 1:
            facet_tags = self._refined_facet_tags(refined)
        else:
            facet_tags = dolfinx.mesh.transfer_meshtag(
                self.topology.facet_tags,
                refined,
                np.asarray(parent_cell, dtype=np.int32),
                np.asarray(parent_facet, dtype=np.int8),
            )
        return refined, cell_tags, facet_tags

    def _refined_facet_tags(self, refined: Any) -> Any:
        """Transfer parent facet tags onto a refined 1D mesh (facets are points)."""
        import dolfinx.geometry
        import dolfinx.mesh

        mesh = self.mesh
        fdim = 0
        mesh.topology.create_connectivity(fdim, 0)
        parent_points = mesh.topology.connectivity(fdim, 0)
        n_parent = int(
            mesh.topology.index_map(fdim).size_local
            + mesh.topology.index_map(fdim).num_ghosts
        )
        parent_ids = np.arange(n_parent, dtype=np.int32)
        tree = dolfinx.geometry.bb_tree(mesh, fdim, entities=parent_ids)
        midpoint_tree = dolfinx.geometry.create_midpoint_tree(mesh, fdim, parent_ids)
        refined.topology.create_connectivity(fdim, 0)
        refined_points = refined.topology.connectivity(fdim, 0)
        n_facets = int(refined.topology.index_map(fdim).size_local)
        gdim = int(refined.geometry.dim)
        coordinates = _vertex_coordinates(refined)
        midpoints = np.zeros((n_facets, 3))
        for facet in range(n_facets):
            midpoints[facet, :gdim] = coordinates[refined_points.links(facet), :gdim].mean(axis=0)
        candidates = dolfinx.geometry.compute_closest_entity(
            tree, midpoint_tree, mesh, midpoints
        )
        parent_coordinates = _vertex_coordinates(mesh)
        bounding = parent_coordinates[:, :gdim]
        extent = float(np.linalg.norm(bounding.max(axis=0) - bounding.min(axis=0)))
        tolerance = 1.0e-9 * max(extent, 1.0e-30)
        values = np.zeros(n_facets, dtype=np.int32)
        for facet, candidate in enumerate(np.asarray(candidates, dtype=np.int64)):
            if candidate < 0:
                continue
            if self._point_on_parent_facet(
                parent_points,
                int(candidate),
                midpoints[facet],
                gdim,
                tolerance,
                parent_coordinates,
            ):
                values[facet] = int(self.topology.facet_tag_values[int(candidate)])
        keep = np.flatnonzero(values != 0).astype(np.int32)
        return dolfinx.mesh.meshtags(refined, fdim, keep, values[keep])

    def _point_on_parent_facet(
        self,
        connectivity: Any,
        facet: int,
        point: np.ndarray,
        gdim: int,
        tolerance: float,
        parent_coordinates: np.ndarray | None = None,
    ) -> bool:
        """True when ``point`` lies on the geometric parent facet."""
        coordinates = (
            _vertex_coordinates(self.mesh)
            if parent_coordinates is None
            else parent_coordinates
        )
        coords = [np.asarray(coordinates[int(v), :gdim]) for v in connectivity.links(facet)]
        if len(coords) == 1:  # 1D: the facet is a point
            return abs(float(point[0] - coords[0][0])) <= tolerance
        if len(coords) == 2:  # 2D: the facet is a segment
            start, end = coords
            direction = end - start
            denominator = float(np.dot(direction, direction))
            if denominator == 0.0:
                return float(np.linalg.norm(point[:gdim] - start)) <= tolerance
            parameter = float(np.dot(point[:gdim] - start, direction) / denominator)
            if parameter < -1.0e-9 or parameter > 1.0 + 1.0e-9:
                return False
            clamped = min(max(parameter, 0.0), 1.0)
            closest = start + clamped * direction
            return float(np.linalg.norm(point[:gdim] - closest)) <= tolerance
        return False

    # -- field archives --------------------------------------------------
    def _gather_and_write_fields(self) -> dict[str, Path]:
        if self.options.get("write_fields") is False:
            return {}
        payloads = {
            key: self._collect_group(group) for key, group in self._mesh_groups.items()
        }
        gathered = self.comm.gather(payloads, root=0)
        gathered_scalars = self.comm.gather(
            {name: list(values) for name, values in self._scalar_history.items()}, root=0
        )
        times = list(self._frame_times)
        field_paths: dict[str, Path] = {}
        if self.rank != 0:
            return field_paths
        run_dir = Path(self.plan.run_dir or ".")
        fields_dir = Path(self.plan.fields_dir or (run_dir / "fields"))
        fields_dir.mkdir(parents=True, exist_ok=True)
        manifest: dict[str, Any] = {
            "schema_version": 1,
            "run_id": self.run_id,
            "mode": self.mode,
            "times": times,
            "meshes": [],
            "scalar_fields": {},
        }
        for key, group in self._mesh_groups.items():
            parts = [entry[key] for entry in gathered if entry and key in entry]
            if not parts:
                continue
            merged = _merge_group_payloads(parts)
            npz_path = fields_dir / f"{_safe_name(key)}.npz"
            arrays: dict[str, np.ndarray] = {
                "points": merged["points"],
                "cells": merged["cells"],
                "cell_tags": merged["cell_tags"],
                "times": np.asarray(times, dtype=float),
            }
            for name, frames in merged["fields"].items():
                arrays[f"values__{name}"] = np.asarray(frames, dtype=float)
            np.savez(npz_path, **arrays)
            field_paths[key] = npz_path
            manifest["meshes"].append(
                {
                    "mesh_key": key,
                    "kind": group.kind,
                    "region": group.region,
                    "domains": list(group.domains),
                    "dimension": int(merged["dimension"]),
                    "npz": str(npz_path.relative_to(run_dir)),
                    "n_vertices": int(merged["points"].shape[0]),
                    "n_cells": int(merged["cells"].shape[0]),
                    "cell_type": _cell_type_name(self.topology.tdim, group.kind),
                    "fields": [
                        {
                            "name": name,
                            "units": self._field_units(name),
                            "frames": int(np.asarray(merged["fields"][name]).shape[0]),
                            "components": 1,
                        }
                        for name in merged["fields"]
                    ],
                }
            )
        scalar_payload: dict[str, list[float]] = {}
        for entry in gathered_scalars or []:
            for name, values in (entry or {}).items():
                if values:
                    scalar_payload[name] = list(values)
        if scalar_payload:
            scalars_path = fields_dir / "scalars.npz"
            np.savez(
                scalars_path,
                times=np.asarray(times, dtype=float),
                **{
                    f"values__{name}": np.asarray(values, dtype=float)
                    for name, values in scalar_payload.items()
                },
            )
            field_paths["scalars"] = scalars_path
            for name, values in scalar_payload.items():
                manifest["scalar_fields"][name] = {
                    "npz": str(scalars_path.relative_to(run_dir)),
                    "final": float(values[-1]),
                    "initial": float(values[0]),
                    "frames": len(values),
                    "units": self._field_units(name),
                }
        manifest_path = fields_dir / "fields_manifest.json"
        manifest_path.write_text(
            json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8"
        )
        field_paths["manifest"] = manifest_path
        return field_paths

    def _field_units(self, name: str) -> str:
        for field_spec in self.spec.bulk_fields:
            if field_spec.name == name:
                return field_spec.unit
        if name == "T":
            return self.spec.thermal.unit
        for field_spec in self.spec.surface_fields:
            if field_spec.name == name:
                return field_spec.unit
        return ""

    def _collect_group(self, group: _MeshGroup) -> dict[str, Any]:
        mesh = group.mesh
        tdim = int(mesh.topology.dim)
        vertex_map = mesh.topology.index_map(0)
        # Owned *and* ghost vertices: an owned cell can reference a vertex that
        # this rank sees only as a ghost, so exporting owned vertices alone would
        # leave the cell connectivity pointing outside the exported point array.
        n_vertices = int(vertex_map.size_local) + int(vertex_map.num_ghosts)
        geometry = mesh.geometry
        coordinates = np.array(_vertex_coordinates(mesh), copy=True)
        mesh.topology.create_connectivity(tdim, 0)
        cell_vertices = mesh.topology.connectivity(tdim, 0)
        cell_map = mesh.topology.index_map(tdim)
        n_cells = int(cell_map.size_local)
        n_verts_per_cell = int(cell_vertices.links(0).size) if n_cells else 0
        cells = np.zeros((n_cells, n_verts_per_cell), dtype=np.int32)
        if n_cells:
            offsets = np.asarray(cell_vertices.offsets)
            uniform = bool(np.all(np.diff(offsets[: n_cells + 1]) == n_verts_per_cell))
            if uniform:
                cells[:, :] = np.asarray(cell_vertices.array)[: n_cells * n_verts_per_cell].reshape(
                    n_cells, n_verts_per_cell
                )
            else:  # pragma: no cover - mixed cell types
                for cell in range(n_cells):
                    cells[cell, :] = cell_vertices.links(cell)
        fields = {
            name: self._frame_values.get(name, []) for name in group.fields
        }
        return {
            "key": group.key,
            "dimension": int(geometry.dim),
            "coordinates": coordinates,
            "cells": cells,
            "cell_tags": self._group_cell_tags(group, n_cells),
            "fields": fields,
        }

    def _group_cell_tags(self, group: _MeshGroup, n_cells: int) -> np.ndarray:
        if group.kind == "surface":
            tag = self.topology.facet_tag_ids.get(group.region, 0)
            return np.full(n_cells, int(tag), dtype=np.int32)
        if group.kind == "parent":
            return np.asarray(self.topology.cell_tag_values[:n_cells], dtype=np.int32)
        region = self.topology.region_submeshes.get(group.key[len("region[") : -1])
        if region is None or region.cell_map is None:
            return np.zeros(n_cells, dtype=np.int32)
        parent = np.asarray(
            region.cell_map.sub_topology_to_topology(
                np.arange(n_cells, dtype=np.int32), False
            ),
            dtype=np.int64,
        )
        tags = np.zeros(n_cells, dtype=np.int32)
        valid = parent >= 0
        tags[valid] = self.topology.cell_tag_values[parent[valid]]
        return tags


def _parse_conservation_key(key: str) -> tuple[str, str] | None:
    """``bulk_c_A_flux_0`` -> ``("bulk:c_A", "flux")``; ``None`` if unrecognised."""
    for prefix in ("bulk_", "surface_"):
        if not key.startswith(prefix):
            continue
        rest = key[len(prefix) :]
        if rest.endswith("_inventory"):
            return f"{prefix[:-1]}:{rest[: -len('_inventory')]}", "inventory"
        if rest.endswith("_reaction"):
            return f"{prefix[:-1]}:{rest[: -len('_reaction')]}", "reaction"
        marker = rest.rfind("_flux")
        if marker > 0:
            return f"{prefix[:-1]}:{rest[:marker]}", "flux"
        return None
    if key == "thermal_inventory":
        return "thermal", "inventory"
    if key.endswith("_inventory") and key.startswith("thermal"):
        return "thermal", "inventory"
    if key.startswith("thermal") and "_flux" in key:
        return "thermal", "flux"
    return None


def _sanitize_prefix(value: str) -> str:
    """Reduce a run id to the alphanumeric+underscore PETSc prefix alphabet."""
    cleaned = "".join(
        character if (character.isalnum() or character == "_") else "_"
        for character in str(value)
    )
    return cleaned or "run"


def _deterministic_run_id(
    spec_hash: str, mesh_hash: str, options: dict[str, Any]
) -> str:
    """Content-derived run id shared by every rank and every re-preparation.

    ``uuid4()`` was generated per rank, so two ranks could disagree about the
    run id (and therefore about the PETSc options prefix).  Deriving the id from
    the plan content keeps it stable; callers that need several runs of the same
    plan pass distinct ``run_dir`` values (see the docstring of ``prepare_run``).
    """
    import hashlib

    payload = json.dumps(
        {"spec": spec_hash, "mesh": mesh_hash, "options": sorted(options.items())},
        sort_keys=True,
        default=str,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:12]


def _safe_name(key: str) -> str:
    return "".join(character if character.isalnum() or character in "-_." else "_" for character in key)


def _cell_type_name(tdim: int, kind: str) -> str:
    if kind == "surface":
        return {1: "point", 2: "interval", 3: "triangle"}.get(tdim - 1, "unknown")
    return {1: "interval", 2: "triangle", 3: "tetrahedron"}.get(tdim, "unknown")



def _vertex_coordinates(mesh: Any) -> np.ndarray:
    """Physical coordinates of every local topology vertex (owned + ghost).

    DOLFINx numbers *geometry* dofs independently of topology vertices for meshes
    read through ``dolfinx.io.gmsh``: on a 2-rank run 13 of 149 cells had
    ``geometry.dofmap[cell] != topology.connectivity(tdim, 0).links(cell)``, so
    ``geometry.x[vertex]`` returned the coordinate of a different vertex (cells
    appeared to span two mesh spacings, and the exported archives disagreed with
    a serial run).  The geometry dofmap is the authoritative cell-to-coordinate
    map, so coordinates are gathered through it.
    """
    gdim = int(mesh.geometry.dim)
    vertex_map = mesh.topology.index_map(0)
    n_vertices = int(vertex_map.size_local) + int(vertex_map.num_ghosts)
    mapping = np.arange(n_vertices, dtype=np.int64)
    try:
        dofmaps = getattr(mesh.geometry, "dofmaps", None)
        gdofmap = np.asarray(
            dofmaps[0] if dofmaps is not None else mesh.geometry.dofmap, dtype=np.int64
        )
    except Exception:  # pragma: no cover - very old/odd geometry
        gdofmap = np.empty((0, 0), dtype=np.int64)
    tdim = int(mesh.topology.dim)
    mesh.topology.create_connectivity(tdim, 0)
    connectivity = mesh.topology.connectivity(tdim, 0)
    cell_map = mesh.topology.index_map(tdim)
    n_cells = int(cell_map.size_local) + int(cell_map.num_ghosts)
    if n_cells and gdofmap.size:
        if gdofmap.ndim == 1:  # pragma: no cover - old flat layout
            gdofmap = gdofmap.reshape(-1, int(connectivity.links(0).size))
        if gdofmap.shape[0] >= n_cells:
            offsets = np.asarray(connectivity.offsets)
            width = int(connectivity.links(0).size) if n_cells else 0
            uniform = width > 0 and bool(
                np.all(np.diff(offsets[: n_cells + 1]) == width)
            )
            if uniform:
                vertices = np.asarray(connectivity.array)[: n_cells * width].reshape(
                    n_cells, width
                )
            else:  # pragma: no cover - mixed cell types
                vertices = np.concatenate(
                    [connectivity.links(cell) for cell in range(n_cells)]
                )
            mapping[vertices.reshape(-1)] = gdofmap[:n_cells].reshape(-1)
    return np.asarray(mesh.geometry.x)[mapping, :gdim]


def _merge_group_payloads(parts: Sequence[dict[str, Any]]) -> dict[str, Any]:
    """Merge per-rank mesh parts into one global vertex/cell array set.

    Vertices are deduplicated **by coordinate**, not by index-map global id: a
    facet submesh built with ``create_submesh`` does not order its ghost vertices
    the way ``IndexMap.ghosts`` does (rank 0 reported ghost order ``[10, 9, 11]``
    for coordinates ``0.00045, 0.0005, 0.00055``), so trusting the local index
    silently paired neighbouring interface vertices with the wrong points.
    Mesh vertices are copied verbatim from the parent geometry on every rank, so
    identical points are bit-identical and an exact coordinate key is safe.

    The merged point array is sorted lexicographically, which makes the archive
    layout canonical (and therefore directly comparable between a serial and a
    parallel run).
    """
    coordinates = np.concatenate([np.asarray(part["coordinates"], dtype=float) for part in parts])
    gdim = int(coordinates.shape[1]) if coordinates.ndim == 2 else 0
    order = np.lexsort(coordinates.T[::-1]) if coordinates.size else np.empty(0, dtype=np.int64)
    sorted_coordinates = coordinates[order]
    unique_mask = np.ones(sorted_coordinates.shape[0], dtype=bool)
    if sorted_coordinates.shape[0] > 1:
        unique_mask[1:] = np.any(sorted_coordinates[1:] != sorted_coordinates[:-1], axis=1)
    points = sorted_coordinates[unique_mask]
    positions = np.cumsum(unique_mask) - 1
    lookup = np.empty(sorted_coordinates.shape[0], dtype=np.int64)
    lookup[order] = positions
    cell_parts: list[np.ndarray] = []
    tag_parts: list[np.ndarray] = []
    field_parts: dict[str, list[tuple[np.ndarray, np.ndarray]]] = {}
    offset = 0
    for part in parts:
        vertices = np.asarray(part["coordinates"])
        count = int(vertices.shape[0])
        local_index = lookup[offset : offset + count]
        offset += count
        cells = np.asarray(part["cells"])
        if cells.size:
            if int(cells.max()) >= count:  # pragma: no cover - structural guard
                raise RuntimeError(
                    "cell connectivity references a vertex that the rank did not "
                    "export; the gathered point set would be incomplete"
                )
            cell_parts.append(local_index[cells.reshape(-1)].reshape(cells.shape))
        tag_parts.append(np.asarray(part["cell_tags"]))
        for name, frames in part["fields"].items():
            stacked = np.asarray(frames, dtype=float)
            if stacked.size:
                field_parts.setdefault(name, []).append((local_index, stacked))
            else:
                field_parts.setdefault(name, [])
    cells = np.concatenate(cell_parts) if cell_parts else np.empty((0, 0), dtype=np.int64)
    tags = np.concatenate(tag_parts) if tag_parts else np.empty(0, dtype=np.int32)
    fields: dict[str, np.ndarray] = {}
    for name, blocks in field_parts.items():
        if not blocks:
            fields[name] = np.zeros((0, points.shape[0]), dtype=float)
            continue
        frames = blocks[0][1].shape[0]
        target = np.zeros((frames, points.shape[0]), dtype=float)
        for local_index, stacked in blocks:
            target[:, local_index] = stacked
        fields[name] = target
    return {
        "points": points,
        "cells": cells,
        "cell_tags": tags,
        "fields": fields,
        "dimension": gdim,
    }


# ---------------------------------------------------------------------------
# Solve path 1: dolfinx NonlinearProblem
# ---------------------------------------------------------------------------


class _StandardNonlinearProblem:
    """``dolfinx.fem.petsc.NonlinearProblem`` for single-domain, scalar-free runs."""

    def __init__(self, run: _MixedDomainRun) -> None:
        self.run = run
        unknowns = list(run.bundle.unknowns)
        order = {function.name: index for index, function in enumerate(unknowns)}
        blocks = sorted(
            run.bundle.residual_blocks,
            key=lambda block: order.get(block.unknown_name, len(order)),
        )
        forms = []
        for block in blocks:
            form = block.terms[0]
            for term in block.terms[1:]:
                form = form + term
            forms.append(form)
        run._emit("setup", progress=0.18, message="building PETSc NonlinearProblem")
        self.problem = dolfinx.fem.petsc.NonlinearProblem(
            forms,
            unknowns,
            bcs=list(run.bcs) or None,
            petsc_options_prefix=run._petsc_prefix,
            kind="mpi",
            entity_maps=list(run.entity_maps) or None,
            petsc_options=_petsc_options(run.options),
        )

    def solve(self) -> _StepOutcome:
        run = self.run
        reason = -1
        residual_norm = math.inf
        iterations = 0
        converged = False
        try:
            self.problem.solve()
            reason = int(self.problem.solver.getConvergedReason())
            norm = self.problem.solver.getFunctionNorm()
            residual_norm = float(norm) if norm is not None else 0.0
            iterations = int(self.problem.solver.getIterationNumber())
            solution_finite = all(
                np.all(np.isfinite(function.x.array)) for function in run.functions.values()
            )
            converged = reason > 0 and math.isfinite(residual_norm) and solution_finite
        except (PETSc.Error, RuntimeError, ArithmeticError, ValueError, FloatingPointError) as error:
            # A solver failure must become a *rejected step* (so the adaptive
            # timestep loop can halve dt and retry), never an escaping exception.
            run.warnings.append(f"solve failed ({type(error).__name__}): {error}")
            reason = self._current_reason(reason)
            converged = False
            residual_norm = math.inf
        for function in run.functions.values():
            function.x.scatter_forward()
        return _StepOutcome(
            converged=converged,
            reason=reason,
            residual_norm=residual_norm,
            iterations=iterations,
        )

    def _current_reason(self, fallback: int) -> int:
        try:
            return int(self.problem.solver.getConvergedReason())
        except Exception:  # pragma: no cover - defensive
            return fallback


# ---------------------------------------------------------------------------
# Solve path 2/3: monolithic PETSc SNES
# ---------------------------------------------------------------------------


class _MonolithicSnesSolver:
    """Custom SNES over a monolithic ghosted PETSc vector/matrix."""

    def __init__(self, run: _MixedDomainRun) -> None:
        self.run = run
        run._emit("setup", progress=0.18, message="assembling mixed-domain PETSc system")
        self.layout = _Layout.build(run)
        self.block_terms = {
            index: block.terms for index, block in enumerate(run.bundle.residual_blocks)
        }
        self.name_by_block = {
            index: block.unknown_name
            for index, block in enumerate(run.bundle.residual_blocks)
        }
        self.compiled: dict[tuple[int, int], Any] = {}
        self.derivatives: dict[tuple[int, int, int], Any] = {}
        self.block_vectors: dict[int, PETSc.Vec] = {}
        self._compile_forms()
        self.bcs_by_block = self._group_bcs()
        self._callback_error: Exception | None = None
        self._owned_global_rows = self.layout.owned_mono()
        self._coo_pattern: np.ndarray | None = None
        self.matrix: PETSc.Mat | None = None
        self.x = self._create_vector()
        self.residual_vec = self._create_vector()
        self.snes = self._create_snes()

    # -- PETSc objects ---------------------------------------------------
    def _create_vector(self) -> PETSc.Vec:
        return PETSc.Vec().createGhost(
            [int(value) for value in self.layout.ghosts],
            size=(self.layout.owned_size, self.layout.total),
            comm=self.run.comm,
        )

    def _create_snes(self) -> PETSc.SNES:
        snes = PETSc.SNES().create(self.run.comm)
        prefix = self.run._petsc_prefix
        options = PETSc.Options()
        for key, value in _petsc_options(self.run.options).items():
            options[prefix + key] = value
        snes.setOptionsPrefix(prefix)
        snes.setFunction(self._residual, self.residual_vec)
        snes.setJacobian(self._jacobian, self._matrix_placeholder(), self._matrix_placeholder())
        snes.setFromOptions()
        snes.setErrorIfNotConverged(False)
        snes.getKSP().setErrorIfNotConverged(False)
        return snes

    def _matrix_placeholder(self) -> PETSc.Mat:
        """PETSc needs a matrix object at ``setJacobian`` time."""
        if self.matrix is None:
            # An empty 1x1 stand-in; the real matrix is built with its COO
            # pattern on the first Jacobian evaluation and handed to SNES then.
            self.matrix = PETSc.Mat().createAIJ(
                size=((self.layout.owned_size, self.layout.total),) * 2,
                nnz=32,
                comm=self.run.comm,
            )
            self.matrix.setOption(PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False)
        return self.matrix

    # -- compilation -----------------------------------------------------
    def _compile_forms(self) -> None:
        run = self.run
        for index, block in enumerate(run.bundle.residual_blocks):
            self.block_vectors[index] = dolfinx.fem.petsc.create_vector(
                run.spaces[block.unknown_name]
            )
            for term_index, term in enumerate(block.terms):
                self.compiled[(index, term_index)] = dolfinx.fem.form(
                    term, entity_maps=list(run.entity_maps)
                )

    def _derivative(self, block_index: int, term_index: int, name: str) -> Any | None:
        key = (block_index, term_index, self.layout.names.index(name))
        if key in self.derivatives:
            return self.derivatives[key]
        run = self.run
        term = self.block_terms[block_index][term_index]
        coefficient = run.functions[name]
        # A term that does not reference the coefficient at all has a *zero*
        # derivative; compiling it would still pull in the direction argument
        # (and with it a mesh that has no entity map), so skip it outright.
        if not any(candidate is coefficient for candidate in term.coefficients()):
            self.derivatives[key] = None
            return None
        trial = ufl.TrialFunction(run.spaces[name])
        derivative = ufl.derivative(term, coefficient, trial)
        if not isinstance(derivative, ufl.form.Form) or len(derivative.integrals()) == 0:
            self.derivatives[key] = None
            return None
        try:
            compiled = dolfinx.fem.form(derivative, entity_maps=list(run.entity_maps))
        except (ValueError, RuntimeError):
            # A facet-submesh Argument integrated over a parent interior facet
            # must carry a restriction; "+" only selects the dof-mapping side
            # (the surface field itself is single-valued).
            restricted = ufl.derivative(term, coefficient, trial("+"))
            if not isinstance(restricted, ufl.form.Form) or len(restricted.integrals()) == 0:
                self.derivatives[key] = None
                return None
            compiled = dolfinx.fem.form(restricted, entity_maps=list(run.entity_maps))
        self.derivatives[key] = compiled
        return compiled

    def _group_bcs(self) -> dict[int, list[Any]]:
        grouped: dict[int, list[Any]] = {}
        for bc in self.run.bcs:
            for index, name in enumerate(self.layout.names):
                if _same_space(bc.function_space, self.run.spaces[name]):
                    grouped.setdefault(index, []).append(bc)
                    break
        return grouped

    # -- residual --------------------------------------------------------
    def _residual(self, snes: PETSc.SNES, x: PETSc.Vec, residual: PETSc.Vec) -> None:
        try:
            self._residual_body(x, residual)
        except Exception as error:  # pragma: no cover - defensive
            self._callback_error = error
            raise

    def _residual_body(self, x: PETSc.Vec, residual: PETSc.Vec) -> None:
        self._load_state(x)
        # Scatter the *raw* per-rank contributions: the monolithic vector's own
        # reverse ghost update performs the global accumulation (accumulating
        # here first would count every ghost contribution twice).
        scatter = []
        for index in range(len(self.run.bundle.residual_blocks)):
            self._assemble_block(index, accumulate=False)
            scatter.append((self._block_local_values(index), self.layout.blocks[index]))
        # Scalar residuals reduce point values across ranks, so they must be
        # evaluated on *every* rank and outside the local-form view.
        scalar_residuals: list[float] = []
        if self.run.n_scalar:
            thetas = self.run._theta_values()
            scalar_residuals = [
                self.run._scalar_residual(coupling, thetas)
                for coupling in self.run.scalar_couplings
            ]
        with residual.localForm() as local:
            array = local.array
            array[:] = 0.0
            for values, layout_block in scatter:
                array[
                    layout_block.owned_off : layout_block.owned_off + layout_block.n_owned
                ] += values[: layout_block.n_owned]
                array[
                    layout_block.ghost_off : layout_block.ghost_off + layout_block.n_ghost
                ] += values[layout_block.n_owned :]
            for index, layout_block in enumerate(self.layout.blocks):
                for bc in self.bcs_by_block.get(index, []):
                    for dof in _bc_dofs(bc):
                        position = _local_position(layout_block, int(dof))
                        if position is not None:
                            array[position] = 0.0
            if self.run.n_scalar and self.run.rank == 0:
                # Only rank 0 owns the scalar rows.
                for index, value in enumerate(scalar_residuals):
                    array[self.layout.scalar_local_position(index)] = value
        residual.ghostUpdate(PETSc.InsertMode.ADD_VALUES, PETSc.ScatterMode.REVERSE)
        residual.ghostUpdate(PETSc.InsertMode.INSERT_VALUES, PETSc.ScatterMode.FORWARD)

    def _assemble_block(self, index: int, *, accumulate: bool) -> PETSc.Vec:
        vector = self.block_vectors[index]
        with vector.localForm() as local:
            local.array[:] = 0.0
        for term_index in range(len(self.block_terms[index])):
            dolfinx.fem.petsc.assemble_vector(vector, self.compiled[(index, term_index)])
        if accumulate:
            vector.ghostUpdate(PETSc.InsertMode.ADD_VALUES, PETSc.ScatterMode.REVERSE)
        return vector

    def _block_local_values(self, index: int) -> np.ndarray:
        """Owned + ghost values of one assembled block residual (copied)."""
        with self.block_vectors[index].localForm() as local:
            return np.array(local.array, dtype=float)

    # -- jacobian --------------------------------------------------------
    def _jacobian(
        self, snes: PETSc.SNES, x: PETSc.Vec, matrix: PETSc.Mat, preconditioner: PETSc.Mat
    ) -> None:
        try:
            self._jacobian_body(x)
        except Exception as error:  # pragma: no cover - defensive
            self._callback_error = error
            raise

    def _jacobian_body(self, x: PETSc.Vec) -> None:
        self._load_state(x)
        rows: list[np.ndarray] = []
        cols: list[np.ndarray] = []
        values: list[np.ndarray] = []
        for block_index, name in self.name_by_block.items():
            for trial_name in self.layout.names:
                block_matrix = None
                for term_index in range(len(self.block_terms[block_index])):
                    compiled = self._derivative(block_index, term_index, trial_name)
                    if compiled is None:
                        continue
                    if block_matrix is None:
                        block_matrix = dolfinx.fem.petsc.create_matrix(compiled)
                        block_matrix.setOption(
                            PETSc.Mat.Option.NEW_NONZERO_ALLOCATION_ERR, False
                        )
                    dolfinx.fem.petsc.assemble_matrix(block_matrix, compiled)
                if block_matrix is None:
                    continue
                block_matrix.assemble()
                indptr, columns, data = _csr(block_matrix)
                block_matrix.destroy()
                row_local = np.repeat(np.arange(indptr.size - 1), np.diff(indptr))
                layout_block = self.layout.blocks[block_index]
                rows.append(self._owned_global_rows[layout_block.owned_off + row_local])
                cols.append(self.layout.mono(trial_name, columns))
                values.append(np.asarray(data, dtype=float))
        if self.run.n_scalar:
            self._scalar_block_entries(rows, cols, values)
        self._install_matrix(rows, cols, values)

    def _scalar_block_entries(
        self,
        rows: list[np.ndarray],
        cols: list[np.ndarray],
        values: list[np.ndarray],
    ) -> None:
        run = self.run
        thetas = run._theta_values()
        # Full (row, column) scalar block: every row is differentiated with
        # respect to every scalar unknown (competitive adsorption couples them).
        scalar_matrix, field_derivatives = run._scalar_jacobian_block(thetas)
        if run.rank == 0:
            for row_index, coupling in enumerate(run.scalar_couplings):
                row = int(
                    self._owned_global_rows[self.layout.scalar_local_position(row_index)]
                )
                for column_index in range(len(run.scalar_couplings)):
                    rows.append(np.asarray([row], dtype=np.int64))
                    cols.append(
                        np.asarray(
                            [self.layout.scalar_mono(column_index)], dtype=np.int64
                        )
                    )
                    values.append(
                        np.asarray([scalar_matrix[row_index, column_index]], dtype=float)
                    )
                for name, derivative in field_derivatives[row_index].items():
                    functional = coupling["functionals"].get(name)
                    if functional is None or derivative == 0.0:
                        continue
                    rows.append(np.full(functional.global_dofs.size, row, dtype=np.int64))
                    cols.append(self.layout.mono(name, functional.global_dofs))
                    values.append(derivative * functional.weights)
        # dF_bulk / dtheta_j: central difference of the assembled block residual.
        # Local assembly only - every rank contributes its own rows.
        for column_index, coupling in enumerate(run.scalar_couplings):
            for block_index in sorted(set(coupling["dependent_blocks"])):
                layout_block = self.layout.blocks[block_index]
                step = 1.0e-7 * max(1.0, abs(float(thetas[column_index])))
                high = list(thetas)
                high[column_index] += step
                run._sync_point_scalars(high)
                self._assemble_block(block_index, accumulate=True)
                residual_high = self._block_local_values(block_index)[: layout_block.n_owned]
                low = list(thetas)
                low[column_index] -= step
                run._sync_point_scalars(low)
                self._assemble_block(block_index, accumulate=True)
                residual_low = self._block_local_values(block_index)[: layout_block.n_owned]
                run._sync_point_scalars(thetas)
                column = (residual_high - residual_low) / (2.0 * step)
                active = np.flatnonzero(column != 0.0)
                if active.size == 0:
                    continue
                rows.append(self._owned_global_rows[active + layout_block.owned_off])
                cols.append(
                    np.full(
                        active.size, self.layout.scalar_mono(column_index), dtype=np.int64
                    )
                )
                values.append(column[active])

    def _install_matrix(
        self,
        rows: list[np.ndarray],
        cols: list[np.ndarray],
        values: list[np.ndarray],
    ) -> None:
        """Install the Jacobian through PETSc's COO path.

        ``Mat.setValuesCSR`` silently drops off-process columns, which makes the
        parallel Jacobian wrong at rank boundaries (Newton then only creeps
        forward).  ``setPreallocationCOO``/``setValuesCOO`` route off-process
        columns correctly, so the pattern is built once and only the values are
        refreshed for every Newton iteration.
        """
        layout = self.layout
        all_rows = np.concatenate(rows) if rows else np.empty(0, dtype=np.int64)
        all_cols = np.concatenate(cols) if cols else np.empty(0, dtype=np.int64)
        all_values = np.concatenate(values) if values else np.empty(0, dtype=float)
        keys = all_rows * np.int64(layout.total) + all_cols
        pattern = self._coo_pattern
        stale = pattern is None or (
            keys.size > 0 and not np.all(np.isin(keys, pattern))
        )
        if stale:
            parts = [keys, self._bc_diagonal_keys()]
            if pattern is not None:
                parts.append(pattern)
            pattern = np.unique(np.concatenate([part for part in parts if part.size]))
            self._coo_pattern = pattern
            self.matrix = self._create_coo_matrix(pattern)
            self.snes.setJacobian(self._jacobian, self.matrix, self.matrix)
        matrix = self.matrix
        data = np.zeros(pattern.size, dtype=float)
        if keys.size:
            positions = np.searchsorted(pattern, keys)
            np.add.at(data, positions, all_values)
        matrix.setValuesCOO(data, addv=PETSc.InsertMode.INSERT_VALUES)
        matrix.assemble()
        bc_rows = [
            layout.owned_bc_dofs(index, bc)
            for index in self.bcs_by_block
            for bc in self.bcs_by_block[index]
        ]
        if bc_rows:
            owned = np.concatenate(bc_rows)
            if owned.size:
                matrix.zeroRowsColumns(owned.astype(PETSc.IntType), diag=1.0)
                matrix.assemble()

    def _bc_diagonal_keys(self) -> np.ndarray:
        """COO keys of the diagonal entries of every constrained dof."""
        layout = self.layout
        keys = []
        for index in self.bcs_by_block:
            for bc in self.bcs_by_block[index]:
                for dof in layout.owned_bc_dofs(index, bc):
                    keys.append(int(dof) * layout.total + int(dof))
        return np.asarray(keys, dtype=np.int64)

    def _create_coo_matrix(self, pattern: np.ndarray) -> PETSc.Mat:
        layout = self.layout
        matrix = PETSc.Mat().create(comm=self.run.comm)
        matrix.setSizes(((layout.owned_size, layout.total),) * 2)
        matrix.setType(PETSc.Mat.Type.AIJ)
        matrix.setPreallocationCOO(
            (pattern // np.int64(layout.total)).astype(PETSc.IntType),
            (pattern % np.int64(layout.total)).astype(PETSc.IntType),
        )
        return matrix

    # -- state transfer --------------------------------------------------
    def _load_state(self, x: PETSc.Vec) -> None:
        run = self.run
        x.ghostUpdate(PETSc.InsertMode.INSERT_VALUES, PETSc.ScatterMode.FORWARD)
        with x.localForm() as local:
            array = local.array
            for index, block in enumerate(self.layout.blocks):
                function = run.functions[block.name]
                # the local array of a Function is [owned dofs, ghost dofs]
                function.x.array[: block.n_owned] = array[
                    block.owned_off : block.owned_off + block.n_owned
                ]
                if block.n_ghost:
                    function.x.array[block.n_owned :] = array[
                        block.ghost_off : block.ghost_off + block.n_ghost
                    ]
            if run.n_scalar:
                theta_values = [
                    float(array[self.layout.scalar_local_position(index)])
                    for index in range(run.n_scalar)
                ]
        for index, block in enumerate(self.layout.blocks):
            function = run.functions[block.name]
            for bc in self.bcs_by_block.get(index, []):
                bc.set(function.x.array)
            function.x.scatter_forward()
        if run.n_scalar:
            for name, value in zip(run._theta_names(), theta_values):
                run._theta_now[name] = value
            run._sync_point_scalars(theta_values)

    def _initial_guess(self) -> None:
        run = self.run
        values: list[tuple[np.ndarray, _Block]] = []
        for index, block in enumerate(self.layout.blocks):
            function = run.functions[block.name]
            for bc in self.bcs_by_block.get(index, []):
                bc.set(function.x.array)
            function.x.scatter_forward()
            values.append((np.array(function.x.array, dtype=float), block))
        with self.x.localForm() as local:
            array = local.array
            array[:] = 0.0
            for function_values, block in values:
                array[block.owned_off : block.owned_off + block.n_owned] = function_values[
                    : block.n_owned
                ]
                if block.n_ghost:
                    array[block.ghost_off : block.ghost_off + block.n_ghost] = function_values[
                        block.n_owned :
                    ]
            if run.n_scalar and run.rank == 0:
                for index in range(run.n_scalar):
                    array[self.layout.scalar_local_position(index)] = float(
                        run._theta_now[run._theta_names()[index]]
                    )

    # -- solve -----------------------------------------------------------
    def solve(self) -> _StepOutcome:
        run = self.run
        # A SNES that bails out leaves the solution vector read-only locked, so
        # every attempt gets its own vector instead of recycling ``self.x``.
        self.x = self._create_vector()
        self._initial_guess()
        self.x.ghostUpdate(PETSc.InsertMode.INSERT_VALUES, PETSc.ScatterMode.FORWARD)
        reason = -1
        residual_norm = math.inf
        iterations = 0
        converged = False
        self._callback_error = None
        try:
            self.snes.solve(None, self.x)
            if self._callback_error is not None:
                raise RuntimeError(
                    f"SNES callback failed: {self._callback_error!r}"
                ) from self._callback_error
            reason = int(self.snes.getConvergedReason())
            iterations = int(self.snes.getIterationNumber())
            norm = self.snes.getFunctionNorm()
            residual_norm = float(norm) if norm is not None else math.nan
            self._load_state(self.x)
            solution_finite = all(
                np.all(np.isfinite(function.x.array)) for function in run.functions.values()
            ) and all(math.isfinite(value) for value in run._theta_values())
            converged = (
                reason > 0
                and math.isfinite(residual_norm)
                and solution_finite
                and math.isfinite(float(self.x.norm()))
            )
        except (PETSc.Error, RuntimeError, ArithmeticError, ValueError, FloatingPointError) as error:
            # Callback failures (including the re-raised ``_callback_error``) and
            # PETSc errors are reported as a rejected step; the transient loop
            # then halves dt and retries (or converts it to a hard failure).
            run.warnings.append(f"solve failed ({type(error).__name__}): {error}")
            try:
                reason = int(self.snes.getConvergedReason())
            except Exception:  # pragma: no cover - defensive
                reason = -1
            converged = False
            residual_norm = math.inf
        for function in run.functions.values():
            function.x.scatter_forward()
        return _StepOutcome(
            converged=converged,
            reason=reason,
            residual_norm=residual_norm,
            iterations=iterations,
        )





def _global_dofs(index_map: Any, local_dofs: np.ndarray) -> np.ndarray:
    """Global dof ids of local (owned or ghost) dofs, without collectives.

    ``IndexMap.local_to_global`` may communicate, which is unsafe when only the
    rank that owns the point calls it; this arithmetic mapping is local.
    """
    dofs = np.asarray(local_dofs, dtype=np.int64)
    n_local = int(index_map.size_local)
    r0 = int(index_map.local_range[0])
    out = np.empty(dofs.size, dtype=np.int64)
    owned = dofs < n_local
    out[owned] = r0 + dofs[owned]
    if dofs.size and not bool(owned.all()):
        ghosts = np.asarray(index_map.ghosts, dtype=np.int64)
        out[~owned] = ghosts[dofs[~owned] - n_local]
    return out

def _bc_dof_indices(bc: Any) -> tuple[np.ndarray, int]:
    """``(local dofs, first ghost position)`` of a :class:`DirichletBC`."""
    dofs, pos = bc.dof_indices()
    return np.asarray(dofs, dtype=np.int64), int(pos)


def _bc_dofs(bc: Any) -> np.ndarray:
    return _bc_dof_indices(bc)[0]

def _same_space(left: Any, right: Any) -> bool:
    """True when two function-space handles reference the same space.

    ``DirichletBC.function_space`` returns the C++ space object while the
    adapter holds Python :class:`dolfinx.fem.FunctionSpace` wrappers, so identity
    has to be established on the underlying C++ object (or by subspace
    containment).
    """
    if left is right:
        return True
    left_cpp = getattr(left, "_cpp_object", left)
    right_cpp = getattr(right, "_cpp_object", right)
    if left_cpp is right_cpp:
        return True
    for candidate, other in ((left, right_cpp), (right, left_cpp)):
        contains = getattr(candidate, "contains", None)
        if contains is None:
            continue
        try:
            if bool(contains(other)):
                return True
        except Exception:  # pragma: no cover - defensive
            continue
    return False

def _csr(matrix: PETSc.Mat) -> tuple[np.ndarray, np.ndarray, np.ndarray]:
    result = matrix.getValuesCSR()
    if len(result) == 3:
        indptr, indices, data = result
    else:  # pragma: no cover - older petsc4py returns nnz as well
        _nnz, indptr, indices, data = result
    return (
        np.asarray(indptr, dtype=np.int64),
        np.asarray(indices, dtype=np.int64),
        np.asarray(data, dtype=float),
    )


def _local_position(block: _Block, dof: int) -> int | None:
    if 0 <= dof < block.n_owned:
        return block.owned_off + dof
    dof -= block.n_owned
    if 0 <= dof < block.n_ghost:
        return block.ghost_off + dof
    return None


# ---------------------------------------------------------------------------
# The adapter
# ---------------------------------------------------------------------------


class CompiledSweepSession:
    """A compiled mixed-domain model reused across material/operating points.

    Point 0 builds the :class:`MixedDomainTopology`, function spaces,
    ``FormContext``, ``FormBundle`` (via ``build_forms(ctx)``) and the PETSc
    solver exactly once.  Every later point updates the live
    ``dolfinx.fem.Constant`` values through
    :meth:`~physim_mcp.solver.protocol.FormContext.set_param` (which also updates
    the per-submesh copies), re-applies initial conditions, and re-solves into
    that point's own ``run_dir`` - without recompiling any UFL form.

    :attr:`form_build_count` exposes how many times ``build_forms`` ran for this
    session (always 1 for a healthy multi-point sweep).
    """

    def __init__(
        self,
        adapter: "FenicsxMixedDomainSensorAdapter",
        run: _MixedDomainRun,
    ) -> None:
        self.adapter = adapter
        self.run = run

    @property
    def form_build_count(self) -> int:
        """How many times ``build_forms(ctx)`` has run for this session."""
        return self.adapter.form_build_count

    def run_point(
        self,
        plan: RunPlan,
        progress_cb: Callable[[ProgressEvent], None],
    ) -> SimulationResult:
        """Re-solve the compiled model for the point described by ``plan``."""
        spec = ProjectSpec.model_validate(plan.metadata["spec"])
        self._apply_parameter_values(spec)
        self.run.reset_for_point(plan, progress_cb)
        return self.run.execute()

    def _apply_parameter_values(self, spec: ProjectSpec) -> None:
        run = self.run
        baseline = run.spec
        # Reusing compiled forms is only valid when the *structure* is identical:
        # only declared parameter values and the operating point may differ.
        left = baseline.model_dump(mode="json")
        right = spec.model_dump(mode="json")
        for payload in (left, right):
            for parameter in payload.get("parameters", []):
                parameter["value"] = 0.0
            operating = payload.get("operating_point")
            if isinstance(operating, dict):
                operating["temperature"] = 0.0
                operating["time"] = 0.0
                operating["values"] = {}
        if hash_canonical(left) != hash_canonical(right):
            raise ValueError(
                "compiled sweep session only supports parameter/operating-point value "
                "changes; the point spec structurally differs from the baseline"
            )
        declared = {parameter.name for parameter in baseline.parameters}
        for parameter in spec.parameters:
            if parameter.name not in declared:
                continue
            for target in baseline.parameters:
                if target.name == parameter.name:
                    target.value = float(parameter.value)
                    break
            # Live fem.Constant update, including any submesh copies: no UFL
            # recompilation and no form rebuild.  The declared unit is converted
            # to SI exactly like the baseline constants were.
            run.context.set_param(
                parameter.name,
                parameter_value_to_si(spec, parameter.name, float(parameter.value)),
            )
        baseline.operating_point = spec.operating_point.model_copy(deep=True)
        run.context.set_param(
            "T_operating", float(collect_si_parameters(spec)["T_operating"])
        )
        run._refresh_dirichlet_updates()


class FenicsxMixedDomainSensorAdapter:
    """The native ``sensor_rd`` adapter (DOLFINx >= 0.10, PETSc SNES)."""

    name = "fenicsx_sensor"
    supported_domains = ("sensor_rd",)
    execution_mode = "native"

    def __init__(
        self,
        *,
        solver_options: dict[str, Any] | None = None,
        comm: MPI.Comm | None = None,
        reuse_compiled_forms: bool = True,
    ) -> None:
        self.solver_options = dict(solver_options or {})
        self.comm = MPI.COMM_WORLD if comm is None else comm
        #: Sweeps reuse one compiled bundle for all material/operating points.
        self.reuse_compiled_forms = bool(reuse_compiled_forms)
        #: Number of ``build_forms(ctx)`` invocations on this adapter instance.
        self.form_build_count = 0

    def _note_form_build(self) -> None:
        """Count one compile of the weak-form bundle (sweep diagnostics)."""
        self.form_build_count += 1

    def create_sweep_session(
        self,
        baseline_plan: RunPlan,
        progress_cb: Callable[[ProgressEvent], None] | None = None,
    ) -> CompiledSweepSession:
        """Compile the baseline point once for reuse by later material points."""
        if not self.reuse_compiled_forms:
            raise RuntimeError(
                "create_sweep_session() requires reuse_compiled_forms=True"
            )
        spec = ProjectSpec.model_validate(baseline_plan.metadata["spec"])
        mesh_artifact = MeshArtifact.model_validate(
            baseline_plan.metadata["mesh_artifact"]
        )
        options = {**DEFAULT_SOLVER_OPTIONS, **dict(baseline_plan.solver_options or {})}
        run = _MixedDomainRun(
            plan=baseline_plan,
            spec=spec,
            mesh_artifact=mesh_artifact,
            options=options,
            comm=self.comm,
            progress_cb=progress_cb or (lambda event: None),
            form_build_cb=self._note_form_build,
        )
        return CompiledSweepSession(self, run)

    # -- validation ------------------------------------------------------
    def validate_spec(self, spec: ProjectSpec) -> list[ValidationIssue]:
        issues: list[ValidationIssue] = []

        def add(
            severity: str, code: str, message: str, field_name: str | None = None
        ) -> None:
            issues.append(
                ValidationIssue(
                    severity=severity, code=code, message=message, field=field_name
                )
            )

        if spec.domain not in self.supported_domains:
            add(
                "error",
                "adapter_domain",
                f"adapter {self.name!r} cannot run domain {spec.domain!r} "
                f"(supports {', '.join(self.supported_domains)})",
            )
        if not spec.bulk_fields and not spec.thermal.enabled:
            add(
                "error",
                "no_fields",
                "the spec declares neither a bulk field nor a thermal field",
            )
        names = [field_spec.name for field_spec in spec.bulk_fields]
        if spec.thermal.enabled:
            names.append("T")
        names.extend(field_spec.name for field_spec in spec.surface_fields)
        duplicates = sorted({name for name in names if names.count(name) > 1})
        if duplicates:
            add("error", "duplicate_field", f"field name {duplicates[0]!r} is declared twice")
        regions = {boundary.name for boundary in spec.boundaries} | {
            interface.name for interface in spec.interfaces
        }
        for field_spec in spec.surface_fields:
            if field_spec.interface not in regions:
                add(
                    "error",
                    "surface_region",
                    f"surface field {field_spec.name!r} references undeclared region "
                    f"{field_spec.interface!r}",
                    field_spec.name,
                )
            if field_spec.representation == "coverage" and field_spec.gamma_max is None:
                add(
                    "warning",
                    "coverage_without_gamma",
                    f"coverage species {field_spec.name!r} has no gamma_max; the coupling "
                    "flux is used directly as a rate",
                    field_spec.name,
                )
        if spec.dimension == 1 and spec.surface_fields:
            add(
                "info",
                "scalar_ode_path",
                "1D surface species are solved as coupled PETSc scalar blocks "
                "(0D point values)",
            )
        for index, law in enumerate(spec.rate_laws):
            target = law.target_field
            if target and target not in names and target not in _THERMAL_ALIASES:
                add(
                    "error",
                    "rate_target",
                    f"rate law {index} targets undeclared field {target!r}",
                )
        if spec.coordinate_system == "axisymmetric" and spec.dimension != 2:
            add("error", "axisymmetric_dimension", "axisymmetric models must be 2D")
        if not self._is_steady(spec):
            if spec.t_end is None:
                add("error", "missing_t_end", "a transient run needs spec.t_end")
            if spec.dt is not None and spec.t_end is not None and spec.dt > spec.t_end:
                add("warning", "dt_larger_than_t_end", "spec.dt is larger than spec.t_end")
        return issues

    @staticmethod
    def _is_steady(spec: ProjectSpec) -> bool:
        reductions = {str(item).strip().lower() for item in spec.accepted_reductions}
        return bool(spec.is_steady) or "steady_state" in reductions

    # -- planning --------------------------------------------------------
    def prepare_run(
        self,
        spec: ProjectSpec,
        mesh: MeshArtifact,
        symbolic: SymbolicArtifact | None,
        run_dir: Path,
    ) -> RunPlan:
        issues = self.validate_spec(spec)
        errors = [issue for issue in issues if issue.severity == "error"]
        if errors:
            raise ValueError(
                "cannot prepare a run for this spec: "
                + "; ".join(issue.message for issue in errors)
            )
        run_dir = Path(run_dir).expanduser().resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        fields_dir = run_dir / "fields"
        fields_dir.mkdir(parents=True, exist_ok=True)
        if mesh.msh_path is None:
            raise ValueError("the mesh artifact has no msh_path")
        weak_form_path: Path | None = None
        weak_form_hash = ""
        if symbolic is not None and symbolic.weak_form_source_path is not None:
            candidate = Path(symbolic.weak_form_source_path)
            if candidate.is_file():
                weak_form_path = candidate
                weak_form_hash = symbolic.weak_form_hash
        if weak_form_path is None:
            source, weak_form_hash = generate_weak_form_source(spec)
            weak_form_path = run_dir / "weak_form.py"
            if self.comm.rank == 0:
                weak_form_path.write_text(source, encoding="utf-8")
            self.comm.barrier()
        mode = "steady" if self._is_steady(spec) else "transient"
        t_end = float(spec.t_end) if spec.t_end is not None else None
        options = {**DEFAULT_SOLVER_OPTIONS, **self.solver_options}
        dt = options.get("initial_dt")
        if dt is None:
            dt = float(spec.dt) if spec.dt is not None else None
        if mode == "transient" and dt is None:
            dt = float(t_end) / 100.0
        dt = float(dt) if dt is not None else None
        dt_min = options.get("dt_min")
        field_names = [field_spec.name for field_spec in spec.bulk_fields]
        if spec.thermal.enabled:
            field_names.append("T")
        field_names.extend(field_spec.name for field_spec in spec.surface_fields)
        spec_hash = hash_canonical(spec)
        run_id = _deterministic_run_id(spec_hash, mesh.mesh_hash, options)
        plan = RunPlan(
            run_id=run_id,
            project_id=spec.name,
            adapter=self.name,
            execution_mode=self.execution_mode,
            mode=mode,
            t_end=t_end,
            dt=dt,
            dt_min=float(dt_min) if dt_min is not None else (dt * 1.0e-6 if dt else None),
            max_steps=options.get("max_steps"),
            mesh_path=Path(mesh.msh_path),
            weak_form_path=weak_form_path,
            run_dir=run_dir,
            fields_dir=fields_dir,
            parameters={
                parameter.name: float(parameter.value) for parameter in spec.parameters
            },
            solver_options=options,
            field_names=field_names,
            observables=[observable.name for observable in spec.observables],
            scalar_ode=bool(spec.surface_fields),
            spec_hash=spec_hash,
            weak_form_hash=weak_form_hash,
            mesh_hash=mesh.mesh_hash,
            metadata={
                "spec": spec.model_dump(mode="json"),
                "mesh_artifact": mesh.model_dump(mode="json"),
                "validation": [issue.model_dump() for issue in issues],
            },
        )
        if self.comm.rank == 0:
            (run_dir / "plan.json").write_text(
                plan.model_dump_json(indent=2) + "\n", encoding="utf-8"
            )
        self.comm.barrier()
        return plan

    # -- execution -------------------------------------------------------
    def execute(
        self,
        plan: RunPlan,
        progress_cb: Callable[[ProgressEvent], None],
    ) -> SimulationResult:
        spec = ProjectSpec.model_validate(plan.metadata["spec"])
        mesh_artifact = MeshArtifact.model_validate(plan.metadata["mesh_artifact"])
        options = {**DEFAULT_SOLVER_OPTIONS, **dict(plan.solver_options or {})}
        run = _MixedDomainRun(
            plan=plan,
            spec=spec,
            mesh_artifact=mesh_artifact,
            options=options,
            comm=self.comm,
            progress_cb=progress_cb,
            form_build_cb=self._note_form_build,
        )
        return run.execute()
