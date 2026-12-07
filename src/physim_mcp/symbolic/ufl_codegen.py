"""Deterministic lowering of a :class:`ProjectSpec` to readable UFL source.

The generator walks the canonical :class:`~physim_mcp.schemas.expr.Expr` AST and
emits a ``weak_form.py`` module with one documented entry point::

    def build_forms(ctx: FormContext) -> FormBundle:

Every declared parameter is emitted as ``ctx.params["<name>"]`` (a live
``dolfinx.fem.Constant``), every bulk/thermal field as ``ctx.functions[...]``,
and interface traces strictly from ``TraceExpr`` (or the declared interface
side).  That keeps parameter sweeps working without recompiling forms and keeps
the generated source byte-identical for a byte-identical spec.

Geometry weighting is applied consistently inside residuals, observables and
conservation diagnostics: ``2*pi*r`` for ``coordinate_system == "axisymmetric"``
and the declared cross-section ``ctx.area_scale`` for 1D models.  1D
point-bound surface species are emitted as :class:`ScalarODEBlock` closures
instead of codim-1 facet UFL residuals.

Surface-diffusion coefficients use live per-submesh ``fem.Constant`` copies
(``ctx.submesh_params``) whose scalar storage is shared with ``ctx.params``, so a
parameter sweep updates the already-compiled facet-submesh form without a
rebuild (FFCx cannot combine parent-mesh ``fem.Constant`` objects with a
facet-submesh cell integral).  Such coefficients may depend on declared
parameters, time, the isothermal operating temperature, the surface species
itself and facet-submesh coordinates; parent bulk/thermal field dependencies are
rejected with an actionable error.

The module is import-light (stdlib + schemas); the generated code is plain UFL
and is never imported here.
"""

from __future__ import annotations

import hashlib
import importlib.util
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from pathlib import Path
from physim_mcp.schemas.expr import (
    AddExpr,
    CallExpr,
    ConstExpr,
    Expr,
    MulExpr,
    PowExpr,
    SymbolExpr,
    TraceExpr,
    collect_symbols,
    hash_canonical,
)
from physim_mcp.schemas.spec import (
    BulkFieldSpec,
    InterfaceSideSpec,
    ObservableSpec,
    ProjectSpec,
    RateLawSpec,
    SurfaceFieldSpec,
)
from physim_mcp.solver.protocol import FormBundle, FormContext
from physim_mcp.symbolic.pint_checker import _constant_value

__all__ = ["generate_weak_form_source", "load_weak_form_module"]

_TEMPERATURE_ALIASES = ("T", "temperature")

_UNARY_UFL_FUNCTIONS = {
    "exp": "ufl.exp",
    "log": "ufl.log",
    "sqrt": "ufl.sqrt",
    "sin": "ufl.sin",
    "cos": "ufl.cos",
    "tan": "ufl.tan",
    "sinh": "ufl.sinh",
    "cosh": "ufl.cosh",
    "tanh": "ufl.tanh",
}

_COORDINATE_INDICES = {"x": 0, "y": 1, "z": 2, "r": 0}

_PREC_ADD = 1
_PREC_MUL = 2
_PREC_POW = 3
_PREC_ATOM = 4


class CodegenError(ValueError):
    """Raised when a spec cannot be lowered to valid UFL."""


@dataclass(frozen=True)
class _EmitContext:
    """How field symbols are interpreted while rendering one expression."""

    path: str = "expression"
    side: str | None = None
    values: bool = False  # emit ``values[...]``/numeric parameter reads
    mesh: str | None = None  # spatial-coordinate mesh expression
    submesh_region: str | None = None  # live per-submesh parameter copies
    submesh_only: bool = False  # reject parent-mesh fields/coordinates


def _format_number(value: float) -> str:
    """Stable, round-trippable float literal."""
    if value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return repr(float(value))


def _quote(text: str) -> str:
    escaped = str(text).replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _is_negative_one(node: Expr) -> bool:
    return isinstance(node, ConstExpr) and node.value == -1.0


def _strip_negative_one(node: Expr) -> list[Expr] | None:
    """Return the remaining factors when ``node`` is exactly ``-1 * rest``."""
    if not isinstance(node, MulExpr):
        return None
    negatives = sum(1 for factor in node.args if _is_negative_one(factor))
    if negatives != 1:
        return None
    rest = [factor for factor in node.args if not _is_negative_one(factor)]
    return rest if rest else None


def _point_coordinate(spec: ProjectSpec, region: str) -> float:
    """Best-effort x-coordinate of a 1D point boundary/interface."""
    for collection in (spec.boundaries, spec.interfaces):
        for item in collection:
            if item.name != region:
                continue
            for key in ("x", "point", "coord", "coordinate", "position", "at", "location"):
                value = item.predicate.get(key)
                if isinstance(value, bool):
                    continue
                if isinstance(value, (int, float)):
                    return float(value)
                if isinstance(value, (list, tuple)) and value and isinstance(value[0], (int, float)):
                    return float(value[0])
    for key in ("x", "point"):
        value = spec.operating_point.values.get(key)
        if isinstance(value, (int, float)) and not isinstance(value, bool):
            return float(value)
    return 0.0


def _source_zero(expr: Expr) -> bool:
    """True when ``expr`` is a symbol-free constant that evaluates to exactly 0."""
    value = _constant_value(expr)
    return value is not None and value == 0.0


class _WeakFormGenerator:
    """One-shot deterministic spec -> UFL Python source generator."""

    def __init__(
        self,
        spec: ProjectSpec,
        accepted_reductions: Iterable[str] | None = None,
    ) -> None:
        self.spec = spec
        reductions = {str(item).strip().lower() for item in (accepted_reductions or ())}
        reductions.update(spec.accepted_reductions)
        self.reductions: tuple[str, ...] = tuple(sorted(reductions))

        self.isothermal = (not spec.thermal.enabled) or ("isothermal" in reductions)
        self.thermal_active = spec.thermal.enabled and not self.isothermal
        self.steady = spec.is_steady or ("steady_state" in reductions)
        self.is_1d = spec.dimension == 1

        if spec.coordinate_system == "axisymmetric":
            self.weight_kind = "axisymmetric"
        elif self.is_1d:
            self.weight_kind = "area"
        else:
            self.weight_kind = "none"

        self.bulk_fields: list[BulkFieldSpec] = list(spec.bulk_fields)
        self.surface_fields: list[SurfaceFieldSpec] = list(spec.surface_fields)
        self.bulk_names = [field.name for field in self.bulk_fields]
        self.surface_names = [field.name for field in self.surface_fields]
        self.interface_by_name: dict[str, InterfaceSideSpec] = {
            interface.name: interface for interface in spec.interfaces
        }
        self.subdomain_names = {subdomain.name for subdomain in spec.subdomains}
        self.boundary_names = {boundary.name for boundary in spec.boundaries}
        self._surface_by_name = {field.name: field for field in self.surface_fields}

        parameter_names = {parameter.name for parameter in spec.parameters}
        for surface_field in self.surface_fields:
            if surface_field.gamma_max is not None:
                parameter_names.add(surface_field.gamma_max.name)
        self.param_names = parameter_names

        for bc in spec.bcs:
            if bc.field in self._surface_by_name:
                raise CodegenError(
                    f"boundary condition on surface field {bc.field!r} is not supported by the "
                    "generated weak form; prescribe the surface value through a surface_source "
                    "rate law or a weak_form_override instead"
                )

        self.body: list[str] = []
        self.uses_dirichlet = False
        self.uses_param_value = False
        self.uses_submesh_param = False
        self._bcs_index = 0

    # ------------------------------------------------------------------
    # Expression rendering
    # ------------------------------------------------------------------

    def _emit(self, expr: Expr, context: _EmitContext) -> str:
        if isinstance(expr, ConstExpr):
            return _format_number(expr.value)
        if isinstance(expr, SymbolExpr):
            return self._symbol(expr.name, context)
        if isinstance(expr, TraceExpr):
            return self._trace(expr, context)
        if isinstance(expr, CallExpr):
            return self._call(expr, context)
        if isinstance(expr, PowExpr):
            return self._power(expr, context)
        if isinstance(expr, MulExpr):
            return self._product(expr.args, context)
        if isinstance(expr, AddExpr):
            return self._sum(expr.args, context)
        raise CodegenError(  # pragma: no cover - discriminated union is exhaustive
            f"cannot render expression kind {type(expr).__name__} at {context.path}"
        )

    def _atomic(self, expr: Expr, context: _EmitContext) -> str:
        code = self._emit(expr, context)
        if isinstance(expr, ConstExpr) and expr.value < 0:
            return f"({code})"
        if isinstance(expr, (ConstExpr, SymbolExpr, TraceExpr, CallExpr)):
            return code
        return f"({code})"

    def _factor(self, expr: Expr, context: _EmitContext) -> str:
        code = self._emit(expr, context)
        if isinstance(expr, AddExpr):
            return f"({code})"
        if isinstance(expr, ConstExpr) and expr.value < 0:
            return f"({code})"
        return code

    def _product(self, factors: Sequence[Expr], context: _EmitContext) -> str:
        rendered: list[str] = []
        for factor in factors:
            if isinstance(factor, ConstExpr) and factor.value == 1.0 and len(factors) > 1:
                continue
            rendered.append(self._factor(factor, context))
        return " * ".join(rendered) if rendered else "1"

    def _sum(self, terms: Sequence[Expr], context: _EmitContext) -> str:
        parts: list[str] = []
        for index, term in enumerate(terms):
            rest = _strip_negative_one(term)
            if rest is not None:
                body = self._product(rest, context)
                parts.append((" - " if index else "-") + body)
            else:
                parts.append((" + " if index else "") + self._factor(term, context))
        return "".join(parts)

    def _power(self, expr: PowExpr, context: _EmitContext) -> str:
        if isinstance(expr.exponent, ConstExpr) and expr.exponent.value == -1.0:
            return f"1 / {self._atomic(expr.base, context)}"
        return f"{self._atomic(expr.base, context)} ** {self._atomic(expr.exponent, context)}"

    def _call(self, expr: CallExpr, context: _EmitContext) -> str:
        arguments = [self._emit(argument, context) for argument in expr.args]
        if expr.func in ("min", "max"):
            helper = f"_{expr.func}"
            result = arguments[0]
            for argument in arguments[1:]:
                result = f"{helper}({result}, {argument})"
            return result
        if expr.func == "abs":
            return f"abs({arguments[0]})"
        function = _UNARY_UFL_FUNCTIONS.get(expr.func)
        if function is None:  # pragma: no cover - schema validation prevents this
            raise CodegenError(f"unsupported function {expr.func!r} at {context.path}")
        return f"{function}({arguments[0]})"

    def _symbol(self, name: str, context: _EmitContext) -> str:
        if name in self.bulk_names:
            return self._bulk_value(name, context)
        if name in self._surface_by_name:
            return self._surface_value(name, context)
        if name in self.param_names:
            return self._parameter(name, context)
        if name in _TEMPERATURE_ALIASES:
            if self.thermal_active:
                return self._bulk_value("T", context)
            return self._temperature_constant(context)
        if name == "pi":
            return "ufl.pi"
        if name == "e":
            return "ufl.e"
        if name in _COORDINATE_INDICES:
            if context.values:
                raise CodegenError(
                    f"coordinate {name!r} cannot be used in a 1D point rate law at {context.path}"
                )
            target = context.mesh or "ctx.mesh"
            return f"ufl.SpatialCoordinate({target})[{_COORDINATE_INDICES[name]}]"
        if name in ("t", "time"):
            if context.values:
                self.uses_param_value = True
                return f"_param_value(ctx, {_quote('t')})"
            if context.submesh_region is not None:
                self.uses_submesh_param = True
                return (
                    f"_submesh_param(ctx, {_quote(context.submesh_region)}, "
                    f"{_quote('t')})"
                )
            return 'ctx.params["t"]'
        raise CodegenError(f"unknown symbol {name!r} referenced at {context.path}")

    def _bulk_value(self, name: str, context: _EmitContext) -> str:
        if context.submesh_only:
            raise CodegenError(
                f"bulk/thermal field {name!r} cannot appear in a surface-diffusion "
                f"coefficient at {context.path}: FFCx cannot mix parent-mesh "
                "coefficients into a facet-submesh integral"
            )
        if context.values:
            # Bare field symbols are the (single) point value; only an explicit
            # TraceExpr asks for a side-qualified value.
            return f"values[{_quote(name)}]"
        base = f"ctx.functions[{_quote(name)}]"
        if context.side is not None:
            return f"{base}({_quote(context.side)})"
        return base

    def _surface_value(self, name: str, context: _EmitContext) -> str:
        if context.values:
            return f"values[{_quote(name)}]"
        if self.is_1d:
            return f"ctx.point_scalar_values[{_quote(name)}]"
        return f"ctx.functions[{_quote(name)}]"

    def _parameter(self, name: str, context: _EmitContext) -> str:
        if context.values:
            self.uses_param_value = True
            return f"_param_value(ctx, {_quote(name)})"
        if context.submesh_region is not None:
            self.uses_submesh_param = True
            return (
                f"_submesh_param(ctx, {_quote(context.submesh_region)}, "
                f"{_quote(name)})"
            )
        return f"ctx.params[{_quote(name)}]"

    def _trace(self, node: TraceExpr, context: _EmitContext) -> str:
        field = node.field
        side = "+" if node.side == "+" else "-"
        if field in self._surface_by_name:
            return self._surface_value(field, context)
        if field in self.bulk_names:
            if context.submesh_only:
                raise CodegenError(
                    f"trace({field!r}, {node.side!r}) cannot appear in a "
                    f"surface-diffusion coefficient at {context.path}: FFCx cannot "
                    "mix parent-mesh coefficients into a facet-submesh integral"
                )
            if context.values:
                key = f"{field}__{'plus' if side == '+' else 'minus'}"
                return f"values[{_quote(key)}]"
            return f"ctx.functions[{_quote(field)}]({_quote(side)})"
        if field in _TEMPERATURE_ALIASES:
            if self.thermal_active:
                if context.submesh_only:
                    raise CodegenError(
                        f"trace({field!r}, {node.side!r}) cannot appear in a "
                        f"surface-diffusion coefficient at {context.path}: FFCx "
                        "cannot mix parent-mesh coefficients into a facet-submesh "
                        "integral"
                    )
                if context.values:
                    key = f"T__{'plus' if side == '+' else 'minus'}"
                    return f"values[{_quote(key)}]"
                return f'ctx.functions["T"]({_quote(side)})'
            return self._temperature_constant(context)
        raise CodegenError(f"trace() references unknown field {field!r} at {context.path}")

    def _temperature_constant(self, context: _EmitContext) -> str:
        """Constant operating-point temperature used by isothermal reductions.

        Whenever thermal transport is not an active unknown the temperature is
        the single scalar ``ctx.params["T_operating"]``: it carries
        ``operating_point.temperature`` (converted to kelvin by
        :func:`~physim_mcp.symbolic.pint_checker.collect_si_parameters`) and
        stays sweepable.  Emitting a literal instead would silently ignore the
        declared operating point.
        """
        if context.values:
            self.uses_param_value = True
            return f"_param_value(ctx, {_quote('T_operating')})"
        if context.submesh_region is not None:
            self.uses_submesh_param = True
            return (
                f"_submesh_param(ctx, {_quote(context.submesh_region)}, "
                f"{_quote('T_operating')})"
            )
        return 'ctx.params["T_operating"]'

    # ------------------------------------------------------------------
    # Geometry helpers used by the generated module
    # ------------------------------------------------------------------

    def _measure(self, domains: Sequence[str]) -> str:
        if not domains:
            return "ctx.dx_parent"
        arguments = ", ".join(_quote(domain) for domain in domains)
        return f"_domain_measure(ctx, {arguments})"

    def _source_measure(self, rate_law: RateLawSpec, fallback_domains: Sequence[str]) -> str:
        """Integration measure for one rate law, mirroring the residual logic."""
        region = rate_law.domain_or_interface
        if region in self.subdomain_names:
            return self._measure([region])
        return self._measure(list(fallback_domains))

    def _integral(self, integrand: str, measure: str, weight: str | None = "auto") -> str:
        code = f"({integrand})"
        if weight == "auto":
            weight = "w" if self.weight_kind != "none" else None
        if weight is not None:
            code += f" * {weight}"
        return f"{code} * {measure}"

    def _append(self, target: str, term: str, *, guard: str | None = None) -> None:
        if guard is not None:
            self.body.append(f"    if {guard}:")
            self.body.append(f"        {target}.append({term})")
        else:
            self.body.append(f"    {target}.append({term})")

    # ------------------------------------------------------------------
    # Domain/interface helpers
    # ------------------------------------------------------------------

    def _interface_side(
        self,
        interface: InterfaceSideSpec,
        field_name: str,
        declared: str,
    ) -> str:
        if declared == "plus":
            return "+"
        if declared == "minus":
            return "-"
        species_side = interface.species_sides.get(field_name)
        if species_side == "plus":
            return "+"
        if species_side == "minus":
            return "-"
        return "+"

    def _default_interface_side(self, interface: InterfaceSideSpec) -> str:
        declared = set(interface.species_sides.values())
        if declared and declared <= {"minus"}:
            return "-"
        return "+"

    def _term_measure(self, region: str) -> str:
        if region in self.interface_by_name:
            return f"ctx.dS_interfaces[{_quote(region)}]"
        if region in self.boundary_names:
            return f"_facet_measure(ctx, {_quote(region)})"
        return "ctx.dx_parent"

    # ------------------------------------------------------------------
    # Bulk / thermal residuals
    # ------------------------------------------------------------------

    def _bulk_terms(self, index: int, field: BulkFieldSpec) -> str:
        name = field.name
        target = f"terms_{name}"
        self.body.append(f"    {target} = []")
        u = f"ctx.functions[{_quote(name)}]"
        u_previous = f"ctx.prev_functions[{_quote(name)}]"
        test = f"ctx.test_functions[{_quote(name)}]"
        measure = self._measure(list(field.domains))

        if not self.steady:
            integrand = f"(({u} - {u_previous}) / ctx.dt) * {test}"
            self._append(target, self._integral(integrand, measure), guard="not ctx.is_steady")

        diffusivity = self._emit(
            field.diffusivity,
            _EmitContext(path=f"bulk_fields[{index}].diffusivity"),
        )
        diffusion = f"ufl.inner(({diffusivity}) * ufl.grad({u}), ufl.grad({test}))"
        self._append(target, self._integral(diffusion, measure))

        for law_index, rate_law in enumerate(self.spec.rate_laws):
            if rate_law.kind != "bulk_source" or rate_law.target_field != name:
                continue
            if self._zero_law(rate_law):
                continue
            expression = self._emit(
                rate_law.expr,
                _EmitContext(path=f"rate_laws[{law_index}].expr"),
            )
            source_measure = self._source_measure(rate_law, field.domains)
            self._append(
                target,
                self._integral(f"-({self._scaled_source(rate_law, expression)}) * {test}", source_measure),
            )

        self._flux_terms(target, name, test)

        self._bc_terms(target, name, u, test)
        return target

    def _thermal_terms(self) -> str:
        target = "terms_T"
        self.body.append(f"    {target} = []")
        thermal = self.spec.thermal
        u = 'ctx.functions["T"]'
        u_previous = 'ctx.prev_functions["T"]'
        test = 'ctx.test_functions["T"]'
        measure = self._measure(list(thermal.domains))

        if not self.steady:
            density = self._emit(thermal.rho, _EmitContext(path="thermal.rho"))
            heat_capacity = self._emit(thermal.cp, _EmitContext(path="thermal.cp"))
            integrand = (
                f"({density}) * ({heat_capacity}) * (({u} - {u_previous}) / ctx.dt) * {test}"
            )
            self._append(target, self._integral(integrand, measure), guard="not ctx.is_steady")

        conductivity = self._emit(thermal.k, _EmitContext(path="thermal.k"))
        conduction = f"ufl.inner(({conductivity}) * ufl.grad({u}), ufl.grad({test}))"
        self._append(target, self._integral(conduction, measure))

        if not _source_zero(thermal.q_ext):
            external = self._emit(thermal.q_ext, _EmitContext(path="thermal.q_ext"))
            self._append(target, self._integral(f"-({external}) * {test}", measure))

        for law_index, rate_law in enumerate(self.spec.rate_laws):
            if rate_law.target_field not in _TEMPERATURE_ALIASES:
                continue
            if self._zero_law(rate_law):
                continue
            expression = self._emit(
                rate_law.expr,
                _EmitContext(
                    path=f"rate_laws[{law_index}].expr",
                    side=self._law_side(rate_law),
                ),
            )
            if rate_law.kind == "bulk_source":
                source_measure = self._source_measure(rate_law, thermal.domains)
                self._append(
                    target,
                    self._integral(
                        f"-({self._scaled_source(rate_law, expression)}) * {test}",
                        source_measure,
                    ),
                )
            elif rate_law.kind in ("surface_heat_flux", "boundary_flux"):
                region = rate_law.domain_or_interface
                side = self._law_side(rate_law)
                interface = self.interface_by_name.get(region)
                if interface is not None:
                    side = self._interface_side(interface, "T", rate_law.side)
                restricted_test = (
                    f"{test}({_quote(side)})" if interface is not None else test
                )
                measure_expression = self._term_measure(region)
                sign = "-" if rate_law.kind == "surface_heat_flux" else ""
                self._append(
                    target,
                    self._integral(
                        f"{sign}({self._scaled_source(rate_law, expression)}) * {restricted_test}",
                        measure_expression,
                    ),
                )

        self._bc_terms(target, "T", u, test)
        return target

    @staticmethod
    def _zero_law(rate_law: RateLawSpec) -> bool:
        """True when a source/flux law is an identically-zero constant.

        Emitting an integrand that is identically zero produces a UFL form whose
        assembly fails inside PETSc (``SNESComputeFunction`` error 101) instead of
        contributing nothing.  A constant-zero flux/source is exactly the natural
        (no-flux / no-source) condition, so the term is omitted - the same
        treatment ``thermal.q_ext == 0`` already receives.
        """
        return _source_zero(rate_law.expr)

    def _scaled_source(self, rate_law: RateLawSpec, expression: str) -> str:
        stoichiometry = float(rate_law.stoichiometry)
        if stoichiometry == 1.0:
            return expression
        return f"{_format_number(stoichiometry)} * ({expression})"

    def _law_side(self, rate_law: RateLawSpec) -> str | None:
        interface = self.interface_by_name.get(rate_law.domain_or_interface)
        if interface is None:
            return None
        return self._interface_side(interface, rate_law.target_field, rate_law.side)

    # ------------------------------------------------------------------
    # Fluxes and boundary conditions
    # ------------------------------------------------------------------

    def _flux_terms(self, target: str, field_name: str, test: str) -> None:
        """Bulk-to-boundary/interface fluxes declared as ``boundary_flux`` laws."""
        for law_index, rate_law in enumerate(self.spec.rate_laws):
            if rate_law.kind != "boundary_flux" or rate_law.target_field != field_name:
                continue
            if self._zero_law(rate_law):
                continue
            region = rate_law.domain_or_interface
            interface = self.interface_by_name.get(region)
            side = rate_law.side
            if interface is not None:
                side = self._interface_side(interface, field_name, rate_law.side)
            expression = self._emit(
                rate_law.expr,
                _EmitContext(
                    path=f"rate_laws[{law_index}].expr",
                    side=side if interface is not None else None,
                ),
            )
            restricted_test = (
                f"{test}({_quote(side)})"
                if interface is not None and side in ("+", "-")
                else test
            )
            measure = self._term_measure(region)
            self._append(
                target,
                self._integral(f"({self._scaled_source(rate_law, expression)}) * {restricted_test}", measure),
            )

    def _bc_terms(self, target: str, field_name: str, u: str, test: str) -> None:
        aliases = _TEMPERATURE_ALIASES if field_name == "T" else (field_name,)
        for bc_index, bc in enumerate(self.spec.bcs):
            if bc.field not in aliases:
                continue
            interface = self.interface_by_name.get(bc.boundary)
            side = bc.side
            if interface is not None:
                side = self._interface_side(interface, field_name, bc.side)
            side_code = (
                f"({_quote(side)})" if interface is not None and side in ("+", "-") else ""
            )
            restricted = f"{u}{side_code}"
            restricted_test = f"{test}{side_code}"
            measure = self._term_measure(bc.boundary)

            if bc.kind == "dirichlet":
                value = self._emit(bc.expr, _EmitContext(path=f"bcs[{bc_index}].expr"))
                variable = f"_bc_{self._bcs_index}"
                self._bcs_index += 1
                self.uses_dirichlet = True
                self.body.append(
                    f"    {variable} = _make_dirichlet(ctx, {_quote(field_name)}, {_quote(bc.boundary)}, ({value}))"
                )
                self.body.append(f"    if {variable} is not None:")
                self.body.append(f"        bcs.append({variable})")
                continue

            value = self._emit(
                bc.expr,
                _EmitContext(path=f"bcs[{bc_index}].expr", side=side if interface is not None else None),
            )
            if bc.kind == "robin":
                if bc.htc is None:
                    continue
                coefficient = self._emit(bc.htc, _EmitContext(path=f"bcs[{bc_index}].htc"))
                ambient = (
                    self._emit(bc.ambient, _EmitContext(path=f"bcs[{bc_index}].ambient"))
                    if bc.ambient is not None
                    else "0.0"
                )
                integrand = f"({coefficient}) * ({restricted} - ({ambient})) * {restricted_test}"
            else:  # neumann / nonlinear_flux
                if _source_zero(bc.expr):
                    # Constant-zero flux: the natural (no-flux) boundary.  An
                    # identically-zero facet integral cannot be assembled.
                    continue
                integrand = f"({value}) * {restricted_test}"
            self._append(target, self._integral(integrand, measure))

    # ------------------------------------------------------------------
    # Surface species
    # ------------------------------------------------------------------

    def _surface_terms(self, index: int, field: SurfaceFieldSpec) -> str:
        name = field.name
        target = f"terms_{name}"
        self.body.append(f"    {target} = []")
        theta = f"ctx.functions[{_quote(name)}]"
        theta_previous = f"ctx.prev_functions[{_quote(name)}]"
        test = f"ctx.test_functions[{_quote(name)}]"
        interface = self.interface_by_name.get(field.interface)
        measure = self._term_measure(field.interface)
        coverage = field.representation == "coverage"
        gamma = self._gamma_max(field)
        scale = f"({gamma}) * " if coverage and gamma is not None else ""
        # UFL requires the interior-facet *argument* to be restricted even when
        # its space lives on a codim-1 submesh.  The surface species itself
        # remains unrestricted (single-valued on the facet submesh); restricting
        # q to the ordered plus side only selects the dof-mapping side.
        parent_test = f"{test}(\"+\")" if interface is not None else test

        if not self.steady:
            integrand = f"{scale}(({theta} - {theta_previous}) / ctx.dt) * {parent_test}"
            self._append(target, self._integral(integrand, measure), guard="not ctx.is_steady")

        if not _source_zero(field.surface_diffusivity):
            # FFCx cannot combine parent-mesh Constants with a facet-submesh
            # cell integral, so the surface diffusivity is evaluated at build
            # time (parameters become Python floats; coordinates use the
            # facet-submesh geometry).  Parent bulk/thermal dependencies are
            # rejected with an actionable error.
            diffusivity = self._emit(
                field.surface_diffusivity,
                _EmitContext(
                    path=f"surface_fields[{index}].surface_diffusivity",
                    mesh=f"ctx.submeshes[{_quote(field.interface)}]",
                    submesh_region=field.interface,
                    submesh_only=True,
                ),
            )
            # The surface residual lives in molar flux units
            # (mol/(m^2*s)), so the transient accumulation (Gamma*dtheta/dt) and
            # every source already carry Gamma_max.  The diffusion term is a
            # *flux divergence* and must carry the same factor, otherwise
            # doubling Gamma_max would change the coverage profile.
            diffusion = (
                f"{self._diffusion_scale(field)}"
                f"ufl.inner(({diffusivity}) * ufl.grad({theta}), ufl.grad({test}))"
            )
            weight = self._surface_weight(field.interface)
            surface_measure = f"ctx.dx_surfaces[{_quote(field.interface)}]"
            self._append(target, self._integral(diffusion, surface_measure, weight=weight))

        default_side = self._default_interface_side(interface) if interface is not None else None
        for law_index, rate_law in enumerate(self.spec.rate_laws):
            if (
                rate_law.kind != "surface_source"
                or rate_law.target_field != name
                or rate_law.domain_or_interface != field.interface
            ):
                continue
            if self._zero_law(rate_law):
                continue
            expression = self._emit(
                rate_law.expr,
                _EmitContext(path=f"rate_laws[{law_index}].expr", side=default_side),
            )
            self._append(
                target,
                self._integral(
                    f"-{scale}({self._scaled_source(rate_law, expression)}) * {parent_test}",
                    measure,
                ),
            )

        for law_index, rate_law, side in self._coupled_flux_laws(field):
            if self._zero_law(rate_law):
                continue
            expression = self._emit(
                rate_law.expr,
                _EmitContext(path=f"rate_laws[{law_index}].expr", side=side),
            )
            self._append(
                target,
                self._integral(f"-({self._scaled_source(rate_law, expression)}) * {parent_test}", measure),
            )
        return target

    def _gamma_max(self, field: SurfaceFieldSpec) -> str | None:
        gamma_max = field.gamma_max
        if gamma_max is None:
            return None
        if gamma_max.name in self.param_names:
            return f"ctx.params[{_quote(gamma_max.name)}]"
        return _format_number(float(gamma_max.value))

    def _diffusion_scale(self, field: SurfaceFieldSpec) -> str:
        """``Gamma_max`` factor for a surface-diffusion term (or ``""``).

        The diffusion integral is a *cell* integral on the facet submesh, so the
        factor must be the per-submesh ``Constant`` copy: referencing the
        parent-mesh ``ctx.params[...]`` Constant would add a second (parent)
        domain to the form, which FFCx rejects for a codim-0 coefficient.
        """
        gamma_max = field.gamma_max
        if field.representation != "coverage" or gamma_max is None:
            return ""
        if gamma_max.name in self.param_names:
            self.uses_submesh_param = True
            return (
                f"(_submesh_param(ctx, {_quote(field.interface)}, "
                f"{_quote(gamma_max.name)})) * "
            )
        return f"({_format_number(float(gamma_max.value))}) * "

    def _surface_weight(self, region: str) -> str | None:
        if self.weight_kind == "axisymmetric":
            return f"_surface_weight(ctx, {_quote(region)})"
        if self.weight_kind == "area":
            return "ctx.area_scale"
        return None

    def _coupled_flux_laws(
        self, field: SurfaceFieldSpec
    ) -> list[tuple[int, RateLawSpec, str]]:
        """Interface/boundary fluxes that feed this surface species' balance."""
        interface = self.interface_by_name.get(field.interface)
        surface_count = sum(
            1 for surface in self.surface_fields if surface.interface == field.interface
        )
        coupled: list[tuple[int, RateLawSpec, str]] = []
        for law_index, rate_law in enumerate(self.spec.rate_laws):
            if rate_law.kind != "boundary_flux":
                continue
            if rate_law.domain_or_interface != field.interface:
                continue
            # Only species fluxes carry molar surface inventory; thermal
            # boundary fluxes are heat fluxes and belong to the thermal block.
            target = rate_law.target_field
            if target not in self.bulk_names:
                continue
            if not (field.name in collect_symbols(rate_law.expr) or surface_count == 1):
                continue
            if interface is not None:
                side = self._interface_side(interface, target, rate_law.side)
            else:
                side = "+" if rate_law.side in ("plus", "none") else "-"
            coupled.append((law_index, rate_law, side))
        return coupled

    # ------------------------------------------------------------------
    # 1D scalar ODE blocks
    # ------------------------------------------------------------------

    def _scalar_blocks(self) -> list[str]:
        blocks: list[str] = []
        for field in self.surface_fields:
            name = field.name
            interface = self.interface_by_name.get(field.interface)
            default_side = self._default_interface_side(interface) if interface is not None else None

            source_terms: list[str] = []
            for law_index, rate_law in enumerate(self.spec.rate_laws):
                if (
                    rate_law.kind != "surface_source"
                    or rate_law.target_field != name
                    or rate_law.domain_or_interface != field.interface
                ):
                    continue
                expression = self._emit(
                    rate_law.expr,
                    _EmitContext(
                        path=f"rate_laws[{law_index}].expr",
                        side=default_side,
                        values=True,
                    ),
                )
                source_terms.append(self._scaled_source(rate_law, expression))
            rate_body = " + ".join(f"({term})" for term in source_terms) or "0.0"
            self.body.append(f"    def _{name}_rate(values):")
            self.body.append(f"        return {rate_body}")

            plus_terms: list[str] = []
            minus_terms: list[str] = []
            for law_index, rate_law, side in self._coupled_flux_laws(field):
                if self._zero_law(rate_law):
                    continue
                expression = self._emit(
                    rate_law.expr,
                    _EmitContext(
                        path=f"rate_laws[{law_index}].expr",
                        side=side,
                        values=True,
                    ),
                )
                term = self._scaled_source(rate_law, expression)
                (plus_terms if side == "+" else minus_terms).append(term)

            plus_body = " + ".join(f"({term})" for term in plus_terms) or "0.0"
            self.body.append(f"    def _{name}_flux_plus(values):")
            self.body.append(f"        return {plus_body}")
            if minus_terms:
                minus_body = " + ".join(f"({term})" for term in minus_terms)
                self.body.append(f"    def _{name}_flux_minus(values):")
                self.body.append(f"        return {minus_body}")
                minus_reference = f"_{name}_flux_minus"
            else:
                minus_reference = "None"

            gamma_max = field.gamma_max
            gamma_max_param = gamma_max.name if gamma_max is not None else None
            blocks.append(
                "            ScalarODEBlock(\n"
                f"                name={_quote(name)},\n"
                f"                interface={_quote(field.interface)},\n"
                f"                point_coord={_format_number(_point_coordinate(self.spec, field.interface))},\n"
                f"                representation={_quote(field.representation)},\n"
                f"                gamma_max_param={_quote(gamma_max_param) if gamma_max_param is not None else None},\n"
                f"                rate_fn=_{name}_rate,\n"
                f"                flux_plus_fn=_{name}_flux_plus,\n"
                f"                flux_minus_fn={minus_reference},\n"
                "            )"
            )
        return blocks

    # ------------------------------------------------------------------
    # Observables and conservation diagnostics
    # ------------------------------------------------------------------

    def _field_value(self, name: str) -> str | None:
        if name in self.bulk_names:
            return f"ctx.functions[{_quote(name)}]"
        if name in self._surface_by_name:
            if self.is_1d:
                return None
            return f"ctx.functions[{_quote(name)}]"
        if name in _TEMPERATURE_ALIASES:
            if self.thermal_active:
                return 'ctx.functions["T"]'
            return self._temperature_constant(_EmitContext(path="observable.field"))
        return None

    def _flux_coefficient(self, name: str) -> str:
        if name in self.bulk_names:
            field = next(field for field in self.bulk_fields if field.name == name)
            return self._emit(field.diffusivity, _EmitContext(path=f"diffusivity of {name}"))
        if name in self._surface_by_name:
            field = self._surface_by_name[name]
            return self._emit(
                field.surface_diffusivity,
                _EmitContext(path=f"surface_diffusivity of {name}"),
            )
        if self.thermal_active:
            return self._emit(self.spec.thermal.k, _EmitContext(path="thermal.k"))
        return "1.0"

    def _observables(self) -> None:
        self.body.append("    observables = {}")
        for index, observable in enumerate(self.spec.observables):
            entry = self._observable_entry(index, observable)
            if entry is None:
                continue
            pairs = ", ".join(f"{_quote(key)}: {value}" for key, value in entry.items())
            self.body.append(f"    observables[{_quote(observable.name)}] = {{{pairs}}}")

    def _known_regions(self) -> set[str]:
        return self.subdomain_names | self.boundary_names | set(self.interface_by_name)

    def _check_observable_references(self, index: int, observable: ObservableSpec) -> None:
        """Reject observables that name a field/region the spec does not declare.

        Substituting ``1.0`` (or the parent measure) for an unknown reference
        produces a plausible-looking KPI for physics that does not exist, so it
        is a hard codegen error instead.
        """
        path = f"observables[{index}]"
        field_name = observable.field
        known_fields = set(self.bulk_names) | set(self._surface_by_name)
        if field_name in _TEMPERATURE_ALIASES:
            known_fields.add(field_name)
        if field_name and field_name not in known_fields:
            raise CodegenError(
                f"observable {observable.name!r} at {path} references unknown field "
                f"{field_name!r} (declared fields: {sorted(known_fields)})"
            )
        region = observable.region
        if region and region not in self._known_regions():
            raise CodegenError(
                f"observable {observable.name!r} at {path} references unknown region "
                f"{region!r} (declared regions: {sorted(self._known_regions())})"
            )

    def _observable_entry(self, index: int, observable: ObservableSpec) -> dict[str, str] | None:
        path = f"observables[{index}]"
        self._check_observable_references(index, observable)
        field_name = observable.field
        value = self._field_value(field_name) if field_name else None
        if field_name in self._surface_by_name and self.is_1d:
            return None
        interface = self.interface_by_name.get(observable.region)
        if observable.expr is not None:
            value = self._emit(
                observable.expr,
                _EmitContext(
                    path=f"{path}.expr",
                    side=(
                        self._default_interface_side(interface)
                        if interface is not None
                        else None
                    ),
                ),
            )
        if value is None:
            value = "1.0"

        entry: dict[str, str] = {
            "kind": _quote(observable.kind),
            "field": _quote(field_name),
            "region": _quote(observable.region),
            "scale": _format_number(float(observable.scale)),
            "normalization": (
                "None" if observable.normalization is None else _format_number(float(observable.normalization))
            ),
            "unit": _quote(observable.unit),
        }
        if observable.kind == "boundary_flux":
            side: str | None = None
            interface = self.interface_by_name.get(observable.region)
            thermal_field = field_name in _TEMPERATURE_ALIASES
            if thermal_field and not self.thermal_active:
                # Isothermal model: no temperature gradient exists.
                entry["expr"] = "0.0"
            else:
                coefficient = self._flux_coefficient(field_name)
                flux = (
                    f"-1 * ufl.inner(({coefficient}) * ufl.grad({value}), "
                    "ufl.FacetNormal(ctx.mesh))"
                )
                restrictable = field_name in self.bulk_names or thermal_field
                if interface is not None and restrictable:
                    side = self._interface_side(interface, field_name, "none")
                    flux = f"({flux})({_quote(side)})"
                entry["expr"] = f"({flux})" + (" * w" if self.weight_kind != "none" else "")
            entry["measure"] = self._term_measure(observable.region)
            entry["average"] = "False"
        elif observable.kind in ("volume_average", "surface_average"):
            entry["expr"] = f"({value})" + (" * w" if self.weight_kind != "none" else "")
            if observable.kind == "surface_average":
                entry["measure"] = self._term_measure(observable.region)
            elif observable.region in self.subdomain_names:
                entry["measure"] = self._measure([observable.region])
            else:
                entry["measure"] = "ctx.dx_parent"
            entry["average"] = "True"
        elif observable.kind == "point_value":
            entry["expr"] = f"({value})"
            entry["measure"] = "None"
            entry["average"] = "False"
            entry["point_coord"] = _format_number(
                _point_coordinate(self.spec, observable.region) if observable.region else 0.0
            )
        else:  # expression
            entry["expr"] = f"({value})" + (" * w" if self.weight_kind != "none" else "")
            if observable.region in self.subdomain_names:
                entry["measure"] = self._measure([observable.region])
            elif observable.region in self.interface_by_name or observable.region in self.boundary_names:
                entry["measure"] = self._term_measure(observable.region)
            else:
                entry["measure"] = "ctx.dx_parent"
            entry["average"] = "False"
        return entry

    def _bc_flux_integrand(
        self, bc_index: int, bc: Any, field_name: str
    ) -> str | None:
        """Outward natural flux of a ``neumann``/``nonlinear_flux``/``robin`` BC.

        The sign convention is identical to ``RateLawSpec.boundary_flux``: the
        returned expression is the flux *leaving* the bulk control volume, so
        the same ``+integral`` slot in the discrete balance applies.
        """
        interface = self.interface_by_name.get(bc.boundary)
        side = bc.side
        if interface is not None:
            side = self._interface_side(interface, field_name, bc.side)
        side_code = (
            f"({_quote(side)})"
            if interface is not None and side in ("+", "-")
            else ""
        )
        if bc.kind == "robin":
            if bc.htc is None:
                return None
            coefficient = self._emit(
                bc.htc, _EmitContext(path=f"bcs[{bc_index}].htc")
            )
            ambient = (
                self._emit(
                    bc.ambient, _EmitContext(path=f"bcs[{bc_index}].ambient")
                )
                if bc.ambient is not None
                else "0.0"
            )
            value = f"ctx.functions[{_quote(field_name)}]{side_code}"
            return f"({coefficient}) * ({value} - ({ambient}))"
        if _source_zero(bc.expr):
            return None
        return self._emit(
            bc.expr,
            _EmitContext(
                path=f"bcs[{bc_index}].expr",
                side=side if interface is not None else None,
            ),
        )

    def _append_bc_flux_conservation(
        self, target: str, field_name: str, key_prefix: str, weight: str | None
    ) -> None:
        """Add every natural BCSpec boundary flux to the conservation dict."""
        for bc_index, bc in enumerate(self.spec.bcs):
            if bc.kind == "dirichlet":
                continue
            if bc.field != field_name and not (
                field_name == "T" and bc.field in _TEMPERATURE_ALIASES
            ):
                continue
            integrand = self._bc_flux_integrand(bc_index, bc, field_name)
            if integrand is None:
                continue
            measure = self._term_measure(bc.boundary)
            self.body.append(
                f"    conservation[{_quote(f'{key_prefix}_bc{bc_index}')}] = "
                f"{self._integral(integrand, measure, weight=weight)}"
            )

    def _dirichlet_flux_integrand(
        self, bc_index: int, bc: Any, field_name: str
    ) -> str | None:
        """Physical outward diffusive flux ``-D grad(u) . n`` on an essential BC.

        This is what a Dirichlet boundary actually exchanges, and it is
        *independent* of the transient storage and volumetric sources that the
        unconstrained residual row also contains.  Interior-facet (interface)
        essentials have no exterior normal, so they are skipped.
        """
        if bc.boundary in self.interface_by_name:
            return None
        if field_name == "T":
            coefficient = self._emit(
                self.spec.thermal.k, _EmitContext(path="thermal.k")
            )
            value = 'ctx.functions["T"]'
        else:
            field = next(
                (item for item in self.bulk_fields if item.name == field_name), None
            )
            if field is None:
                return None
            coefficient = self._emit(
                field.diffusivity,
                _EmitContext(path=f"diffusivity of {field_name}"),
            )
            value = f"ctx.functions[{_quote(field_name)}]"
        return (
            f"-1 * ufl.dot(({coefficient}) * ufl.grad({value}), "
            "ufl.FacetNormal(ctx.mesh))"
        )

    def _append_dirichlet_flux_conservation(
        self, field_name: str, key_prefix: str, weight: str | None
    ) -> None:
        """Add the outward diffusive flux through every Dirichlet boundary."""
        for bc_index, bc in enumerate(self.spec.bcs):
            if bc.kind != "dirichlet":
                continue
            if bc.field != field_name and not (
                field_name == "T" and bc.field in _TEMPERATURE_ALIASES
            ):
                continue
            integrand = self._dirichlet_flux_integrand(bc_index, bc, field_name)
            if integrand is None:
                continue
            measure = self._term_measure(bc.boundary)
            self.body.append(
                f"    conservation["
                f"{_quote(f'{key_prefix}_dirichlet_bc{bc_index}')}] = "
                f"{self._integral(integrand, measure, weight=weight)}"
            )

    def _conservation_has_dirichlet_bc(self) -> dict[str, bool]:
        """Fields whose essential BC makes the discrete balance an *open* system."""
        fields: dict[str, bool] = {}
        for bc in self.spec.bcs:
            if bc.kind != "dirichlet":
                continue
            name = "T" if bc.field in _TEMPERATURE_ALIASES else bc.field
            if name in self.bulk_names or (name == "T" and self.thermal_active):
                fields[name] = True
        return fields

    def _conservation(self) -> bool:
        """Emit conservation diagnostics; return True when any were emitted."""
        if not (self.bulk_fields or self.thermal_active or (self.surface_fields and not self.is_1d)):
            self.body.append("    conservation = None")
            return False
        self.body.append("    conservation = {}")

        for field in self.bulk_fields:
            name = field.name
            measure = self._measure(list(field.domains))
            weight = "w" if self.weight_kind != "none" else None
            self.body.append(
                f"    conservation[{_quote(f'bulk_{name}_inventory')}] = "
                f"{self._integral(f'ctx.functions[{_quote(name)}]', measure, weight=weight)}"
            )

            reaction_terms: list[str] = []
            for law_index, rate_law in enumerate(self.spec.rate_laws):
                if rate_law.kind == "bulk_source" and rate_law.target_field == name:
                    if self._zero_law(rate_law):
                        continue
                    expression = self._emit(
                        rate_law.expr,
                        _EmitContext(path=f"rate_laws[{law_index}].expr"),
                    )
                    law_measure = self._source_measure(rate_law, field.domains)
                    reaction_terms.append(
                        self._integral(
                            self._scaled_source(rate_law, expression),
                            law_measure,
                            weight=weight,
                        )
                    )
            if reaction_terms:
                self.body.append(
                    f"    conservation[{_quote(f'bulk_{name}_reaction')}] = "
                    + " + ".join(reaction_terms)
                )

            for law_index, rate_law in enumerate(self.spec.rate_laws):
                if rate_law.kind != "boundary_flux" or rate_law.target_field != name:
                    continue
                if self._zero_law(rate_law):
                    continue
                interface = self.interface_by_name.get(rate_law.domain_or_interface)
                side = rate_law.side
                if interface is not None:
                    side = self._interface_side(interface, name, rate_law.side)
                expression = self._emit(
                    rate_law.expr,
                    _EmitContext(
                        path=f"rate_laws[{law_index}].expr",
                        side=side if interface is not None else None,
                    ),
                )
                measure_expression = self._term_measure(rate_law.domain_or_interface)
                self.body.append(
                    f"    conservation[{_quote(f'bulk_{name}_flux_{law_index}')}] = "
                    f"{self._integral(self._scaled_source(rate_law, expression), measure_expression, weight=weight)}"
                )

            # Natural (Neumann/nonlinear_flux/robin) BCSpec fluxes are part of
            # the same outward-flux bookkeeping as declared boundary_flux laws,
            # and an essential (Dirichlet) boundary contributes its *physical*
            # outward diffusive flux - not the residual row, which would also
            # contain transient storage and volumetric source terms.
            self._append_bc_flux_conservation(
                "conservation", name, f"bulk_{name}_flux", weight
            )
            self._append_dirichlet_flux_conservation(
                name, f"bulk_{name}_flux", weight
            )

        if self.thermal_active:
            measure = self._measure(list(self.spec.thermal.domains))
            weight = "w" if self.weight_kind != "none" else None
            density = self._emit(self.spec.thermal.rho, _EmitContext(path="thermal.rho"))
            heat_capacity = self._emit(self.spec.thermal.cp, _EmitContext(path="thermal.cp"))
            self.body.append(
                f"    conservation[{_quote('thermal_inventory')}] = "
                f"{self._integral(f'({density}) * ({heat_capacity}) * ctx.functions[\"T\"]', measure, weight=weight)}"
            )
            self._append_bc_flux_conservation(
                "conservation", "T", "thermal_flux", weight
            )
            self._append_dirichlet_flux_conservation("T", "thermal_flux", weight)

        if self.is_1d:
            return True

        for field in self.surface_fields:
            name = field.name
            interface = self.interface_by_name.get(field.interface)
            measure = self._term_measure(field.interface)
            weight = "w" if self.weight_kind != "none" else None
            gamma = self._gamma_max(field) if field.representation == "coverage" else None
            integrand = f"ctx.functions[{_quote(name)}]"
            if gamma is not None:
                integrand = f"({gamma}) * {integrand}"
            self.body.append(
                f"    conservation[{_quote(f'surface_{name}_inventory')}] = "
                f"{self._integral(integrand, measure, weight=weight)}"
            )
            sources: list[str] = []
            for law_index, rate_law in enumerate(self.spec.rate_laws):
                if (
                    rate_law.kind == "surface_source"
                    and rate_law.target_field == name
                    and rate_law.domain_or_interface == field.interface
                ):
                    if self._zero_law(rate_law):
                        continue
                    default_side = (
                        self._default_interface_side(interface) if interface is not None else None
                    )
                    expression = self._emit(
                        rate_law.expr,
                        _EmitContext(path=f"rate_laws[{law_index}].expr", side=default_side),
                    )
                    term = self._scaled_source(rate_law, expression)
                    sources.append(f"({gamma}) * ({term})" if gamma is not None else term)
            if sources:
                total = " + ".join(sources)
                self.body.append(
                    f"    conservation[{_quote(f'surface_{name}_reaction')}] = "
                    f"{self._integral(total, measure, weight=weight)}"
                )
            for law_index, rate_law, side in self._coupled_flux_laws(field):
                if self._zero_law(rate_law):
                    continue
                expression = self._emit(
                    rate_law.expr,
                    _EmitContext(path=f"rate_laws[{law_index}].expr", side=side),
                )
                self.body.append(
                    f"    conservation[{_quote(f'surface_{name}_flux_{law_index}')}] = "
                    f"{self._integral(f'-({self._scaled_source(rate_law, expression)})', measure, weight=weight)}"
                )
        return True

    # ------------------------------------------------------------------
    # Module assembly
    # ------------------------------------------------------------------

    def _helper_source(self) -> list[str]:
        lines: list[str] = [
            "def _min(a, b):",
            "    return ufl.conditional(ufl.lt(a, b), a, b)",
            "",
            "",
            "def _max(a, b):",
            "    return ufl.conditional(ufl.gt(a, b), a, b)",
            "",
            "",
        ]
        if self.weight_kind != "none":
            lines.extend(
                [
                    "def _weight(ctx):",
                    "    if ctx.coordinate_system == 'axisymmetric':",
                    "        return 2 * ufl.pi * ufl.SpatialCoordinate(ctx.mesh)[0]",
                    "    return ctx.area_scale",
                    "",
                    "",
                    "def _surface_weight(ctx, region):",
                    "    if ctx.coordinate_system == 'axisymmetric':",
                    "        mesh = ctx.submeshes[region]",
                    "        return 2 * ufl.pi * ufl.SpatialCoordinate(mesh)[0]",
                    "    return ctx.area_scale",
                    "",
                    "",
                ]
            )
        lines.extend(
            [
                "def _domain_measure(ctx, *domains):",
                "    measure = None",
                "    for domain in domains:",
                "        tag = ctx.cell_tag_ids.get(domain) if ctx.cell_tag_ids else None",
                "        if tag is None:",
                "            raise KeyError(",
                "                f'cell tag for subdomain {domain!r} is not bound in this FormContext'",
                "            )",
                "        part = ctx.dx_parent(tag)",
                "        measure = part if measure is None else measure + part",
                "    return measure if measure is not None else ctx.dx_parent",
                "",
                "",
                "def _facet_measure(ctx, region):",
                "    tag = ctx.facet_tag_ids.get(region) if ctx.facet_tag_ids else None",
                "    if tag is None:",
                "        raise KeyError(",
                "            f'facet tag for region {region!r} is not bound in this FormContext'",
                "        )",
                "    return ctx.ds_parent(tag)",
                "",
                "",
            ]
        )
        if self.uses_submesh_param:
            lines.extend(
                [
                    "def _submesh_param(ctx, region, name):",
                    "    key = (region, name)",
                    "    constant = ctx.submesh_params.get(key)",
                    "    if constant is not None:",
                    "        return constant",
                    "    parent = ctx.params[name]",
                    "    value = getattr(parent, 'value', parent)",
                    "    constant = dolfinx.fem.Constant(ctx.submeshes[region], float(value))",
                    "    cpp = getattr(parent, '_cpp_object', None)",
                    "    if cpp is not None:",
                    "        try:",
                    "            constant._cpp_object = cpp",
                    "        except AttributeError:",
                    "            pass",
                    "    ctx.submesh_params[key] = constant",
                    "    return constant",
                    "",
                    "",
                ]
            )
        if self.uses_param_value or (self.is_1d and self.surface_fields):
            lines.extend(
                [
                    "def _param_value(ctx, name):",
                    "    value = ctx.params[name]",
                    "    return float(getattr(value, 'value', value))",
                    "",
                    "",
                ]
            )
        if self.uses_dirichlet:
            lines.extend(
                [
                    "def _make_dirichlet(ctx, field, region, value):",
                    "    space = ctx.spaces[field]",
                    "    if space.mesh is not ctx.mesh:",
                    "        # Submesh-restricted spaces cannot be located from the parent",
                    "        # facet tags; the adapter adds those BCs itself.",
                    "        return None",
                    "    tag = ctx.facet_tag_ids.get(region) if ctx.facet_tag_ids else None",
                    "    if tag is None or ctx.facet_tags is None:",
                    "        raise ValueError(",
                    "            f'Dirichlet BC region {region!r} is not bound to a facet tag '",
                    "            'in this FormContext'",
                    "        )",
                    "    facets = ctx.facet_tags.indices[ctx.facet_tags.values == tag]",
                    "    if facets.size == 0:",
                    "        raise ValueError(",
                    "            f'Dirichlet BC region {region!r} matches zero facets; the '",
                    "            'declared predicate selects no boundary of this mesh'",
                    "        )",
                    "    fdim = ctx.mesh.topology.dim - 1",
                    "    dofs = dolfinx.fem.locate_dofs_topological(space, fdim, facets)",
                    "    if isinstance(value, int):",
                    "        value = float(value)",
                    "    if isinstance(value, (float, complex)):",
                    "        return dolfinx.fem.dirichletbc(value, dofs, space)",
                    "    if isinstance(value, dolfinx.fem.Constant):",
                    "        # A parameter reference stays live through the Constant itself.",
                    "        return dolfinx.fem.dirichletbc(value, dofs, space)",
                    "    function = dolfinx.fem.Function(space)",
                    "    points = space.element.interpolation_points",
                    "    if callable(points):",
                    "        points = points()",
                    "    expression = dolfinx.fem.Expression(value, points)",
                    "    function.interpolate(expression)",
                    "    ctx.dirichlet_updates.append((function, expression))",
                    "    return dolfinx.fem.dirichletbc(function, dofs)",
                    "",
                    "",
                ]
            )
        return lines

    def _return_source(
        self,
        blocks: list[tuple[str, str]],
        scalar_blocks: list[str],
        has_conservation: bool,
    ) -> list[str]:
        unknowns = [f"ctx.functions[{_quote(name)}]" for name in self.bulk_names]
        if self.thermal_active:
            unknowns.append('ctx.functions["T"]')
        if not self.is_1d:
            unknowns.extend(f"ctx.functions[{_quote(field.name)}]" for field in self.surface_fields)

        lines = ["    return FormBundle(", "        unknowns=["]
        lines.extend(f"            {unknown}," for unknown in unknowns)
        lines.append("        ],")
        lines.append("        residual_blocks=[")
        for name, variable in blocks:
            lines.append(
                f"            ResidualBlock(unknown_name={_quote(name)}, terms={variable}),"
            )
        lines.append("        ],")
        lines.append("        bcs=bcs,")
        lines.append("        entity_maps=list(ctx.entity_maps),")
        if scalar_blocks:
            lines.append("        scalar_ode_blocks=[")
            for block in scalar_blocks:
                lines.append(block + ",")
            lines.append("        ],")
        else:
            lines.append("        scalar_ode_blocks=[],")
        lines.append("        observables=observables,")
        lines.append(
            "        conservation_terms=conservation," if has_conservation else "        conservation_terms=None,"
        )
        lines.append("        custom_unverified=False,")
        dirichlet = self._conservation_has_dirichlet_bc()
        if dirichlet:
            entries = ", ".join(f"{_quote(name)}: True" for name in dirichlet)
            lines.append(
                '        diagnostics={"conservation_has_dirichlet_bc": {'
                + entries
                + "}},"
            )
        else:
            lines.append('        diagnostics={"conservation_has_dirichlet_bc": {}},')
        lines.append("    )")
        return lines

    def generate(self) -> str:
        self.body.append("    bcs = []")
        if self.weight_kind != "none":
            self.body.append("    w = _weight(ctx)")
        blocks: list[tuple[str, str]] = []
        for index, field in enumerate(self.bulk_fields):
            blocks.append((field.name, self._bulk_terms(index, field)))
        if self.thermal_active:
            blocks.append(("T", self._thermal_terms()))

        scalar_blocks: list[str] = []
        if self.is_1d:
            scalar_blocks = self._scalar_blocks()
        else:
            for index, field in enumerate(self.surface_fields):
                blocks.append((field.name, self._surface_terms(index, field)))

        self._observables()
        has_conservation = self._conservation()

        protocol_names = ["FormBundle", "FormContext"]
        if blocks:
            protocol_names.append("ResidualBlock")
        if scalar_blocks:
            protocol_names.append("ScalarODEBlock")

        header = [
            f'"""Weak forms for project {self.spec.name!r}.',
            "",
            "Generated deterministically by physim_mcp.symbolic.ufl_codegen; do not",
            "edit by hand unless this module is registered as a weak_form_override.",
            "",
            f"Spec hash: {hash_canonical(self.spec)}",
            f"Accepted reductions: {', '.join(self.reductions) or '<none>'}",
            '"""',
            "",
            "from __future__ import annotations",
            "",
            "import ufl",
        ]
        if self.uses_dirichlet or self.uses_submesh_param:
            header.append("import dolfinx.fem")
        header.extend(
            [
                "",
                f"from physim_mcp.solver.protocol import {', '.join(protocol_names)}",
                "",
                "",
            ]
        )

        source = "\n".join(
            header
            + self._helper_source()
            + ["def build_forms(ctx: FormContext) -> FormBundle:"]
            + self.body
            + [""]
            + self._return_source(blocks, scalar_blocks, has_conservation)
        )
        return source.rstrip() + "\n"


def generate_weak_form_source(
    spec: ProjectSpec,
    accepted_reductions: list[str] | None = None,
) -> tuple[str, str]:
    """Return ``(python_source, weak_form_hash)`` for ``spec``.

    The hash is the SHA-256 digest of the exact generated source, so identical
    specs (and reduction sets) always produce identical hashes, and any change
    to the emitted forms changes it.  ``accepted_reductions`` supplements (and
    never removes) :attr:`ProjectSpec.accepted_reductions`.
    """
    source = _WeakFormGenerator(spec, accepted_reductions).generate()
    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    return source, digest


def load_weak_form_module(path: Path) -> Callable[[FormContext], FormBundle]:
    """Import a generated/overridden ``weak_form.py`` and return ``build_forms``."""
    path = Path(path)
    if not path.is_file():
        raise FileNotFoundError(f"weak-form module does not exist: {path}")
    module_name = "physim_weak_form_" + hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()[:16]
    spec = importlib.util.spec_from_file_location(module_name, path)
    if spec is None or spec.loader is None:  # pragma: no cover - defensive
        raise ImportError(f"cannot load weak-form module from {path}")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    builder = getattr(module, "build_forms", None)
    if not callable(builder):
        raise ValueError(f"{path} does not define a callable build_forms(ctx)")
    return builder  # type: ignore[no-any-return]
