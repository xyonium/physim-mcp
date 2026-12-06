"""Task 4 acceptance tests: deterministic UFL codegen, override validation, protocol.

The numerical test assembles the generated residual on a real DOLFINx mesh and
compares it against an independent, high-order SymPy/quadrature evaluation of
the same truncated weak form.  The finite-difference directional derivative is
then compared against the Jacobian produced by ``ufl.derivative``.
"""

from __future__ import annotations

import math
from pathlib import Path

import numpy as np
import pytest
import sympy
import ufl
from dolfinx import fem, mesh as dmesh
from mpi4py import MPI

import dolfinx.fem.petsc  # noqa: F401  (registers the PETSc assembly wrappers)

from physim_mcp.schemas.spec import (
    BCSpec,
    BoundarySpec,
    BulkFieldSpec,
    InterfaceSideSpec,
    ObservableSpec,
    ParameterDecl,
    ProjectSpec,
    RateLawSpec,
    SubdomainSpec,
    SurfaceFieldSpec,
    ThermalSpec,
)
from physim_mcp.solver.protocol import (
    AdapterRegistry,
    FormBundle,
    FormContext,
    ResidualBlock,
    ScalarODEBlock,
    SolverAdapter,
)
from physim_mcp.symbolic.override import validate_and_save_override
from physim_mcp.symbolic.ufl_codegen import generate_weak_form_source, load_weak_form_module

# ---------------------------------------------------------------------------
# Specs used by the tests
# ---------------------------------------------------------------------------


def _axisymmetric_michaelis_menten_spec() -> ProjectSpec:
    """Nonlinear Michaelis-Menten + Arrhenius in a 2D axisymmetric domain."""
    return ProjectSpec(
        name="axisym-michaelis-menten",
        domain="sensor_rd",
        dimension=2,
        coordinate_system="axisymmetric",
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-6, unit="m^2/s"),
            ParameterDecl(name="k_mm", value=2.0, unit="mol/(m^3*s)"),
            ParameterDecl(name="K_M", value=0.5, unit="mol/m^3"),
            ParameterDecl(name="Ea", value=1000.0, unit="J/mol"),
            ParameterDecl(name="R_gas", value=8.314, unit="J/(mol*K)"),
            ParameterDecl(name="T", value=300.0, unit="K"),
        ],
        subdomains=[SubdomainSpec(name="Omega", physical_tag=1)],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Omega"],
                diffusivity="D_A",
                initial_value=1.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Omega",
                name="michaelis_menten",
                expr="-k_mm * c_A / (K_M + c_A) * exp(-Ea / (R_gas * T))",
            )
        ],
        t_end=2.0,
        dt=0.25,
    )


def _two_domain_interface_spec() -> ProjectSpec:
    """Two subdomains + internal interface + surface coverage species."""
    return ProjectSpec(
        name="two-domain-interface",
        domain="sensor_rd",
        dimension=2,
        coordinate_system="cartesian",
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="D_s", value=1.0e-12, unit="m^2/s"),
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="k_cat", value=1.0e-4, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
        ],
        subdomains=[
            SubdomainSpec(name="Film", physical_tag=1),
            SubdomainSpec(name="Substrate", physical_tag=2),
        ],
        boundaries=[BoundarySpec(name="electrode", physical_tag=3)],
        interfaces=[
            InterfaceSideSpec(
                name="gamma",
                plus_domain="Film",
                minus_domain="Substrate",
                species_sides={"c_A": "plus"},
                coupling="one_sided_exchange",
                physical_tag=10,
            )
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Film"],
                diffusivity="D_A",
                initial_value=1.0,
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="gamma",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
                surface_diffusivity="D_s",
                initial_value=0.0,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="boundary_flux",
                target_field="c_A",
                domain_or_interface="gamma",
                side="plus",
                expr="k_ads * c_A * (1 - theta) - k_des * theta",
            ),
            RateLawSpec(
                kind="surface_source",
                target_field="theta",
                domain_or_interface="gamma",
                expr="-k_cat * theta",
            ),
        ],
        t_end=1.0,
        dt=0.1,
    )


def _exterior_surface_spec() -> ProjectSpec:
    """Bulk species plus a coverage species on an exterior boundary."""
    base = _two_domain_interface_spec()
    surface = SurfaceFieldSpec(
        name="theta_s",
        interface="electrode",
        representation="coverage",
        gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
        surface_diffusivity="D_s",
        initial_value=0.0,
    )
    return base.model_copy(
        update={
            "surface_fields": [surface],
            "rate_laws": [
                RateLawSpec(
                    kind="boundary_flux",
                    target_field="c_A",
                    domain_or_interface="electrode",
                    expr="k_ads * c_A * (1 - theta_s)",
                ),
                RateLawSpec(
                    kind="surface_source",
                    target_field="theta_s",
                    domain_or_interface="electrode",
                    expr="-k_cat * theta_s",
                ),
            ],
            "observables": [
                ObservableSpec(
                    name="c_avg", kind="volume_average", field="c_A", region="Film"
                ),
                ObservableSpec(
                    name="theta_avg",
                    kind="surface_average",
                    field="theta_s",
                    region="electrode",
                ),
                ObservableSpec(
                    name="I_electrode",
                    kind="boundary_flux",
                    field="c_A",
                    region="electrode",
                ),
            ],
        }
    )


def _1d_point_surface_spec() -> ProjectSpec:
    """1D slab with a 0D point-bound coverage species."""
    return ProjectSpec(
        name="1d-point-theta",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="k_cat", value=1.0e-4, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[BoundarySpec(name="electrode", physical_tag=2, predicate={"x": 1.0e-3})],
        bulk_fields=[
            BulkFieldSpec(name="c_A", domains=["Slab"], diffusivity="D_A", initial_value=1.0)
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="electrode",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="boundary_flux",
                target_field="c_A",
                domain_or_interface="electrode",
                expr="k_ads * c_A * (1 - theta) - k_des * theta",
            ),
            RateLawSpec(
                kind="surface_source",
                target_field="theta",
                domain_or_interface="electrode",
                expr="-k_cat * theta",
            ),
        ],
        t_end=1.0,
        dt=0.1,
    )


# ---------------------------------------------------------------------------
# Independent SymPy/quadrature reference
# ---------------------------------------------------------------------------


def _gauss_triangle_rule(order: int = 20) -> tuple[np.ndarray, np.ndarray]:
    """Collapsed Gauss-Legendre rule on the reference triangle."""
    gx, gw = np.polynomial.legendre.leggauss(order)
    u = 0.5 * (gx + 1.0)
    wu = 0.5 * gw
    points: list[tuple[float, float]] = []
    weights: list[float] = []
    for i, (ui, wi) in enumerate(zip(u, wu)):
        for j, (vj, wj) in enumerate(zip(u, wu)):
            points.append((float(ui), float(vj)))
            weights.append(float(wi * wj * (1.0 - ui)))
    return np.asarray(points), np.asarray(weights)


def _affine_coefficients(points: np.ndarray, values: np.ndarray) -> tuple[float, float, float]:
    """Coefficients ``(a, b, c)`` of ``a + b*x + c*y`` through three vertices."""
    matrix = np.asarray([[1.0, point[0], point[1]] for point in points], dtype=float)
    a, b, c = np.linalg.solve(matrix, np.asarray(values, dtype=float))
    return float(a), float(b), float(c)


def _reference_residual(
    mesh,
    u: fem.Function,
    u_n: fem.Function,
    dt: float,
    params: dict[str, float],
    *,
    radial_weight: bool,
) -> np.ndarray:
    """Exact high-order quadrature of the generated truncated weak form."""
    x, y = sympy.symbols("x y")
    quadrature_points, quadrature_weights = _gauss_triangle_rule(20)
    tdim = mesh.topology.dim
    dofmap = u.function_space.dofmap
    num_dofs = u.function_space.dofmap.index_map.size_local
    reference = np.zeros(num_dofs, dtype=float)

    d_a = params["D_A"]
    k_mm = params["k_mm"]
    k_m = params["K_M"]
    arrhenius = math.exp(-params["Ea"] / (params["R_gas"] * params["T"]))

    geometry = mesh.geometry
    for cell in range(mesh.topology.index_map(tdim).size_local):
        vertices = geometry.x[geometry.dofmaps[0][cell]][:, :2]
        physical_points = (
            vertices[0]
            + quadrature_points[:, 0:1] * (vertices[1] - vertices[0])
            + (quadrature_points[:, 1] * (1.0 - quadrature_points[:, 0]))[:, None]
            * (vertices[2] - vertices[0])
        )
        jacobian = np.asarray(
            [[*(vertices[1] - vertices[0])], [*(vertices[2] - vertices[0])]], dtype=float
        )
        area_jacobian = abs(float(np.linalg.det(jacobian)))
        cell_weights = quadrature_weights * area_jacobian
        cell_dofs = dofmap.cell_dofs(cell)
        u_values = u.x.array[cell_dofs]
        u_n_values = u_n.x.array[cell_dofs]
        u_coeffs = _affine_coefficients(vertices, u_values)
        u_n_coeffs = _affine_coefficients(vertices, u_n_values)

        u_expr = u_coeffs[0] + u_coeffs[1] * x + u_coeffs[2] * y
        u_n_expr = u_n_coeffs[0] + u_n_coeffs[1] * x + u_n_coeffs[2] * y
        rate_expr = -k_mm * u_expr / (k_m + u_expr) * arrhenius

        for local_dof in range(len(cell_dofs)):
            phi_coeffs = _affine_coefficients(
                vertices, np.eye(len(cell_dofs))[local_dof]
            )
            phi_expr = phi_coeffs[0] + phi_coeffs[1] * x + phi_coeffs[2] * y
            integrand = sympy.simplify(
                ((u_expr - u_n_expr) / dt) * phi_expr
                + d_a
                * (u_coeffs[1] * phi_coeffs[1] + u_coeffs[2] * phi_coeffs[2])
                - rate_expr * phi_expr
            )
            if radial_weight:
                integrand = integrand * 2 * sympy.pi * x
            function = sympy.lambdify((x, y), integrand, "numpy")
            value = 0.0
            for point, weight in zip(physical_points, cell_weights):
                value += weight * float(function(point[0], point[1]))
            reference[cell_dofs[local_dof]] += value
    return reference


# ---------------------------------------------------------------------------
# Tests
# ---------------------------------------------------------------------------


def test_sympy_ufl_numerical_agreement_and_jacobian_fd(tmp_path: Path) -> None:
    spec = _axisymmetric_michaelis_menten_spec()

    source, weak_form_hash = generate_weak_form_source(spec)
    source_again, weak_form_hash_again = generate_weak_form_source(spec)
    assert source == source_again
    assert weak_form_hash == weak_form_hash_again
    assert len(weak_form_hash) == 64
    assert "def build_forms(ctx: FormContext) -> FormBundle:" in source
    assert 'ctx.params["D_A"]' in source
    assert "ufl.conditional(ufl.lt(" in source
    assert "2 * ufl.pi * ufl.SpatialCoordinate(ctx.mesh)[0]" in source
    assert "def build_forms(ctx: FormContext) -> FormBundle:" in source

    weak_form_path = tmp_path / "weak_form.py"
    weak_form_path.write_text(source)
    build_forms = load_weak_form_module(weak_form_path)

    mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 2, 2)
    tdim = mesh.topology.dim
    num_cells = mesh.topology.index_map(tdim).size_local
    cell_indices = np.arange(num_cells, dtype=np.int32)
    cell_tags = dmesh.meshtags(
        mesh, tdim, cell_indices, np.full(num_cells, 1, dtype=np.int32)
    )
    # The reference below is exact to ~1e-15; raise the assembly quadrature so
    # the rational Michaelis-Menten integrand is integrated to the same order
    # and the comparison isolates code-generation correctness.
    dx_parent = ufl.Measure(
        "dx",
        domain=mesh,
        subdomain_data=cell_tags,
        metadata={"quadrature_degree": 16},
    )

    space = fem.functionspace(mesh, ("Lagrange", 1))
    u = fem.Function(space)
    u.interpolate(lambda p: 1.0 + 0.5 * p[0] + 0.25 * p[1] + 0.125 * p[0] * p[1])
    u_n = fem.Function(space)
    u_n.interpolate(lambda p: 1.0 - 0.1 * p[0] + 0.05 * p[1])
    test_function = ufl.TestFunction(space)

    parameter_values = {"D_A": 1.0e-6, "k_mm": 2.0, "K_M": 0.5, "Ea": 1000.0, "R_gas": 8.314, "T": 300.0}
    params = {name: fem.Constant(mesh, np.float64(value)) for name, value in parameter_values.items()}
    dt = fem.Constant(mesh, np.float64(0.25))

    context = FormContext(
        mesh=mesh,
        submeshes={},
        entity_maps=[],
        cell_tags=cell_tags,
        facet_tags=None,
        dx_parent=dx_parent,
        ds_parent=ufl.Measure("ds", domain=mesh),
        dS_interfaces={},
        dx_surfaces={},
        spaces={"c_A": space},
        functions={"c_A": u},
        prev_functions={"c_A": u_n},
        test_functions={"c_A": test_function},
        params=params,
        dt=dt,
        coordinate_system="axisymmetric",
        area_scale=1.0,
        is_steady=False,
        point_scalar_values={},
        cell_tag_ids={"Omega": 1},
        facet_tag_ids={},
    )
    bundle = build_forms(context)
    assert isinstance(bundle, FormBundle)
    assert bundle.custom_unverified is False
    assert bundle.unknowns == [u]
    assert len(bundle.residual_blocks) == 1
    assert bundle.residual_blocks[0].unknown_name == "c_A"
    assert len(bundle.residual_blocks[0].terms) >= 3
    assert bundle.scalar_ode_blocks == []

    residual = bundle.residual_blocks[0].terms[0]
    for term in bundle.residual_blocks[0].terms[1:]:
        residual = residual + term
    assembled = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(residual))
    assembled.assemble()

    reference = _reference_residual(
        mesh, u, u_n, 0.25, parameter_values, radial_weight=True
    )
    np.testing.assert_allclose(assembled.array, reference, rtol=0.0, atol=1.0e-10)

    # Directional finite-difference Jacobian vs. ufl.derivative.
    direction = fem.Function(space)
    direction.interpolate(lambda p: 0.3 + 0.2 * p[0] - 0.1 * p[1])
    jacobian = ufl.derivative(residual, u, direction)
    jacobian_vector = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(jacobian))
    jacobian_vector.assemble()

    base = u.x.array.copy()
    direction_values = direction.x.array.copy()
    epsilon = 1.0e-6
    u.x.array[:] = base + epsilon * direction_values
    plus_vector = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(residual))
    plus_vector.assemble()
    u.x.array[:] = base - epsilon * direction_values
    minus_vector = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(residual))
    minus_vector.assemble()
    u.x.array[:] = base

    finite_difference = (plus_vector.array - minus_vector.array) / (2.0 * epsilon)
    np.testing.assert_allclose(
        finite_difference, jacobian_vector.array, rtol=1.0e-6, atol=1.0e-8
    )


def test_generated_source_reductions_interface_and_1d(tmp_path: Path) -> None:
    # Isothermal + steady-state reductions must remove the thermal unknown and
    # every time-derivative term while keeping the constant operating temperature.
    thermal_spec = _axisymmetric_michaelis_menten_spec()
    thermal_spec = thermal_spec.model_copy(
        update={
            "parameters": [
                parameter for parameter in thermal_spec.parameters if parameter.name != "T"
            ],
            "thermal": ThermalSpec(
                enabled=True,
                initial_value=310.0,
                rho=1000.0,
                cp=1000.0,
                k=0.6,
            ),
        }
    )
    transient_source, transient_hash = generate_weak_form_source(thermal_spec)
    assert 'ctx.functions["T"]' in transient_source
    assert "/ ctx.dt" in transient_source
    assert "ctx.params[\"T_operating\"]" not in transient_source

    reduced_source, reduced_hash = generate_weak_form_source(
        thermal_spec, accepted_reductions=["isothermal", "steady_state"]
    )
    assert reduced_hash != transient_hash
    assert 'ctx.functions["T"]' not in reduced_source
    assert "/ ctx.dt" not in reduced_source
    # The isothermal temperature is the live operating-point scalar (so it can
    # be swept); a hard-coded literal would freeze 310 K / 298.15 K.
    assert 'ctx.params["T_operating"]' in reduced_source
    assert "310" not in reduced_source

    interface_spec = _two_domain_interface_spec()
    interface_source, _ = generate_weak_form_source(interface_spec)
    assert 'ctx.functions["c_A"]("+")' in interface_source
    assert 'ctx.test_functions["c_A"]("+")' in interface_source
    # UFL requires the interior-facet *argument* q to be restricted; the
    # surface coefficient theta stays unrestricted (single-valued submesh).
    assert 'ctx.test_functions["theta"]("+")' in interface_source
    assert 'ctx.functions["theta"]("' not in interface_source
    assert 'ctx.dS_interfaces["gamma"]' in interface_source
    assert 'ctx.dx_surfaces["gamma"]' in interface_source
    # Surface diffusion uses a live per-submesh Constant (FFCx cannot mix
    # parent-mesh Constants into facet-submesh integrals).
    assert '_submesh_param(ctx, "gamma", "D_s")' in interface_source
    assert "ScalarODEBlock(" not in interface_source
    assert interface_source.count("ResidualBlock(") == 2  # c_A and theta

    point_spec = _1d_point_surface_spec()
    point_source, _ = generate_weak_form_source(point_spec)
    assert "ScalarODEBlock(" in point_source
    assert 'interface="electrode"' in point_source
    assert "ctx.area_scale" in point_source
    assert "ctx.dS_interfaces" not in point_source
    assert "def _theta_rate(values):" in point_source

    # The generated 1D module must still import and return a FormBundle.
    point_path = tmp_path / "weak_form_1d.py"
    point_path.write_text(point_source)
    point_builder = load_weak_form_module(point_path)
    interval = dmesh.create_interval(
        MPI.COMM_WORLD, 4, np.asarray([0.0, 1.0e-3])
    )
    interval_space = fem.functionspace(interval, ("Lagrange", 1))
    interval_u = fem.Function(interval_space)
    interval_u.interpolate(lambda p: 1.0 + 0.0 * p[0])
    interval_un = fem.Function(interval_space)
    interval_un.x.array[:] = interval_u.x.array
    interval_params = {
        "D_A": fem.Constant(interval, np.float64(1.0e-9)),
        "k_ads": fem.Constant(interval, np.float64(1.0e-4)),
        "k_des": fem.Constant(interval, np.float64(1.0e-3)),
        "Gamma_max": fem.Constant(interval, np.float64(1.0e-5)),
        "k_cat": fem.Constant(interval, np.float64(1.0e-4)),
    }
    point_context = FormContext(
        mesh=interval,
        submeshes={},
        entity_maps=[],
        cell_tags=None,
        facet_tags=None,
        dx_parent=ufl.Measure("dx", domain=interval),
        ds_parent=ufl.Measure("ds", domain=interval),
        dS_interfaces={},
        dx_surfaces={},
        spaces={"c_A": interval_space, "theta": interval_space},
        functions={"c_A": interval_u, "theta": fem.Function(interval_space)},
        prev_functions={"c_A": interval_un, "theta": fem.Function(interval_space)},
        test_functions={"c_A": ufl.TestFunction(interval_space)},
        params=interval_params,
        dt=0.1,
        coordinate_system="planar",
        area_scale=2.0e-6,
        is_steady=False,
        point_scalar_values={"theta": fem.Constant(interval, np.float64(0.2))},
        cell_tag_ids={"Slab": 1},
        facet_tag_ids={"electrode": 2},
    )
    point_bundle = point_builder(point_context)
    assert isinstance(point_bundle, FormBundle)
    assert len(point_bundle.scalar_ode_blocks) == 1
    block = point_bundle.scalar_ode_blocks[0]
    assert isinstance(block, ScalarODEBlock)
    assert block.name == "theta"
    assert block.interface == "electrode"
    assert block.representation == "coverage"
    assert block.gamma_max_param == "Gamma_max"
    assert block.point_coord == pytest.approx(1.0e-3)
    assert block.flux_minus_fn is None
    values = {"c_A": 1.0, "theta": 0.2}
    assert float(block.rate_fn(values)) == pytest.approx(-1.0e-4 * 0.2)
    assert float(block.flux_plus_fn(values)) == pytest.approx(
        1.0e-4 * 1.0 * (1.0 - 0.2) - 1.0e-3 * 0.2
    )


def test_weak_form_override_validation_and_custom_unverified(tmp_path: Path) -> None:
    bad_syntax = "def build_forms(ctx):\n    return ("
    with pytest.raises(ValueError, match="syntax"):
        validate_and_save_override(bad_syntax, tmp_path / "bad.py")

    bad_signature = "def wrong_name(x): return x"
    with pytest.raises(ValueError, match="build_forms"):
        validate_and_save_override(bad_signature, tmp_path / "wrong.py")

    good_override = '''
import ufl
from physim_mcp.solver.protocol import FormBundle, ResidualBlock

def build_forms(ctx):
    u = ctx.functions["c_A"]
    v = ctx.test_functions["c_A"]
    D = ctx.params["D_A"]
    F = ufl.inner(D * ufl.grad(u), ufl.grad(v)) * ctx.dx_parent
    return FormBundle(
        unknowns=[u],
        residual_blocks=[ResidualBlock(unknown_name="c_A", terms=[F])],
        bcs=[],
        entity_maps=list(ctx.entity_maps),
        scalar_ode_blocks=[],
        observables={},
        conservation_terms=None,
        custom_unverified=True,
    )
'''
    weak_form_hash, issues = validate_and_save_override(
        good_override, tmp_path / "override.py"
    )
    assert weak_form_hash
    assert not any(issue.severity == "error" for issue in issues)
    assert (tmp_path / "override.py").read_text() == good_override

    dangerous = "import subprocess\n\ndef build_forms(ctx):\n    return None\n"
    dangerous_hash, dangerous_issues = validate_and_save_override(
        dangerous, tmp_path / "dangerous.py"
    )
    assert dangerous_hash
    assert any(issue.severity == "error" for issue in dangerous_issues)
    assert not (tmp_path / "dangerous.py").exists()

    dry_run_failure = '''
def build_forms(ctx):
    return ctx.functions["not_declared"]
'''
    _, dry_run_issues = validate_and_save_override(
        dry_run_failure, tmp_path / "dry_run.py"
    )
    assert any(issue.severity == "error" for issue in dry_run_issues)
    assert not (tmp_path / "dry_run.py").exists()

    dynamic_exec = '''
def build_forms(ctx):
    eval("1 + 1")
    return None
'''
    _, eval_issues = validate_and_save_override(dynamic_exec, tmp_path / "eval.py")
    assert any(issue.code == "override_call" for issue in eval_issues)
    assert not (tmp_path / "eval.py").exists()

    star_import = "from ufl import *\n\ndef build_forms(ctx):\n    return None\n"
    _, star_issues = validate_and_save_override(star_import, tmp_path / "star.py")
    assert any(issue.code == "override_import" for issue in star_issues)
    assert not (tmp_path / "star.py").exists()


def test_solver_adapter_protocol_and_registry() -> None:
    class DummyAdapter:
        name = "dummy"
        supported_domains = ("sensor_rd",)
        execution_mode = "native"

        def validate_spec(self, spec):
            return []

        def prepare_run(self, spec, mesh, symbolic, run_dir):
            raise NotImplementedError

        def execute(self, plan, progress_cb):
            raise NotImplementedError

    adapter = DummyAdapter()
    assert isinstance(adapter, SolverAdapter)

    registry = AdapterRegistry()
    registry.register(adapter)
    assert registry.get("dummy") is adapter
    assert registry.find_for_domain("sensor_rd") is adapter
    with pytest.raises(KeyError):
        registry.get("missing")
    with pytest.raises(LookupError):
        registry.find_for_domain("structural")
    with pytest.raises(ValueError):
        registry.register(DummyAdapter())

    bundle = FormBundle(
        unknowns=[],
        residual_blocks=[ResidualBlock(unknown_name="c_A", terms=[object()])],
        bcs=[],
        entity_maps=[],
        scalar_ode_blocks=[],
        observables={},
        conservation_terms=None,
    )
    assert bundle.custom_unverified is False
    assert bundle.residual_blocks[0].unknown_name == "c_A"


def test_generated_modules_pass_override_dry_run(tmp_path: Path) -> None:
    """Generated modules must build against the synthetic Gate-A FormContext."""
    specs = [
        _axisymmetric_michaelis_menten_spec(),
        _two_domain_interface_spec(),
        _two_domain_interface_spec().model_copy(
            update={"coordinate_system": "axisymmetric"}
        ),
        _exterior_surface_spec(),
        _axisymmetric_michaelis_menten_spec().model_copy(
            update={
                "boundaries": [BoundarySpec(name="inlet", physical_tag=7)],
                "bcs": [
                    BCSpec(field="c_A", boundary="inlet", kind="dirichlet", expr="1.5")
                ],
            }
        ),
        _1d_point_surface_spec(),
    ]
    for spec in specs:
        source, _ = generate_weak_form_source(spec)
        target = tmp_path / f"weak_form_{spec.name.replace('-', '_')}.py"
        digest, issues = validate_and_save_override(source, target, spec=spec)
        errors = [issue for issue in issues if issue.severity == "error"]
        assert digest
        assert not errors, [issue.message for issue in errors]
        # A generated module is not a user override, so the "mark unverified"
        # advisory is expected; the module itself must have been saved.
        assert target.read_text() == source


def test_dirichlet_bc_observables_and_conservation_weights(tmp_path: Path) -> None:
    spec = _axisymmetric_michaelis_menten_spec().model_copy(
        update={
            "boundaries": [BoundarySpec(name="inlet", physical_tag=7)],
            "bcs": [BCSpec(field="c_A", boundary="inlet", kind="dirichlet", expr="1.5")],
            "observables": [
                ObservableSpec(
                    name="c_avg",
                    kind="volume_average",
                    field="c_A",
                    region="Omega",
                    unit="mol/m^3",
                ),
                ObservableSpec(
                    name="I_inlet",
                    kind="boundary_flux",
                    field="c_A",
                    region="inlet",
                    unit="mol/(m^2*s)",
                    scale=2.0,
                ),
            ],
        }
    )
    source, _ = generate_weak_form_source(spec)
    assert "import dolfinx.fem" in source
    assert '_make_dirichlet(ctx, "c_A", "inlet", (1.5))' in source

    mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 2, 2)
    mesh.topology.create_entities(1)
    facets = dmesh.locate_entities_boundary(mesh, 1, lambda p: np.isclose(p[0], 0.0))
    facet_tags = dmesh.meshtags(
        mesh, 1, facets, np.full(len(facets), 7, dtype=np.int32)
    )
    cell_tags = dmesh.meshtags(
        mesh,
        2,
        np.arange(mesh.topology.index_map(2).size_local, dtype=np.int32),
        np.full(mesh.topology.index_map(2).size_local, 1, dtype=np.int32),
    )
    space = fem.functionspace(mesh, ("Lagrange", 1))
    parameters = {
        "D_A": 1.0e-6,
        "k_mm": 2.0,
        "K_M": 0.5,
        "Ea": 1000.0,
        "R_gas": 8.314,
        "T": 300.0,
    }
    context = FormContext(
        mesh=mesh,
        cell_tags=cell_tags,
        facet_tags=facet_tags,
        dx_parent=ufl.Measure(
            "dx",
            domain=mesh,
            subdomain_data=cell_tags,
            metadata={"quadrature_degree": 4},
        ),
        ds_parent=ufl.Measure("ds", domain=mesh, subdomain_data=facet_tags),
        spaces={"c_A": space},
        functions={"c_A": fem.Function(space)},
        prev_functions={"c_A": fem.Function(space)},
        test_functions={"c_A": ufl.TestFunction(space)},
        params={
            name: fem.Constant(mesh, np.float64(value))
            for name, value in parameters.items()
        },
        dt=fem.Constant(mesh, np.float64(0.25)),
        coordinate_system="axisymmetric",
        cell_tag_ids={"Omega": 1},
        facet_tag_ids={"inlet": 7},
    )
    path = tmp_path / "weak_form_bc.py"
    path.write_text(source)
    bundle = load_weak_form_module(path)(context)

    assert len(bundle.bcs) == 1
    assert isinstance(bundle.bcs[0], fem.DirichletBC)
    assert bundle.observables["c_avg"]["average"] is True
    assert "x[0]" in str(bundle.observables["c_avg"]["expr"])  # 2*pi*r weight
    assert bundle.observables["I_inlet"]["scale"] == 2.0
    assert "x[0]" in str(bundle.observables["I_inlet"]["expr"])  # 2*pi*r weight
    assert bundle.conservation_terms is not None
    assert "bulk_c_A_inventory" in bundle.conservation_terms
    assert "x[0]" in str(bundle.conservation_terms["bulk_c_A_inventory"])
    assert "2 * ufl.pi" in source


def test_interface_surface_coupling_signs_and_restrictions() -> None:
    source, _ = generate_weak_form_source(_two_domain_interface_spec())

    # Bulk plus-side flux: F_{c,+} += int_Gamma J v_c^+ dS (positive J leaves +).
    assert 'ctx.functions["c_A"]("+")' in source
    assert 'ctx.test_functions["c_A"]("+")' in source
    # Surface balance: Gamma_max (theta - theta_n)/dt - Gamma_max S - J.
    assert 'ctx.params["Gamma_max"]) * ((ctx.functions["theta"] - ctx.prev_functions["theta"]) / ctx.dt)' in source
    assert '-(-ctx.params["k_des"] * ctx.functions["theta"] + ctx.functions["c_A"]("+") * ctx.params["k_ads"] * (1 - ctx.functions["theta"])) * ctx.test_functions["theta"]("+")' in source
    # Surface diffusion lives on its own codim-1 measure (multi-domain block).
    assert 'ctx.dx_surfaces["gamma"]' in source
    # theta is single-valued on the facet submesh (no trace restriction); only
    # the interior-facet argument q is restricted, as UFL requires.
    assert 'ctx.functions["theta"]("' not in source
    assert 'ctx.test_functions["theta"]("+")' in source


def test_surface_field_boundary_condition_fails_loudly() -> None:
    spec = _two_domain_interface_spec().model_copy(
        update={
            "bcs": [
                BCSpec(field="theta", boundary="gamma", kind="dirichlet", expr="0.1")
            ]
        }
    )
    with pytest.raises(ValueError, match="surface field"):
        generate_weak_form_source(spec)


def test_1d_area_scaled_residual_and_point_flux(tmp_path: Path) -> None:
    """1D bulk residual uses the cross-section area and couples the point flux."""
    spec = _1d_point_surface_spec()
    source, _ = generate_weak_form_source(spec)
    path = tmp_path / "weak_form_1d_assembly.py"
    path.write_text(source)

    length = 1.0e-3
    area_scale = 2.0e-6
    mesh = dmesh.create_interval(MPI.COMM_WORLD, 4, np.asarray([0.0, length]))
    mesh.topology.create_entities(0)
    cell_tags = dmesh.meshtags(
        mesh,
        1,
        np.arange(mesh.topology.index_map(1).size_local, dtype=np.int32),
        np.full(mesh.topology.index_map(1).size_local, 1, dtype=np.int32),
    )
    facets = dmesh.locate_entities_boundary(
        mesh, 0, lambda p: np.isclose(p[0], length)
    )
    facet_tags = dmesh.meshtags(
        mesh, 0, facets, np.full(len(facets), 2, dtype=np.int32)
    )
    space = fem.functionspace(mesh, ("Lagrange", 1))
    u = fem.Function(space)
    u.interpolate(lambda p: 1.0 + 2.0e3 * p[0])
    u_n = fem.Function(space)
    u_n.interpolate(lambda p: 1.0 + 1.0e3 * p[0])
    theta = fem.Constant(mesh, np.float64(0.2))
    parameters = {"D_A": 1.0e-9, "k_ads": 1.0e-4, "k_des": 1.0e-3, "Gamma_max": 1.0e-5}
    context = FormContext(
        mesh=mesh,
        cell_tags=cell_tags,
        facet_tags=facet_tags,
        dx_parent=ufl.Measure(
            "dx",
            domain=mesh,
            subdomain_data=cell_tags,
            metadata={"quadrature_degree": 8},
        ),
        ds_parent=ufl.Measure("ds", domain=mesh, subdomain_data=facet_tags),
        spaces={"c_A": space},
        functions={"c_A": u},
        prev_functions={"c_A": u_n},
        test_functions={"c_A": ufl.TestFunction(space)},
        params={
            name: fem.Constant(mesh, np.float64(value))
            for name, value in parameters.items()
        },
        dt=fem.Constant(mesh, np.float64(0.1)),
        coordinate_system="planar",
        area_scale=area_scale,
        cell_tag_ids={"Slab": 1},
        facet_tag_ids={"electrode": 2},
        point_scalar_values={"theta": theta},
    )
    bundle = load_weak_form_module(path)(context)
    residual = bundle.residual_blocks[0].terms[0]
    for term in bundle.residual_blocks[0].terms[1:]:
        residual = residual + term
    assembled = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(residual))
    assembled.assemble()

    reference = np.zeros(space.dofmap.index_map.size_local, dtype=float)
    nodes, weights = np.polynomial.legendre.leggauss(20)
    geometry = mesh.geometry
    for cell in range(mesh.topology.index_map(1).size_local):
        vertices = geometry.x[geometry.dofmaps[0][cell]]
        x0, x1 = float(vertices[0][0]), float(vertices[1][0])
        dofs = space.dofmap.cell_dofs(cell)
        u_values = u.x.array[dofs]
        u_n_values = u_n.x.array[dofs]
        u_slope = (u_values[1] - u_values[0]) / (x1 - x0)
        u_n_slope = (u_n_values[1] - u_n_values[0]) / (x1 - x0)
        for local_dof in range(2):
            phi_slope = (1.0 if local_dof == 1 else -1.0) / (x1 - x0)
            value = 0.0
            for node, weight in zip(nodes, weights):
                x = 0.5 * (x1 - x0) * node + 0.5 * (x1 + x0)
                jacobian = 0.5 * (x1 - x0)
                u_here = u_values[0] + u_slope * (x - x0)
                u_n_here = u_n_values[0] + u_n_slope * (x - x0)
                phi = (
                    (x1 - x) / (x1 - x0)
                    if local_dof == 0
                    else (x - x0) / (x1 - x0)
                )
                integrand = ((u_here - u_n_here) / 0.1) * phi
                integrand += parameters["D_A"] * u_slope * phi_slope
                value += weight * jacobian * area_scale * integrand
            reference[dofs[local_dof]] += value

    # Point flux at x = L: +area * J * v(L) with J = k_ads*c*(1-theta) - k_des*theta.
    u_at_point = float(u.x.array[space.dofmap.cell_dofs(mesh.topology.index_map(1).size_local - 1)[1]])
    theta_value = float(theta.value)
    flux = (
        parameters["k_ads"] * u_at_point * (1.0 - theta_value)
        - parameters["k_des"] * theta_value
    )
    last_dof = int(space.dofmap.cell_dofs(mesh.topology.index_map(1).size_local - 1)[1])
    reference[last_dof] += area_scale * flux

    np.testing.assert_allclose(assembled.array, reference, rtol=0.0, atol=1.0e-12)


def test_override_dry_run_compiles_ufl_forms(tmp_path: Path) -> None:
    """A returned FormBundle must contain compiled UFL forms, not bare expressions."""
    template = '''
import ufl
from physim_mcp.solver.protocol import FormBundle, ResidualBlock

def build_forms(ctx):
    u = ctx.functions["c_A"]
    v = ctx.test_functions["c_A"]
    return FormBundle(
        unknowns=[u],
        residual_blocks=[ResidualBlock(unknown_name="c_A", terms=[TERMS])],
        bcs=[],
        entity_maps=list(ctx.entity_maps),
        scalar_ode_blocks=[],
        observables={},
        conservation_terms=None,
        custom_unverified=True,
    )
'''
    unintegrated = template.replace("TERMS", "u * v")
    first = tmp_path / "unintegrated.py"
    digest, issues = validate_and_save_override(unintegrated, first)
    assert digest
    assert [issue for issue in issues if issue.code == "override_form_compile_error"]
    assert not first.exists()

    bare_coefficient = template.replace("TERMS", "u")
    second = tmp_path / "bare.py"
    _, bare_issues = validate_and_save_override(bare_coefficient, second)
    assert any(issue.code == "override_form_compile_error" for issue in bare_issues)
    assert not second.exists()

    uncompilable = template.replace("TERMS", "ufl.Form([])")
    third = tmp_path / "uncompilable.py"
    _, compile_issues = validate_and_save_override(uncompilable, third)
    assert any(issue.code == "override_form_compile_error" for issue in compile_issues)
    assert not third.exists()

    bad_conservation = '''
import ufl
from physim_mcp.solver.protocol import FormBundle, ResidualBlock

def build_forms(ctx):
    u = ctx.functions["c_A"]
    v = ctx.test_functions["c_A"]
    F = ufl.inner(ufl.grad(u), ufl.grad(v)) * ctx.dx_parent
    return FormBundle(
        unknowns=[u],
        residual_blocks=[ResidualBlock(unknown_name="c_A", terms=[F])],
        bcs=[],
        entity_maps=list(ctx.entity_maps),
        scalar_ode_blocks=[],
        observables={},
        conservation_terms={"bad": u * v},
        custom_unverified=True,
    )
'''
    fourth = tmp_path / "bad_conservation.py"
    _, conservation_issues = validate_and_save_override(bad_conservation, fourth)
    assert any(
        issue.code == "override_form_compile_error" for issue in conservation_issues
    )
    assert not fourth.exists()


def test_bulk_conservation_reaction_uses_source_subdomains(tmp_path: Path) -> None:
    """A source active in one subdomain must not leak into the other's inventory."""
    spec = ProjectSpec(
        name="two-domain-bulk-source",
        dimension=2,
        coordinate_system="cartesian",
        parameters=[ParameterDecl(name="k", value=2.0, unit="mol/(m^3*s)")],
        subdomains=[
            SubdomainSpec(name="Left", physical_tag=1),
            SubdomainSpec(name="Right", physical_tag=2),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Left", "Right"],
                diffusivity=0.0,
                initial_value=1.0,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Left",
                expr="k",
            )
        ],
        t_end=1.0,
        dt=0.1,
    )
    source, _ = generate_weak_form_source(spec)
    path = tmp_path / "weak_form_source.py"
    path.write_text(source)

    mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 2, 2)
    cells = np.arange(mesh.topology.index_map(2).size_local, dtype=np.int32)
    midpoints = dmesh.compute_midpoints(mesh, 2, cells)
    cell_values = np.where(midpoints[:, 0] < 0.5, 1, 2).astype(np.int32)
    cell_tags = dmesh.meshtags(mesh, 2, cells, cell_values)
    space = fem.functionspace(mesh, ("Lagrange", 1))
    context = FormContext(
        mesh=mesh,
        cell_tags=cell_tags,
        dx_parent=ufl.Measure(
            "dx",
            domain=mesh,
            subdomain_data=cell_tags,
            metadata={"quadrature_degree": 4},
        ),
        ds_parent=ufl.Measure("ds", domain=mesh),
        spaces={"c_A": space},
        functions={"c_A": fem.Function(space)},
        prev_functions={"c_A": fem.Function(space)},
        test_functions={"c_A": ufl.TestFunction(space)},
        params={"k": fem.Constant(mesh, np.float64(2.0))},
        dt=fem.Constant(mesh, np.float64(0.1)),
        cell_tag_ids={"Left": 1, "Right": 2},
        facet_tag_ids={},
    )
    bundle = load_weak_form_module(path)(context)
    reaction = bundle.conservation_terms["bulk_c_A_reaction"]
    value = dolfinx.fem.assemble_scalar(dolfinx.fem.form(reaction))
    # k=2 over the left half (area 0.5) = 1.0; the full domain would give 2.0.
    assert value == pytest.approx(1.0, rel=1.0e-12)
    assert value != pytest.approx(2.0, rel=1.0e-6)


def test_surface_conservation_flux_is_inward_relative_to_surface(
    tmp_path: Path,
) -> None:
    """Bulk outward flux and surface outward flux are exact opposites."""
    spec = _two_domain_interface_spec()
    source, _ = generate_weak_form_source(spec)
    path = tmp_path / "weak_form_surface_flux.py"
    path.write_text(source)
    builder = load_weak_form_module(path)

    mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 2, 2)
    space = fem.functionspace(mesh, ("Lagrange", 1))
    c_a = fem.Function(space)
    c_a.x.array[:] = 1.0
    theta = fem.Function(space)
    theta.x.array[:] = 0.0
    parameters = {
        "D_A": 1.0e-9,
        "D_s": 1.0e-12,
        "k_ads": 1.0e-4,
        "k_des": 1.0e-3,
        "k_cat": 1.0e-4,
        "Gamma_max": 1.0e-5,
    }
    context = FormContext(
        mesh=mesh,
        submeshes={"gamma": mesh},
        dx_parent=ufl.Measure("dx", domain=mesh),
        ds_parent=ufl.Measure("ds", domain=mesh),
        dS_interfaces={"gamma": ufl.Measure("dS", domain=mesh)},
        dx_surfaces={"gamma": ufl.Measure("dx", domain=mesh)},
        spaces={"c_A": space, "theta": space},
        functions={"c_A": c_a, "theta": theta},
        prev_functions={"c_A": fem.Function(space), "theta": fem.Function(space)},
        test_functions={
            "c_A": ufl.TestFunction(space),
            "theta": ufl.TestFunction(space),
        },
        params={
            name: fem.Constant(mesh, np.float64(value))
            for name, value in parameters.items()
        },
        dt=fem.Constant(mesh, np.float64(0.1)),
        coordinate_system="cartesian",
        cell_tag_ids={"Film": 1, "Substrate": 2},
        facet_tag_ids={"gamma": 10, "electrode": 3},
    )
    bundle = builder(context)
    bulk_flux = dolfinx.fem.assemble_scalar(
        dolfinx.fem.form(bundle.conservation_terms["bulk_c_A_flux_0"])
    )
    surface_flux = dolfinx.fem.assemble_scalar(
        dolfinx.fem.form(bundle.conservation_terms["surface_theta_flux_0"])
    )
    assert bulk_flux > 0.0  # k_ads * c_A * (1 - theta) leaves the bulk
    assert surface_flux == pytest.approx(-bulk_flux, rel=1.0e-12)


def test_surface_diffusivity_rejects_parent_field_dependence() -> None:
    """Field-dependent surface diffusion cannot be represented on the submesh."""
    interface_spec = _two_domain_interface_spec()
    payload = interface_spec.surface_fields[0].model_dump(mode="json")
    payload["surface_diffusivity"] = "c_A"
    surface_field = SurfaceFieldSpec.model_validate(payload)
    spec = interface_spec.model_copy(update={"surface_fields": [surface_field]})
    with pytest.raises(ValueError, match="surface-diffusion"):
        generate_weak_form_source(spec)


def test_surface_diffusivity_parameters_remain_live(tmp_path: Path) -> None:
    """D_s, t and the isothermal operating temperature stay live sweep params."""
    base = _two_domain_interface_spec()
    payload = base.surface_fields[0].model_dump(mode="json")
    payload["surface_diffusivity"] = "D_s * (1 + t) * (T / 300)"
    surface_field = SurfaceFieldSpec.model_validate(payload)
    spec = base.model_copy(
        update={
            "surface_fields": [surface_field],
            "parameters": [
                *base.parameters,
                ParameterDecl(name="T_operating", value=300.0, unit="K"),
            ],
            "accepted_reductions": ["isothermal"],
            "thermal": ThermalSpec(enabled=True, initial_value=300.0),
        }
    )
    source, _ = generate_weak_form_source(spec)
    assert '_submesh_param(ctx, "gamma", "D_s")' in source
    assert '_submesh_param(ctx, "gamma", "t")' in source
    assert '_submesh_param(ctx, "gamma", "T_operating")' in source
    # No parent-mesh Constant may leak into the facet-submesh form.
    assert 'ctx.params["D_s"]' not in source
    assert 'ctx.params["t"]' not in source
    assert 'ctx.params["T_operating"]' not in source
    assert "import dolfinx.fem" in source

    path = tmp_path / "weak_form_live.py"
    digest, issues = validate_and_save_override(source, path, spec=spec)
    assert digest
    assert not [issue for issue in issues if issue.severity == "error"]
    builder = load_weak_form_module(path)

    mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 2, 2)
    mesh.topology.create_entities(1)
    mesh.topology.create_connectivity(1, 2)
    facets = np.arange(mesh.topology.index_map(1).size_local, dtype=np.int32)
    facet_tags = dmesh.meshtags(
        mesh, 1, facets, np.full(len(facets), 10, dtype=np.int32)
    )
    facet_tags  # keeps the placeholder interface tag explicit for readers
    submesh, entity_map = dmesh.create_submesh(mesh, 1, facets)[:2]
    surface_space = fem.functionspace(submesh, ("Lagrange", 1))
    theta = fem.Function(surface_space)
    theta.interpolate(lambda p: 1.0 + p[0])
    previous_theta = fem.Function(surface_space)
    previous_theta.x.array[:] = theta.x.array
    surface_test = ufl.TestFunction(surface_space)

    bulk_space = fem.functionspace(mesh, ("Lagrange", 1))
    d_s0 = 1.0e-12
    parameter_values = {
        "D_A": 1.0e-9,
        "D_s": d_s0,
        "k_ads": 0.0,
        "k_des": 0.0,
        "k_cat": 0.0,
        "Gamma_max": 1.0e-5,
        "T_operating": 300.0,
        "t": 0.0,
    }
    params = {
        name: fem.Constant(mesh, np.float64(value))
        for name, value in parameter_values.items()
    }
    context = FormContext(
        mesh=mesh,
        submeshes={"gamma": submesh},
        entity_maps=[entity_map],
        dx_parent=ufl.Measure("dx", domain=mesh),
        ds_parent=ufl.Measure("ds", domain=mesh),
        dS_interfaces={"gamma": ufl.Measure("dS", domain=mesh)},
        dx_surfaces={"gamma": ufl.Measure("dx", domain=submesh)},
        spaces={"c_A": bulk_space, "theta": surface_space},
        functions={"c_A": fem.Function(bulk_space), "theta": theta},
        prev_functions={"c_A": fem.Function(bulk_space), "theta": previous_theta},
        test_functions={
            "c_A": ufl.TestFunction(bulk_space),
            "theta": surface_test,
        },
        params=params,
        dt=fem.Constant(mesh, np.float64(0.1)),
        coordinate_system="cartesian",
        cell_tag_ids={"Film": 1, "Substrate": 2},
        facet_tag_ids={"gamma": 10, "electrode": 3},
    )
    bundle = builder(context)
    assert bundle.residual_blocks[1].unknown_name == "theta"
    diffusion = bundle.residual_blocks[1].terms[1]
    compiled = dolfinx.fem.form(diffusion)

    def assemble() -> np.ndarray:
        vector = dolfinx.fem.petsc.assemble_vector(compiled)
        vector.assemble()
        return vector.array.copy()

    baseline = assemble()
    assert np.linalg.norm(baseline) > 0.0

    # Direct Constant.value mutation updates the already-compiled form.
    params["D_s"].value = 2.0 * d_s0
    np.testing.assert_allclose(assemble(), 2.0 * baseline, rtol=1.0e-12, atol=1.0e-15)
    assert float(context.submesh_params[("gamma", "D_s")].value) == pytest.approx(
        2.0 * d_s0
    )
    params["D_s"].value = d_s0

    params["t"].value = 1.0
    np.testing.assert_allclose(assemble(), 2.0 * baseline, rtol=1.0e-12, atol=1.0e-15)
    assert float(context.submesh_params[("gamma", "t")].value) == pytest.approx(1.0)
    params["t"].value = 0.0

    params["T_operating"].value = 600.0
    np.testing.assert_allclose(assemble(), 2.0 * baseline, rtol=1.0e-12, atol=1.0e-15)
    params["T_operating"].value = 300.0

    # The explicit FormContext.set_param hook synchronizes parent + submesh copies.
    context.set_param("D_s", 3.0 * d_s0)
    assert float(params["D_s"].value) == pytest.approx(3.0 * d_s0)
    assert float(context.submesh_params[("gamma", "D_s")].value) == pytest.approx(
        3.0 * d_s0
    )
    np.testing.assert_allclose(assemble(), 3.0 * baseline, rtol=1.0e-12, atol=1.0e-15)


def test_zero_valued_sources_and_fluxes_are_omitted(tmp_path: Path) -> None:
    """A constant-zero source/flux/BC must add no term, not an unassemblable one.

    Emitting ``0 * test * dx`` (or ``* ds``) produced a UFL form whose assembly
    raised inside PETSc (``SNESComputeFunction`` error 101), which surfaced as a
    non-converging first transient step for the genuinely closed 1D Langmuir
    box in the Task 11 benchmark.  A zero flux is exactly the natural boundary
    condition and a zero source adds nothing, so both must be omitted.
    """
    def spec(*, with_zero_terms: bool) -> ProjectSpec:
        laws = (
            [
                RateLawSpec(
                    kind="bulk_source",
                    target_field="c_A",
                    domain_or_interface="Slab",
                    expr="0.0",
                    unit="mol/(m^3*s)",
                ),
                RateLawSpec(
                    kind="boundary_flux",
                    target_field="c_A",
                    domain_or_interface="Left",
                    expr=0.0,
                    unit="mol/(m^2*s)",
                ),
            ]
            if with_zero_terms
            else []
        )
        bcs = (
            [BCSpec(field="c_A", boundary="Left", kind="neumann", expr=0.0)]
            if with_zero_terms
            else []
        )
        return ProjectSpec(
            name="zero-terms" if with_zero_terms else "plain",
            domain="sensor_rd",
            dimension=1,
            coordinate_system="cartesian",
            characteristic_scales={"L_x": 1.0e-3, "area": 2.0e-6, "units": "m"},
            parameters=[ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s")],
            subdomains=[SubdomainSpec(name="Slab")],
            boundaries=[
                BoundarySpec(
                    name="Left",
                    predicate={"type": "plane", "axis": "x", "position": "min", "tol": 1e-12},
                ),
                BoundarySpec(
                    name="Right",
                    predicate={"type": "plane", "axis": "x", "position": "max", "tol": 1e-12},
                ),
            ],
            bulk_fields=[
                BulkFieldSpec(
                    name="c_A", domains=["Slab"], diffusivity="D_A", initial_value=1.0
                )
            ],
            rate_laws=laws,
            bcs=bcs,
            t_end=0.1,
            dt=0.01,
        )

    zero_source, _ = generate_weak_form_source(spec(with_zero_terms=True))
    plain_source, _ = generate_weak_form_source(spec(with_zero_terms=False))
    # The generated program body is byte-identical: the zero terms are gone.
    assert zero_source.split('"""', 2)[2] == plain_source.split('"""', 2)[2]
    assert '_facet_measure(ctx, "Left")' not in zero_source

    path = tmp_path / "weak_form_zero_terms.py"
    path.write_text(zero_source)

    length = 1.0e-3
    area_scale = 2.0e-6
    mesh = dmesh.create_interval(MPI.COMM_WORLD, 4, np.asarray([0.0, length]))
    mesh.topology.create_entities(0)
    cell_tags = dmesh.meshtags(
        mesh,
        1,
        np.arange(mesh.topology.index_map(1).size_local, dtype=np.int32),
        np.full(mesh.topology.index_map(1).size_local, 1, dtype=np.int32),
    )
    left = dmesh.locate_entities_boundary(mesh, 0, lambda p: np.isclose(p[0], 0.0))
    right = dmesh.locate_entities_boundary(mesh, 0, lambda p: np.isclose(p[0], length))
    facet_tags = dmesh.meshtags(
        mesh,
        0,
        np.concatenate([left, right]),
        np.concatenate(
            [
                np.full(len(left), 2, dtype=np.int32),
                np.full(len(right), 3, dtype=np.int32),
            ]
        ),
    )
    space = fem.functionspace(mesh, ("Lagrange", 1))
    u = fem.Function(space)
    u.interpolate(lambda p: 1.0 - 5.0e2 * p[0])
    u_n = fem.Function(space)
    u_n.interpolate(lambda p: np.ones_like(p[0]))
    context = FormContext(
        mesh=mesh,
        cell_tags=cell_tags,
        facet_tags=facet_tags,
        dx_parent=ufl.Measure("dx", domain=mesh, subdomain_data=cell_tags),
        ds_parent=ufl.Measure("ds", domain=mesh, subdomain_data=facet_tags),
        spaces={"c_A": space},
        functions={"c_A": u},
        prev_functions={"c_A": u_n},
        test_functions={"c_A": ufl.TestFunction(space)},
        params={"D_A": fem.Constant(mesh, np.float64(1.0e-9))},
        dt=fem.Constant(mesh, np.float64(0.01)),
        coordinate_system="cartesian",
        area_scale=area_scale,
        cell_tag_ids={"Slab": 1},
        facet_tag_ids={"Left": 2, "Right": 3},
    )
    bundle = load_weak_form_module(path)(context)
    residual = bundle.residual_blocks[0].terms[0]
    for term in bundle.residual_blocks[0].terms[1:]:
        residual = residual + term
    # Before the fix this assembly raised a PETSc error; now it is finite.
    assembled = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(residual))
    assembled.assemble()
    assert np.all(np.isfinite(assembled.array))
    assert np.linalg.norm(assembled.array) > 0.0


def test_zero_coupled_surface_flux_is_omitted() -> None:
    """A zero-valued ``boundary_flux`` coupled to a codim-1 species adds nothing.

    The codim-1 surface residual and its conservation diagnostics consume
    ``_coupled_flux_laws`` separately from the bulk residual, so each of those
    loops needs the same constant-zero guard: ``0 * q * dS`` cannot be assembled.
    """
    spec = _two_domain_interface_spec()
    zero_law = RateLawSpec(
        kind="boundary_flux",
        target_field="c_A",
        domain_or_interface="gamma",
        side="plus",
        expr="0.0",
        unit="mol/(m^2*s)",
    )
    with_zero = spec.model_copy(deep=True)
    with_zero.rate_laws = [zero_law, spec.rate_laws[1]]
    without = spec.model_copy(deep=True)
    without.rate_laws = [spec.rate_laws[1]]

    zero_source, _ = generate_weak_form_source(with_zero)
    plain_source, _ = generate_weak_form_source(without)
    # The generated program body is byte-identical: no surface / bulk / bulk
    # conservation term survives from the zero law.
    assert zero_source.split('"""', 2)[2] == plain_source.split('"""', 2)[2]
    assert "surface_theta_flux_0" not in zero_source
    assert "bulk_c_A_flux_0" not in zero_source


# ---------------------------------------------------------------------------
# Fix round: gamma_max-scaled surface diffusion, live operating temperature
# ---------------------------------------------------------------------------


def _pure_surface_rd_spec(gamma_max: float) -> ProjectSpec:
    """Surface coverage species reacting + diffusing on one boundary, no uptake."""
    return ProjectSpec(
        name="surface-rd-gamma",
        domain="sensor_rd",
        dimension=2,
        coordinate_system="cartesian",
        characteristic_scales={
            "L_x": 1.0e-3,
            "L_y": 1.0e-3,
            "area": 1.0e-6,
            "units": "m",
        },
        parameters=[
            ParameterDecl(name="D_s", value=1.0e-12, unit="m^2/s"),
            ParameterDecl(name="k_src", value=1.0e-3, unit="1/s"),
        ],
        subdomains=[SubdomainSpec(name="Film", physical_tag=1)],
        boundaries=[BoundarySpec(name="gamma", physical_tag=10)],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="gamma",
                representation="coverage",
                # Declared ONLY here (never duplicated in spec.parameters).
                gamma_max=ParameterDecl(
                    name="Gamma_max", value=gamma_max, unit="mol/m^2"
                ),
                surface_diffusivity="D_s",
                initial_value=0.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="surface_source",
                target_field="theta",
                domain_or_interface="gamma",
                expr="k_src",
                unit="1/s",
            )
        ],
        t_end=1.0,
        dt=0.1,
    )


def test_coverage_surface_diffusion_carries_the_gamma_max_factor(tmp_path: Path) -> None:
    """``Gamma*dtheta/dt``, ``-Gamma*S`` and ``Gamma*D_s*grad(theta)`` share units.

    The surface residual lives in mol/(m^2*s), so the surface-diffusion term must
    carry ``Gamma_max`` exactly like the transient and source terms.  Scaling
    ``Gamma_max`` by 10 must therefore scale the assembled surface residual by
    10 (before the fix the diffusion term was left unscaled).
    """
    gamma = 1.0e-5
    spec = _pure_surface_rd_spec(gamma)
    source, _ = generate_weak_form_source(spec)
    assert '_submesh_param(ctx, "gamma", "Gamma_max")' in source
    path = tmp_path / "weak_form_gamma.py"
    path.write_text(source)

    mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 2, 2)
    space = fem.functionspace(mesh, ("Lagrange", 1))
    theta = fem.Function(space)
    theta.interpolate(lambda p: 0.2 + 0.1 * p[0])
    previous = fem.Function(space)
    previous.interpolate(lambda p: 0.2 + 0.1 * p[0])
    parameters = {"Gamma_max": gamma, "D_s": 1.0e-12, "k_src": 1.0e-3}
    context = FormContext(
        mesh=mesh,
        submeshes={"gamma": mesh},
        dx_parent=ufl.Measure("dx", domain=mesh),
        ds_parent=ufl.Measure("ds", domain=mesh),
        dS_interfaces={"gamma": ufl.Measure("dS", domain=mesh)},
        dx_surfaces={"gamma": ufl.Measure("dx", domain=mesh)},
        spaces={"theta": space},
        functions={"theta": theta},
        prev_functions={"theta": previous},
        test_functions={"theta": ufl.TestFunction(space)},
        params={
            name: fem.Constant(mesh, np.float64(value))
            for name, value in parameters.items()
        },
        dt=fem.Constant(mesh, np.float64(0.1)),
        coordinate_system="cartesian",
        cell_tag_ids={"Film": 1},
        facet_tag_ids={"gamma": 10},
    )
    bundle = load_weak_form_module(path)(context)
    terms = bundle.residual_blocks[0].terms
    # transient + diffusion + source, in that order
    assert len(terms) == 3

    def assemble_residual():
        total = None
        for term in terms:
            vector = dolfinx.fem.petsc.assemble_vector(dolfinx.fem.form(term))
            vector.assemble()
            array = vector.array.copy()
            total = array if total is None else total + array
        return total

    baseline = assemble_residual()
    assert np.linalg.norm(baseline) > 0.0
    context.set_param("Gamma_max", 10.0 * gamma)
    scaled = assemble_residual()
    np.testing.assert_allclose(scaled, 10.0 * baseline, rtol=1.0e-12, atol=1.0e-18)


def test_isothermal_temperature_is_the_live_operating_point(tmp_path: Path) -> None:
    """A thermal-disabled model evaluates Arrhenius kinetics at the operating point.

    The generated form must read ``ctx.params["T_operating"]`` (so the value can
    be swept) instead of freezing ``thermal.initial_value`` / 298.15 K.
    """
    def spec(temperature: float) -> ProjectSpec:
        return ProjectSpec(
            name="isothermal-arrhenius",
            domain="sensor_rd",
            dimension=1,
            coordinate_system="cartesian",
            characteristic_scales={"L_x": 1.0e-3, "area": 1.0e-6, "units": "m"},
            parameters=[
                ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
                ParameterDecl(name="k_rxn", value=1.0e-3, unit="1/s"),
                ParameterDecl(name="Ea", value=20000.0, unit="J/mol"),
                ParameterDecl(name="R_gas", value=8.314, unit="J/(mol*K)"),
            ],
            subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
            boundaries=[
                BoundarySpec(
                    name="Left",
                    predicate={"type": "plane", "axis": "x", "position": "min"},
                )
            ],
            bulk_fields=[
                BulkFieldSpec(
                    name="c_A", domains=["Slab"], diffusivity="D_A", initial_value=1.0
                )
            ],
            rate_laws=[
                RateLawSpec(
                    kind="bulk_source",
                    target_field="c_A",
                    domain_or_interface="Slab",
                    expr="-k_rxn * exp(-Ea / (R_gas * T)) * c_A",
                    unit="mol/(m^3*s)",
                )
            ],
            operating_point={"temperature": temperature},
            t_end=1.0,
        )

    low = spec(300.0)
    high = spec(350.0)
    low_source, _ = generate_weak_form_source(low)
    high_source, _ = generate_weak_form_source(high)
    assert 'ctx.params["T_operating"]' in low_source
    assert "298.15" not in low_source
    # The operating point is part of the spec hash, so the two models differ.
    assert low_source != high_source

    path = tmp_path / "weak_form_isothermal.py"
    path.write_text(high_source)

    def assemble_source(project_spec: ProjectSpec, temperature: float) -> float:
        from physim_mcp.symbolic.override import _synthetic_context

        context = _synthetic_context(project_spec)
        # The synthetic context starts every field at zero; give c_A its
        # declared initial value so the source term is non-trivial.
        context.functions["c_A"].x.array[:] = 1.0
        context.functions["c_A"].x.scatter_forward()
        context.set_param("T_operating", temperature)
        bundle = load_weak_form_module(path)(context)
        source_terms = bundle.residual_blocks[0].terms
        # transient, diffusion, source
        vector = dolfinx.fem.petsc.assemble_vector(
            dolfinx.fem.form(source_terms[2])
        )
        vector.assemble()
        return float(np.linalg.norm(vector.array))

    at_300 = assemble_source(high, 300.0)
    at_350 = assemble_source(high, 350.0)
    expected = math.exp(-20000.0 / 8.314 * (1.0 / 350.0 - 1.0 / 300.0))
    assert at_350 / at_300 == pytest.approx(expected, rel=1.0e-9)
    # A sweep can move the temperature without rebuilding the form.
    at_400 = assemble_source(high, 400.0)
    expected_400 = math.exp(-20000.0 / 8.314 * (1.0 / 400.0 - 1.0 / 300.0))
    assert at_400 / at_300 == pytest.approx(expected_400, rel=1.0e-9)


def test_unknown_observable_references_fail_codegen() -> None:
    """An unknown field/region is a hard codegen error, never a silent stdout."""
    from physim_mcp.symbolic.ufl_codegen import CodegenError

    spec = _two_domain_interface_spec().model_copy(
        update={
            "observables": [
                ObservableSpec(
                    name="missing", kind="volume_average", field="c_X", region="Film"
                )
            ]
        }
    )
    with pytest.raises(CodegenError, match="unknown field"):
        generate_weak_form_source(spec)

    spec = _two_domain_interface_spec().model_copy(
        update={
            "observables": [
                ObservableSpec(
                    name="elsewhere", kind="volume_average", field="c_A", region="nowhere"
                )
            ]
        }
    )
    with pytest.raises(CodegenError, match="unknown region"):
        generate_weak_form_source(spec)


def test_spatially_varying_dirichlet_bc_is_interpolated_and_refreshable(
    tmp_path: Path,
) -> None:
    """A parent-mesh parametric BC becomes a live ``fem.Function`` value."""
    spec = _two_domain_interface_spec().model_copy(
        update={
            "boundaries": [BoundarySpec(name="electrode", physical_tag=3)],
            "bcs": [
                BCSpec(
                    field="c_A",
                    boundary="electrode",
                    kind="dirichlet",
                    expr="c_bulk * (2 + x)",
                )
            ],
            "parameters": [
                *_two_domain_interface_spec().parameters,
                ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
            ],
        }
    )
    source, _ = generate_weak_form_source(spec)
    assert "dirichlet_updates.append" in source
    assert "dolfinx.fem.dirichletbc(function, dofs)" in source

    path = tmp_path / "weak_form_spatial_bc.py"
    digest, issues = validate_and_save_override(source, path, spec=spec)
    assert digest
    assert not [issue for issue in issues if issue.severity == "error"]
