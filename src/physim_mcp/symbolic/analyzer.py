"""SymPy-based nondimensional analysis and simplification hints.

``analyze_symbolic`` is the analytic half of Gate A.  It lowers the canonical
:class:`~physim_mcp.schemas.expr.Expr` AST to pure :mod:`sympy` expressions
(never Pint quantities, so SymPy differentiation is well defined), evaluates the
model at :attr:`ProjectSpec.operating_point`, and reports:

* characteristic timescales ``tau_diff``/``tau_rxn``/``tau_surf``/``tau_therm``,
* dimensionless numbers ``Da``/``Pe``/``Fo``/``Bi_T``/``Bi_m``/``Thiele`` and
  ``Da_surf`` for surface-bound species,
* symbolic Jacobians :math:`\\partial R_i/\\partial c_i` and
  :math:`\\partial S_k/\\partial \\theta_k`,
* LaTeX forms of the governing equations,
* advisory physics toggles (``isothermal``/``steady_state``) and a structured
  3D -> 1D or 3D -> 2D-axisymmetric dimensional-reduction patch.

All evaluation is defensive: an invalid spec produces warnings and missing
numbers instead of raising, because ``symbolic_analyze`` also runs on drafts.
"""

from __future__ import annotations

import json
import math
from typing import Any

import sympy

from physim_mcp.schemas.artifacts import PhysicsReduction, SymbolicArtifact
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
from physim_mcp.schemas.spec import BulkFieldSpec, ProjectSpec, SurfaceFieldSpec, ThermalSpec
from physim_mcp.symbolic.pint_checker import _si_value, validate_spec

__all__ = ["analyze_symbolic"]

_TRANSCENDENTAL_FUNCTIONS = {
    "exp": sympy.exp,
    "log": sympy.log,
    "sqrt": sympy.sqrt,
    "sin": sympy.sin,
    "cos": sympy.cos,
    "tan": sympy.tan,
    "sinh": sympy.sinh,
    "cosh": sympy.cosh,
    "tanh": sympy.tanh,
}

_CYLINDRICAL_SYSTEMS = frozenset({"cylindrical", "axisymmetric", "polar"})

_ASPECT_RATIO_THRESHOLD = 20.0
_ISOTHERMAL_DELTA_T_LIMIT = 0.5  # [K]
_STEADY_STATE_FOURIER_LIMIT = 10.0

_DEFAULT_DIFFUSIVITY = 1e-9  # [m^2/s] fallback when a field declares nothing usable
_DEFAULT_LENGTH = 1e-3  # [m] fallback when characteristic scales are empty
_DEFAULT_END_TIME = 1.0  # [s] fallback when no simulation horizon is declared
_DEFAULT_HEAT_CAPACITY = 1000.0  # [J/(kg*K)] fallback for the adiabatic-rise estimate
_DEFAULT_DENSITY = 1000.0  # [kg/m^3] fallback for the adiabatic-rise estimate

_HEAT_OF_REACTION_NAMES = ("dH_rxn", "delta_H", "delta_H_rxn", "dH", "heat_of_reaction")
_VELOCITY_NAMES = ("v_flow", "u_flow", "v_inlet", "velocity", "u", "v")


# ---------------------------------------------------------------------------
# AST lowering
# ---------------------------------------------------------------------------


def _symbol_table(spec: ProjectSpec) -> dict[str, sympy.Symbol]:
    names: set[str] = {"T", "t", "x", "y", "z", "r"}
    names.update(parameter.name for parameter in spec.parameters)
    names.update(field.name for field in spec.bulk_fields)
    names.update(field.name for field in spec.surface_fields)
    for surface_field in spec.surface_fields:
        if surface_field.gamma_max is not None:
            names.add(surface_field.gamma_max.name)
    if spec.thermal.enabled:
        names.update({"rho", "cp", "k", "q_ext"})
    return {name: sympy.Symbol(name) for name in names}


def _lower(expr: Expr, symbols: dict[str, sympy.Symbol]) -> sympy.Expr:
    """Lower an Expr AST to a pure SymPy expression (no Pint objects)."""
    if isinstance(expr, ConstExpr):
        value = float(expr.value)
        return sympy.Integer(int(value)) if value.is_integer() else sympy.Float(value)
    if isinstance(expr, SymbolExpr):
        if expr.name in symbols:
            return symbols[expr.name]
        if expr.name == "pi":
            return sympy.pi
        if expr.name == "e":
            return sympy.E
        return sympy.Symbol(expr.name)
    if isinstance(expr, TraceExpr):
        return symbols.get(expr.field, sympy.Symbol(expr.field))
    if isinstance(expr, AddExpr):
        return sympy.Add(*[_lower(arg, symbols) for arg in expr.args])
    if isinstance(expr, MulExpr):
        return sympy.Mul(*[_lower(arg, symbols) for arg in expr.args])
    if isinstance(expr, PowExpr):
        return sympy.Pow(_lower(expr.base, symbols), _lower(expr.exponent, symbols))
    if isinstance(expr, CallExpr):
        arguments = [_lower(arg, symbols) for arg in expr.args]
        if expr.func == "min":
            return sympy.Min(*arguments)
        if expr.func == "max":
            return sympy.Max(*arguments)
        if expr.func == "abs":
            return sympy.Abs(*arguments)
        function = _TRANSCENDENTAL_FUNCTIONS.get(expr.func)
        if function is None:  # pragma: no cover - schema validation prevents this
            return sympy.Symbol(f"{expr.func}_unknown")
        return function(*arguments)
    return sympy.Symbol("unknown")  # pragma: no cover - discriminated union is exhaustive


def _evaluate(expression: sympy.Expr, environment: dict[sympy.Symbol, sympy.Expr]) -> float | None:
    """Substitute ``environment`` and return a finite float (or ``None``)."""
    try:
        substituted = expression.subs(environment)
    except Exception:  # pragma: no cover - defensive
        return None
    try:
        value = float(substituted)
    except (TypeError, ValueError):
        try:
            value = float(sympy.N(substituted, 15))
        except (TypeError, ValueError, OverflowError):
            return None
    if not math.isfinite(value):
        return None
    return value


def _latex(expression: sympy.Expr) -> str:
    try:
        return sympy.latex(expression)
    except Exception:  # pragma: no cover - defensive
        return str(expression)


def _format_number(value: float) -> str:
    if value == 0.0:
        return "0"
    return f"{value:.6g}"


# ---------------------------------------------------------------------------
# Model evaluation
# ---------------------------------------------------------------------------


def _field_operating_value(
    spec: ProjectSpec,
    name: str,
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> float:
    operating_point = spec.operating_point
    if name in operating_point.values:
        unit = operating_point.units.get(name)
        raw = operating_point.values[name]
        return _si_value(raw, unit) if unit else float(raw)
    for bulk_field in spec.bulk_fields:
        if bulk_field.name == name:
            value = _evaluate(_lower(bulk_field.initial_value, symbols), environment)
            if value is not None:
                return value
    for surface_field in spec.surface_fields:
        if surface_field.name == name:
            value = _evaluate(_lower(surface_field.initial_value, symbols), environment)
            if value is not None:
                return value
    if name in ("T", "temperature"):
        return float(operating_point.temperature)
    if name in ("t", "time"):
        return float(operating_point.time)
    return 0.0


def _build_environment(
    spec: ProjectSpec,
    symbols: dict[str, sympy.Symbol],
    si_params: dict[str, float],
) -> dict[sympy.Symbol, sympy.Expr]:
    environment: dict[sympy.Symbol, sympy.Expr] = {}
    for parameter in spec.parameters:
        if parameter.name in si_params:
            environment[symbols[parameter.name]] = sympy.Float(si_params[parameter.name])
    for surface_field in spec.surface_fields:
        gamma_max = surface_field.gamma_max
        if gamma_max is not None and gamma_max.name in si_params:
            environment[symbols[gamma_max.name]] = sympy.Float(si_params[gamma_max.name])

    thermal = spec.thermal
    if thermal.enabled:
        for name, expression in (
            ("rho", thermal.rho),
            ("cp", thermal.cp),
            ("k", thermal.k),
            ("q_ext", thermal.q_ext),
        ):
            value = _evaluate(_lower(expression, symbols), environment)
            if value is not None:
                environment[symbols[name]] = sympy.Float(value)

    for bulk_field in spec.bulk_fields:
        environment[symbols[bulk_field.name]] = sympy.Float(
            _field_operating_value(spec, bulk_field.name, symbols, environment)
        )
    for surface_field in spec.surface_fields:
        environment[symbols[surface_field.name]] = sympy.Float(
            _field_operating_value(spec, surface_field.name, symbols, environment)
        )

    if "T" not in {field.name for field in spec.bulk_fields} and "T" not in {
        field.name for field in spec.surface_fields
    }:
        environment[symbols["T"]] = sympy.Float(float(spec.operating_point.temperature))
    environment[symbols["t"]] = sympy.Float(float(spec.operating_point.time))
    for axis in ("x", "y", "z", "r"):
        environment[symbols[axis]] = sympy.Float(float(spec.operating_point.values.get(axis, 0.0)))
    return environment


def _rate_expression(
    spec: ProjectSpec,
    target_field: str,
    kinds: tuple[str, ...],
    symbols: dict[str, sympy.Symbol],
) -> sympy.Expr:
    total = sympy.Integer(0)
    for rate_law in spec.rate_laws:
        if rate_law.target_field != target_field or rate_law.kind not in kinds:
            continue
        term = _lower(rate_law.expr, symbols)
        stoichiometry = float(rate_law.stoichiometry)
        if stoichiometry != 1.0:
            term = sympy.Float(stoichiometry) * term
        total = total + term
    return total


def _first_bulk_field(spec: ProjectSpec) -> BulkFieldSpec | None:
    return spec.bulk_fields[0] if spec.bulk_fields else None


def _first_surface_field(spec: ProjectSpec) -> SurfaceFieldSpec | None:
    return spec.surface_fields[0] if spec.surface_fields else None


def _characteristic_length(spec: ProjectSpec) -> float:
    length = spec.characteristic_scales.characteristic_length()
    if length is None or length <= 0.0:
        return _DEFAULT_LENGTH
    return float(length)


def _diffusivity(
    spec: ProjectSpec,
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> float:
    bulk_field = _first_bulk_field(spec)
    if bulk_field is not None:
        value = _evaluate(_lower(bulk_field.diffusivity, symbols), environment)
        if value is not None and value > 0.0:
            return value
    return _DEFAULT_DIFFUSIVITY


def _thermal_values(
    spec: ProjectSpec,
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> dict[str, float]:
    thermal: ThermalSpec = spec.thermal
    values: dict[str, float] = {}
    for name, expression in (
        ("rho", thermal.rho),
        ("cp", thermal.cp),
        ("k", thermal.k),
        ("q_ext", thermal.q_ext),
    ):
        value = _evaluate(_lower(expression, symbols), environment)
        if value is not None:
            values[name] = value
    return values


def _boundary_coefficient(
    spec: ProjectSpec,
    field_name: str,
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> float | None:
    for bc in spec.bcs:
        if bc.field == field_name and bc.kind == "robin" and bc.htc is not None:
            value = _evaluate(_lower(bc.htc, symbols), environment)
            if value is not None:
                return abs(value)
    return None


def _velocity(
    spec: ProjectSpec,
    si_params: dict[str, float],
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> float:
    for name in _VELOCITY_NAMES:
        if name in si_params:
            return abs(si_params[name])
    # Fall back to any parameter declared with a velocity unit.
    from physim_mcp.symbolic.pint_checker import PINT  # local import keeps the module import-light

    for parameter in spec.parameters:
        try:
            if PINT.Unit(parameter.unit).is_compatible_with(PINT.Unit("m/s")):
                return abs(si_params.get(parameter.name, parameter.value))
        except Exception:  # pragma: no cover - invalid units are reported elsewhere
            continue
    return 0.0


# ---------------------------------------------------------------------------
# Equations and Jacobians
# ---------------------------------------------------------------------------


def _rate_latex(rate: sympy.Expr) -> str:
    """Render a signed source term for the right-hand side of an equation."""
    if rate == 0:
        return ""
    rendered = _latex(rate)
    if rendered.startswith("-"):
        return f" - {rendered[1:].lstrip()}"
    return f" + {rendered}"


def _flux_coefficient_latex(
    spec: ProjectSpec,
    field_name: str,
    symbols: dict[str, sympy.Symbol],
) -> str:
    """Pick the diffusive coefficient that belongs to ``field_name``."""
    for bulk_field in spec.bulk_fields:
        if bulk_field.name == field_name:
            return _latex(_lower(bulk_field.diffusivity, symbols))
    for surface_field in spec.surface_fields:
        if surface_field.name == field_name:
            return _latex(_lower(surface_field.surface_diffusivity, symbols))
    if field_name in ("T", "temperature") and spec.thermal.enabled:
        return "k"
    return "D"


def _jacobian_latex(derivative: sympy.Expr, environment: dict[sympy.Symbol, sympy.Expr]) -> str:
    """LaTeX of the derivative, annotated with its operating-point value."""
    value = _evaluate(derivative, environment)
    if value is None:
        return _latex(derivative)
    return f"{_latex(derivative)} = {_format_number(value)}"


def _build_equations(
    spec: ProjectSpec,
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> tuple[dict[str, str], dict[str, str]]:
    equations: dict[str, str] = {}
    jacobians: dict[str, str] = {}

    for bulk_field in spec.bulk_fields:
        field_symbol = symbols[bulk_field.name]
        diffusivity = _lower(bulk_field.diffusivity, symbols)
        rate = _rate_expression(spec, bulk_field.name, ("bulk_source",), symbols)
        equations[f"bulk_{bulk_field.name}"] = (
            f"\\frac{{\\partial {_latex(field_symbol)}}}{{\\partial t}} = "
            f"\\nabla \\cdot \\left({_latex(diffusivity)} \\nabla {_latex(field_symbol)}\\right)"
            f"{_rate_latex(rate)}"
        )
        derivative = sympy.diff(rate, field_symbol)
        jacobians[f"dR_{bulk_field.name}/d{bulk_field.name}"] = _jacobian_latex(derivative, environment)

    for surface_field in spec.surface_fields:
        field_symbol = symbols[surface_field.name]
        rate = _rate_expression(spec, surface_field.name, ("surface_source",), symbols)
        equations[f"surface_{surface_field.name}"] = (
            f"\\frac{{\\partial {_latex(field_symbol)}}}{{\\partial t}} = {_latex(rate)}"
        )
        derivative = sympy.diff(rate, field_symbol)
        jacobians[f"dS_{surface_field.name}/d{surface_field.name}"] = _jacobian_latex(derivative, environment)

    if spec.thermal.enabled:
        equations["thermal_T"] = (
            "\\rho c_p \\frac{\\partial T}{\\partial t} = "
            "\\nabla \\cdot \\left(k \\nabla T\\right) + q_{ext}"
        )

    for index, bc in enumerate(spec.bcs):
        field_latex = _latex(symbols.get(bc.field, sympy.Symbol(bc.field)))
        value_latex = _latex(_lower(bc.expr, symbols))
        coefficient_latex = _flux_coefficient_latex(spec, bc.field, symbols)
        key = f"bc_{index}_{bc.field}_{bc.boundary}"
        if bc.kind == "dirichlet":
            equations[key] = f"\\left. {field_latex} \\right|_{{{bc.boundary}}} = {value_latex}"
        elif bc.kind in ("neumann", "nonlinear_flux"):
            equations[key] = (
                f"-{coefficient_latex} \\nabla {field_latex} \\cdot \\mathbf{{n}} = {value_latex}"
                f" \\quad \\text{{on }} {bc.boundary}"
            )
        else:  # robin
            ambient_latex = _latex(_lower(bc.ambient, symbols)) if bc.ambient is not None else "0"
            transfer_latex = _latex(_lower(bc.htc, symbols)) if bc.htc is not None else "h"
            equations[key] = (
                f"-{coefficient_latex} \\nabla {field_latex} \\cdot \\mathbf{{n}} = "
                f"{transfer_latex}\\left({field_latex} - {ambient_latex}\\right)"
                f" \\quad \\text{{on }} {bc.boundary}"
            )
    return equations, jacobians


# ---------------------------------------------------------------------------
# Reduction hints
# ---------------------------------------------------------------------------


def _isothermal_reduction(
    spec: ProjectSpec,
    si_params: dict[str, float],
    symbols: dict[str, sympy.Symbol],
    environment: dict[sympy.Symbol, sympy.Expr],
) -> PhysicsReduction | None:
    thermal = spec.thermal
    if not thermal.enabled:
        return PhysicsReduction(
            id="isothermal",
            label="Assume isothermal",
            rationale="Thermal transport is disabled, so temperature is not part of the model.",
            category="physics_toggle",
            accepted="isothermal" in spec.accepted_reductions,
            patch={"thermal": {"enabled": False}},
        )

    values = _thermal_values(spec, symbols, environment)
    density = values.get("rho", _DEFAULT_DENSITY)
    heat_capacity = values.get("cp", _DEFAULT_HEAT_CAPACITY)
    if density <= 0.0 or heat_capacity <= 0.0:
        density, heat_capacity = _DEFAULT_DENSITY, _DEFAULT_HEAT_CAPACITY

    heat_of_reaction = 0.0
    for name in _HEAT_OF_REACTION_NAMES:
        if name in si_params:
            heat_of_reaction = abs(si_params[name])
            break

    bulk_field = _first_bulk_field(spec)
    reference_concentration = (
        _field_operating_value(spec, bulk_field.name, symbols, environment) if bulk_field is not None else 1.0
    )
    delta_t_ad = heat_of_reaction * abs(reference_concentration) / (density * heat_capacity)
    external_heat = abs(values.get("q_ext", 0.0))

    if delta_t_ad >= _ISOTHERMAL_DELTA_T_LIMIT or external_heat > 0.0:
        return None
    return PhysicsReduction(
        id="isothermal",
        label="Assume isothermal",
        rationale=(
            f"Adiabatic temperature rise is {delta_t_ad:.3g} K (< {_ISOTHERMAL_DELTA_T_LIMIT:g} K) "
            "and no external volumetric heat source is declared."
        ),
        category="physics_toggle",
        accepted="isothermal" in spec.accepted_reductions,
        patch={"thermal": {"enabled": False}},
    )


def _steady_state_reduction(
    spec: ProjectSpec,
    fourier: float,
    end_time: float,
    tau_diff: float,
    tau_surf: float | None,
) -> PhysicsReduction | None:
    if spec.is_steady:
        return None
    reference = [tau_diff] if tau_diff > 0.0 else []
    if tau_surf is not None and tau_surf > 0.0:
        reference.append(tau_surf)
    if not reference:
        return None
    if fourier <= _STEADY_STATE_FOURIER_LIMIT or end_time <= _STEADY_STATE_FOURIER_LIMIT * max(reference):
        return None
    return PhysicsReduction(
        id="steady_state",
        label="Assume steady state",
        rationale=(
            f"Fourier number Fo = {fourier:.3g} > {_STEADY_STATE_FOURIER_LIMIT:g} and the simulation "
            f"horizon {end_time:.3g} s exceeds 10x the slowest timescale ({max(reference):.3g} s)."
        ),
        category="physics_toggle",
        accepted="steady_state" in spec.accepted_reductions,
        patch={"is_steady": True},
    )


def _dimensional_reduction(
    spec: ProjectSpec,
) -> tuple[dict[str, Any] | None, PhysicsReduction | None]:
    if spec.dimension != 3:
        return None, None
    scales = spec.characteristic_scales
    extents: list[tuple[str, float]] = []
    for axis in ("x", "y", "z"):
        value = scales.extent(axis)
        if value is not None and value > 0.0:
            extents.append((axis, float(value)))
    if len(extents) < 2:
        return None, None

    thin_axis, thin = min(extents, key=lambda item: item[1])
    laterals = [(axis, value) for axis, value in extents if axis != thin_axis and value > 0.0]
    if not laterals:
        return None, None
    aspect_ratio = min(value for _, value in laterals) / thin
    if aspect_ratio <= _ASPECT_RATIO_THRESHOLD:
        return None, None

    lateral_values = [value for _, value in laterals]
    cylindrical = spec.coordinate_system in _CYLINDRICAL_SYSTEMS or scales.radius is not None
    if cylindrical:
        radius = float(scales.radius) if scales.radius is not None else max(lateral_values)
        patch: dict[str, Any] = {
            "dimension": 2,
            "coordinate_system": "axisymmetric",
            "observable_scaling": {
                "area_scale": "2*pi*r",
                "jacobian": "2*pi*r",
                "radius": radius,
                "axial_length": thin,
                "thin_axis": thin_axis,
            },
            "suggested_geometry": {
                "mode": "gmsh_native",
                "dimension": 2,
                "coordinate_system": "axisymmetric",
                "radius": radius,
                "height": thin,
            },
            "rationale": (
                f"Lateral/axial aspect ratio {aspect_ratio:.3g} > {_ASPECT_RATIO_THRESHOLD:g} on a "
                f"cylindrical domain; use a 2D axisymmetric model with a 2*pi*r Jacobian."
            ),
        }
        hint = PhysicsReduction(
            id="reduce_to_2d_axisymmetric",
            label="Reduce 3D to 2D axisymmetric",
            rationale=patch["rationale"],
            category="dimensional",
            accepted="reduce_to_2d_axisymmetric" in spec.accepted_reductions,
            patch=patch,
        )
        return patch, hint

    cross_section = math.prod(lateral_values) if len(lateral_values) >= 2 else lateral_values[0] ** 2
    patch = {
        "dimension": 1,
        "coordinate_system": "planar",
        "observable_scaling": {
            "area_scale": cross_section,
            "area_scale_units": "m^2",
            "volume_scale": cross_section * thin,
            "thin_axis": thin_axis,
            "thin_extent": thin,
        },
        "suggested_geometry": {
            "mode": "gmsh_native",
            "dimension": 1,
            "coordinate_system": "planar",
            "length": thin,
            "cross_section_area": cross_section,
            "axis": thin_axis,
        },
        "rationale": (
            f"Lateral/thickness aspect ratio {aspect_ratio:.3g} > {_ASPECT_RATIO_THRESHOLD:g}; "
            f"reduce the {thin_axis}-direction thickness to a 1D layered model integrating over "
            f"a cross-sectional area of {cross_section:.6g} m^2."
        ),
    }
    hint = PhysicsReduction(
        id="reduce_to_1d_planar",
        label="Reduce 3D to 1D planar",
        rationale=patch["rationale"],
        category="dimensional",
        accepted="reduce_to_1d_planar" in spec.accepted_reductions,
        patch=patch,
    )
    return patch, hint


# ---------------------------------------------------------------------------
# Report
# ---------------------------------------------------------------------------


def _build_report(
    spec: ProjectSpec,
    equations: dict[str, str],
    timescales: dict[str, float],
    dimensionless: dict[str, float],
    reductions: list[PhysicsReduction],
    patch: dict[str, Any] | None,
    warnings: list[str],
) -> str:
    lines: list[str] = [f"# Symbolic analysis — {spec.name or 'untitled project'}", ""]
    lines.append(f"Domain: `{spec.domain}` · dimension: {spec.dimension} · coordinates: `{spec.coordinate_system}`")
    lines.append("")

    lines.append("## Governing equations")
    lines.append("")
    if equations:
        for key, equation in equations.items():
            lines.append(f"- **{key}**: `${equation}$`")
    else:
        lines.append("_No equations were generated._")
    lines.append("")

    lines.append("## Characteristic timescales")
    lines.append("")
    if timescales:
        lines.append("| Quantity | Value (s) |")
        lines.append("| --- | --- |")
        for key, value in timescales.items():
            lines.append(f"| `{key}` | {_format_number(value)} |")
    else:
        lines.append("_No timescales could be evaluated._")
    lines.append("")

    lines.append("## Dimensionless numbers")
    lines.append("")
    if dimensionless:
        lines.append("| Quantity | Value |")
        lines.append("| --- | --- |")
        for key, value in dimensionless.items():
            lines.append(f"| `{key}` | {_format_number(value)} |")
    else:
        lines.append("_No dimensionless numbers could be evaluated._")
    lines.append("")

    lines.append("## Recommended simplifications")
    lines.append("")
    if reductions:
        for reduction in reductions:
            lines.append(f"- **{reduction.id}** ({reduction.category}): {reduction.rationale}")
    else:
        lines.append("_No simplification is recommended._")
    lines.append("")

    if patch is not None:
        lines.append("## Suggested dimensional reduction")
        lines.append("")
        lines.append("```json")
        lines.append(json.dumps(patch, indent=2, sort_keys=True))
        lines.append("```")
        lines.append("")

    if warnings:
        lines.append("## Validation warnings")
        lines.append("")
        for warning in warnings:
            lines.append(f"- {warning}")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------


def analyze_symbolic(spec: ProjectSpec) -> SymbolicArtifact:
    """Run nondimensional analysis and generate Gate-A simplification hints."""
    _valid, issues, si_params = validate_spec(spec)
    warnings = [f"[{issue.severity}:{issue.code}] {issue.message}" for issue in issues if issue.severity != "info"]

    symbols = _symbol_table(spec)
    environment = _build_environment(spec, symbols, si_params)

    length = _characteristic_length(spec)
    diffusivity = _diffusivity(spec, symbols, environment)
    end_time = float(spec.t_end) if spec.t_end is not None else float(
        spec.characteristic_scales.time_end or _DEFAULT_END_TIME
    )

    timescales: dict[str, float] = {}
    dimensionless: dict[str, float] = {}

    tau_diff = length * length / diffusivity
    timescales["tau_diff"] = tau_diff

    # Bulk reaction timescale and Damkoehler number.
    tau_rxn: float | None = None
    bulk_field = _first_bulk_field(spec)
    if bulk_field is not None:
        bulk_symbol = symbols[bulk_field.name]
        rate = _rate_expression(spec, bulk_field.name, ("bulk_source",), symbols)
        derivative = sympy.diff(rate, bulk_symbol)
        derivative_value = _evaluate(derivative, environment)
        if derivative_value is not None and abs(derivative_value) > 0.0:
            tau_rxn = 1.0 / abs(derivative_value)
            timescales["tau_rxn"] = tau_rxn
    da = tau_diff / tau_rxn if tau_rxn is not None and tau_rxn > 0.0 else 0.0
    dimensionless["Da"] = da
    dimensionless["Thiele"] = math.sqrt(da) if da > 0.0 else 0.0

    # Surface reaction timescale and surface Damkoehler number.
    tau_surf: float | None = None
    surface_field = _first_surface_field(spec)
    if surface_field is not None:
        surface_symbol = symbols[surface_field.name]
        rate = _rate_expression(spec, surface_field.name, ("surface_source",), symbols)
        derivative = sympy.diff(rate, surface_symbol)
        derivative_value = _evaluate(derivative, environment)
        if derivative_value is not None and abs(derivative_value) > 0.0:
            tau_surf = 1.0 / abs(derivative_value)
            timescales["tau_surf"] = tau_surf
    if tau_surf is not None and tau_surf > 0.0:
        dimensionless["Da_surf"] = tau_diff / tau_surf
    elif surface_field is not None:
        # A surface species exists but no surface kinetics were declared.
        dimensionless["Da_surf"] = 0.0

    # Thermal timescale and Biot numbers.
    thermal_values = _thermal_values(spec, symbols, environment) if spec.thermal.enabled else {}
    conductivity = thermal_values.get("k", 0.0)
    if spec.thermal.enabled and conductivity > 0.0:
        density = thermal_values.get("rho", _DEFAULT_DENSITY)
        heat_capacity = thermal_values.get("cp", _DEFAULT_HEAT_CAPACITY)
        if density > 0.0 and heat_capacity > 0.0:
            timescales["tau_therm"] = density * heat_capacity * length * length / conductivity

    mass_transfer_field = bulk_field.name if bulk_field is not None else "c_A"
    mass_transfer = _boundary_coefficient(spec, mass_transfer_field, symbols, environment)
    if mass_transfer is None and "h_m" in si_params:
        mass_transfer = abs(si_params["h_m"])
    heat_transfer = _boundary_coefficient(spec, "T", symbols, environment)
    if heat_transfer is None and "h_T" in si_params:
        heat_transfer = abs(si_params["h_T"])

    velocity = _velocity(spec, si_params, symbols, environment)
    fourier = end_time / tau_diff if tau_diff > 0.0 else 0.0

    dimensionless["Pe"] = velocity * length / diffusivity
    dimensionless["Fo"] = fourier
    dimensionless["Bi_T"] = (
        heat_transfer * length / conductivity
        if heat_transfer is not None and conductivity > 0.0
        else 0.0
    )
    dimensionless["Bi_m"] = mass_transfer * length / diffusivity if mass_transfer is not None else 0.0

    equations, jacobians = _build_equations(spec, symbols, environment)

    reductions: list[PhysicsReduction] = []
    isothermal = _isothermal_reduction(spec, si_params, symbols, environment)
    if isothermal is not None:
        reductions.append(isothermal)
    steady_state = _steady_state_reduction(spec, fourier, end_time, tau_diff, tau_surf)
    if steady_state is not None:
        reductions.append(steady_state)
    patch, dimensional_hint = _dimensional_reduction(spec)
    if dimensional_hint is not None:
        reductions.append(dimensional_hint)

    report = _build_report(spec, equations, timescales, dimensionless, reductions, patch, warnings)

    return SymbolicArtifact(
        spec_hash=hash_canonical(spec),
        equations=equations,
        jacobians=jacobians,
        dimensionless_numbers={key: float(value) for key, value in dimensionless.items()},
        timescales={key: float(value) for key, value in timescales.items()},
        physics_reductions=reductions,
        suggested_spec_patch=patch,
        warnings=warnings,
        equations_latex=dict(equations),
        report_markdown=report,
    )
