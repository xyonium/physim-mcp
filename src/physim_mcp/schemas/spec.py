"""Pydantic schemas describing a complete, solver-independent physics project.

Everything here is JSON-first: MCP callers may send readable expression strings
(``"D_A * exp(-Ea / (R_gas * T))"``) and Pydantic field validators coerce them
into the canonical :mod:`physim_mcp.schemas.expr` AST so persisted state only
ever contains typed nodes.

The models deliberately carry *structure and units*, not physics verdicts:
semantic checks (dimensional balance, coverage vs. concentration, Kelvin-only
Arrhenius temperatures, ...) belong to ``symbolic.pint_checker`` and are reported
as :class:`ValidationIssue` values instead of raising here.

This module must stay import-light: only the standard library and Pydantic.
"""

from __future__ import annotations

import re
from typing import Any, Literal

from pydantic import AliasChoices, BaseModel, ConfigDict, Field, field_validator

from physim_mcp.schemas.expr import (
    CoercedExpr,
    ConstExpr,
    Expr,
    hash_canonical,
    parse_expr,
)

__all__ = [
    "BCSpec",
    "BoundarySpec",
    "BulkFieldSpec",
    "CharacteristicScales",
    "Expr",
    "InterfaceSideSpec",
    "ObservableSpec",
    "OperatingPointSpec",
    "ParameterDecl",
    "ProjectSpec",
    "RateLawSpec",
    "SubdomainSpec",
    "SurfaceFieldSpec",
    "SweepEnvelopeSpec",
    "ThermalSpec",
    "ValidationIssue",
    "hash_canonical",
    "parse_expr",
]

_INT_IDENTIFIER = r"^[A-Za-z_][A-Za-z0-9_]*$"


class _SpecModel(BaseModel):
    """Strict base: unknown keys are configuration typos, not extensions."""

    model_config = ConfigDict(extra="forbid", populate_by_name=True)


class ParameterDecl(_SpecModel):
    """A named, unit-carrying scalar parameter referenced by expressions."""

    name: str
    value: float = Field(allow_inf_nan=False)
    unit: str = "1"
    role: str = "material"  # material | operating | geometry | kinetic | constant
    description: str = ""
    lower_bound: float | None = None
    upper_bound: float | None = None

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_math_name(value, "parameter name")

    @field_validator("unit")
    @classmethod
    def _validate_unit(cls, value: str) -> str:
        if not value or not value.strip():
            raise ValueError("parameter unit must be a non-empty string (use '1' for dimensionless)")
        return value.strip()

    @field_validator("role")
    @classmethod
    def _normalise_role(cls, value: str) -> str:
        return value.strip().lower() or "material"


class CharacteristicScales(_SpecModel):
    """Pre-CAD geometric scales used by symbolic analysis and geometry checks.

    All lengths are in metres (``units`` records the canonical unit).  Callers
    only need to fill the axes that matter for their model; lookups go through
    :meth:`extent` / :meth:`characteristic_length`, which tolerate partial data.
    """

    L_x: float | None = Field(default=None, gt=0)
    L_y: float | None = Field(default=None, gt=0)
    L_z: float | None = Field(default=None, gt=0)
    W_x: float | None = Field(default=None, gt=0)
    W_y: float | None = Field(default=None, gt=0)
    W_z: float | None = Field(default=None, gt=0)
    length: float | None = Field(default=None, gt=0)
    width: float | None = Field(default=None, gt=0)
    height: float | None = Field(default=None, gt=0)
    thickness: float | None = Field(default=None, gt=0)
    radius: float | None = Field(default=None, gt=0)
    area: float | None = Field(default=None, gt=0)
    volume: float | None = Field(default=None, gt=0)
    time_end: float | None = Field(default=None, gt=0)
    units: str = "m"
    notes: str = ""

    def extent(self, axis: str) -> float | None:
        """Best-effort extent along ``"x"``/``"y"``/``"z"`` (uniform units)."""
        axis = str(axis).strip().lower()
        if axis in {"r", "radius"}:
            return self.radius
        if axis not in {"x", "y", "z"}:
            return None
        for attribute in (f"L_{axis}", f"W_{axis}"):
            candidate = getattr(self, attribute)
            if candidate is not None:
                return candidate
        fallback = {
            "x": ("length", "width"),
            "y": ("width", "height", "thickness"),
            "z": ("height", "thickness"),
        }[axis]
        for attribute in fallback:
            candidate = getattr(self, attribute, None)
            if candidate is not None:
                return candidate
        return self.radius

    def characteristic_length(self) -> float | None:
        """The smallest declared length-like scale (the usual diffusion length)."""
        candidates = [
            value
            for value in (
                self.L_z,
                self.L_y,
                self.L_x,
                self.thickness,
                self.height,
                self.length,
                self.width,
                self.radius,
            )
            if value is not None
        ]
        return min(candidates) if candidates else None

    def as_dict(self) -> dict[str, float | str]:
        """Return only the populated scales (handy for reports and warnings)."""
        return {
            key: value
            for key, value in self.model_dump().items()
            if value is not None and key != "notes" and not (isinstance(value, str) and value == "")
        }


class SubdomainSpec(_SpecModel):
    """A named volumetric region bound by a declarative Gmsh predicate."""

    name: str
    predicate: dict[str, Any] = Field(default_factory=dict)
    material: str = ""
    properties: dict[str, Any] = Field(default_factory=dict)
    dimension: int | None = Field(default=None, ge=1, le=3)
    physical_tag: int | None = None
    volume_m3: float | None = Field(default=None, ge=0)

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("subdomain name must be non-empty")
        return value.strip()


class BoundarySpec(_SpecModel):
    """A named exterior boundary (or named facet group) and its predicate."""

    name: str
    predicate: dict[str, Any] = Field(default_factory=dict)
    dimension: int | None = Field(default=None, ge=1, le=3)
    physical_tag: int | None = None
    notes: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("boundary name must be non-empty")
        return value.strip()


class InterfaceSideSpec(_SpecModel):
    """An internal interface between a ``plus`` and a ``minus`` subdomain.

    ``species_sides`` records, per bulk species, which side(s) of the interface
    that species lives on – this is what makes ``trace(c_A, '-')`` verifiable.
    """

    name: str
    plus_domain: str
    minus_domain: str
    species_sides: dict[str, Literal["plus", "minus", "both"]] = Field(default_factory=dict)
    coupling: Literal["one_sided_exchange", "two_sided_exchange", "transmission"] = "one_sided_exchange"
    predicate: dict[str, Any] = Field(default_factory=dict)
    physical_tag: int | None = None
    notes: str = ""

    @field_validator("name", "plus_domain", "minus_domain")
    @classmethod
    def _validate_required(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("interface name/plus_domain/minus_domain must be non-empty")
        return value.strip()


class BulkFieldSpec(_SpecModel):
    """A subdomain-restricted bulk species (or scalar field) ``c_i(x, t)``."""

    name: str
    domains: list[str] = Field(default_factory=list)
    unit: str = "mol/m^3"
    diffusivity: CoercedExpr = Field(default_factory=ConstExpr)
    initial_value: CoercedExpr = Field(default_factory=ConstExpr)
    element_degree: int = Field(default=1, ge=1, le=4)
    description: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_math_name(value, "bulk field name")


class ThermalSpec(_SpecModel):
    """Optional whole-domain (or subdomain) heat equation field ``T(x, t)``."""

    enabled: bool = False
    domains: list[str] = Field(default_factory=list)
    rho: CoercedExpr = Field(default_factory=lambda: ConstExpr(value=1.0))
    cp: CoercedExpr = Field(default_factory=lambda: ConstExpr(value=1.0))
    k: CoercedExpr = Field(default_factory=lambda: ConstExpr(value=1.0))
    q_ext: CoercedExpr = Field(default_factory=ConstExpr)
    initial_value: CoercedExpr = Field(default_factory=lambda: ConstExpr(value=298.15))
    unit: str = "K"
    rho_unit: str = "kg/m^3"
    cp_unit: str = "J/(kg*K)"
    k_unit: str = "W/(m*K)"


class SurfaceFieldSpec(_SpecModel):
    """A surface-bound species ``theta_k`` living on a codim-1 interface."""

    name: str
    interface: str
    representation: Literal["coverage", "concentration"] = "coverage"
    gamma_max: ParameterDecl | None = None
    surface_diffusivity: CoercedExpr = Field(default_factory=ConstExpr)
    initial_value: CoercedExpr = Field(default_factory=ConstExpr)
    unit: str = "1"
    element_degree: int = Field(default=1, ge=0, le=4)
    description: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_math_name(value, "surface field name")

    @field_validator("interface")
    @classmethod
    def _validate_interface(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("surface field interface must be non-empty")
        return value.strip()


class RateLawSpec(_SpecModel):
    """A reaction/kinetic source term applied to a field on a domain or interface."""

    kind: Literal["bulk_source", "surface_source", "boundary_flux", "surface_heat_flux"] = "bulk_source"
    target_field: str = ""
    domain_or_interface: str = ""
    side: Literal["plus", "minus", "none"] = "none"
    expr: CoercedExpr = Field(default_factory=ConstExpr)
    stoichiometry: float = Field(default=1.0, allow_inf_nan=False)
    name: str = ""
    unit: str = ""


class BCSpec(_SpecModel):
    """A boundary/interface condition for one field."""

    field: str
    boundary: str
    kind: Literal["dirichlet", "neumann", "robin", "nonlinear_flux"] = "dirichlet"
    expr: CoercedExpr = Field(default_factory=ConstExpr)
    htc: CoercedExpr | None = None
    ambient: CoercedExpr | None = None
    side: Literal["plus", "minus", "none"] = "none"
    predicate: dict[str, Any] = Field(default_factory=dict)
    unit: str = ""

    @field_validator("field", "boundary")
    @classmethod
    def _validate_target(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("BC field/boundary must be non-empty")
        return value.strip()


class ObservableSpec(_SpecModel):
    """A sensor readout: boundary flux integral, volume/surface average, ..."""

    name: str
    kind: Literal["boundary_flux", "volume_average", "surface_average", "point_value", "expression"] = (
        "volume_average"
    )
    field: str = ""
    region: str = ""
    expr: CoercedExpr | None = None
    unit: str = ""
    scale: float = Field(default=1.0, allow_inf_nan=False)
    normalization: float | None = Field(default=None, allow_inf_nan=False)
    kpis: list[str] = Field(default_factory=list)
    description: str = ""

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("observable name must be non-empty")
        return value.strip()


class OperatingPointSpec(_SpecModel):
    """The state at which Jacobians / dimensionless numbers are evaluated."""

    temperature: float = Field(default=298.15, allow_inf_nan=False)
    time: float = Field(default=0.0, allow_inf_nan=False)
    values: dict[str, float] = Field(default_factory=dict)
    units: dict[str, str] = Field(default_factory=dict)

    def value_for(self, name: str, default: float | None = None) -> float | None:
        """Look up a named field/parameter value at the operating point."""
        if name in self.values:
            return self.values[name]
        if name in {"T", "temperature", "T0"}:
            return self.temperature
        if name in {"t", "time"}:
            return self.time
        return default


class SweepEnvelopeSpec(_SpecModel):
    """The pre-approved envelope for a parameter sweep (Gate B safety net)."""

    parameters: dict[str, list[float]] = Field(default_factory=dict)
    bounds: dict[str, tuple[float, float]] = Field(default_factory=dict)
    mode: str = "grid_1d"  # grid_1d | grid_2d | lhs | latin_hypercube
    samples: int | None = Field(default=None, ge=1)
    seed: int | None = None
    max_points: int = Field(default=64, ge=1)
    geometry_parametric: bool = False
    kpis: list[str] = Field(default_factory=list)
    pareto_objectives: list[str] = Field(default_factory=list)
    tolerances: dict[str, float] = Field(default_factory=dict)

    @field_validator("mode")
    @classmethod
    def _normalise_mode(cls, value: str) -> str:
        normalised = value.strip().lower().replace(" ", "_")
        aliases = {"latin_hypercube": "lhs", "latin_hypercube_sampling": "lhs"}
        return aliases.get(normalised, normalised)


class ValidationIssue(_SpecModel):
    """A structured, non-fatal finding produced by the symbolic/unit checkers."""

    model_config = ConfigDict(extra="allow")

    severity: Literal["error", "warning", "info"] = "error"
    code: str = ""
    message: str
    field: str | None = None
    path: str | None = None
    suggestion: str | None = None
    context: dict[str, Any] = Field(default_factory=dict)


class ProjectSpec(_SpecModel):
    """The full declarative physics specification for one project."""

    name: str = ""
    domain: str = "sensor_rd"
    dimension: int = Field(default=3, ge=1, le=3)
    coordinate_system: str = "cartesian"
    unit_system: str = "SI"
    characteristic_scales: CharacteristicScales = Field(default_factory=CharacteristicScales)
    parameters: list[ParameterDecl] = Field(default_factory=list)
    subdomains: list[SubdomainSpec] = Field(default_factory=list)
    boundaries: list[BoundarySpec] = Field(default_factory=list)
    interfaces: list[InterfaceSideSpec] = Field(default_factory=list)
    bulk_fields: list[BulkFieldSpec] = Field(default_factory=list)
    thermal: ThermalSpec = Field(default_factory=ThermalSpec)
    surface_fields: list[SurfaceFieldSpec] = Field(
        default_factory=list,
        validation_alias=AliasChoices("surface_fields", "surface_species"),
    )
    rate_laws: list[RateLawSpec] = Field(default_factory=list)
    bcs: list[BCSpec] = Field(
        default_factory=list,
        validation_alias=AliasChoices("bcs", "boundary_conditions"),
    )
    observables: list[ObservableSpec] = Field(default_factory=list)
    operating_point: OperatingPointSpec = Field(default_factory=OperatingPointSpec)
    sweep_envelope: SweepEnvelopeSpec | None = None
    default_zero_flux: bool = False
    is_steady: bool = False
    t_end: float | None = Field(default=None, gt=0)
    dt: float | None = Field(default=None, gt=0)
    accepted_reductions: list[str] = Field(default_factory=list)
    observable_scaling: dict[str, Any] = Field(default_factory=dict)
    suggested_geometry: dict[str, Any] = Field(default_factory=dict)
    notes: str = ""

    @field_validator("name", "domain", "coordinate_system", "unit_system")
    @classmethod
    def _strip_text(cls, value: str) -> str:
        if not isinstance(value, str):
            raise ValueError("expected a string")
        return value.strip()

    @field_validator("coordinate_system")
    @classmethod
    def _normalise_coordinate_system(cls, value: str) -> str:
        return value.lower()

    @field_validator("accepted_reductions")
    @classmethod
    def _normalise_reductions(cls, value: list[str]) -> list[str]:
        return [item.strip().lower() for item in value if item and item.strip()]


def _validate_math_name(value: str, what: str) -> str:
    """Validate a name that will appear as a symbol in generated code."""
    if not value.strip():
        raise ValueError(f"{what} must be non-empty")
    if not re.match(_INT_IDENTIFIER, value):
        raise ValueError(f"{what} must be a Python-style identifier, got {value!r}")
    if value.startswith("__"):
        raise ValueError(f"{what} must not be a private/dunder name")
    return value
