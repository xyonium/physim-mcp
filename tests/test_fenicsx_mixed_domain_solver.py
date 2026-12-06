"""Task 7 acceptance tests: DOLFINx >= 0.10 mixed-domain sensor solver.

The fixtures build **real** conformal gmsh meshes (through the public mesher) so
this suite exercises the whole path the MCP server will drive:

    domain.msh  ->  codim-0/codim-1 submeshes + ordered interior facets
                ->  generated weak forms
                ->  PETSc SNES (standard blocked / multi-domain / 1D scalar)
                ->  metrics.json + fields/*.npz

Three contracts are enforced:

1. ``test_one_sided_internal_interface_reversed_orientation_and_mpi`` – the
   plus/minus ordering of an interior interface must not depend on gmsh's
   physical tags or on cell ordering, and a 2-rank MPI solve must reproduce the
   serial observables.  Both the ``D_s = 0`` and ``D_s > 0`` surface variants are
   covered (the latter spans two integration domains, so it can only be
   assembled term by term).
2. ``test_1d_point_surface_species_conservation`` – a 1D 0D-point coverage
   species driven by bulk adsorption must hit the analytical Langmuir
   equilibrium while conserving the combined bulk + surface inventory.
3. ``test_snes_failure_nan_rollback_and_bounds_reporting`` – non-convergence
   must raise, transient step failures must roll back and halve ``dt`` without
   losing the accepted state, and bounds violations must be *reported*, never
   silently clipped.
"""

from __future__ import annotations

import json
import subprocess
import sys
import textwrap
from pathlib import Path

import numpy as np
import pytest

from physim_mcp.geometry.gmsh_native import build_native_geometry
from physim_mcp.mesh.mesher import generate_mesh
from physim_mcp.schemas.artifacts import MeshArtifact, RunStatus
from physim_mcp.schemas.spec import (
    BCSpec,
    BoundarySpec,
    BulkFieldSpec,
    CharacteristicScales,
    InterfaceSideSpec,
    ObservableSpec,
    ParameterDecl,
    ProjectSpec,
    RateLawSpec,
    SubdomainSpec,
    SurfaceFieldSpec,
    ThermalSpec,
)
from physim_mcp.solver.fenicsx_sensor import (
    FenicsxMixedDomainSensorAdapter,
    SolverNotConvergedError,
)

# ---------------------------------------------------------------------------
# Fixture geometry / specs
# ---------------------------------------------------------------------------

L_X = 1.0e-3
L_SUBSTRATE = 2.0e-4
L_FILM = 5.0e-5
MESH_SIZE = 5.0e-5


def _plane(
    name: str,
    axis: str,
    position: str,
    bodies: list[str] | None = None,
    tol: float = 1e-9,
) -> BoundarySpec:
    predicate: dict[str, object] = {
        "type": "plane",
        "axis": axis,
        "position": position,
        "tol": tol,
    }
    if bodies is not None:
        predicate["bodies"] = list(bodies)
    return BoundarySpec(name=name, predicate=predicate)



def _point_plane(name: str, coordinate: float) -> BoundarySpec:
    """A 1D ``x = coordinate`` boundary that also declares its point position.

    The plane predicate drives the mesher; the extra ``point`` key is what
    ``ufl_codegen`` reads to place a 0D-point surface species at ``x``.
    """
    return BoundarySpec(
        name=name,
        predicate={
            "type": "plane",
            "axis": "x",
            "position": "max",
            "tol": 1e-12,
            "point": float(coordinate),
        },
    )

def _two_domain_geometry(reverse: bool = False) -> dict:
    """Two touching layers; ``reverse`` flips OCC/Gmsh creation order."""
    regions = [
        {"name": "Substrate", "x0": 0.0, "x1": L_X, "y0": 0.0, "y1": L_SUBSTRATE},
        {
            "name": "SensingFilm",
            "x0": 0.0,
            "x1": L_X,
            "y0": L_SUBSTRATE,
            "y1": L_SUBSTRATE + L_FILM,
        },
    ]
    if reverse:
        regions.reverse()
    return {
        "dimension": 2,
        "coordinate_system": "cartesian",
        "thickness_m": L_X,
        "regions": regions,
    }


def _two_domain_spec(reverse: bool = False, surface_diffusivity: float = 0.0) -> ProjectSpec:
    """Substrate (T only) + SensingFilm (T + c_A) with a Langmuir interface."""
    subdomains = [
        SubdomainSpec(name="Substrate", predicate={"type": "volume_by_name", "name": "Substrate"}),
        SubdomainSpec(name="SensingFilm", predicate={"name": "SensingFilm"}),
    ]
    if reverse:
        subdomains.reverse()
    return ProjectSpec(
        name="two-domain-sensor" + ("-reversed" if reverse else ""),
        domain="sensor_rd",
        dimension=2,
        coordinate_system="cartesian",
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="D_s", value=1.0e-12, unit="m^2/s"),
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
            ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
            ParameterDecl(name="T_bottom", value=350.0, unit="K"),
        ],
        subdomains=subdomains,
        boundaries=[
            _plane("Bottom", "y", "min", bodies=["Substrate"]),
            _plane("Top", "y", "max", bodies=["SensingFilm"]),
            _plane("Left", "x", "min"),
            _plane("Right", "x", "max"),
        ],
        interfaces=[
            InterfaceSideSpec(
                name="CatalyticInterface",
                plus_domain="SensingFilm",
                minus_domain="Substrate",
                species_sides={"c_A": "plus", "theta": "plus"},
                coupling="one_sided_exchange",
            )
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["SensingFilm"],
                diffusivity="D_A",
                initial_value="c_bulk",
                element_degree=1,
            )
        ],
        thermal=ThermalSpec(
            enabled=True,
            domains=[],
            rho=1000.0,
            cp=1000.0,
            k=0.5,
            q_ext=0.0,
            initial_value=300.0,
        ),
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="CatalyticInterface",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-5, unit="mol/m^2"),
                surface_diffusivity=surface_diffusivity,
                initial_value=0.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="boundary_flux",
                target_field="c_A",
                domain_or_interface="CatalyticInterface",
                side="plus",
                expr="k_ads * c_A * (1 - theta) - k_des * theta",
                unit="mol/(m^2*s)",
            )
        ],
        bcs=[BCSpec(field="T", boundary="Bottom", kind="dirichlet", expr="T_bottom")],
        observables=[
            ObservableSpec(
                name="theta_avg",
                kind="surface_average",
                field="theta",
                region="CatalyticInterface",
                unit="1",
            ),
            ObservableSpec(
                name="c_A_avg",
                kind="volume_average",
                field="c_A",
                region="SensingFilm",
                unit="mol/m^3",
            ),
            ObservableSpec(
                name="c_A_flux",
                kind="boundary_flux",
                field="c_A",
                region="CatalyticInterface",
                unit="mol/(m^2*s)",
            ),
            ObservableSpec(
                name="T_interface",
                kind="surface_average",
                field="T",
                region="CatalyticInterface",
                unit="K",
            ),
        ],
        t_end=0.05,
        dt=0.01,
    )


def _one_d_geometry() -> dict:
    return {
        "dimension": 1,
        "coordinate_system": "cartesian",
        "cross_section_area_m2": 1.0e-6,
        "regions": [{"name": "Slab", "x0": 0.0, "x1": L_X}],
    }


def _one_d_point_spec() -> ProjectSpec:
    """Closed 1D slab with a 0D point-bound Langmuir coverage species at x = L."""
    return ProjectSpec(
        name="1d-point-theta",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
            ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            _point_plane("Right", L_X),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value="c_bulk",
                element_degree=1,
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="Right",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="boundary_flux",
                target_field="c_A",
                domain_or_interface="Right",
                side="plus",
                expr="k_ads * c_A * (1 - theta) - k_des * theta",
                unit="mol/(m^2*s)",
            )
        ],
        t_end=1.0e-2,
        dt=1.0e-3,
    )


def _stiff_closed_slab_spec(*, is_steady: bool, t_end: float, dt: float) -> ProjectSpec:
    """Closed 1D slab with a strongly nonlinear consumption source ``-k_r c^2``.

    The source is polynomial on purpose: the residual and the conservation
    diagnostic then use exact (if different) quadrature rules, so the discrete
    balance of an accepted step is machine-exact and any corruption introduced by
    a rejected step shows up immediately.
    """
    return ProjectSpec(
        name="stiff-slab",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k_r", value=1.0e4, unit="m^3/(mol*s)"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            _point_plane("Right", L_X),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value=1.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Slab",
                expr="-k_r * c_A ** 2",
                unit="mol/(m^3*s)",
            )
        ],
        is_steady=is_steady,
        t_end=t_end,
        dt=dt,
    )


def _out_of_bounds_spec() -> ProjectSpec:
    """Constant bulk sink (drives c < 0) + constant surface source (drives theta > 1)."""
    return ProjectSpec(
        name="out-of-bounds",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-7, unit="mol/m^2"),
            # a coverage source is a rate in 1/s (gamma_max only scales inventory)
            ParameterDecl(name="k_src", value=1.0e3, unit="1/s"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            _point_plane("Right", L_X),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value=1.0,
                element_degree=1,
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="Right",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-7, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Slab",
                expr="-1.0e3",
                unit="mol/(m^3*s)",
            ),
            RateLawSpec(
                kind="surface_source",
                target_field="theta",
                domain_or_interface="Right",
                expr="k_src",
                unit="1/s",
            ),
        ],
        t_end=1.0e-2,
        dt=5.0e-3,
    )


def _steady_diffusion_spec() -> ProjectSpec:
    """One linear block, one term: the standard blocked ``NonlinearProblem`` path."""
    return ProjectSpec(
        name="steady-diffusion",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_left", value=2.0, unit="mol/m^3"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            _point_plane("Right", L_X),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value=0.0,
                element_degree=1,
            )
        ],
        bcs=[BCSpec(field="c_A", boundary="Left", kind="dirichlet", expr="c_left")],
        observables=[
            ObservableSpec(
                name="c_A_avg",
                kind="volume_average",
                field="c_A",
                region="Slab",
                unit="mol/m^3",
            )
        ],
        is_steady=True,
    )


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _build_mesh(tmp_path: Path, spec: ProjectSpec, geometry: dict) -> MeshArtifact:
    """Build a real conformal mesh with the public mesher and freeze it on disk."""
    geom = build_native_geometry(geometry, tmp_path / "geometry")
    return generate_mesh(tmp_path, spec, geom, mesh_size=MESH_SIZE)


def _run(
    spec: ProjectSpec,
    mesh: MeshArtifact,
    run_dir: Path,
    *,
    solver_options: dict | None = None,
):
    adapter = FenicsxMixedDomainSensorAdapter(solver_options=solver_options)
    plan = adapter.prepare_run(spec, mesh, None, run_dir)
    events: list = []
    result = adapter.execute(plan, events.append)
    assert events, "execute() must emit progress events"
    return result


def _comparable(result) -> dict[str, float]:
    """The scalar KPIs that must agree across orderings and MPI decompositions."""
    values = {
        key: float(value)
        for key, value in result.metrics.items()
        if key.startswith("observable_")
    }
    for name, block in result.diagnostics.get("scalar_blocks", {}).items():
        values[f"scalar:{name}"] = float(block["final"])
    for name, stats in result.diagnostics.get("field_stats", {}).items():
        values[f"field_min:{name}"] = float(stats["final_min"])
        values[f"field_max:{name}"] = float(stats["final_max"])
    return values


def _assert_close(reference: dict[str, float], candidate: dict[str, float], *, rtol: float) -> None:
    assert set(reference) == set(candidate), (sorted(reference), sorted(candidate))
    for key, expected in reference.items():
        actual = candidate[key]
        assert abs(actual - expected) <= rtol * max(abs(expected), 1.0e-30) + 1.0e-30, (
            f"{key}: {actual!r} != {expected!r} (rtol={rtol})"
        )


_MPI_RUNNER = textwrap.dedent(
    """
    import json
    import sys

    from physim_mcp.schemas.artifacts import MeshArtifact
    from physim_mcp.schemas.spec import ProjectSpec
    from physim_mcp.solver.fenicsx_sensor import FenicsxMixedDomainSensorAdapter

    payload = json.loads(open(sys.argv[1], encoding="utf-8").read())
    spec = ProjectSpec.model_validate(payload["spec"])
    mesh = MeshArtifact.model_validate(payload["mesh"])
    adapter = FenicsxMixedDomainSensorAdapter()
    plan = adapter.prepare_run(spec, mesh, None, payload["run_dir"])
    result = adapter.execute(plan, lambda event: None)

    def comparable(result):
        values = {
            key: float(value)
            for key, value in result.metrics.items()
            if key.startswith("observable_")
        }
        for name, block in result.diagnostics.get("scalar_blocks", {}).items():
            values["scalar:" + name] = float(block["final"])
        for name, stats in result.diagnostics.get("field_stats", {}).items():
            values["field_min:" + name] = float(stats["final_min"])
            values["field_max:" + name] = float(stats["final_max"])
        return values

    from mpi4py import MPI

    comm = MPI.COMM_WORLD
    if comm.rank == 0:
        print(
            "PHYSIM_KPIS "
            + json.dumps(
                {
                    "comparable": comparable(result),
                    "converged": bool(result.converged),
                    "reason": int(result.snes_converged_reason or 0),
                },
                sort_keys=True,
            )
        )
    """
)



def _mpirun() -> str:
    """Locate ``mpirun`` (the toolchain env's launcher is not always on PATH)."""
    import shutil

    found = shutil.which("mpirun")
    if found:
        return found
    candidate = Path(sys.executable).with_name("mpirun")
    if candidate.is_file():
        return str(candidate)
    pytest.skip("mpirun is not available in this environment")

def _run_mpi(
    tmp_path: Path, spec: ProjectSpec, mesh: MeshArtifact, ranks: int = 2
) -> dict:
    tmp_path.mkdir(parents=True, exist_ok=True)
    payload_path = tmp_path / "mpi_payload.json"
    payload_path.write_text(
        json.dumps(
            {
                "spec": spec.model_dump(mode="json"),
                "mesh": mesh.model_dump(mode="json"),
                "run_dir": str(tmp_path / "mpi_run"),
            }
        ),
        encoding="utf-8",
    )
    script = tmp_path / "mpi_runner.py"
    script.write_text(_MPI_RUNNER, encoding="utf-8")
    completed = subprocess.run(
        [_mpirun(), "-n", str(ranks), sys.executable, str(script), str(payload_path)],
        capture_output=True,
        text=True,
        timeout=900,
    )
    assert completed.returncode == 0, (
        f"mpirun -n {ranks} failed\nstdout:\n{completed.stdout}\nstderr:\n{completed.stderr}"
    )
    for line in reversed(completed.stdout.splitlines()):
        if line.startswith("PHYSIM_KPIS "):
            payload = json.loads(line[len("PHYSIM_KPIS ") :])
            assert payload["converged"], completed.stdout
            assert payload["reason"] > 0, completed.stdout
            return payload["comparable"]
    raise AssertionError(f"no PHYSIM_KPIS line in:\n{completed.stdout}")


# ---------------------------------------------------------------------------
# 1. One-sided internal interface: ordering invariance + MPI equivalence
# ---------------------------------------------------------------------------


def test_one_sided_internal_interface_reversed_orientation_and_mpi(tmp_path):
    results = {}
    meshes = {}
    # ``reverse`` only flips the *declaration order* of the subdomains: the
    # geometry (and therefore the triangulation) is identical, while gmsh binds
    # the physical tags the other way round and writes the element blocks in the
    # opposite order.  That permutes the parent cell indices and swaps the
    # plus/minus tags without changing the discrete problem - the exact
    # invariance this test is about.
    for label, reverse in (("forward", False), ("reversed", True)):
        spec = _two_domain_spec(reverse=reverse)
        mesh = _build_mesh(tmp_path / label, spec, _two_domain_geometry())
        base = tmp_path / label
        result = _run(spec, mesh, base / "run")
        assert result.status is RunStatus.COMPLETED, result.error
        assert result.converged is True
        assert result.snes_converged_reason is not None and result.snes_converged_reason > 0
        assert result.step_count >= 1
        assert result.rollback_count == 0
        results[label] = result
        meshes[label] = mesh

        # The interface is one-sided: theta must stay a physical coverage.
        theta = result.diagnostics["scalar_blocks"]
        assert set(theta) == set()
        theta_avg = result.metrics["observable_theta_avg"]
        assert 0.0 < theta_avg < 1.0
        stats = result.diagnostics["field_stats"]["theta"]
        assert stats["final_min"] > 0.0 and stats["final_max"] < 1.0
        assert result.bounds_violations["theta"]["negative"] is False
        assert result.bounds_violations["theta"]["above_one"] is False

        # Bulk + surface mass must close for this closed (zero-flux) species.
        assert abs(result.conservation_errors["total_inventory_balance"]) < 1.0e-6
        for key in ("bulk_c_A_inventory", "surface_theta_inventory"):
            assert key in result.diagnostics["conservation_terms"]

        # Outputs Task 9/10 consume.
        run_dir = base / "run"
        assert (run_dir / "metrics.json").is_file()
        assert (run_dir / "manifest.json").is_file()
        manifest_path = run_dir / "fields" / "fields_manifest.json"
        assert manifest_path.is_file()
        manifest = json.loads(manifest_path.read_text())
        surface = [entry for entry in manifest["meshes"] if entry["kind"] == "surface"]
        assert any(entry["region"] == "CatalyticInterface" for entry in surface)
        parent = [entry for entry in manifest["meshes"] if entry["kind"] == "parent"]
        assert parent and parent[0]["dimension"] == 2
        for entry in manifest["meshes"]:
            npz_path = run_dir / entry["npz"]
            assert npz_path.is_file()
            arrays = np.load(npz_path)
            assert arrays["points"].ndim == 2
            assert arrays["cells"].ndim == 2
            assert arrays["times"].ndim == 1
            for field in entry["fields"]:
                values = arrays[f"values__{field['name']}"]
                assert values.shape == (arrays["times"].size, arrays["points"].shape[0])
        assert result.field_paths["manifest"].is_file()

    _assert_close(_comparable(results["forward"]), _comparable(results["reversed"]), rtol=1.0e-8)

    # Surface diffusion (D_s > 0) mixes a facet-submesh cell integral with the
    # parent interior-facet integral: only a per-term assembly can compile it.
    diffusive_spec = _two_domain_spec(surface_diffusivity=1.0e-12)
    diffusive = _run(diffusive_spec, meshes["forward"], tmp_path / "forward" / "run_ds")
    assert diffusive.converged is True
    assert diffusive.diagnostics["solver_path"] in {"snes_multi_term", "snes_scalar"}
    assert abs(diffusive.conservation_errors["total_inventory_balance"]) < 1.0e-6
    assert 0.0 < diffusive.metrics["observable_theta_avg"] < 1.0
    # Surface diffusion perturbs the solution slightly (the coefficients differ
    # by 1e-12 m^2/s); the transient must stay on the same physical branch.
    _assert_close(_comparable(results["forward"]), _comparable(diffusive), rtol=1.0e-2)

    # Serial vs 2-rank MPI must agree on every observable.
    mpi_values = _run_mpi(tmp_path / "forward" / "mpi", _two_domain_spec(), meshes["forward"])
    _assert_close(_comparable(results["forward"]), mpi_values, rtol=1.0e-7)


# ---------------------------------------------------------------------------
# 2. 1D 0D-point surface species
# ---------------------------------------------------------------------------


def test_1d_point_surface_species_conservation(tmp_path):
    spec = _one_d_point_spec()
    mesh = _build_mesh(tmp_path, spec, _one_d_geometry())
    result = _run(spec, mesh, tmp_path / "run")

    assert result.status is RunStatus.COMPLETED, result.error
    assert result.converged is True
    assert result.snes_converged_reason > 0
    assert result.diagnostics["solver_path"] == "snes_scalar"

    k_ads = 1.0e-4
    k_des = 1.0e-3
    c_bulk = 1.0
    expected = k_ads * c_bulk / (k_ads * c_bulk + k_des)

    block = result.diagnostics["scalar_blocks"]["theta"]
    assert block["representation"] == "coverage"
    assert block["point_coord"] == pytest.approx(L_X)
    assert block["final"] == pytest.approx(expected, rel=1.0e-4)
    assert 0.0 < block["final"] < 1.0

    # The 0D point species and the bulk must conserve their combined inventory.
    assert abs(result.conservation_errors["total_inventory_balance"]) < 1.0e-6
    terms = result.diagnostics["conservation_terms"]
    assert "bulk_c_A_inventory" in terms
    assert "surface_theta_inventory" in terms
    # Point-bound inventory must be gamma_max * theta * area, not a facet integral.
    assert terms["surface_theta_inventory"] == pytest.approx(
        1.0e-9 * block["final"] * 1.0e-6, rel=1.0e-6
    )

    # The saved scalar trace must match the reported final coverage.
    manifest = json.loads((tmp_path / "run" / "fields" / "fields_manifest.json").read_text())
    assert manifest["scalar_fields"]["theta"]["final"] == pytest.approx(block["final"])

    # The 0D scalar block is a real PETSc unknown: it must be rank-safe too.
    serial_values = dict(_comparable(result))
    mpi_values = _run_mpi(tmp_path / "mpi", _one_d_point_spec(), mesh)
    _assert_close(serial_values, mpi_values, rtol=1.0e-7)


# ---------------------------------------------------------------------------
# 3. Non-convergence, rollback and bounds reporting
# ---------------------------------------------------------------------------


def test_snes_failure_nan_rollback_and_bounds_reporting(tmp_path):
    # (1) A stiff steady problem with a single Newton iteration must raise.
    steady_spec = _stiff_closed_slab_spec(is_steady=True, t_end=1.0, dt=1.0)
    steady_mesh = _build_mesh(tmp_path / "steady", steady_spec, _one_d_geometry())
    with pytest.raises(SolverNotConvergedError) as failure:
        _run(
            steady_spec,
            steady_mesh,
            tmp_path / "steady" / "run",
            solver_options={"snes_max_it": 1},
        )
    assert "converge" in str(failure.value).lower()
    assert failure.value.diagnostics["converged"] is False

    # (2) A transient step that cannot converge at the requested dt must halve dt,
    # restore the accepted state exactly and still conserve mass.
    transient_spec = _stiff_closed_slab_spec(is_steady=False, t_end=2.0e-1, dt=1.0e-1)
    transient_mesh = _build_mesh(tmp_path / "transient", transient_spec, _one_d_geometry())
    transient = _run(
        transient_spec,
        transient_mesh,
        tmp_path / "transient" / "run",
        solver_options={"snes_max_it": 6, "max_halvings": 8},
    )
    assert transient.converged is True
    assert transient.status is RunStatus.COMPLETED
    assert transient.rollback_count >= 1
    assert transient.diagnostics["rollbacks"][0]["halvings"] >= 1
    assert abs(transient.conservation_errors["total_inventory_balance"]) < 1.0e-6

    # (3) Out-of-bounds states are reported, never clipped.
    bounds_spec = _out_of_bounds_spec()
    bounds_mesh = _build_mesh(tmp_path / "bounds", bounds_spec, _one_d_geometry())
    bounds = _run(bounds_spec, bounds_mesh, tmp_path / "bounds" / "run")
    assert bounds.converged is True

    violations = bounds.diagnostics["bounds_violations"]
    assert violations["c_A"]["negative"] is True
    assert violations["c_A"]["final_min"] < 0.0
    assert violations["theta"]["above_one"] is True
    assert violations["theta"]["final_max"] > 1.0

    stats = bounds.diagnostics["field_stats"]
    assert stats["c_A"]["final_min"] < 0.0
    assert stats["theta"]["final_max"] > 1.0
    # The solution arrays must not have been silently clipped ...
    assert bounds.bounds_violations["c_A"]["final_min"] == pytest.approx(
        stats["c_A"]["final_min"]
    )
    # ... and the saved frame must carry the same out-of-bounds value.
    manifest = json.loads((tmp_path / "bounds" / "run" / "fields" / "fields_manifest.json").read_text())
    entry = next(item for item in manifest["meshes"] if item["kind"] == "parent")
    arrays = np.load(tmp_path / "bounds" / "run" / entry["npz"])
    saved = arrays[f"values__{entry['fields'][0]['name']}"][-1]
    assert saved.min() == pytest.approx(stats["c_A"]["final_min"], rel=1.0e-12)
    assert saved.min() < 0.0


# ---------------------------------------------------------------------------
# 4. The plain blocked ``NonlinearProblem`` path
# ---------------------------------------------------------------------------


def test_standard_blocked_nonlinear_problem_path(tmp_path):
    spec = _steady_diffusion_spec()
    mesh = _build_mesh(tmp_path, spec, _one_d_geometry())
    result = _run(spec, mesh, tmp_path / "run")
    assert result.converged is True
    assert result.mode == "steady"
    assert result.step_count == 1
    assert result.diagnostics["solver_path"] == "nonlinear_problem"
    # Pure diffusion with c(0) = 2 and a zero-flux right end -> uniform c = 2.
    assert result.metrics["observable_c_A_avg"] == pytest.approx(2.0, rel=1.0e-8)

# ---------------------------------------------------------------------------
# 5. Optional two-level mesh refinement check
# ---------------------------------------------------------------------------


def test_optional_refinement_check_reports_observable_drift(tmp_path):
    spec = _steady_diffusion_spec()
    mesh = _build_mesh(tmp_path, spec, _one_d_geometry())

    disabled = _run(spec, mesh, tmp_path / "disabled")
    assert disabled.diagnostics["refinement_check"]["performed"] is False

    refined = _run(
        spec, mesh, tmp_path / "refined", solver_options={"refinement_check": True}
    )
    check = refined.diagnostics["refinement_check"]
    assert check["performed"] is True
    assert check["levels"] == 2
    assert check["refined_cells"] > refined.diagnostics["mesh"]["n_cells"]
    # Uniform steady diffusion is reproduced exactly on the refined mesh.
    assert check["relative_change"]["c_A_avg"] < 1.0e-10
    assert (tmp_path / "refined" / "refinement_check" / "manifest.json").is_file()

# ---------------------------------------------------------------------------
# 6. Adapter contract: protocol, registry and spec validation
# ---------------------------------------------------------------------------


def test_adapter_protocol_registry_and_spec_validation(tmp_path):
    from physim_mcp.solver import default_registry
    from physim_mcp.solver.protocol import SolverAdapter

    adapter = FenicsxMixedDomainSensorAdapter()
    assert isinstance(adapter, SolverAdapter)
    assert adapter.name == "fenicsx_sensor"
    assert adapter.supported_domains == ("sensor_rd",)
    assert adapter.execution_mode == "native"

    registry = default_registry()
    assert registry.names() == ("fenicsx_sensor",)
    assert registry.find_for_domain("sensor_rd") is registry.get("fenicsx_sensor")

    good = _steady_diffusion_spec()
    assert [issue for issue in adapter.validate_spec(good) if issue.severity == "error"] == []

    empty = ProjectSpec(name="empty", domain="sensor_rd", dimension=1)
    codes = {issue.code for issue in adapter.validate_spec(empty) if issue.severity == "error"}
    assert "no_fields" in codes and "missing_t_end" in codes
    mesh = _build_mesh(tmp_path, good, _one_d_geometry())
    with pytest.raises(ValueError, match="cannot prepare a run"):
        adapter.prepare_run(empty, mesh, None, tmp_path / "bad")

    bad_domain = good.model_copy(update={"domain": "structural"})
    assert any(
        issue.code == "adapter_domain" for issue in adapter.validate_spec(bad_domain)
    )
