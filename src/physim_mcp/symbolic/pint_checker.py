"""Structural and Pint-based dimensional validation for :class:`ProjectSpec`.

The checker is deliberately *non-fatal*: it never raises for a user-authored
spec.  Instead it returns a list of :class:`ValidationIssue` values (errors,
warnings and informational notes) plus a canonical SI view of every declared
parameter.  That makes ``spec_validate`` safe to call from the MCP server on
partially filled drafts.

Two layers cooperate:

* **Structural checks** verify that every reference in the declarative spec
  (subdomains, interfaces, boundaries, fields, rate laws and BCs) points at a
  declared object, and that interface ``species_sides`` agree with both the
  bulk-field domains and every :class:`TraceExpr` in the model.
* **Dimensional checks** recursively infer a :class:`pint.Unit` for each
  :class:`Expr` AST node.  Numeric literals are intentionally *polymorphic*:
  a bare number inherits the units of its context (so ``diffusivity=1e-9`` is
  read as ``1e-9 m^2/s``), while unit-bearing symbols drive the analysis.  This
  keeps unit checking useful without forcing callers to write units on every
  literal.

Offset temperature scales (``degC``/``degF``/``celsius``/``fahrenheit``) are
rejected whenever they appear in a temperature expression, because absolute
temperatures in Arrhenius, exponential or other nonlinear terms must be in
kelvin.  The error messages always name ``kelvin``/``absolute`` so callers can
recover automatically.
"""

from __future__ import annotations

import math
from functools import lru_cache
from typing import Iterator

import pint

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
    walk_expr,
)
from physim_mcp.schemas.spec import (
    BulkFieldSpec,
    InterfaceSideSpec,
    ProjectSpec,
    RateLawSpec,
    SurfaceFieldSpec,
    ValidationIssue,
)

__all__ = [
    "OFFSET_TEMPERATURE_UNITS",
    "PINT",
    "PintChecker",
    "collect_si_parameters",
    "parameter_value_to_si",
    "validate_spec",
]

#: Parameter names that override the operating-point temperature when present.
TEMPERATURE_PARAMETER_NAMES: tuple[str, ...] = ("T_operating", "T0", "temperature")

#: One shared registry keeps parsing fast and unit objects comparable.
PINT = pint.UnitRegistry()

#: Offset temperature scales that are never valid as *absolute* temperatures.
OFFSET_TEMPERATURE_UNITS: tuple[str, ...] = ("degC", "degF", "celsius", "fahrenheit")

_TRANSCENDENTAL = frozenset({"exp", "log", "sin", "cos", "tan", "sinh", "cosh", "tanh"})
_DIMENSIONLESS = PINT.Unit("1")

_EXPECTED_DIFFUSIVITY = "m^2/s"
_EXPECTED_SUBSTANCE_PER_VOLUME_TIME = "mol/(m^3*s)"
_EXPECTED_SUBSTANCE_PER_AREA_TIME = "mol/(m^2*s)"
_EXPECTED_SURFACE_COVERAGE_RATE = "1/s"
_EXPECTED_HEAT_FLUX = "W/m^2"
_EXPECTED_HEAT_SOURCE = "W/m^3"
_EXPECTED_SURFACE_CONCENTRATION = "mol/m^2"
_EXPECTED_MASS_TRANSFER = "m/s"
_EXPECTED_HEAT_TRANSFER = "W/(m^2*K)"


# ---------------------------------------------------------------------------
# Unit helpers
# ---------------------------------------------------------------------------


@lru_cache(maxsize=512)
def _parse_unit(text: str) -> pint.Unit:
    """Parse (and cache) a unit string; raises Pint's own exceptions."""
    return PINT.Unit(str(text).strip() or "1")


def _unit_text(unit: pint.Unit) -> str:
    """Stable human-readable unit rendering used in issue messages."""
    return str(unit)


def _unit_is_offset(unit: pint.Unit | None) -> bool:
    """True for absolute-but-offset temperature scales (``degC``/``degF``)."""
    if unit is None:
        return False
    text = str(unit).strip().lower().replace("°", "")
    if text.startswith("delta_"):
        return False
    return any(token in text for token in ("degc", "degf", "celsius", "fahrenheit"))


def _compatible(left: pint.Unit, right: pint.Unit) -> bool:
    """Dimensional compatibility (offset scales compare as ``[temperature]``)."""
    try:
        return bool(left.is_compatible_with(right))
    except Exception:  # pragma: no cover - defensive for exotic units
        return False


def _si_value(value: float, unit_text: str) -> float:
    """Convert a scalar to canonical SI base units; fall back to the raw value."""
    try:
        quantity = PINT.Quantity(float(value), str(unit_text))
        return float(quantity.to_base_units().magnitude)
    except Exception:
        return float(value)


def _constant_value(expr: Expr) -> float | None:
    """Evaluate a symbol-free expression tree, or return ``None``."""
    try:
        if isinstance(expr, ConstExpr):
            return float(expr.value)
        if isinstance(expr, AddExpr):
            values = [_constant_value(arg) for arg in expr.args]
            if any(value is None for value in values):
                return None
            return float(sum(values))  # type: ignore[arg-type]
        if isinstance(expr, MulExpr):
            values = [_constant_value(arg) for arg in expr.args]
            if any(value is None for value in values):
                return None
            product = 1.0
            for value in values:
                product *= value  # type: ignore[operator]
            return float(product)
        if isinstance(expr, PowExpr):
            base = _constant_value(expr.base)
            exponent = _constant_value(expr.exponent)
            if base is None or exponent is None:
                return None
            result = base**exponent
            return float(result.real) if isinstance(result, complex) else float(result)
        if isinstance(expr, CallExpr):
            values = [_constant_value(arg) for arg in expr.args]
            if any(value is None for value in values):
                return None
            numeric = values  # type: ignore[assignment]
            if expr.func == "min":
                return float(min(numeric))
            if expr.func == "max":
                return float(max(numeric))
            functions = {
                "exp": math.exp,
                "log": math.log,
                "sqrt": math.sqrt,
                "sin": math.sin,
                "cos": math.cos,
                "tan": math.tan,
                "sinh": math.sinh,
                "cosh": math.cosh,
                "tanh": math.tanh,
                "abs": abs,
            }
            return float(functions[expr.func](numeric[0]))
    except (ArithmeticError, TypeError, ValueError):
        return None
    return None


def _is_negative_power(expr: Expr) -> bool:
    """True when ``expr`` is ``base ** c`` with a constant negative ``c``."""
    if not isinstance(expr, PowExpr):
        return False
    exponent = _constant_value(expr.exponent)
    return exponent is not None and exponent < 0.0


def _is_temperature_unit(unit: pint.Unit | None) -> bool:
    if unit is None:
        return False
    try:
        return bool(unit.is_compatible_with(PINT.Unit("K"))) and not unit.dimensionless
    except Exception:  # pragma: no cover - defensive
        return False


# ---------------------------------------------------------------------------
# Checker
# ---------------------------------------------------------------------------


class PintChecker:
    """Walk a :class:`ProjectSpec` and report structural/unit problems."""

    def __init__(self, spec: ProjectSpec) -> None:
        self.spec = spec
        self.issues: list[ValidationIssue] = []

        self._subdomains: set[str] = {subdomain.name for subdomain in spec.subdomains}
        self._boundaries: set[str] = {boundary.name for boundary in spec.boundaries}
        self._interfaces: dict[str, InterfaceSideSpec] = {interface.name: interface for interface in spec.interfaces}
        self._bulk: dict[str, BulkFieldSpec] = {field.name: field for field in spec.bulk_fields}
        self._surface: dict[str, SurfaceFieldSpec] = {field.name: field for field in spec.surface_fields}

        self._offset_symbols: set[str] = set()
        self._offset_unit_text: dict[str, str] = {}
        self._symbol_units: dict[str, pint.Unit | None] = self._build_symbol_units()
        # Unit-parsing issues are discovered while building the symbol table; keep
        # them separate so repeated ``check()`` calls stay idempotent.
        self._base_issues: list[ValidationIssue] = list(self.issues)

    # -- issue helpers ---------------------------------------------------------

    def _add(
        self,
        severity: str,
        code: str,
        message: str,
        *,
        path: str | None = None,
        field: str | None = None,
        suggestion: str | None = None,
    ) -> None:
        self.issues.append(
            ValidationIssue(
                severity=severity,  # type: ignore[arg-type]
                code=code,
                message=message,
                path=path,
                field=field,
                suggestion=suggestion,
            )
        )

    def _error(self, code: str, message: str, **kwargs) -> None:
        self._add("error", code, message, **kwargs)

    def _warning(self, code: str, message: str, **kwargs) -> None:
        self._add("warning", code, message, **kwargs)

    # -- symbol table ----------------------------------------------------------

    def _parse_unit_or_issue(self, text: str, label: str, path: str) -> pint.Unit | None:
        try:
            return _parse_unit(text)
        except Exception as exc:
            self._error("invalid_unit", f"{label} has an invalid unit {text!r}: {exc}", path=path)
            return None

    def _build_symbol_units(self) -> dict[str, pint.Unit | None]:
        units: dict[str, pint.Unit | None] = {}

        for parameter in self.spec.parameters:
            unit = self._parse_unit_or_issue(
                parameter.unit, f"parameter '{parameter.name}'", f"parameters.{parameter.name}.unit"
            )
            units[parameter.name] = unit
            if _unit_is_offset(unit):
                self._offset_symbols.add(parameter.name)
                self._offset_unit_text[parameter.name] = _unit_text(unit)  # type: ignore[arg-type]

        for surface_field in self.spec.surface_fields:
            gamma_max = surface_field.gamma_max
            if gamma_max is None:
                continue
            unit = self._parse_unit_or_issue(
                gamma_max.unit,
                f"gamma_max of surface field '{surface_field.name}'",
                f"surface_fields.{surface_field.name}.gamma_max.unit",
            )
            units.setdefault(gamma_max.name, unit)
            if _unit_is_offset(unit):
                self._offset_symbols.add(gamma_max.name)
                self._offset_unit_text[gamma_max.name] = _unit_text(unit)  # type: ignore[arg-type]

        for bulk_field in self.spec.bulk_fields:
            units.setdefault(
                bulk_field.name,
                self._parse_unit_or_issue(
                    bulk_field.unit, f"bulk field '{bulk_field.name}'", f"bulk_fields.{bulk_field.name}.unit"
                ),
            )

        for surface_field in self.spec.surface_fields:
            units.setdefault(
                surface_field.name,
                self._parse_unit_or_issue(
                    surface_field.unit,
                    f"surface field '{surface_field.name}'",
                    f"surface_fields.{surface_field.name}.unit",
                ),
            )

        thermal = self.spec.thermal
        if thermal.enabled:
            units.setdefault("rho", self._parse_unit_or_issue(thermal.rho_unit, "thermal.rho", "thermal.rho_unit"))
            units.setdefault("cp", self._parse_unit_or_issue(thermal.cp_unit, "thermal.cp", "thermal.cp_unit"))
            units.setdefault("k", self._parse_unit_or_issue(thermal.k_unit, "thermal.k", "thermal.k_unit"))
            units.setdefault("q_ext", _parse_unit(_EXPECTED_HEAT_SOURCE))
            temperature_unit = self._parse_unit_or_issue(thermal.unit, "thermal.unit", "thermal.unit")
            units.setdefault("T", temperature_unit)
            if _unit_is_offset(temperature_unit):
                self._offset_symbols.add("T")
                self._offset_unit_text["T"] = _unit_text(temperature_unit)  # type: ignore[arg-type]

        # Implicit coordinates, time and constants.  Parameters and fields win.
        units.setdefault("T", _parse_unit("K"))
        units.setdefault("t", _parse_unit("s"))
        for axis in ("x", "y", "z", "r"):
            units.setdefault(axis, _parse_unit("m"))
        units.setdefault("pi", _DIMENSIONLESS)
        units.setdefault("e", _DIMENSIONLESS)
        return units

    # -- public entry point ----------------------------------------------------

    def check(self) -> tuple[bool, list[ValidationIssue], dict[str, float]]:
        """Return ``(valid, issues, si_params)`` for the configured spec."""
        self.issues = list(self._base_issues)
        self._check_completeness()
        self._check_declared_units()
        self._check_structure()
        self._check_bulk_fields()
        self._check_surface_fields()
        self._check_thermal()
        self._check_rate_laws()
        self._check_bcs()
        self._check_observables()
        self._check_offset_temperature_usage()

        si_params = self._build_si_params()
        valid = not any(issue.severity == "error" for issue in self.issues)
        return valid, self.issues, si_params

    # -- structural completeness -----------------------------------------------

    def _check_completeness(self) -> None:
        """Reject an empty or structurally incomplete spec before analysis.

        ``spec_validate`` is the first tool a caller runs; returning ``valid``
        for a spec with no subdomain, no governable field or no characteristic
        length would let an unusable draft through to symbolic analysis (where
        the failure would be far less actionable).
        """
        if not self.spec.subdomains:
            self._error(
                "missing_subdomains",
                "the spec declares no subdomains; at least one volumetric region is "
                "required before symbolic analysis or meshing",
                path="subdomains",
                suggestion="Declare the modelled regions in spec.subdomains (with a "
                "predicate or physical_tag for the mesher).",
            )
        if (
            not self.spec.bulk_fields
            and not self.spec.thermal.enabled
            and not self.spec.surface_fields
        ):
            self._error(
                "missing_fields",
                "the spec declares no solvable governing field; add a bulk field, a "
                "surface field, or enable thermal transport",
                path="bulk_fields",
                suggestion="Declare at least one bulk_fields entry (or enable thermal "
                "and/or add a surface field).",
            )
        if self.spec.characteristic_scales.characteristic_length() is None:
            self._error(
                "missing_characteristic_length",
                "the spec declares no positive characteristic length scale; pre-CAD "
                "symbolic analysis needs at least one of L_x/L_y/L_z/thickness/"
                "length/width/radius",
                path="characteristic_scales",
                suggestion="Set characteristic_scales.L_x (or the geometry length that "
                "applies) so dimensionless numbers and timescales are well defined.",
            )

    # -- declared units --------------------------------------------------------

    def _check_declared_units(self) -> None:
        scale_unit = self._try_unit(self.spec.characteristic_scales.units)
        if scale_unit is None:
            self._error(
                "invalid_unit",
                f"characteristic_scales.units has an invalid unit "
                f"{self.spec.characteristic_scales.units!r}",
                path="characteristic_scales.units",
            )
        elif not _compatible(scale_unit, _parse_unit("m")):
            self._error(
                "unit_mismatch",
                f"characteristic_scales.units must be a length unit, got "
                f"'{_unit_text(scale_unit)}'",
                path="characteristic_scales.units",
            )
        for name, unit_text in self.spec.operating_point.units.items():
            if unit_text and self._try_unit(unit_text) is None:
                self._error(
                    "invalid_unit",
                    f"operating_point.units['{name}'] has an invalid unit {unit_text!r}",
                    path=f"operating_point.units.{name}",
                )
        for bulk_field in self.spec.bulk_fields:
            unit = self._try_unit(bulk_field.unit)
            if _unit_is_offset(unit):
                self._error(
                    "temperature_unit",
                    f"bulk field '{bulk_field.name}' is declared in offset temperature unit "
                    f"'{_unit_text(unit)}'; use absolute temperature in kelvin (K)",
                    field=bulk_field.name,
                    path=f"bulk_fields.{bulk_field.name}.unit",
                )
        for surface_field in self.spec.surface_fields:
            unit = self._try_unit(surface_field.unit)
            if _unit_is_offset(unit):
                self._error(
                    "temperature_unit",
                    f"surface field '{surface_field.name}' is declared in offset temperature unit "
                    f"'{_unit_text(unit)}'; use absolute temperature in kelvin (K)",
                    field=surface_field.name,
                    path=f"surface_fields.{surface_field.name}.unit",
                )
        if self.spec.thermal.enabled:
            unit = self._try_unit(self.spec.thermal.unit)
            if _unit_is_offset(unit):
                self._error(
                    "temperature_unit",
                    f"thermal model temperature unit '{_unit_text(unit)}' is an offset scale; "
                    "use absolute temperature in kelvin (K)",
                    field="T",
                    path="thermal.unit",
                )

    @staticmethod
    def _try_unit(text: str) -> pint.Unit | None:
        try:
            return _parse_unit(text)
        except Exception:  # invalid units are reported while building the symbol table
            return None

    def _field_unit(self, name: str) -> pint.Unit | None:
        """Declared unit of a bulk/surface field (independent of parameter shadowing)."""
        if name in self._bulk:
            return self._try_unit(self._bulk[name].unit)
        if name in self._surface:
            return self._try_unit(self._surface[name].unit)
        if name in ("T", "temperature"):
            if self.spec.thermal.enabled:
                return self._try_unit(self.spec.thermal.unit)
            return _parse_unit("K")
        return None

    # -- structural checks -----------------------------------------------------

    def _check_structure(self) -> None:
        for index, bulk_field in enumerate(self.spec.bulk_fields):
            path = f"bulk_fields[{index}].domains"
            if not bulk_field.domains:
                self._warning(
                    "empty_domains",
                    f"bulk field '{bulk_field.name}' declares no domains",
                    field=bulk_field.name,
                    path=path,
                )
            for domain in bulk_field.domains:
                if domain not in self._subdomains:
                    self._error(
                        "unknown_subdomain",
                        f"bulk field '{bulk_field.name}' is declared on unknown subdomain '{domain}'",
                        field=bulk_field.name,
                        path=path,
                    )

        for index, surface_field in enumerate(self.spec.surface_fields):
            region = surface_field.interface
            if region not in self._interfaces and region not in self._boundaries:
                self._error(
                    "unknown_interface",
                    f"surface field '{surface_field.name}' references unknown interface/boundary '{region}'",
                    field=surface_field.name,
                    path=f"surface_fields[{index}].interface",
                )

        for index, interface in enumerate(self.spec.interfaces):
            path = f"interfaces[{index}]"
            for attribute in ("plus_domain", "minus_domain"):
                domain = getattr(interface, attribute)
                if domain not in self._subdomains:
                    self._error(
                        "interface_domain",
                        f"interface '{interface.name}' declares {attribute} '{domain}' which is not a subdomain",
                        field=interface.name,
                        path=f"{path}.{attribute}",
                    )
            for species, side in interface.species_sides.items():
                if species not in self._bulk:
                    self._error(
                        "interface_species",
                        f"interface '{interface.name}' references undeclared bulk species '{species}'",
                        field=interface.name,
                        path=f"{path}.species_sides.{species}",
                    )
                    continue
                field = self._bulk[species]
                if not field.domains:
                    continue
                required = {
                    "plus": [interface.plus_domain],
                    "minus": [interface.minus_domain],
                    "both": [interface.plus_domain, interface.minus_domain],
                }[side]
                missing = [domain for domain in required if domain not in field.domains]
                if missing:
                    self._error(
                        "interface_species",
                        f"interface '{interface.name}' declares '{species}' on the {side} side, but "
                        f"field '{species}' is only declared on {sorted(field.domains)}",
                        field=species,
                        path=f"{path}.species_sides.{species}",
                    )

    # -- expression traversal --------------------------------------------------

    def _iter_expressions(self) -> Iterator[tuple[Expr, str]]:
        for index, bulk_field in enumerate(self.spec.bulk_fields):
            yield bulk_field.diffusivity, f"bulk_fields[{index}].diffusivity"
            yield bulk_field.initial_value, f"bulk_fields[{index}].initial_value"
        for index, surface_field in enumerate(self.spec.surface_fields):
            yield surface_field.surface_diffusivity, f"surface_fields[{index}].surface_diffusivity"
            yield surface_field.initial_value, f"surface_fields[{index}].initial_value"
        thermal = self.spec.thermal
        yield thermal.rho, "thermal.rho"
        yield thermal.cp, "thermal.cp"
        yield thermal.k, "thermal.k"
        yield thermal.q_ext, "thermal.q_ext"
        yield thermal.initial_value, "thermal.initial_value"
        for index, rate_law in enumerate(self.spec.rate_laws):
            yield rate_law.expr, f"rate_laws[{index}].expr"
        for index, bc in enumerate(self.spec.bcs):
            yield bc.expr, f"bcs[{index}].expr"
            if bc.htc is not None:
                yield bc.htc, f"bcs[{index}].htc"
            if bc.ambient is not None:
                yield bc.ambient, f"bcs[{index}].ambient"
        for index, observable in enumerate(self.spec.observables):
            if observable.expr is not None:
                yield observable.expr, f"observables[{index}].expr"

    def _infer(
        self,
        expr: Expr,
        *,
        path: str,
        interface: InterfaceSideSpec | None = None,
        severity: str = "error",
    ) -> pint.Unit | None:
        """Recursively infer the unit of ``expr`` (``None`` = polymorphic literal)."""
        if isinstance(expr, ConstExpr):
            return None

        if isinstance(expr, SymbolExpr):
            if expr.name not in self._symbol_units:
                self._add(
                    severity,
                    "unknown_symbol",
                    f"unknown symbol '{expr.name}' referenced at {path}",
                    path=path,
                )
                return None
            return self._symbol_units[expr.name]

        if isinstance(expr, TraceExpr):
            return self._check_trace(expr, interface=interface, path=path, severity=severity)

        if isinstance(expr, AddExpr):
            units = [
                self._infer(arg, path=f"{path}.add[{index}]", interface=interface, severity=severity)
                for index, arg in enumerate(expr.args)
            ]
            return self._combine_units(units, "addition", path=path, severity=severity)

        if isinstance(expr, MulExpr):
            product: pint.Unit | None = None
            for index, arg in enumerate(expr.args):
                unit = self._infer(arg, path=f"{path}.mul[{index}]", interface=interface, severity=severity)
                if unit is None:
                    continue
                if product is None:
                    product = unit
                    continue
                try:
                    product = product * unit
                except Exception as exc:  # pragma: no cover - exotic unit algebra
                    self._add(
                        severity,
                        "unit_mismatch",
                        f"cannot combine units in product at {path}: {exc}",
                        path=path,
                    )
                    return None
            return product

        if isinstance(expr, PowExpr):
            base_unit = self._infer(expr.base, path=f"{path}.base", interface=interface, severity=severity)
            exponent_unit = self._infer(
                expr.exponent, path=f"{path}.exponent", interface=interface, severity=severity
            )
            if exponent_unit is not None and not exponent_unit.dimensionless:
                self._add(
                    severity,
                    "dimensionless_required",
                    f"exponent of power at {path} must be dimensionless, got '{_unit_text(exponent_unit)}'",
                    path=path,
                )
                return None
            exponent = _constant_value(expr.exponent)
            if exponent is None:
                if base_unit is not None and not base_unit.dimensionless:
                    self._add(
                        severity,
                        "dimensionless_required",
                        f"power at {path} has a non-constant exponent, so its base must be "
                        f"dimensionless (got '{_unit_text(base_unit)}')",
                        path=path,
                    )
                    return None
                return _DIMENSIONLESS if base_unit is not None else None
            if base_unit is None:
                return None
            try:
                return base_unit**exponent
            except Exception as exc:  # pragma: no cover - exotic unit algebra
                self._add(
                    severity,
                    "unit_mismatch",
                    f"cannot raise unit '{_unit_text(base_unit)}' to power {exponent} at {path}: {exc}",
                    path=path,
                )
                return None

        if isinstance(expr, CallExpr):
            func = expr.func
            if func in _TRANSCENDENTAL:
                argument_unit = self._infer(
                    expr.args[0], path=f"{path}.{func}", interface=interface, severity=severity
                )
                if argument_unit is not None and not argument_unit.dimensionless:
                    self._add(
                        severity,
                        "dimensionless_required",
                        f"argument of {func}() at {path} must be dimensionless, got "
                        f"'{_unit_text(argument_unit)}'",
                        path=path,
                    )
                    return None
                return _DIMENSIONLESS
            if func == "sqrt":
                argument_unit = self._infer(
                    expr.args[0], path=f"{path}.sqrt", interface=interface, severity=severity
                )
                if argument_unit is None:
                    return None
                try:
                    return argument_unit**0.5
                except Exception as exc:  # pragma: no cover - exotic unit algebra
                    self._add(
                        severity,
                        "unit_mismatch",
                        f"cannot take the square root of unit '{_unit_text(argument_unit)}' at {path}: {exc}",
                        path=path,
                    )
                    return None
            if func == "abs":
                return self._infer(expr.args[0], path=f"{path}.abs", interface=interface, severity=severity)
            if func in ("min", "max"):
                units = [
                    self._infer(arg, path=f"{path}.{func}[{index}]", interface=interface, severity=severity)
                    for index, arg in enumerate(expr.args)
                ]
                return self._combine_units(units, f"{func}()", path=path, severity=severity)
            self._add(
                severity,
                "unknown_symbol",
                f"unknown function '{func}' referenced at {path}",
                path=path,
            )
            return None

        return None  # pragma: no cover - discriminated union is exhaustive

    def _combine_units(
        self,
        units: list[pint.Unit | None],
        label: str,
        *,
        path: str,
        severity: str,
    ) -> pint.Unit | None:
        concrete = [unit for unit in units if unit is not None]
        if not concrete:
            return None
        first = concrete[0]
        for other in concrete[1:]:
            if not _compatible(first, other):
                self._add(
                    severity,
                    "unit_mismatch",
                    f"incompatible units in {label} at {path}: "
                    f"'{_unit_text(first)}' vs '{_unit_text(other)}'",
                    path=path,
                )
                break
        return first

    def _check_trace(
        self,
        node: TraceExpr,
        *,
        interface: InterfaceSideSpec | None,
        path: str,
        severity: str,
    ) -> pint.Unit | None:
        if node.field not in self._bulk and node.field not in self._surface:
            self._add(
                severity,
                "unknown_field",
                f"trace() at {path} references undeclared field '{node.field}'",
                path=path,
            )
            return None

        side_word = "plus" if node.side == "+" else "minus"
        if interface is not None:
            declared = interface.species_sides.get(node.field)
            if declared is None:
                self._add(
                    severity,
                    "trace_side",
                    f"trace({node.field}, {node.side!r}) at {path} is not declared on interface "
                    f"'{interface.name}'",
                    path=path,
                )
            elif declared not in ("both", side_word):
                self._add(
                    severity,
                    "trace_side",
                    f"trace({node.field}, {node.side!r}) at {path} contradicts interface "
                    f"'{interface.name}' species_sides['{node.field}'] = '{declared}'",
                    path=path,
                )
        else:
            candidates = [
                candidate for candidate in self.spec.interfaces if node.field in candidate.species_sides
            ]
            if not candidates:
                self._add(
                    severity,
                    "trace_side",
                    f"trace({node.field}, {node.side!r}) at {path} requires an interface that declares "
                    f"'{node.field}'",
                    path=path,
                )
            elif not any(candidate.species_sides[node.field] in ("both", side_word) for candidate in candidates):
                self._add(
                    severity,
                    "trace_side",
                    f"trace({node.field}, {node.side!r}) at {path} is not a legal side on any interface "
                    f"declaring '{node.field}'",
                    path=path,
                )
        return self._field_unit(node.field)

    def _check_expr_units(
        self,
        expr: Expr,
        expected: pint.Unit | str | None,
        *,
        path: str,
        label: str,
        code: str,
        interface: InterfaceSideSpec | None = None,
        severity: str = "error",
    ) -> None:
        unit = self._infer(expr, path=path, interface=interface, severity=severity)
        expected_unit = self._coerce_expected(expected)
        if unit is None or expected_unit is None:
            return
        if not _compatible(unit, expected_unit):
            self._add(
                severity,
                code,
                f"{label} must have units of '{_unit_text(expected_unit)}', got '{_unit_text(unit)}' "
                f"({path})",
                path=path,
            )

    @staticmethod
    def _coerce_expected(expected: pint.Unit | str | None) -> pint.Unit | None:
        if expected is None:
            return None
        if isinstance(expected, str):
            try:
                return _parse_unit(expected)
            except Exception:  # pragma: no cover - internal constants are valid
                return None
        return expected

    # -- field checks ----------------------------------------------------------

    def _check_bulk_fields(self) -> None:
        for index, bulk_field in enumerate(self.spec.bulk_fields):
            path = f"bulk_fields[{index}]"
            self._check_expr_units(
                bulk_field.diffusivity,
                _EXPECTED_DIFFUSIVITY,
                path=f"{path}.diffusivity",
                label=f"diffusivity of '{bulk_field.name}'",
                code="field_unit",
            )
            self._check_expr_units(
                bulk_field.initial_value,
                self._field_unit(bulk_field.name),
                path=f"{path}.initial_value",
                label=f"initial value of '{bulk_field.name}'",
                code="field_unit",
            )

    def _surface_is_coupled(self, surface_field: SurfaceFieldSpec) -> bool:
        for rate_law in self.spec.rate_laws:
            if rate_law.kind == "boundary_flux" and rate_law.domain_or_interface == surface_field.interface:
                return True
            if rate_law.kind == "bulk_source" and surface_field.name in collect_symbols(rate_law.expr):
                return True
        for bc in self.spec.bcs:
            if bc.kind == "nonlinear_flux" and bc.boundary == surface_field.interface:
                if bc.field == surface_field.name or surface_field.name in collect_symbols(bc.expr):
                    return True
        return False

    def _check_surface_fields(self) -> None:
        expected_gamma = _parse_unit(_EXPECTED_SURFACE_CONCENTRATION)
        for index, surface_field in enumerate(self.spec.surface_fields):
            path = f"surface_fields[{index}]"
            interface = self._interfaces.get(surface_field.interface)
            self._check_expr_units(
                surface_field.surface_diffusivity,
                _EXPECTED_DIFFUSIVITY,
                path=f"{path}.surface_diffusivity",
                label=f"surface diffusivity of '{surface_field.name}'",
                code="field_unit",
                interface=interface,
            )
            self._check_expr_units(
                surface_field.initial_value,
                self._field_unit(surface_field.name),
                path=f"{path}.initial_value",
                label=f"initial value of '{surface_field.name}'",
                code="field_unit",
                interface=interface,
            )
            gamma_max = surface_field.gamma_max
            if gamma_max is not None:
                unit = self._try_unit(gamma_max.unit)
                if unit is not None and not _compatible(unit, expected_gamma):
                    self._error(
                        "gamma_max_unit",
                        f"gamma_max for surface field '{surface_field.name}' must have units of "
                        f"[substance]/[length]**2 (e.g. mol/m^2), got '{_unit_text(unit)}'",
                        field=gamma_max.name,
                        path=f"{path}.gamma_max.unit",
                    )
            elif surface_field.representation == "coverage" and self._surface_is_coupled(surface_field):
                self._error(
                    "gamma_max_missing",
                    f"surface field '{surface_field.name}' uses coverage representation and is coupled "
                    "to a bulk uptake/boundary flux, so gamma_max ([substance]/[length]**2) is required",
                    field=surface_field.name,
                    path=f"{path}.gamma_max",
                )

    def _check_thermal(self) -> None:
        thermal = self.spec.thermal
        if not thermal.enabled:
            return
        for attribute, unit_attribute, label in (
            ("rho", "rho_unit", "thermal density rho"),
            ("cp", "cp_unit", "thermal heat capacity cp"),
            ("k", "k_unit", "thermal conductivity k"),
        ):
            self._check_expr_units(
                getattr(thermal, attribute),
                getattr(thermal, unit_attribute),
                path=f"thermal.{attribute}",
                label=label,
                code="thermal_unit",
            )
        self._check_expr_units(
            thermal.q_ext,
            _EXPECTED_HEAT_SOURCE,
            path="thermal.q_ext",
            label="thermal volumetric source q_ext",
            code="thermal_unit",
        )
        self._check_expr_units(
            thermal.initial_value,
            thermal.unit,
            path="thermal.initial_value",
            label="thermal initial value",
            code="thermal_unit",
        )

    # -- rate laws and boundary conditions -------------------------------------

    def _expected_rate_unit(self, rate_law: RateLawSpec) -> pint.Unit | None:
        target = rate_law.target_field
        thermal_target = (
            target in ("T", "temperature")
            and target not in self._bulk
            and target not in self._surface
            and self.spec.thermal.enabled
        )
        if rate_law.kind == "bulk_source":
            return _parse_unit(_EXPECTED_HEAT_SOURCE if thermal_target else _EXPECTED_SUBSTANCE_PER_VOLUME_TIME)
        if rate_law.kind == "boundary_flux":
            return _parse_unit(_EXPECTED_HEAT_FLUX if thermal_target else _EXPECTED_SUBSTANCE_PER_AREA_TIME)
        if rate_law.kind == "surface_source":
            surface_field = self._surface.get(rate_law.target_field)
            if surface_field is not None and surface_field.representation == "concentration":
                return _parse_unit(_EXPECTED_SUBSTANCE_PER_AREA_TIME)
            return _parse_unit(_EXPECTED_SURFACE_COVERAGE_RATE)
        if rate_law.kind == "surface_heat_flux":
            return _parse_unit(_EXPECTED_HEAT_FLUX)
        return None  # pragma: no cover - Literal is exhaustive

    def _rate_law_target_kind(self, target: str, path: str) -> str | None:
        if target in self._bulk:
            return "bulk"
        if target in self._surface:
            return "surface"
        if target in ("T", "temperature"):
            if not self.spec.thermal.enabled:
                self._error(
                    "unknown_field",
                    f"{path}: rate law targets temperature but thermal transport is disabled",
                    field=target,
                    path=path,
                )
                return None
            return "thermal"
        self._error(
            "unknown_field",
            f"{path}: rate law targets undeclared field '{target}'",
            field=target or None,
            path=path,
        )
        return None

    def _check_rate_laws(self) -> None:
        for index, rate_law in enumerate(self.spec.rate_laws):
            path = f"rate_laws[{index}]"
            target_kind = None
            if not rate_law.target_field:
                self._error(
                    "unknown_field",
                    f"{path}: rate law must declare target_field",
                    path=path,
                )
            else:
                target_kind = self._rate_law_target_kind(rate_law.target_field, path)

            region = rate_law.domain_or_interface
            interface = self._interfaces.get(region)
            region_declared = region in self._subdomains or region in self._interfaces or region in self._boundaries
            if not region:
                self._error(
                    "unknown_region",
                    f"{path}: rate law must declare domain_or_interface",
                    path=path,
                )
            elif not region_declared:
                self._error(
                    "unknown_region",
                    f"{path}: rate law region '{region}' is not a declared subdomain/interface/boundary",
                    field=region,
                    path=path,
                )
            else:
                self._check_rate_law_semantics(rate_law, target_kind, region, path)

            if interface is not None and rate_law.side in ("plus", "minus"):
                declared_side = interface.species_sides.get(rate_law.target_field)
                if declared_side is not None and declared_side not in ("both", rate_law.side):
                    self._error(
                        "interface_side",
                        f"{path}: rate law side '{rate_law.side}' contradicts interface "
                        f"'{interface.name}' species_sides['{rate_law.target_field}'] = "
                        f"'{declared_side}'",
                        field=rate_law.target_field,
                        path=path,
                    )

            self._check_expr_units(
                rate_law.expr,
                self._expected_rate_unit(rate_law),
                path=f"{path}.expr",
                label=f"rate law {path} ({rate_law.kind})",
                code="rate_law_unit",
                interface=interface,
            )

    def _check_rate_law_semantics(
        self,
        rate_law: RateLawSpec,
        target_kind: str | None,
        region: str,
        path: str,
    ) -> None:
        """Validate the kind/target/region contract of a rate law."""
        kind = rate_law.kind
        target = rate_law.target_field
        on_subdomain = region in self._subdomains
        on_surface = region in self._interfaces or region in self._boundaries

        if kind == "bulk_source":
            if target_kind not in ("bulk", "thermal"):
                self._error(
                    "rate_law_kind",
                    f"{path}: bulk_source must target a bulk field or the thermal field, "
                    f"got '{target}'",
                    field=target or None,
                    path=path,
                )
            if not on_subdomain:
                self._error(
                    "rate_law_kind",
                    f"{path}: bulk_source must live on a declared subdomain, got region '{region}'",
                    field=region,
                    path=path,
                )
            elif target_kind == "bulk":
                field = self._bulk[target]
                if field.domains and region not in field.domains:
                    self._error(
                        "rate_law_region",
                        f"{path}: field '{target}' is not defined on subdomain '{region}'",
                        field=target,
                        path=path,
                    )
            elif target_kind == "thermal" and self.spec.thermal.domains:
                if region not in self.spec.thermal.domains:
                    self._error(
                        "rate_law_region",
                        f"{path}: thermal field is not defined on subdomain '{region}'",
                        field=target,
                        path=path,
                    )

        elif kind == "boundary_flux":
            if target_kind not in ("bulk", "thermal"):
                self._error(
                    "rate_law_kind",
                    f"{path}: boundary_flux must target a bulk field or the thermal field, "
                    f"got '{target}'",
                    field=target or None,
                    path=path,
                )
            if not on_surface:
                self._error(
                    "rate_law_kind",
                    f"{path}: boundary_flux must live on a declared boundary/interface, "
                    f"got region '{region}'",
                    field=region,
                    path=path,
                )

        elif kind == "surface_source":
            if target_kind != "surface":
                self._error(
                    "rate_law_kind",
                    f"{path}: surface_source must target a declared surface field, got '{target}'",
                    field=target or None,
                    path=path,
                )
            if not on_surface:
                self._error(
                    "rate_law_kind",
                    f"{path}: surface_source must live on a declared boundary/interface, "
                    f"got region '{region}'",
                    field=region,
                    path=path,
                )
            elif target_kind == "surface":
                declared_interface = self._surface[target].interface
                if region != declared_interface:
                    self._error(
                        "rate_law_region",
                        f"{path}: surface field '{target}' lives on '{declared_interface}', "
                        f"not '{region}'",
                        field=target,
                        path=path,
                    )

        elif kind == "surface_heat_flux":
            if target not in ("T", "temperature") or not self.spec.thermal.enabled:
                self._error(
                    "rate_law_kind",
                    f"{path}: surface_heat_flux must target the thermal field 'T'/'temperature' "
                    "with thermal transport enabled",
                    field=target or None,
                    path=path,
                )
            if not on_surface:
                self._error(
                    "rate_law_kind",
                    f"{path}: surface_heat_flux must live on a declared boundary/interface, "
                    f"got region '{region}'",
                    field=region,
                    path=path,
                )

    @staticmethod
    def _is_temperature_field(name: str, unit: pint.Unit | None) -> bool:
        if name in ("T", "temperature"):
            return True
        return _is_temperature_unit(unit)

    def _flux_unit(self, field_name: str, field_unit: pint.Unit) -> pint.Unit:
        if self._is_temperature_field(field_name, field_unit):
            return _parse_unit(_EXPECTED_HEAT_FLUX)
        return field_unit * _parse_unit(_EXPECTED_MASS_TRANSFER)

    def _check_bcs(self) -> None:
        for index, bc in enumerate(self.spec.bcs):
            path = f"bcs[{index}]"
            field_unit: pint.Unit | None = None
            if bc.field in self._bulk or bc.field in self._surface:
                field_unit = self._field_unit(bc.field)
            elif bc.field in ("T", "temperature"):
                if not self.spec.thermal.enabled and "T" not in self._bulk:
                    self._error(
                        "unknown_field",
                        f"{path}: temperature BC declared but thermal transport is disabled",
                        field=bc.field,
                        path=path,
                    )
                else:
                    field_unit = self._field_unit(bc.field)
            else:
                self._error(
                    "unknown_field",
                    f"{path}: BC references undeclared field '{bc.field}'",
                    field=bc.field,
                    path=path,
                )

            if bc.boundary not in self._boundaries and bc.boundary not in self._interfaces:
                self._error(
                    "unknown_boundary",
                    f"{path}: BC references undeclared boundary/interface '{bc.boundary}'",
                    field=bc.field,
                    path=path,
                )

            interface = self._interfaces.get(bc.boundary)
            if interface is not None and bc.side in ("plus", "minus"):
                declared_side = interface.species_sides.get(bc.field)
                if declared_side is not None and declared_side not in ("both", bc.side):
                    self._error(
                        "interface_side",
                        f"{path}: BC side '{bc.side}' contradicts interface '{interface.name}' "
                        f"species_sides['{bc.field}'] = '{declared_side}'",
                        field=bc.field,
                        path=path,
                    )

            if field_unit is None:
                continue

            expected_value: pint.Unit | None
            if bc.kind == "dirichlet" or bc.kind == "robin":
                expected_value = field_unit
            else:  # neumann / nonlinear_flux
                expected_value = self._flux_unit(bc.field, field_unit)

            self._check_expr_units(
                bc.expr,
                expected_value,
                path=f"{path}.expr",
                label=f"BC {path} ({bc.kind}) value",
                code="bc_unit",
                interface=interface,
            )

            if bc.kind == "robin":
                if bc.htc is None:
                    self._error(
                        "bc_unit",
                        f"{path}: robin BC requires an htc transfer coefficient",
                        field=bc.field,
                        path=path,
                    )
                else:
                    if self._is_temperature_field(bc.field, field_unit):
                        coefficient_unit = _parse_unit(_EXPECTED_HEAT_TRANSFER)
                    else:
                        coefficient_unit = _parse_unit(_EXPECTED_MASS_TRANSFER)
                    self._check_expr_units(
                        bc.htc,
                        coefficient_unit,
                        path=f"{path}.htc",
                        label=f"BC {path} (robin) htc",
                        code="bc_unit",
                        interface=interface,
                    )
                if bc.ambient is not None:
                    self._check_expr_units(
                        bc.ambient,
                        field_unit,
                        path=f"{path}.ambient",
                        label=f"BC {path} (robin) ambient",
                        code="bc_unit",
                        interface=interface,
                    )

    def _check_observables(self) -> None:
        known_fields = set(self._bulk) | set(self._surface) | {"T", "temperature"}
        known_regions = self._subdomains | set(self._interfaces) | self._boundaries
        for index, observable in enumerate(self.spec.observables):
            path = f"observables[{index}]"
            if observable.field and observable.field not in known_fields:
                # A silently substituted 1.0 in the generated observable would
                # report a plausible-looking number for a field that does not
                # exist, so an unknown reference is a hard error.
                self._error(
                    "unknown_field",
                    f"{path}: observable references undeclared field '{observable.field}' "
                    f"(known fields: {sorted(known_fields)})",
                    field=observable.field,
                    path=path,
                )
            if observable.region and observable.region not in known_regions:
                self._error(
                    "unknown_region",
                    f"{path}: observable references undeclared region '{observable.region}' "
                    f"(known regions: {sorted(known_regions)})",
                    field=observable.field,
                    path=path,
                )
            if observable.expr is not None:
                self._check_expr_units(
                    observable.expr,
                    self._field_unit(observable.field),
                    path=f"{path}.expr",
                    label=f"observable '{observable.name}' expression",
                    code="observable_unit",
                    severity="warning",
                )

    # -- offset temperature scales --------------------------------------------

    def _collect_nonlinear_symbols(self, expr: Expr, nonlinear: bool, found: set[str]) -> None:
        if isinstance(expr, SymbolExpr):
            if nonlinear:
                found.add(expr.name)
            return
        if isinstance(expr, AddExpr):
            for arg in expr.args:
                self._collect_nonlinear_symbols(arg, nonlinear, found)
            return
        if isinstance(expr, MulExpr):
            for arg in expr.args:
                self._collect_nonlinear_symbols(arg, nonlinear or _is_negative_power(arg), found)
            return
        if isinstance(expr, PowExpr):
            exponent = _constant_value(expr.exponent)
            base_nonlinear = nonlinear or (exponent is not None and not float(exponent).is_integer())
            self._collect_nonlinear_symbols(expr.base, base_nonlinear, found)
            self._collect_nonlinear_symbols(expr.exponent, True, found)
            return
        if isinstance(expr, CallExpr):
            is_nonlinear = expr.func in _TRANSCENDENTAL or expr.func == "sqrt"
            for arg in expr.args:
                self._collect_nonlinear_symbols(arg, nonlinear or is_nonlinear, found)
            return
        if isinstance(expr, TraceExpr):
            return

    def _check_offset_temperature_usage(self) -> None:
        used: set[str] = set()
        nonlinear: set[str] = set()
        for expr, _path in self._iter_expressions():
            used.update(node.name for node in walk_expr(expr) if isinstance(node, SymbolExpr))
            self._collect_nonlinear_symbols(expr, False, nonlinear)

        for name in sorted(self._offset_symbols):
            unit_text = self._offset_unit_text.get(name, "offset temperature scale")
            if name in used:
                where = (
                    " inside a nonlinear/Arrhenius/transcendental expression"
                    if name in nonlinear
                    else " in a temperature expression"
                )
                self._error(
                    "temperature_unit",
                    f"parameter '{name}' is declared in offset temperature unit '{unit_text}'"
                    f"{where}; absolute temperature must be supplied in kelvin (K)",
                    field=name,
                    suggestion=f"Declare '{name}' in K (absolute kelvin) and convert the value up front.",
                )
            else:
                self._warning(
                    "temperature_unit",
                    f"parameter '{name}' is declared in offset temperature unit '{unit_text}'; "
                    "prefer kelvin (K) for absolute temperature",
                    field=name,
                )

    # -- canonical SI parameter view ------------------------------------------

    def _build_si_params(self) -> dict[str, float]:
        return collect_si_parameters(self.spec)


# ---------------------------------------------------------------------------
# Shared canonical SI parameter view
# ---------------------------------------------------------------------------
def operating_temperature_kelvin(spec: ProjectSpec) -> float:
    """The isothermal operating temperature in kelvin.

    A declared parameter named ``T_operating``/``T0``/``temperature`` wins (it is
    the value the user can sweep); otherwise ``operating_point.temperature`` is
    converted from its declared unit (``operating_point.units["temperature"]``).
    """
    declared = {parameter.name: parameter for parameter in spec.parameters}
    for name in TEMPERATURE_PARAMETER_NAMES:
        parameter = declared.get(name)
        if parameter is not None:
            return float(_si_value(parameter.value, parameter.unit))
    operating_point = spec.operating_point
    unit = operating_point.units.get("temperature") or "K"
    return float(_si_value(operating_point.temperature, unit))


def collect_si_parameters(spec: ProjectSpec) -> dict[str, float]:
    """Every model scalar converted to canonical SI base units.

    The result is what the solver, the Gate-A dry run and the symbolic analyzer
    must hand to generated UFL forms.  It covers:

    * every declared ``spec.parameters`` entry,
    * every distinct ``SurfaceFieldSpec.gamma_max`` (which may be declared only
      on the surface field, never in ``spec.parameters``),
    * the isothermal operating temperature as ``T_operating`` (and
      ``temperature``),
    * time/``t_end`` and the constant thermal properties.
    """
    si_params: dict[str, float] = {}
    for parameter in spec.parameters:
        si_params[parameter.name] = _si_value(parameter.value, parameter.unit)
    for surface_field in spec.surface_fields:
        gamma_max = surface_field.gamma_max
        if gamma_max is not None and gamma_max.name not in si_params:
            si_params[gamma_max.name] = _si_value(gamma_max.value, gamma_max.unit)

    operating_point = spec.operating_point
    temperature = operating_temperature_kelvin(spec)
    si_params.setdefault("temperature", temperature)
    # The generated forms always read the operating temperature from
    # ctx.params["T_operating"] whenever thermal transport is not an active
    # unknown, so it must always be present (and always be kelvin).
    si_params["T_operating"] = temperature
    si_params.setdefault("time", float(operating_point.time))
    t_end = (
        spec.t_end
        if spec.t_end is not None
        else spec.characteristic_scales.time_end
    )
    if t_end is not None:
        si_params.setdefault("t_end", float(t_end))
    if spec.thermal.enabled:
        thermal = spec.thermal
        for name, expression, unit_text in (
            ("rho", thermal.rho, thermal.rho_unit),
            ("cp", thermal.cp, thermal.cp_unit),
            ("k", thermal.k, thermal.k_unit),
            ("q_ext", thermal.q_ext, _EXPECTED_HEAT_SOURCE),
        ):
            constant = _constant_value(expression)
            if constant is not None:
                converted = _si_value(constant, unit_text)
                si_params.setdefault(name, converted)
                si_params.setdefault(f"thermal.{name}", converted)
    for name, value in operating_point.values.items():
        if name in si_params:
            continue
        unit = operating_point.units.get(name)
        si_params[name] = _si_value(value, unit) if unit else float(value)
    return si_params


def parameter_value_to_si(spec: ProjectSpec, name: str, raw_value: float) -> float:
    """Convert one declared parameter value from its declared unit to SI.

    ``name`` may be a declared parameter, a surface ``gamma_max`` parameter, the
    operating temperature (``T_operating``/``T0``/``temperature``) or a plain
    operating-point scalar.  Unknown names are returned unchanged so callers can
    also push geometry-only sweep values through the same helper.
    """
    for parameter in spec.parameters:
        if parameter.name == name:
            return float(_si_value(raw_value, parameter.unit))
    for surface_field in spec.surface_fields:
        gamma_max = surface_field.gamma_max
        if gamma_max is not None and gamma_max.name == name:
            return float(_si_value(raw_value, gamma_max.unit))
    if name in TEMPERATURE_PARAMETER_NAMES or name in ("T", "temperature"):
        unit = spec.operating_point.units.get("temperature") or "K"
        return float(_si_value(raw_value, unit))
    unit = spec.operating_point.units.get(name)
    if unit:
        return float(_si_value(raw_value, unit))
    return float(raw_value)


def validate_spec(spec: ProjectSpec) -> tuple[bool, list[ValidationIssue], dict[str, float]]:
    """Validate ``spec`` structurally and dimensionally (never raises).

    Returns a ``(valid, issues, si_params)`` tuple where ``valid`` is true when
    no issue has ``severity == "error"`` and ``si_params`` maps every declared
    parameter (plus operating-point scalars) to canonical SI base-unit values.
    """
    return PintChecker(spec).check()
