"""Solver-adapter contract shared by the MCP server, symbolic engine, and workers.

This module is deliberately import-light: it depends only on the schemas and the
standard library so that ``physim_mcp.server`` and ``physim_mcp.symbolic`` never
pull in DOLFINx/PETSc.  Concrete adapters (``solver.fenicsx_sensor``) import the
heavy runtime themselves.

The live object passed to ``build_forms(ctx)`` is a :class:`FormContext`.  It is
a plain dataclass of runtime objects with *stable names* so that both generated
and hand-written ``weak_form.py`` modules can be validated statically:

``mesh`` / ``submeshes``
    Parent :class:`dolfinx.mesh.Mesh` and named codim-0/codim-1 submeshes.
``entity_maps``
    ``dolfinx.mesh.EntityMap`` list used for mixed-domain assembly.
``cell_tags`` / ``facet_tags``
    Parent-mesh ``MeshTags`` objects (or ``None`` when no tags are bound).
``cell_tag_ids`` / ``facet_tag_ids``
    Semantic ``name -> physical tag`` maps.  The generated forms use these to
    restrict bulk integrals to declared subdomains and boundary terms to the
    declared boundaries, so the same module works across re-meshed geometry.
``dx_parent`` / ``ds_parent``
    Untagged parent-mesh measures; ``ds_parent(tag)`` yields a tagged copy.
``dS_interfaces``
    ``interface name -> already tagged interior-facet measure``.
``dx_surfaces``
    ``interface name -> measure on the codim-1 facet submesh``.
``spaces`` / ``functions`` / ``prev_functions`` / ``test_functions``
    Per-unknown dictionaries keyed by field name (bulk species, ``"T"`` for the
    thermal field, surface species names).
``params``
    Live ``dolfinx.fem.Constant`` objects keyed by declared parameter name.  A
    sweep mutates ``Constant.value`` in place, so forms never need rebuilding.
``submesh_params``
    ``(region, parameter name) -> dolfinx.fem.Constant`` copies created on a
    facet submesh by generated surface-diffusion terms.  Their scalar storage is
    shared with the matching ``ctx.params`` entry, so mutating the parent
    ``Constant.value`` also updates the compiled surface form; ``set_param``
    performs the same synchronization explicitly and also supports plain-float
    parameters.
``dt`` / ``coordinate_system`` / ``area_scale`` / ``is_steady``
    Time step, geometry weighting (axisymmetric ``2*pi*r`` or 1D cross-section
    area), and the steady-state switch honoured by the generated residuals.
``point_scalar_values``
    Initial values for 1D 0D-point surface species (and optional point
    coordinates) used by :class:`ScalarODEBlock`.
"""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Literal, Protocol, runtime_checkable

from physim_mcp.schemas.artifacts import (
    MeshArtifact,
    ProgressEvent,
    RunPlan,
    SimulationResult,
    SymbolicArtifact,
)
from physim_mcp.schemas.spec import ProjectSpec, ValidationIssue

__all__ = [
    "AdapterRegistry",
    "FormBundle",
    "FormContext",
    "ResidualBlock",
    "ScalarODEBlock",
    "SolverAdapter",
]


@runtime_checkable
class SolverAdapter(Protocol):
    """The Phase 2/3 extensibility contract (design spec section 8)."""

    name: str
    supported_domains: tuple[str, ...]
    execution_mode: Literal["native", "container"]

    def validate_spec(self, spec: ProjectSpec) -> list[ValidationIssue]:
        """Return adapter-specific spec findings (never raise for user input)."""

    def prepare_run(
        self,
        spec: ProjectSpec,
        mesh: MeshArtifact,
        symbolic: SymbolicArtifact | None,
        run_dir: Path,
    ) -> RunPlan:
        """Freeze everything ``execute`` needs into a persisted ``RunPlan``."""

    def execute(
        self,
        plan: RunPlan,
        progress_cb: Callable[[ProgressEvent], None],
    ) -> SimulationResult:
        """Run the plan, emitting progress events, and report structured status."""


class AdapterRegistry:
    """A small deterministic registry of solver adapters."""

    def __init__(self, adapters: Iterable[SolverAdapter] | None = None) -> None:
        self._adapters: dict[str, SolverAdapter] = {}
        for adapter in adapters or ():
            self.register(adapter)

    def register(self, adapter: SolverAdapter) -> None:
        """Register ``adapter``; re-registering the same object is a no-op."""
        existing = self._adapters.get(adapter.name)
        if existing is adapter:
            return
        if existing is not None:
            raise ValueError(f"a solver adapter named {adapter.name!r} is already registered")
        self._adapters[adapter.name] = adapter

    def get(self, name: str) -> SolverAdapter:
        """Return the adapter registered under ``name`` or raise ``KeyError``."""
        try:
            return self._adapters[name]
        except KeyError:
            known = ", ".join(sorted(self._adapters)) or "<none>"
            raise KeyError(f"unknown solver adapter {name!r} (registered: {known})") from None

    def find_for_domain(self, domain: str) -> SolverAdapter:
        """Return the first adapter declaring ``domain`` in ``supported_domains``."""
        for name in sorted(self._adapters):
            adapter = self._adapters[name]
            if domain in adapter.supported_domains:
                return adapter
        raise LookupError(f"no solver adapter supports domain {domain!r}")

    def names(self) -> tuple[str, ...]:
        """Registered adapter names in deterministic (sorted) order."""
        return tuple(sorted(self._adapters))

    def __contains__(self, name: object) -> bool:
        return name in self._adapters

    def __len__(self) -> int:
        return len(self._adapters)


@dataclass
class FormContext:
    """Everything a ``build_forms(ctx)`` module may read (see module docstring)."""

    mesh: Any
    submeshes: dict[str, Any] = field(default_factory=dict)
    entity_maps: list[Any] = field(default_factory=list)
    cell_tags: Any | None = None
    facet_tags: Any | None = None
    dx_parent: Any = None
    ds_parent: Any = None
    dS_interfaces: dict[str, Any] = field(default_factory=dict)
    dx_surfaces: dict[str, Any] = field(default_factory=dict)
    spaces: dict[str, Any] = field(default_factory=dict)
    functions: dict[str, Any] = field(default_factory=dict)
    prev_functions: dict[str, Any] = field(default_factory=dict)
    test_functions: dict[str, Any] = field(default_factory=dict)
    params: dict[str, Any] = field(default_factory=dict)
    dt: Any = 1.0
    coordinate_system: str = "cartesian"
    area_scale: Any = 1.0
    is_steady: bool = False
    point_scalar_values: dict[str, Any] = field(default_factory=dict)
    cell_tag_ids: dict[str, int] = field(default_factory=dict)
    facet_tag_ids: dict[str, int] = field(default_factory=dict)
    submesh_params: dict[tuple[str, str], Any] = field(default_factory=dict)
    #: ``(function, expression)`` pairs for Dirichlet values interpolated from a
    #: parametric/spatial expression.  The adapter re-interpolates them whenever
    #: a parameter, the time ``t`` or a sweep point changes, so a BC such as
    #: ``"c_bulk * (1 + x)"`` tracks the live constants instead of freezing the
    #: value captured at ``build_forms`` time.
    dirichlet_updates: list[Any] = field(default_factory=list)

    def set_param(self, name: str, value: Any) -> None:
        """Update a live parameter on the parent mesh and its submesh copies.

        Prefer this over assigning ``ctx.params[name].value`` when a model uses
        surface diffusion: it also refreshes any per-submesh
        ``dolfinx.fem.Constant`` kept in :attr:`submesh_params`.  Assigning the
        parent ``Constant.value`` directly works as well because the generated
        helper shares the underlying scalar storage.
        """
        try:
            current = self.params[name]
        except KeyError:
            raise KeyError(f"unknown parameter {name!r}") from None
        if hasattr(current, "value"):
            current.value = value
        else:
            self.params[name] = value
        for (_region, parameter_name), constant in self.submesh_params.items():
            if parameter_name == name and hasattr(constant, "value"):
                constant.value = value


@dataclass
class ResidualBlock:
    """The residual terms owned by one unknown.

    ``terms`` is an ordered list of UFL integrals.  Splitting additive
    integration domains (e.g. ``dx_gamma`` + ``dS_parent`` for a surface species
    with ``D_s > 0``) lets the adapter assemble each term separately when it
    needs a custom PETSc residual/Jacobian path, while ordinary blocked systems
    can simply sum the list.
    """

    unknown_name: str
    terms: list[Any] = field(default_factory=list)

    def __post_init__(self) -> None:
        if not self.unknown_name:
            raise ValueError("ResidualBlock.unknown_name must be non-empty")
        self.terms = list(self.terms)


@dataclass
class ScalarODEBlock:
    """A 1D 0D-point surface species evolved as an algebraic PETSc scalar block.

    The adapter evaluates ``d theta / dt`` as

    * coverage representation: ``rate_fn(values) + (flux_plus_fn(values) +
      flux_minus_fn(values)) / gamma_max``,
    * concentration representation: ``rate_fn(values) + flux_plus_fn(values) +
      flux_minus_fn(values)``,

    where ``rate_fn`` is the declared surface source in the field's own rate
    units and ``flux_*_fn`` are the bulk-to-interface fluxes (mol/m^2/s).
    ``values`` maps bulk field names (and ``"<field>__plus"`` /
    ``"<field>__minus"`` for explicit interface traces) to scalar point values;
    the surface species itself is available under ``name``.
    """

    name: str
    interface: str
    point_coord: float
    representation: str
    gamma_max_param: str | None
    rate_fn: Callable[[dict[str, Any]], Any]
    flux_plus_fn: Callable[[dict[str, Any]], Any]
    flux_minus_fn: Callable[[dict[str, Any]], Any] | None = None

    def __post_init__(self) -> None:
        if not self.name:
            raise ValueError("ScalarODEBlock.name must be non-empty")
        if not self.interface:
            raise ValueError("ScalarODEBlock.interface must be non-empty")
        if self.representation not in {"coverage", "concentration"}:
            raise ValueError(
                "ScalarODEBlock.representation must be 'coverage' or 'concentration', "
                f"got {self.representation!r}"
            )


@dataclass
class FormBundle:
    """The complete weak-form description returned by ``build_forms(ctx)``.

    ``observables`` maps an observable name to a small descriptor dictionary:
    ``{"kind", "field", "region", "expr", "measure", "scale",
    "normalization", "average"}``.  ``expr`` is the UFL integrand (already
    carrying the axisymmetric/1D geometry weight) and ``measure`` the UFL
    measure to integrate it with; ``dolfinx.fem.assemble_scalar(expr * measure)``
    is the raw integral.  ``average`` entries must still be divided by the
    region measure (or the declared ``normalization``).

    ``conservation_terms`` maps a diagnostic name to a UFL integral expression.
    Every flux entry is the net **outward** flux for the control volume of its
    own species, so both bulk and surface blocks satisfy the single discrete
    balance ``delta_storage + dt * sum(flux entries) - dt * reaction == 0``.
    A coupled interface flux ``J`` that leaves a bulk side and enters a surface
    species is therefore ``+J`` in the bulk entry and ``-J`` in the surface
    entry.
    ``custom_unverified`` is ``True`` for overrides that bypass the generated
    conservation bookkeeping.
    """

    unknowns: list[Any] = field(default_factory=list)
    residual_blocks: list[ResidualBlock] = field(default_factory=list)
    bcs: list[Any] = field(default_factory=list)
    entity_maps: list[Any] = field(default_factory=list)
    scalar_ode_blocks: list[ScalarODEBlock] = field(default_factory=list)
    observables: dict[str, Any] = field(default_factory=dict)
    conservation_terms: dict[str, Any] | None = None
    custom_unverified: bool = False
    #: Plain-data notes the adapter copies into ``SimulationResult.diagnostics``.
    #: The generated module records e.g.
    #: ``{"conservation_has_dirichlet_bc": {"c_A": True}}`` so an open
    #: (Dirichlet-driven) system is explicit about needing the discrete boundary
    #: reaction flux for an exact mass balance.
    diagnostics: dict[str, Any] = field(default_factory=dict)

    def __post_init__(self) -> None:
        self.unknowns = list(self.unknowns)
        self.residual_blocks = list(self.residual_blocks)
        self.bcs = list(self.bcs)
        self.entity_maps = list(self.entity_maps)
        self.scalar_ode_blocks = list(self.scalar_ode_blocks)
        self.observables = dict(self.observables)
        self.diagnostics = dict(self.diagnostics)
        if self.conservation_terms is not None:
            self.conservation_terms = dict(self.conservation_terms)

    @property
    def residual_terms(self) -> list[Any]:
        """Every residual integral in deterministic block order."""
        return [term for block in self.residual_blocks for term in block.terms]
