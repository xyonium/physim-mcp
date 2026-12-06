"""Tests for Pint structural/unit validation and the SymPy nondimensional analyzer.

The two headline regression tests from the task brief are kept first, in their
original order and behaviour, so the contract from the plan is pinned directly.
The remaining tests exercise every additional requirement in the brief:
structural reference checks, trace-side validation, rate-law/BC dimensionality,
offset-temperature rejection, canonical SI conversion, and the analyzer's
timescales, dimensionless numbers, LaTeX equations, reduction hints, and
dimensional-reduction patch.
"""

from __future__ import annotations

import json
import math

import pytest

from physim_mcp.schemas.artifacts import SymbolicArtifact
from physim_mcp.schemas.expr import hash_canonical, parse_expr
from physim_mcp.schemas.spec import (
    BCSpec,
    BoundarySpec,
    BulkFieldSpec,
    CharacteristicScales,
    InterfaceSideSpec,
    ObservableSpec,
    OperatingPointSpec,
    ParameterDecl,
    ProjectSpec,
    RateLawSpec,
    SubdomainSpec,
    SurfaceFieldSpec,
    ThermalSpec,
)
from physim_mcp.symbolic.analyzer import analyze_symbolic, expr_to_sympy
from physim_mcp.symbolic.pint_checker import PintChecker, validate_spec

# ---------------------------------------------------------------------------
# Shared sample project
# ---------------------------------------------------------------------------


def _sample_sensor_spec(
    *,
    conc_unit: str = "mol/m^3",
    conc_val: float = 1.0,
    temp_unit: str = "K",
    temp_val: float = 298.15,
    use_arrhenius: bool = False,
    surface_representation: str = "coverage",
    gamma_max: float | None = 1e-6,
    L_z: float = 10e-6,
    W_x: float | None = 2e-3,
    W_y: float | None = 2e-3,
    radius: float | None = None,
    q_rxn_small: bool = False,
    t_end: float = 1.0,
    coordinate_system: str = "cartesian",
    thermal_enabled: bool = True,
    include_boundary_flux: bool = True,
) -> ProjectSpec:
    """A 3D thin-film sensor with Langmuir coverage on a catalytic interface.

    Geometry is W_x=W_y=2 mm by L_z=10 um, so the lateral/thickness aspect ratio
    is 200 and a 3D->1D planar reduction is expected.  All physics is expressed
    with SI parameters (the unit-conversion test overrides ``conc_unit``).
    """
    if surface_representation == "concentration":
        surface_unit = "mol/m^2"
        # A surface *concentration* has units mol/m^2: a first-order surface
        # reaction is 1/s * mol/m^2 = mol/(m^2*s), and a constant adsorption
        # flux is also mol/(m^2*s).  Coverage-style (1 - theta) fractions are
        # only meaningful for the dimensionless coverage representation.
        adsorption_rate_unit = "mol/(m^2*s)"
        desorption_rate_unit = "1/s"
        surface_source = "k_ads_s - k_des_s * theta"
        boundary_flux = "-k_ads * trace(c_A, '+') + k_des"
    else:
        surface_unit = "1"
        adsorption_rate_unit = "1/s"
        desorption_rate_unit = "1/s"
        surface_source = "k_ads_s * (1 - theta) - k_des_s * theta"
        boundary_flux = "-k_ads * trace(c_A, '+') * (1 - theta) + k_des * theta"

    gamma_max_decl: ParameterDecl | None
    if gamma_max is None:
        gamma_max_decl = None
    else:
        gamma_max_decl = ParameterDecl(name="gamma_max", value=gamma_max, unit="mol/m^2")

    parameters = [
        ParameterDecl(name="D_A", value=1e-9, unit="m^2/s", role="material"),
        ParameterDecl(name="c_bulk", value=conc_val, unit=conc_unit, role="operating"),
        ParameterDecl(name="T0", value=temp_val, unit=temp_unit, role="operating"),
        ParameterDecl(name="T_amb", value=298.15, unit="K", role="operating"),
        ParameterDecl(name="k_rxn", value=1e-3, unit="1/s", role="kinetic"),
        ParameterDecl(name="Ea", value=20000.0, unit="J/mol", role="kinetic"),
        ParameterDecl(name="R_gas", value=8.314, unit="J/(mol*K)", role="constant"),
        ParameterDecl(name="k_ads", value=1e-3, unit="m/s", role="kinetic"),
        ParameterDecl(name="k_des", value=1e-6, unit="mol/(m^2*s)", role="kinetic"),
        ParameterDecl(name="k_ads_s", value=1e-3, unit=adsorption_rate_unit, role="kinetic"),
        ParameterDecl(name="k_des_s", value=1e-4, unit=desorption_rate_unit, role="kinetic"),
        ParameterDecl(name="h_m", value=1e-5, unit="m/s", role="kinetic"),
        ParameterDecl(name="h_T", value=10.0, unit="W/(m^2*K)", role="material"),
        ParameterDecl(name="v_flow", value=1e-4, unit="m/s", role="operating"),
        ParameterDecl(name="dH_rxn", value=(-1.0 if q_rxn_small else -50000.0), unit="J/mol", role="kinetic"),
        ParameterDecl(name="q_flux", value=100.0, unit="W/m^2", role="operating"),
        ParameterDecl(name="q_vol", value=1e4, unit="W/m^3", role="operating"),
        ParameterDecl(name="J_flux", value=1e-6, unit="mol/(m^2*s)", role="operating"),
    ]

    bulk_rate = "-k_rxn * exp(-Ea / (R_gas * T0)) * c_A" if use_arrhenius else "-k_rxn * c_A"

    rate_laws = [
        RateLawSpec(
            kind="bulk_source",
            target_field="c_A",
            domain_or_interface="film",
            expr=bulk_rate,
            stoichiometry=1.0,
            name="bulk_consumption",
        ),
        RateLawSpec(
            kind="surface_source",
            target_field="theta",
            domain_or_interface="catalytic",
            expr=surface_source,
            stoichiometry=1.0,
            name="surface_kinetics",
        ),
    ]
    if include_boundary_flux:
        rate_laws.append(
            RateLawSpec(
                kind="boundary_flux",
                target_field="c_A",
                domain_or_interface="catalytic",
                side="plus",
                expr=boundary_flux,
                stoichiometry=1.0,
                name="langmuir_uptake",
            )
        )

    bcs = [
        BCSpec(field="c_A", boundary="top", kind="dirichlet", expr="c_bulk"),
        BCSpec(field="c_A", boundary="outlet", kind="robin", expr="c_bulk", htc="h_m", ambient="c_bulk"),
    ]
    if thermal_enabled:
        bcs.extend(
            [
                BCSpec(field="T", boundary="bottom", kind="dirichlet", expr="T_amb"),
                BCSpec(field="T", boundary="outlet", kind="robin", expr="T_amb", htc="h_T", ambient="T_amb"),
            ]
        )

    return ProjectSpec(
        name="thin_film_sensor",
        domain="sensor_rd",
        dimension=3,
        coordinate_system=coordinate_system,
        characteristic_scales=CharacteristicScales(
            L_z=L_z,
            W_x=W_x,
            W_y=W_y,
            radius=radius,
            time_end=t_end,
            units="m",
        ),
        parameters=parameters,
        subdomains=[
            SubdomainSpec(name="film", material="polymer", dimension=3),
            SubdomainSpec(name="electrode", material="metal", dimension=3),
        ],
        boundaries=[
            BoundarySpec(name="top", dimension=2),
            BoundarySpec(name="bottom", dimension=2),
            BoundarySpec(name="outlet", dimension=2),
        ],
        interfaces=[
            InterfaceSideSpec(
                name="catalytic",
                plus_domain="film",
                minus_domain="electrode",
                species_sides={"c_A": "plus"},
                coupling="one_sided_exchange",
            )
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["film"],
                unit="mol/m^3",
                diffusivity="D_A",
                initial_value="0",
            )
        ],
        thermal=ThermalSpec(
            enabled=thermal_enabled,
            domains=["film"],
            rho=1000.0,
            cp=1000.0,
            k=0.6,
            q_ext=0.0,
            initial_value=298.15,
            unit="K",
            rho_unit="kg/m^3",
            cp_unit="J/(kg*K)",
            k_unit="W/(m*K)",
        ),
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="catalytic",
                representation=surface_representation,  # type: ignore[arg-type]
                gamma_max=gamma_max_decl,
                surface_diffusivity="0",
                initial_value="0.1",
                unit=surface_unit,
            )
        ],
        rate_laws=rate_laws,
        bcs=bcs,
        observables=[
            ObservableSpec(name="sensor_current", kind="boundary_flux", field="c_A", region="top", unit="mol/(m^2*s)"),
            ObservableSpec(name="mean_conc", kind="volume_average", field="c_A", region="film", unit="mol/m^3"),
        ],
        operating_point=OperatingPointSpec(
            temperature=298.15,
            time=0.0,
            values={"c_A": 1.0, "theta": 0.5, "T": 298.15},
            units={"c_A": "mol/m^3", "theta": "1", "T": "K"},
        ),
        t_end=t_end,
    )


def _codes(issues) -> set[str]:
    return {issue.code for issue in issues}


def _messages(issues) -> str:
    return " | ".join(issue.message.lower() for issue in issues)


# ---------------------------------------------------------------------------
# Brief-pinned regression tests
# ---------------------------------------------------------------------------


def test_unit_conversion_celsius_rejection_and_coverage_vs_concentration():
    # 1. Mixed units (mol/m^3 vs umol/L) convert consistently to SI mol/m^3
    spec_ok = _sample_sensor_spec(conc_unit="umol/L", conc_val=1000.0)
    ok, issues, si_params = validate_spec(spec_ok)
    assert ok, issues
    assert math.isclose(si_params["c_bulk"], 1.0, rel_tol=1e-9)

    # 2. degC in Arrhenius exponential must fail with explicit absolute-temperature error
    spec_celsius = _sample_sensor_spec(temp_unit="degC", temp_val=25.0, use_arrhenius=True)
    ok_c, issues_c, _ = validate_spec(spec_celsius)
    assert not ok_c
    assert any("kelvin" in i.message.lower() or "absolute" in i.message.lower() for i in issues_c)

    # 3. Surface coverage without gamma_max when coupled to bulk uptake flux must fail
    spec_no_gmax = _sample_sensor_spec(surface_representation="coverage", gamma_max=None)
    ok_g, issues_g, _ = validate_spec(spec_no_gmax)
    assert not ok_g
    assert any("gamma_max" in i.message.lower() for i in issues_g)


def test_symbolic_dimensionless_numbers_and_reduction_patch():
    spec = _sample_sensor_spec(L_z=10e-6, W_x=2e-3, W_y=2e-3, q_rxn_small=True)
    artifact = analyze_symbolic(spec)
    assert "Da" in artifact.dimensionless_numbers
    assert "Fo" in artifact.dimensionless_numbers
    assert "Thiele" in artifact.dimensionless_numbers
    assert "tau_diff" in artifact.timescales
    assert any(r.id == "isothermal" for r in artifact.physics_reductions)
    assert artifact.suggested_spec_patch is not None
    assert artifact.suggested_spec_patch["dimension"] == 1
    assert "area_scale" in artifact.suggested_spec_patch["observable_scaling"]


# ---------------------------------------------------------------------------
# Structural validation
# ---------------------------------------------------------------------------


def test_bulk_field_domains_and_surface_interfaces_must_exist():
    spec = _sample_sensor_spec()
    spec.bulk_fields[0].domains = ["nowhere"]
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_subdomain" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.surface_fields[0].interface = "nowhere"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_interface" in _codes(issues)


def test_interface_references_and_species_sides_are_checked():
    spec = _sample_sensor_spec()
    spec.interfaces[0].plus_domain = "nowhere"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "interface_domain" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.interfaces[0].species_sides = {"c_missing": "plus"}
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "interface_species" in _codes(issues)

    # c_A only lives on ``film`` (the plus side), so declaring it minus is invalid.
    spec = _sample_sensor_spec()
    spec.interfaces[0].species_sides = {"c_A": "minus"}
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "interface_species" in _codes(issues)


def test_trace_sides_must_match_interface_species_sides():
    spec = _sample_sensor_spec()
    spec.rate_laws[2].expr = parse_expr("-k_ads * trace(c_A, '-') * (1 - theta) + k_des * theta")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "trace_side" in _codes(issues)

    # A trace in an expression with no explicit interface context still has to be
    # legal on *some* declared interface.
    spec = _sample_sensor_spec()
    spec.bcs[0].expr = parse_expr("trace(c_A, '-')")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "trace_side" in _codes(issues)


def test_rate_laws_and_bcs_reference_declared_fields_and_regions():
    spec = _sample_sensor_spec()
    spec.rate_laws[0].target_field = "c_missing"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_field" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.rate_laws[0].domain_or_interface = "nowhere"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_region" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.bcs[0].field = "c_missing"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_field" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.bcs[0].boundary = "nowhere"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_boundary" in _codes(issues)


# ---------------------------------------------------------------------------
# Dimensional inference
# ---------------------------------------------------------------------------


def test_rate_law_dimensionality_is_enforced():
    # bulk_source must be mol / m^3 / s
    spec = _sample_sensor_spec()
    spec.rate_laws[0].expr = parse_expr("D_A * c_A")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_unit" in _codes(issues)

    # boundary_flux must be mol / m^2 / s
    spec = _sample_sensor_spec()
    spec.rate_laws[2].expr = parse_expr("c_A")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_unit" in _codes(issues)

    # surface_source on a coverage field must be 1 / s
    spec = _sample_sensor_spec()
    spec.rate_laws[1].expr = parse_expr("c_A")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_unit" in _codes(issues)

    # surface_heat_flux must be W / m^2, both wrong and right forms
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="surface_heat_flux", target_field="T", domain_or_interface="catalytic", expr="k_rxn * c_A")
    )
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_unit" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="surface_heat_flux", target_field="T", domain_or_interface="catalytic", expr="q_flux")
    )
    ok, issues, _ = validate_spec(spec)
    assert ok, issues


def test_bc_dimensionality_is_enforced():
    spec = _sample_sensor_spec()
    spec.bcs[0].expr = parse_expr("T_amb")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "bc_unit" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.bcs.append(BCSpec(field="c_A", boundary="top", kind="neumann", expr="c_bulk"))
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "bc_unit" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.bcs.append(BCSpec(field="c_A", boundary="top", kind="neumann", expr="J_flux"))
    ok, issues, _ = validate_spec(spec)
    assert ok, issues


def test_addition_min_max_and_transcendental_argument_dimensions():
    spec = _sample_sensor_spec()
    spec.bcs[0].expr = parse_expr("c_bulk + h_m")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unit_mismatch" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.bcs[0].expr = parse_expr("max(c_bulk, h_m)")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unit_mismatch" in _codes(issues)
    assert "max" in _messages(issues)

    spec = _sample_sensor_spec()
    spec.bcs[0].expr = parse_expr("exp(c_A)")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "dimensionless_required" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.bcs[0].expr = parse_expr("c_A ** t")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "dimensionless_required" in _codes(issues)


def test_offset_temperature_units_are_rejected():
    conversions = [("degC", 25.0), ("degF", 77.0), ("celsius", 25.0), ("fahrenheit", 77.0)]
    for unit, value in conversions:
        spec = _sample_sensor_spec(temp_unit=unit, temp_val=value, use_arrhenius=True)
        ok, issues, si = validate_spec(spec)
        assert not ok, unit
        assert any("kelvin" in i.message.lower() or "absolute" in i.message.lower() for i in issues), unit
        # SI conversion still yields an absolute kelvin value.
        assert math.isclose(si["T0"], 298.15, rel_tol=1e-6), unit

    # A declared thermal temperature unit in an offset scale is rejected too.
    spec = _sample_sensor_spec()
    spec.thermal.unit = "degC"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "temperature_unit" in _codes(issues)

    # An unused offset parameter is only advisory, not fatal.
    spec = _sample_sensor_spec(temp_unit="degC", temp_val=25.0, use_arrhenius=False)
    ok, issues, _ = validate_spec(spec)
    assert ok, issues
    assert any(i.code == "temperature_unit" and i.severity == "warning" for i in issues)


def test_coverage_gamma_max_requirement_and_units():
    spec = _sample_sensor_spec(surface_representation="coverage", gamma_max=None)
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "gamma_max_missing" in _codes(issues)

    spec = _sample_sensor_spec()
    spec.surface_fields[0].gamma_max = ParameterDecl(name="gamma_max", value=1e-6, unit="m/s")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "gamma_max_unit" in _codes(issues)

    # A concentration-representation surface field does not need gamma_max.
    spec = _sample_sensor_spec(surface_representation="concentration", gamma_max=None)
    ok, issues, _ = validate_spec(spec)
    assert ok, issues

    # An uncoupled coverage field does not need gamma_max either.
    spec = _sample_sensor_spec(include_boundary_flux=False, gamma_max=None)
    ok, issues, _ = validate_spec(spec)
    assert ok, issues


def test_unknown_symbols_are_reported():
    spec = _sample_sensor_spec()
    spec.rate_laws[0].expr = parse_expr("D_A * mystery")
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "unknown_symbol" in _codes(issues)


def test_si_params_convert_all_parameters_and_scalars():
    spec = _sample_sensor_spec(conc_unit="umol/L", conc_val=1000.0)
    spec.parameters[0].value = 1e-5
    spec.parameters[0].unit = "cm^2/s"
    ea = next(p for p in spec.parameters if p.name == "Ea")
    ea.value = 20.0
    ea.unit = "kJ/mol"

    ok, issues, si = validate_spec(spec)
    assert ok, issues
    assert math.isclose(si["c_bulk"], 1.0, rel_tol=1e-9)
    assert math.isclose(si["D_A"], 1e-9, rel_tol=1e-9)
    assert math.isclose(si["Ea"], 20000.0, rel_tol=1e-12)
    assert math.isclose(si["gamma_max"], 1e-6, rel_tol=1e-12)
    assert math.isclose(si["temperature"], 298.15, rel_tol=1e-12)
    assert math.isclose(si["t_end"], 1.0, rel_tol=1e-12)
    assert math.isclose(si["theta"], 0.5, rel_tol=1e-12)
    assert math.isclose(si["rho"], 1000.0, rel_tol=1e-12)
    assert math.isclose(si["cp"], 1000.0, rel_tol=1e-12)
    assert math.isclose(si["k"], 0.6, rel_tol=1e-12)


def test_validation_is_pure_and_pintchecker_is_reusable():
    spec = _sample_sensor_spec()
    before = spec.model_dump(mode="json")
    checker = PintChecker(spec)
    ok, issues, si = checker.check()
    assert ok, issues
    assert si["c_bulk"] == 1.0
    # Repeated checks are idempotent (no accumulated duplicate issues).
    ok_again, issues_again, si_again = checker.check()
    assert (ok_again, len(issues_again), si_again) == (ok, len(issues), si)
    assert spec.model_dump(mode="json") == before


# ---------------------------------------------------------------------------
# Analyzer: timescales and dimensionless numbers
# ---------------------------------------------------------------------------


def test_analyzer_timescales_and_dimensionless_numbers():
    spec = _sample_sensor_spec()
    artifact = analyze_symbolic(spec)

    length = 10e-6
    diffusivity = 1e-9
    tau_diff = length * length / diffusivity

    assert math.isclose(artifact.timescales["tau_diff"], tau_diff, rel_tol=1e-9)
    assert math.isclose(artifact.timescales["tau_rxn"], 1.0 / 1e-3, rel_tol=1e-9)
    assert math.isclose(artifact.timescales["tau_surf"], 1.0 / (1e-3 + 1e-4), rel_tol=1e-9)
    assert math.isclose(artifact.timescales["tau_therm"], 1000.0 * 1000.0 * length**2 / 0.6, rel_tol=1e-9)

    numbers = artifact.dimensionless_numbers
    assert math.isclose(numbers["Da"], tau_diff / (1.0 / 1e-3), rel_tol=1e-9)
    assert math.isclose(numbers["Fo"], 1.0 / tau_diff, rel_tol=1e-9)
    assert math.isclose(numbers["Thiele"], math.sqrt(numbers["Da"]), rel_tol=1e-9)
    assert math.isclose(numbers["Pe"], 1e-4 * length / diffusivity, rel_tol=1e-9)
    assert math.isclose(numbers["Bi_m"], 1e-5 * length / diffusivity, rel_tol=1e-9)
    assert math.isclose(numbers["Bi_T"], 10.0 * length / 0.6, rel_tol=1e-9)
    assert math.isclose(numbers["Da_surf"], tau_diff / artifact.timescales["tau_surf"], rel_tol=1e-9)


def test_analyzer_equations_jacobians_and_report():
    spec = _sample_sensor_spec()
    artifact = analyze_symbolic(spec)

    assert artifact.spec_hash == hash_canonical(spec)
    assert {"bulk_c_A", "surface_theta", "thermal_T"} <= set(artifact.equations)
    assert all(isinstance(value, str) and value for value in artifact.equations.values())
    assert any("nabla" in value for value in artifact.equations.values())
    assert " + -" not in artifact.equations["bulk_c_A"]
    assert artifact.equations["bc_3_T_outlet"].startswith("-k ")
    assert artifact.equations_latex == artifact.equations
    assert "dR_c_A/dc_A" in artifact.jacobians
    assert "dS_theta/dtheta" in artifact.jacobians
    assert "-0.001" in artifact.jacobians["dR_c_A/dc_A"]
    assert "Dimensionless numbers" in artifact.report_markdown
    assert "Characteristic timescales" in artifact.report_markdown
    assert "tau_diff" in artifact.report_markdown

    # The artifact (including the extra LaTeX/report fields) round-trips through JSON.
    restored = SymbolicArtifact.model_validate_json(artifact.model_dump_json())
    assert restored.dimensionless_numbers == artifact.dimensionless_numbers
    assert restored.equations_latex == artifact.equations_latex
    assert restored.report_markdown == artifact.report_markdown


def test_analyzer_physics_reductions_and_dimensional_patch():
    artifact = analyze_symbolic(_sample_sensor_spec())
    ids = {reduction.id for reduction in artifact.physics_reductions}
    assert "isothermal" in ids
    isothermal = next(r for r in artifact.physics_reductions if r.id == "isothermal")
    assert isothermal.category == "physics_toggle"
    assert isothermal.patch is not None

    patch = artifact.suggested_spec_patch
    assert patch is not None
    assert patch["dimension"] == 1
    assert patch["coordinate_system"] == "planar"
    scaling = patch["observable_scaling"]
    assert math.isclose(scaling["area_scale"], 2e-3 * 2e-3, rel_tol=1e-9)
    assert scaling["area_scale_units"] == "m^2"
    assert scaling["thin_axis"] == "z"

    dimensional = [r for r in artifact.physics_reductions if r.category == "dimensional"]
    assert len(dimensional) == 1
    assert dimensional[0].id == "reduce_to_1d_planar"
    assert dimensional[0].patch == patch


def test_analyzer_axisymmetric_patch_uses_two_pi_r():
    spec = _sample_sensor_spec(coordinate_system="cylindrical", radius=2e-3, W_x=None, W_y=None)
    artifact = analyze_symbolic(spec)
    patch = artifact.suggested_spec_patch
    assert patch is not None
    assert patch["dimension"] == 2
    assert patch["coordinate_system"] == "axisymmetric"
    scaling = patch["observable_scaling"]
    assert "2*pi*r" in json.dumps(scaling)
    assert any(r.id == "reduce_to_2d_axisymmetric" for r in artifact.physics_reductions)


def test_analyzer_emits_no_dimensional_patch_for_equidimensional_geometry():
    artifact = analyze_symbolic(_sample_sensor_spec(L_z=2e-3))
    assert artifact.suggested_spec_patch is None
    assert not any(r.category == "dimensional" for r in artifact.physics_reductions)


def test_analyzer_steady_state_recommendation_when_fo_large():
    artifact = analyze_symbolic(_sample_sensor_spec(t_end=1e6))
    assert artifact.dimensionless_numbers["Fo"] > 10
    assert any(r.id == "steady_state" for r in artifact.physics_reductions)


def test_analyzer_isothermal_omitted_with_external_heat_source():
    spec = _sample_sensor_spec()
    spec.thermal.q_ext = parse_expr("1e4")
    artifact = analyze_symbolic(spec)
    assert not any(r.id == "isothermal" for r in artifact.physics_reductions)


def test_analyzer_is_robust_to_invalid_specs_and_does_not_mutate_them():
    spec = _sample_sensor_spec(temp_unit="degC", temp_val=25.0, use_arrhenius=True)
    before = spec.model_dump(mode="json")
    artifact = analyze_symbolic(spec)
    assert spec.model_dump(mode="json") == before
    assert artifact.warnings
    # The SI conversion still makes the Arrhenius evaluation finite.
    assert 0.0 < artifact.timescales["tau_rxn"] < float("inf")


def test_analyzer_handles_spec_without_surface_or_thermal_models():
    spec = _sample_sensor_spec(thermal_enabled=False)
    spec.surface_fields = []
    spec.rate_laws = [law for law in spec.rate_laws if law.kind == "bulk_source"]
    spec.bcs = [bc for bc in spec.bcs if bc.field != "T"]
    artifact = analyze_symbolic(spec)
    assert not artifact.warnings
    assert "tau_diff" in artifact.timescales
    assert "Da" in artifact.dimensionless_numbers
    assert "Da_surf" not in artifact.dimensionless_numbers
    assert "tau_therm" not in artifact.timescales
    assert "surface_theta" not in artifact.equations
    assert artifact.dimensionless_numbers["Bi_T"] == 0.0


# ---------------------------------------------------------------------------
# Fix Round 1: rate-law semantics, SI normalization, trace identity, heating,
# Robin aliases, surface diffusion, velocity-unit selection
# ---------------------------------------------------------------------------


def test_rate_law_kind_target_and_region_compatibility():
    # bulk_source must live on a subdomain, not an interface.
    spec = _sample_sensor_spec()
    spec.rate_laws[0].domain_or_interface = "catalytic"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # bulk_source cannot target a surface field.
    spec = _sample_sensor_spec()
    spec.rate_laws[0].target_field = "theta"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # bulk_source must be on a subdomain where the bulk field lives.
    spec = _sample_sensor_spec()
    spec.rate_laws[0].domain_or_interface = "electrode"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_region" in _codes(issues)

    # boundary_flux must live on a boundary/interface, not a subdomain.
    spec = _sample_sensor_spec()
    spec.rate_laws[2].domain_or_interface = "film"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # boundary_flux cannot target a surface field.
    spec = _sample_sensor_spec()
    spec.rate_laws[2].target_field = "theta"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # surface_source must target a surface field.
    spec = _sample_sensor_spec()
    spec.rate_laws[1].target_field = "c_A"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # surface_source must live on the surface field's own interface.
    spec = _sample_sensor_spec()
    spec.rate_laws[1].domain_or_interface = "film"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # surface_heat_flux must target temperature...
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="surface_heat_flux", target_field="c_A", domain_or_interface="catalytic", expr="q_flux")
    )
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # ...on a boundary/interface.
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="surface_heat_flux", target_field="T", domain_or_interface="film", expr="q_flux")
    )
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # ...and only when the thermal model is enabled.
    spec = _sample_sensor_spec(thermal_enabled=False)
    spec.rate_laws.append(
        RateLawSpec(kind="surface_heat_flux", target_field="T", domain_or_interface="catalytic", expr="q_flux")
    )
    ok, issues, _ = validate_spec(spec)
    assert not ok
    assert "rate_law_kind" in _codes(issues)

    # Positive: thermal bulk_source / boundary_flux use heat-source/flux units.
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="bulk_source", target_field="T", domain_or_interface="film", expr="q_vol")
    )
    ok, issues, _ = validate_spec(spec)
    assert ok, issues

    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="boundary_flux", target_field="T", domain_or_interface="outlet", expr="q_flux")
    )
    ok, issues, _ = validate_spec(spec)
    assert ok, issues


def test_thermal_declarations_are_normalized_to_si_in_analysis():
    spec = _sample_sensor_spec()
    spec.thermal.rho = parse_expr("1")
    spec.thermal.rho_unit = "g/cm^3"
    spec.thermal.k = parse_expr("600")
    spec.thermal.k_unit = "mW/(m*K)"
    h_t = next(parameter for parameter in spec.parameters if parameter.name == "h_T")
    h_t.value = 60.0  # W/(m^2*K), large enough to separate Bi_T from tau_therm

    ok, issues, si_params = validate_spec(spec)
    assert ok, issues
    assert math.isclose(si_params["thermal.rho"], 1000.0, rel_tol=1e-12)
    assert math.isclose(si_params["thermal.k"], 0.6, rel_tol=1e-12)

    artifact = analyze_symbolic(spec)
    length = 10e-6
    assert math.isclose(artifact.timescales["tau_therm"], 1000.0 * 1000.0 * length**2 / 0.6, rel_tol=1e-9)
    assert math.isclose(artifact.dimensionless_numbers["Bi_T"], 60.0 * length / 0.6, rel_tol=1e-9)


def test_mixed_symbolic_thermal_expression_uses_declared_units():
    spec = _sample_sensor_spec()
    spec.parameters.append(ParameterDecl(name="rho0", value=1.0, unit="g/cm^3", role="material"))
    spec.thermal.rho = parse_expr("rho0 + 1")
    spec.thermal.rho_unit = "g/cm^3"

    ok, issues, _ = validate_spec(spec)
    assert ok, issues

    artifact = analyze_symbolic(spec)
    length = 10e-6
    # (1 + 1) g/cm^3 = 2000 kg/m^3, not 1000 + 1 = 1001.
    assert math.isclose(
        artifact.timescales["tau_therm"],
        2000.0 * 1000.0 * length**2 / 0.6,
        rel_tol=1e-9,
    )

    # A dimensionless multiplier must not be unit-scaled: 2 * rho0 is 2 g/cm^3.
    multiplied = _sample_sensor_spec()
    multiplied.parameters.append(ParameterDecl(name="rho0", value=1.0, unit="g/cm^3", role="material"))
    multiplied.thermal.rho = parse_expr("2 * rho0")
    multiplied.thermal.rho_unit = "g/cm^3"
    multiplied_artifact = analyze_symbolic(multiplied)
    assert math.isclose(
        multiplied_artifact.timescales["tau_therm"],
        2000.0 * 1000.0 * length**2 / 0.6,
        rel_tol=1e-9,
    )


def test_characteristic_scale_units_are_normalized_to_metres():
    spec = _sample_sensor_spec()
    spec.characteristic_scales = CharacteristicScales(
        L_z=0.01,
        W_x=2.0,
        W_y=2.0,
        time_end=1.0,
        units="mm",
    )
    artifact = analyze_symbolic(spec)
    length = 0.01 * 1e-3
    assert math.isclose(artifact.timescales["tau_diff"], length * length / 1e-9, rel_tol=1e-9)
    patch = artifact.suggested_spec_patch
    assert patch is not None
    assert math.isclose(patch["observable_scaling"]["area_scale"], 4e-6, rel_tol=1e-9)
    assert math.isclose(patch["observable_scaling"]["thin_extent"], length, rel_tol=1e-9)

    # A non-length scale unit is rejected rather than silently mis-scaled.
    bad = _sample_sensor_spec()
    bad.characteristic_scales.units = "kg"
    ok, issues, _ = validate_spec(bad)
    assert not ok
    assert "unit_mismatch" in _codes(issues)


def test_operating_point_units_are_normalized_to_si_in_analysis():
    spec = _sample_sensor_spec()
    spec.rate_laws[0].expr = parse_expr("-k_rxn * c_A * (c_A / c_bulk)")
    spec.operating_point.values["c_A"] = 1000.0
    spec.operating_point.units["c_A"] = "umol/L"

    ok, issues, _ = validate_spec(spec)
    assert ok, issues

    artifact = analyze_symbolic(spec)
    # c_A = 1.0 mol/m^3 => dR/dc = -2*k_rxn*c_A/c_bulk = -2e-3 1/s.
    assert math.isclose(artifact.timescales["tau_rxn"], 500.0, rel_tol=1e-9)


def test_trace_sides_lower_to_distinct_symbols_and_derivatives():
    spec = _sample_sensor_spec()
    lowered = expr_to_sympy(parse_expr("trace(c_A, '+') - trace(c_A, '-')"), spec)
    assert lowered != 0
    assert "plus" in str(lowered) and "minus" in str(lowered)

    # A rate law that uses only trace('+') still produces a reaction timescale.
    spec = _sample_sensor_spec()
    spec.rate_laws[0].expr = parse_expr("-k_rxn * trace(c_A, '+')")
    artifact = analyze_symbolic(spec)
    assert math.isclose(artifact.timescales["tau_rxn"], 1000.0, rel_tol=1e-9)
    assert "-0.001" in artifact.jacobians["dR_c_A/dc_A"]

    # Side-specific operating-point values override the bulk value; the total
    # sensitivity sums the base/plus/minus partial derivatives.
    spec = _sample_sensor_spec()
    spec.interfaces[0].species_sides = {"c_A": "both"}
    spec.rate_laws[0].expr = parse_expr("-k_rxn * trace(c_A, '+') * trace(c_A, '-')")
    spec.operating_point.values["c_A__plus"] = 2.0
    spec.operating_point.values["c_A__minus"] = 1.0
    artifact = analyze_symbolic(spec)
    assert math.isclose(artifact.timescales["tau_rxn"], 1.0 / (1e-3 * 3.0), rel_tol=1e-9)


def test_isothermal_withheld_for_surface_heating():
    # A surface_heat_flux rate law is an external heat source.
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="surface_heat_flux", target_field="T", domain_or_interface="catalytic", expr="q_flux")
    )
    artifact = analyze_symbolic(spec)
    assert not any(reduction.id == "isothermal" for reduction in artifact.physics_reductions)

    # A non-zero thermal Neumann BC is an external heat flux.
    spec = _sample_sensor_spec()
    spec.bcs.append(BCSpec(field="T", boundary="bottom", kind="neumann", expr="q_flux"))
    artifact = analyze_symbolic(spec)
    assert not any(reduction.id == "isothermal" for reduction in artifact.physics_reductions)

    # A non-zero thermal boundary_flux rate law is boundary heating too.
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="boundary_flux", target_field="T", domain_or_interface="outlet", expr="q_flux")
    )
    artifact = analyze_symbolic(spec)
    assert not any(reduction.id == "isothermal" for reduction in artifact.physics_reductions)

    # A non-zero thermal bulk_source rate law is volumetric heating too.
    spec = _sample_sensor_spec()
    spec.rate_laws.append(
        RateLawSpec(kind="bulk_source", target_field="T", domain_or_interface="film", expr="q_vol")
    )
    artifact = analyze_symbolic(spec)
    assert not any(reduction.id == "isothermal" for reduction in artifact.physics_reductions)


def test_thermal_robin_alias_and_si_transfer_coefficient():
    spec = _sample_sensor_spec()
    spec.parameters.append(ParameterDecl(name="h_conv", value=10000.0, unit="mW/(m^2*K)", role="material"))
    for bc in spec.bcs:
        if bc.field == "T" and bc.kind == "robin":
            bc.field = "temperature"
            bc.htc = parse_expr("h_conv")
    # Remove the h_T parameter so Bi_T can only come from the aliased Robin BC.
    spec.parameters = [parameter for parameter in spec.parameters if parameter.name != "h_T"]

    ok, issues, _ = validate_spec(spec)
    assert ok, issues

    artifact = analyze_symbolic(spec)
    assert math.isclose(artifact.dimensionless_numbers["Bi_T"], 10.0 * 1e-5 / 0.6, rel_tol=1e-9)
    # The validator-supported alias renders as the canonical T symbol.
    assert artifact.equations["bc_3_temperature_outlet"].startswith("-k ")


def test_surface_equation_includes_diffusion_when_nonzero():
    spec = _sample_sensor_spec()
    spec.surface_fields[0].surface_diffusivity = parse_expr("1e-12")
    artifact = analyze_symbolic(spec)
    assert "\\nabla_\\Gamma" in artifact.equations["surface_theta"]

    zero_spec = _sample_sensor_spec()
    zero_artifact = analyze_symbolic(zero_spec)
    assert "\\nabla_\\Gamma" not in zero_artifact.equations["surface_theta"]


def test_velocity_selection_requires_compatible_units():
    spec = _sample_sensor_spec()
    spec.parameters = [parameter for parameter in spec.parameters if parameter.name != "v_flow"]
    spec.parameters.append(ParameterDecl(name="u", value=5.0, unit="J/mol", role="material"))
    artifact = analyze_symbolic(spec)
    assert artifact.dimensionless_numbers["Pe"] == 0.0

    spec = _sample_sensor_spec()
    spec.parameters = [parameter for parameter in spec.parameters if parameter.name != "v_flow"]
    spec.parameters.append(ParameterDecl(name="u", value=0.01, unit="cm/s", role="operating"))
    artifact = analyze_symbolic(spec)
    assert math.isclose(artifact.dimensionless_numbers["Pe"], 1.0, rel_tol=1e-9)


# ---------------------------------------------------------------------------
# Fix round: structural completeness, unknown observables, SI operating point
# ---------------------------------------------------------------------------


def test_validate_spec_rejects_an_empty_or_incomplete_project():
    """``spec_validate`` must fail closed on a draft that cannot be solved."""
    ok, issues, si_params = validate_spec(ProjectSpec())
    assert ok is False
    codes = _codes(issues)
    assert "missing_subdomains" in codes
    assert "missing_fields" in codes
    assert "missing_characteristic_length" in codes
    # The SI view is still produced (never raises) so callers can inspect it.
    assert si_params["T_operating"] == pytest.approx(298.15)

    # A spec with a subdomain and a field but no length scale is still invalid.
    partial = ProjectSpec(
        subdomains=[SubdomainSpec(name="film")],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A", domains=["film"], diffusivity=1e-9, initial_value=1.0
            )
        ],
    )
    ok, issues, _ = validate_spec(partial)
    assert not ok
    assert "missing_characteristic_length" in _codes(issues)
    assert "missing_subdomains" not in _codes(issues)
    assert "missing_fields" not in _codes(issues)

    # ... and a surface-only model is a solvable field set.
    surface_only = _sample_sensor_spec()
    surface_only.bulk_fields = []
    surface_only.thermal = ThermalSpec(enabled=False)
    ok, issues, _ = validate_spec(surface_only)
    assert "missing_fields" not in _codes(issues)


def test_unknown_observable_references_are_errors_not_warnings():
    spec = _sample_sensor_spec()
    spec.observables[0].field = "c_missing"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    issue = next(item for item in issues if item.code == "unknown_field")
    assert issue.severity == "error"

    spec = _sample_sensor_spec()
    spec.observables[1].region = "nowhere"
    ok, issues, _ = validate_spec(spec)
    assert not ok
    issue = next(item for item in issues if item.code == "unknown_region")
    assert issue.severity == "error"


def _temperature_spec(**overrides) -> ProjectSpec:
    """Minimal 1D slab with no temperature parameter, so the operating point wins."""
    return ProjectSpec(
        name="temperature-precedence",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(L_x=1.0e-3, area=1.0e-6),
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A", domains=["Slab"], diffusivity="D_A", initial_value=1.0
            )
        ],
        parameters=[ParameterDecl(name="D_A", value=1e-9, unit="m^2/s")],
        operating_point=OperatingPointSpec(**overrides),
        t_end=1.0,
    )


def test_operating_point_temperature_is_converted_to_kelvin():
    # 350 K declared directly on the operating point.
    ok, issues, si = validate_spec(_temperature_spec(temperature=350.0))
    assert ok, issues
    assert si["T_operating"] == pytest.approx(350.0)

    # A declared T_operating parameter wins over the operating point ...
    declared = _temperature_spec(temperature=350.0)
    declared.parameters.append(
        ParameterDecl(name="T_operating", value=320.0, unit="K", role="operating")
    )
    ok, issues, si = validate_spec(declared)
    assert ok, issues
    assert si["T_operating"] == pytest.approx(320.0)

    # ... as does the historical T0 alias.
    alias = _temperature_spec(temperature=350.0)
    alias.parameters.append(ParameterDecl(name="T0", value=310.0, unit="K"))
    ok, issues, si = validate_spec(alias)
    assert ok, issues
    assert si["T_operating"] == pytest.approx(310.0)

    # An offset operating-point unit is converted to absolute kelvin.
    ok, _issues, si = validate_spec(
        _temperature_spec(temperature=25.0, units={"temperature": "degC"})
    )
    assert si["T_operating"] == pytest.approx(298.15, rel=1e-12)


def test_parameter_value_to_si_converts_declared_units():
    from physim_mcp.symbolic.pint_checker import parameter_value_to_si

    spec = _sample_sensor_spec(conc_unit="umol/L", conc_val=1000.0)
    assert parameter_value_to_si(spec, "c_bulk", 1000.0) == pytest.approx(1.0, rel=1e-12)
    # gamma_max declared only on the surface field is known too.
    assert parameter_value_to_si(spec, "gamma_max", 1.0e6) == pytest.approx(
        1.0e6, rel=1e-12
    )
    # Unknown names pass through unchanged (geometry sweep values).
    assert parameter_value_to_si(spec, "film_h", 2.5) == pytest.approx(2.5)
