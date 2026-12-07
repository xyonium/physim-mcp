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
L_Y = 2.0e-3
L_Z = 1.0e-3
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
                # species_sides lists *bulk* species only; the surface coverage
                # theta lives on the interface itself.
                species_sides={"c_A": "plus"},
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
                # A boundary flux is a *molar* flux [mol/(m^2*s)]: the surface
                # rate [1/s] must be multiplied by the site density gamma_max.
                expr="Gamma_max * (k_ads * c_A * (1 - theta) - k_des * theta)",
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
        characteristic_scales=CharacteristicScales(
            L_x=L_X, L_y=L_SUBSTRATE + L_FILM, area=L_X * (L_SUBSTRATE + L_FILM)
        ),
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
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-6, unit="mol/m^2"),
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
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-6, unit="mol/m^2"),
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
                # Molar uptake flux: gamma_max * (dimensionless Langmuir rate).
                expr="Gamma_max * (k_ads * c_A * (1 - theta) - k_des * theta)",
                unit="mol/(m^2*s)",
            )
        ],
        # Langmuir relaxation time is 1/(k_ads*c + k_des) ~ 9.1e2 s, so the
        # transient needs ~20 relaxation times to reach equilibrium.
        t_end=2.0e4,
        dt=2.0e2,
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
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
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
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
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
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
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


def _competitive_spec() -> ProjectSpec:
    """Two coverage species competing for the same sites at x = L.

    Both rows of the 0D block couple to the *other* coverage
    (``1 - theta_1 - theta_2``), so the scalar Jacobian has non-zero
    off-diagonal entries and the steady state has a closed form:

        theta_i = K_i c / (1 + (K_1 + K_2) c),   K_i = k_ia / k_id

    The coverage laws are pure ``surface_source`` rates, so the bulk stays at
    its uniform initial value and the analytic comparison is exact.
    """
    return ProjectSpec(
        name="competitive-points",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k1a", value=2.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k1d", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="k2a", value=5.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k2d", value=2.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_1", value=1.0e-9, unit="mol/m^2"),
            ParameterDecl(name="Gamma_2", value=1.0e-9, unit="mol/m^2"),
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
                name="theta_1",
                interface="Right",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_1", value=1.0e-9, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            ),
            SurfaceFieldSpec(
                name="theta_2",
                interface="Right",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_2", value=1.0e-9, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            ),
        ],
        rate_laws=[
            RateLawSpec(
                kind="surface_source",
                target_field="theta_1",
                domain_or_interface="Right",
                expr="k1a * c_A * (1 - theta_1 - theta_2) - k1d * theta_1",
                unit="1/s",
            ),
            RateLawSpec(
                kind="surface_source",
                target_field="theta_2",
                domain_or_interface="Right",
                expr="k2a * c_A * (1 - theta_1 - theta_2) - k2d * theta_2",
                unit="1/s",
            ),
        ],
        is_steady=True,
    )


def _two_point_spec() -> ProjectSpec:
    """One species at x = L and one at x = 0, where the bulk value differs.

    With a Dirichlet value ``c_left`` at x = 0 and a constant sink ``S``, the
    steady profile is ``c(x) = c_left + S/(2D) (x^2 - 2 L x)``, so
    ``c(0) = c_left`` and ``c(L) = c_left - S L^2 / (2D)``.  The two independent
    species then settle at ``K c / (1 + K c)`` with *different* ``c``: mixing up
    the point functionals would give both the same coverage.
    """
    return ProjectSpec(
        name="two-point-species",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_left", value=2.0, unit="mol/m^3"),
            ParameterDecl(name="S", value=2.0e-3, unit="mol/(m^3*s)"),
            ParameterDecl(name="k_a", value=2.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_d", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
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
                initial_value="c_left",
                element_degree=1,
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta_left",
                interface="Left",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            ),
            SurfaceFieldSpec(
                name="theta_right",
                interface="Right",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            ),
        ],
        rate_laws=[
            RateLawSpec(
                kind="surface_source",
                target_field="theta_left",
                domain_or_interface="Left",
                expr="k_a * c_A * (1 - theta_left) - k_d * theta_left",
                unit="1/s",
            ),
            RateLawSpec(
                kind="surface_source",
                target_field="theta_right",
                domain_or_interface="Right",
                expr="k_a * c_A * (1 - theta_right) - k_d * theta_right",
                unit="1/s",
            ),
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Slab",
                expr="-S",
                unit="mol/(m^3*s)",
            ),
        ],
        bcs=[BCSpec(field="c_A", boundary="Left", kind="dirichlet", expr="c_left")],
        is_steady=True,
    )


def _recovering_bounds_spec() -> ProjectSpec:
    """Start below zero and diffuse back into bounds (no clipping anywhere)."""
    return ProjectSpec(
        name="recovering-bounds",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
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
                initial_value=-0.5,
                element_degree=1,
            )
        ],
        bcs=[BCSpec(field="c_A", boundary="Left", kind="dirichlet", expr="c_left")],
        t_end=2.0e3,
        dt=2.5e2,
    )


def _box3d_spec() -> ProjectSpec:
    """Steady 3D thermal box: linear profile, exact under uniform refinement."""
    return ProjectSpec(
        name="box3d-thermal",
        domain="sensor_rd",
        dimension=3,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(L_x=L_X, L_y=L_Y, L_z=L_Z, area=L_X * L_Y),
        parameters=[
            ParameterDecl(name="T_left", value=300.0, unit="K"),
            ParameterDecl(name="T_right", value=330.0, unit="K"),
        ],
        subdomains=[SubdomainSpec(name="Substrate"), SubdomainSpec(name="Film")],
        boundaries=[
            _plane("Left", "x", "min"),
            _plane("Right", "x", "max"),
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
        bcs=[
            BCSpec(field="T", boundary="Left", kind="dirichlet", expr="T_left"),
            BCSpec(field="T", boundary="Right", kind="dirichlet", expr="T_right"),
        ],
        observables=[
            ObservableSpec(
                name="T_avg",
                kind="volume_average",
                field="T",
                region="Substrate",
                unit="K",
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


def _build_box3d_mesh(tmp_path: Path) -> MeshArtifact:
    """Two stacked boxes with a conformal internal interface, tagged via gmsh."""
    import gmsh

    from physim_mcp.schemas.expr import hash_canonical

    root = tmp_path / "box3d"
    msh_path = root / "domain.msh"
    msh_path.parent.mkdir(parents=True, exist_ok=True)
    z_mid = 0.5 * L_Z
    gmsh.initialize()
    try:
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("box3d")
        lower = gmsh.model.occ.addBox(0.0, 0.0, 0.0, L_X, L_Y, z_mid)
        upper = gmsh.model.occ.addBox(0.0, 0.0, z_mid, L_X, L_Y, L_Z - z_mid)
        gmsh.model.occ.fragment([(3, lower)], [(3, upper)])
        gmsh.model.occ.synchronize()
        volumes = [tag for _dim, tag in gmsh.model.getEntities(3)]
        centers = {tag: gmsh.model.occ.getCenterOfMass(3, tag) for tag in volumes}
        substrate = min(volumes, key=lambda tag: centers[tag][2])
        film = max(volumes, key=lambda tag: centers[tag][2])
        surfaces = [tag for _dim, tag in gmsh.model.getEntities(2)]
        tolerance = 1.0e-6  # OCC reports bounding boxes with a 1e-7 tolerance
        def bounds(tag: int) -> tuple[float, ...]:
            return tuple(gmsh.model.getBoundingBox(2, tag))
        def flat(tag: int, axis: int, value: float) -> bool:
            box = bounds(tag)
            return abs(box[axis] - value) <= tolerance and abs(box[3 + axis] - value) <= tolerance
        interface = next(
            tag
            for tag in surfaces
            if flat(tag, 2, z_mid) and abs((bounds(tag)[3] - bounds(tag)[0]) - L_X) <= tolerance
        )
        left = [tag for tag in surfaces if flat(tag, 0, 0.0)]
        right = [tag for tag in surfaces if flat(tag, 0, L_X)]
        tags = {
            "Substrate": gmsh.model.addPhysicalGroup(3, [substrate]),
            "Film": gmsh.model.addPhysicalGroup(3, [film]),
            "zmid": gmsh.model.addPhysicalGroup(2, [interface]),
            "Left": gmsh.model.addPhysicalGroup(2, left),
            "Right": gmsh.model.addPhysicalGroup(2, right),
        }
        gmsh.option.setNumber("Mesh.MeshSizeMax", 1.1e-3)
        gmsh.model.mesh.generate(3)
        gmsh.write(str(msh_path))
    finally:
        gmsh.finalize()
    return MeshArtifact(
        mesh_hash=hash_canonical({"box3d": [L_X, L_Y, L_Z]}),
        msh_path=msh_path,
        dimension=3,
        subdomain_tags={"Substrate": tags["Substrate"], "Film": tags["Film"]},
        boundary_tags={"Left": tags["Left"], "Right": tags["Right"]},
        interface_tags={"zmid": tags["zmid"]},
        interface_sides={
            "zmid": {"plus_domain": "Film", "minus_domain": "Substrate"}
        },
    )


def _sorted_rows(array: np.ndarray) -> np.ndarray:
    return array[np.lexsort(array.T[::-1])]


def _cell_centroids(npz_path: Path) -> np.ndarray:
    """Cell centroids of a saved archive, checking the connectivity is in range."""
    arrays = np.load(npz_path)
    points = arrays["points"]
    cells = arrays["cells"]
    assert cells.size == 0 or (cells.min() >= 0 and cells.max() < points.shape[0]), (
        f"{npz_path}: cell connectivity {cells.min()}..{cells.max()} is outside "
        f"[0, {points.shape[0]})"
    )
    return points[cells].mean(axis=1)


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

    # ``theta_bar`` must be the *spatial* surface average, not a vertex mean:
    # the generated ``theta_avg`` observable is exactly that integral.
    forward = results["forward"]
    assert forward.kpis["theta_bar_theta"] == pytest.approx(
        forward.metrics["observable_theta_avg"], rel=1.0e-8
    )
    assert "bulk:c_A_over_T" not in forward.diagnostics["selectivity_ratios"]
    assert forward.diagnostics["selectivity_ratios"], "expected pairwise selectivity ratios"
    assert forward.kpis["selectivity"] == pytest.approx(
        next(iter(forward.diagnostics["selectivity_ratios"].values()))
    )

    # Serial vs 2-rank MPI must agree on every observable.
    mpi_values = _run_mpi(tmp_path / "forward" / "mpi", _two_domain_spec(), meshes["forward"])
    _assert_close(_comparable(forward), mpi_values, rtol=1.0e-7)

    # ... and the gathered archives must carry *valid, identical* connectivity:
    # per-rank local vertex indices were once used as global ids, which produced
    # out-of-range cells and a scrambled surface submesh.
    serial_manifest = json.loads(
        (tmp_path / "forward" / "run" / "fields" / "fields_manifest.json").read_text()
    )
    mpi_manifest = json.loads(
        (tmp_path / "forward" / "mpi" / "mpi_run" / "fields" / "fields_manifest.json").read_text()
    )
    assert [entry["mesh_key"] for entry in serial_manifest["meshes"]] == [
        entry["mesh_key"] for entry in mpi_manifest["meshes"]
    ]
    for serial_entry, mpi_entry in zip(serial_manifest["meshes"], mpi_manifest["meshes"]):
        serial_centroids = _cell_centroids(tmp_path / "forward" / "run" / serial_entry["npz"])
        mpi_centroids = _cell_centroids(
            tmp_path / "forward" / "mpi" / "mpi_run" / mpi_entry["npz"]
        )
        assert mpi_centroids.shape == serial_centroids.shape
        # Rank ownership permutes the cell order, so compare lexicographically
        # sorted centroids (a per-column sort would scramble the pairing).
        np.testing.assert_allclose(
            _sorted_rows(mpi_centroids),
            _sorted_rows(serial_centroids),
            rtol=0.0,
            atol=1.0e-12,
        )
        mpi_arrays = np.load(tmp_path / "forward" / "mpi" / "mpi_run" / mpi_entry["npz"])
        np.testing.assert_allclose(
            mpi_arrays["times"], np.load(tmp_path / "forward" / "run" / serial_entry["npz"])["times"]
        )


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
    # The closed box slowly depletes the bulk (the surface inventory is
    # ~1e-6*theta*area), so the analytic target - which assumes a fixed c - is
    # exact to ~2e-4; the residual-based solver stops just short of it.
    assert block["final"] == pytest.approx(expected, rel=1.0e-3)
    assert 0.0 < block["final"] < 1.0

    # The 0D point species and the bulk must conserve their combined inventory.
    assert abs(result.conservation_errors["total_inventory_balance"]) < 1.0e-6
    terms = result.diagnostics["conservation_terms"]
    assert "bulk_c_A_inventory" in terms
    assert "surface_theta_inventory" in terms
    # Point-bound inventory must be gamma_max * theta * area, not a facet integral.
    assert terms["surface_theta_inventory"] == pytest.approx(
        1.0e-6 * block["final"] * 1.0e-6, rel=1.0e-6
    )

    # The saved scalar trace must match the reported final coverage.
    manifest = json.loads((tmp_path / "run" / "fields" / "fields_manifest.json").read_text())
    assert manifest["scalar_fields"]["theta"]["final"] == pytest.approx(block["final"])

    # theta_bar for a 0D point species *is* the scalar coverage ...
    assert result.kpis["theta_bar_theta"] == pytest.approx(block["final"])
    # ... and a transient rise to equilibrium does have a t90 ...
    assert result.kpis["t_90"] == pytest.approx(result.kpis["scalar_theta_t90"], rel=0.0)
    # ... while a monotone rise has no recovery phase at all.
    assert "recovery_time" not in result.kpis
    assert "t_90" in result.diagnostics["kpi_details"]["unavailable_kpis"] or (
        result.kpis["t_90"] > 0.0
    )

    # The 0D scalar block is a real PETSc unknown: it must be rank-safe too.
    serial_values = dict(_comparable(result))
    mpi_values = _run_mpi(tmp_path / "mpi", _one_d_point_spec(), mesh)
    _assert_close(serial_values, mpi_values, rtol=1.0e-7)


# ---------------------------------------------------------------------------
# 3. Non-convergence, rollback and bounds reporting
# ---------------------------------------------------------------------------


def test_snes_failure_nan_rollback_and_bounds_reporting(tmp_path, monkeypatch):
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

    # (4) Exhausting max_steps before t_end is a *failure*, not a partial success.
    truncated_spec = _stiff_closed_slab_spec(is_steady=False, t_end=1.0e-1, dt=1.0e-2)
    truncated_mesh = _build_mesh(tmp_path / "truncated", truncated_spec, _one_d_geometry())
    truncated_dir = tmp_path / "truncated" / "run"
    with pytest.raises(SolverNotConvergedError) as truncated:
        _run(
            truncated_spec,
            truncated_mesh,
            truncated_dir,
            solver_options={"max_steps": 1},
        )
    assert "max_steps" in str(truncated.value).lower()
    assert truncated.value.diagnostics["converged"] is False
    assert truncated.value.diagnostics["reached_time"] < truncated.value.diagnostics["t_end"]
    truncated_manifest = json.loads((truncated_dir / "manifest.json").read_text())
    assert truncated_manifest["status"] == "FAILED"
    assert truncated_manifest["converged"] is False

    # (5) An *unexpected* solver exception must still leave a FAILED manifest.
    crashing_spec = _one_d_point_spec()
    crashing_mesh = _build_mesh(tmp_path / "crash", crashing_spec, _one_d_geometry())
    crashing_dir = tmp_path / "crash" / "run"
    from physim_mcp.solver.fenicsx_sensor import _MonolithicSnesSolver

    def _explode(self):
        raise ZeroDivisionError("injected solver failure")

    with monkeypatch.context() as patch:
        patch.setattr(_MonolithicSnesSolver, "solve", _explode)
        with pytest.raises(SolverNotConvergedError) as crashed:
            _run(crashing_spec, crashing_mesh, crashing_dir)
    assert "ZeroDivisionError" in str(crashed.value)
    crashed_manifest = json.loads((crashing_dir / "manifest.json").read_text())
    assert crashed_manifest["status"] == "FAILED"
    assert crashed_manifest["diagnostics"]["exception"] == "ZeroDivisionError"

    # (6) Bounds flags are based on *run-wide* extrema: a state that starts out
    # of bounds and recovers is still reported (and never clipped).
    recovering_spec = _recovering_bounds_spec()
    recovering_mesh = _build_mesh(tmp_path / "recovering", recovering_spec, _one_d_geometry())
    recovering = _run(recovering_spec, recovering_mesh, tmp_path / "recovering" / "run")
    assert recovering.converged is True
    recovered = recovering.diagnostics["bounds_violations"]["c_A"]
    assert recovered["run_min"] < 0.0 <= recovered["final_min"]
    assert recovered["negative"] is True
    assert recovered["final_negative"] is False
    assert recovered["violated"] is True
    assert recovering.diagnostics["field_stats"]["c_A"]["final_min"] >= 0.0
    initial_frame = np.load(
        tmp_path / "recovering" / "run" / "fields" / "parent.npz"
    )["values__c_A"][0]
    assert initial_frame.min() == pytest.approx(-0.5, rel=1.0e-12)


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
# 6. Several 0D scalar blocks: cross coupling and per-point functionals
# ---------------------------------------------------------------------------


def test_competitive_scalar_jacobian_and_point_functional_cache(tmp_path):
    """Two coverage species must not share one point functional or one row.

    ``_competitive_spec`` couples ``theta_1`` and ``theta_2`` through
    ``1 - theta_1 - theta_2``, so the scalar Jacobian must carry non-zero
    off-diagonal entries; its closed form at the analytic steady state is

        J = [[k1a c + k1d, k1a c], [k2a c, k2a c + k2d]]

    ``_two_point_spec`` places one species at x = 0 and one at x = L, where the
    bulk value differs: caching the point functional by field name alone made the
    second species read the first species' location.
    """
    competitive_spec = _competitive_spec()
    competitive_mesh = _build_mesh(tmp_path / "competitive", competitive_spec, _one_d_geometry())
    competitive = _run(competitive_spec, competitive_mesh, tmp_path / "competitive" / "run")
    assert competitive.converged is True
    assert competitive.diagnostics["solver_path"] == "snes_scalar"

    k1a, k1d = 2.0e-4, 1.0e-3
    k2a, k2d = 5.0e-4, 2.0e-3
    concentration = 1.0
    total = 1.0 + (k1a / k1d + k2a / k2d) * concentration
    expected_1 = (k1a / k1d) * concentration / total
    expected_2 = (k2a / k2d) * concentration / total

    blocks = competitive.diagnostics["scalar_blocks"]
    assert blocks["theta_1"]["final"] == pytest.approx(expected_1, rel=1.0e-6)
    assert blocks["theta_2"]["final"] == pytest.approx(expected_2, rel=1.0e-6)
    assert competitive.kpis["theta_bar_theta_1"] == pytest.approx(expected_1, rel=1.0e-6)
    assert competitive.kpis["theta_bar_theta_2"] == pytest.approx(expected_2, rel=1.0e-6)

    jacobian = competitive.diagnostics["scalar_jacobian"]
    assert jacobian["names"] == ["theta_1", "theta_2"]
    matrix = np.asarray(jacobian["matrix"], dtype=float)
    # The coverage residual is scaled by gamma_max (inventory per unit coverage),
    # so the Jacobian is gamma_max * d(rate)/d(theta).
    gamma = 1.0e-9
    analytic = gamma * np.asarray(
        [
            [k1a * concentration + k1d, k1a * concentration],
            [k2a * concentration, k2a * concentration + k2d],
        ]
    )
    # The off-diagonal terms are the whole point of this fix.
    assert abs(matrix[0, 1]) > 0.0 and abs(matrix[1, 0]) > 0.0
    np.testing.assert_allclose(matrix, analytic, rtol=1.0e-6, atol=0.0)

    # Pairwise selectivity across two surface species.
    ratios = competitive.diagnostics["selectivity_ratios"]
    assert ratios["surface:theta_1_over_theta_2"] == pytest.approx(
        expected_1 / expected_2, rel=1.0e-6
    )
    assert competitive.kpis["selectivity"] == pytest.approx(
        ratios["surface:theta_1_over_theta_2"], rel=1.0e-6
    )
    # A steady solve has a single frame, so no response time may be invented.
    assert "t_90" not in competitive.kpis
    assert "recovery_time" not in competitive.kpis

    two_point_spec = _two_point_spec()
    two_point_mesh = _build_mesh(tmp_path / "two_point", two_point_spec, _one_d_geometry())
    two_point = _run(two_point_spec, two_point_mesh, tmp_path / "two_point" / "run")
    assert two_point.converged is True
    c_left = 2.0
    sink, diffusivity = 2.0e-3, 1.0e-9
    c_right = c_left - sink * L_X**2 / (2.0 * diffusivity)
    assert c_right == pytest.approx(1.0, rel=1.0e-9)
    ratio = 2.0e-4 / 1.0e-3
    expected_left = ratio * c_left / (1.0 + ratio * c_left)
    expected_right = ratio * c_right / (1.0 + ratio * c_right)
    assert expected_left / expected_right > 1.5  # the two points must differ
    blocks = two_point.diagnostics["scalar_blocks"]
    assert blocks["theta_left"]["point_coord"] == pytest.approx(0.0)
    assert blocks["theta_right"]["point_coord"] == pytest.approx(L_X)
    assert blocks["theta_left"]["final"] == pytest.approx(expected_left, rel=1.0e-6)
    assert blocks["theta_right"]["final"] == pytest.approx(expected_right, rel=1.0e-6)


# ---------------------------------------------------------------------------
# 7. 3D runs and the 3D two-level refinement check
# ---------------------------------------------------------------------------


def test_three_dimensional_refinement_check(tmp_path):
    spec = _box3d_spec()
    mesh = _build_box3d_mesh(tmp_path)
    result = _run(spec, mesh, tmp_path / "run")
    assert result.status is RunStatus.COMPLETED, result.error
    assert result.converged is True
    # Linear steady conduction between 300 K and 330 K averages to 315 K.
    assert result.metrics["observable_T_avg"] == pytest.approx(315.0, rel=1.0e-9)
    assert result.diagnostics["mesh"]["dimension"] == 3
    coarse_cells = result.diagnostics["mesh"]["n_cells"]

    refined = _run(spec, mesh, tmp_path / "refined", solver_options={"refinement_check": True})
    check = refined.diagnostics["refinement_check"]
    assert check["performed"] is True, check
    assert check["levels"] == 2
    # A uniform tetrahedral refinement multiplies every cell by eight.
    assert check["refined_cells"] == 8 * coarse_cells
    assert check["relative_change"]["T_avg"] < 1.0e-10

    # The refined 3D run keeps its facet tags: the interface average still exists.
    assert (tmp_path / "refined" / "refinement_check" / "manifest.json").is_file()


# ---------------------------------------------------------------------------
# 8. Adapter contract: protocol, registry and spec validation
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


# ---------------------------------------------------------------------------
# Fix round: SI parameter conversion, gamma_max units, mesh-resolved points
# ---------------------------------------------------------------------------


def _si_conversion_spec(*, declared_mm: bool) -> ProjectSpec:
    """1D steady sorption model with a configurable unit system.

    ``declared_mm`` declares ``D_A = 1 mm^2/s`` and ``gamma_max = 1 umol/m^2``
    (with ``gamma_max`` present *only* on the ``SurfaceFieldSpec``); otherwise
    the same physics is declared explicitly in SI.  The two specs must solve to
    exactly the same numbers.
    """
    d_a = ParameterDecl(name="D_A", value=1.0, unit="mm^2/s") if declared_mm else ParameterDecl(
        name="D_A", value=1.0e-6, unit="m^2/s"
    )
    if declared_mm:
        gamma_decl = ParameterDecl(name="Gamma_max", value=1.0, unit="umol/m^2")
    else:
        gamma_decl = ParameterDecl(name="Gamma_max", value=1.0e-6, unit="mol/m^2")
    return ProjectSpec(
        name="si-conversion",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
        parameters=[
            d_a,
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            BoundarySpec(
                name="Right",
                predicate={"type": "plane", "axis": "x", "position": "max", "tol": 1e-9},
            ),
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
                # gamma_max is declared ONLY here, never in spec.parameters.
                gamma_max=gamma_decl,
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
                expr="Gamma_max * (k_ads * c_A * (1 - theta) - k_des * theta)",
                unit="mol/(m^2*s)",
            )
        ],
        bcs=[BCSpec(field="c_A", boundary="Left", kind="dirichlet", expr="c_bulk")],
        observables=[
            ObservableSpec(
                name="theta_point",
                kind="expression",
                field="theta",
                region="Right",
                unit="1",
            ),
            ObservableSpec(
                name="c_A_avg",
                kind="volume_average",
                field="c_A",
                region="Slab",
                unit="mol/m^3",
            ),
        ],
        is_steady=True,
    )


def test_declared_units_are_converted_to_si_and_nested_gamma_max_is_collected(
    tmp_path,
):
    """A ``1 mm^2/s`` diffusivity must be solved as ``1e-6 m^2/s``.

    ``gamma_max`` lives only on the ``SurfaceFieldSpec``, so the solver context
    has to collect it too (otherwise the generated form raises ``KeyError``).
    """
    from physim_mcp.symbolic.pint_checker import validate_spec

    declared = _si_conversion_spec(declared_mm=True)
    explicit = _si_conversion_spec(declared_mm=False)

    ok, issues, si = validate_spec(declared)
    assert ok, issues
    assert si["D_A"] == pytest.approx(1.0e-6, abs=0.0)
    assert si["Gamma_max"] == pytest.approx(1.0e-6, abs=0.0)
    assert "Gamma_max" not in {parameter.name for parameter in declared.parameters}

    mesh = _build_mesh(tmp_path, declared, _one_d_geometry())
    converted = _run(declared, mesh, tmp_path / "converted")
    reference = _run(explicit, mesh, tmp_path / "explicit")
    assert converted.converged is True and reference.converged is True
    _assert_close(_comparable(reference), _comparable(converted), rtol=1.0e-9)
    assert converted.diagnostics["scalar_blocks"]["theta"]["gamma_max"] == pytest.approx(
        1.0e-6
    )


def _pure_surface_diffusion_spec(gamma_max: float) -> ProjectSpec:
    """Coverage species diffusing + reacting on an interface, no bulk uptake."""
    return ProjectSpec(
        name="surface-diffusion-gamma",
        domain="sensor_rd",
        dimension=2,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(
            L_x=L_X, L_y=L_SUBSTRATE + L_FILM, area=L_X * (L_SUBSTRATE + L_FILM)
        ),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="D_s", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k_src", value=1.0, unit="1/s"),
            ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
        ],
        subdomains=[
            SubdomainSpec(name="Substrate", physical_tag=1),
            SubdomainSpec(name="SensingFilm", physical_tag=2),
        ],
        boundaries=[
            _plane("Bottom", "y", "min", bodies=["Substrate"]),
            _plane("Top", "y", "max", bodies=["SensingFilm"]),
        ],
        interfaces=[
            InterfaceSideSpec(
                name="CatalyticInterface",
                plus_domain="SensingFilm",
                minus_domain="Substrate",
                species_sides={"c_A": "plus"},
                coupling="one_sided_exchange",
                physical_tag=10,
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
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="CatalyticInterface",
                representation="coverage",
                gamma_max=ParameterDecl(
                    name="Gamma_max", value=gamma_max, unit="mol/m^2"
                ),
                surface_diffusivity="D_s",
                initial_value=0.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            # No boundary_flux at all: the bulk never feeds the surface.
            RateLawSpec(
                kind="surface_source",
                target_field="theta",
                domain_or_interface="CatalyticInterface",
                expr="k_src",
                unit="1/s",
            )
        ],
        default_zero_flux=True,
        t_end=0.05,
        dt=0.01,
    )


def test_gamma_max_scales_the_surface_residual_but_not_coverage(tmp_path):
    """``Gamma`` multiplies every surface term, so ``theta(Gamma, t)`` is invariant.

    With ``D_s > 0`` and no bulk uptake the surface residual is
    ``Gamma*(dtheta/dt - D_s*Delta theta - S)``; scaling ``Gamma`` by 10 must
    leave the solved coverage profile unchanged (before the fix the diffusion
    term was unscaled and the profile moved).
    """
    gamma = 1.0e-5
    low_spec = _pure_surface_diffusion_spec(gamma)
    high_spec = _pure_surface_diffusion_spec(10.0 * gamma)
    mesh = _build_mesh(tmp_path, low_spec, _two_domain_geometry())

    low = _run(low_spec, mesh, tmp_path / "gamma_low")
    high = _run(high_spec, mesh, tmp_path / "gamma_high")
    assert low.converged is True and high.converged is True
    assert low.diagnostics["solver_path"] in {"snes_multi_term", "snes_scalar"}

    def surface_theta(result, run_dir: Path) -> np.ndarray:
        manifest = json.loads(
            (run_dir / "fields" / "fields_manifest.json").read_text()
        )
        entry = next(
            item
            for item in manifest["meshes"]
            if item["kind"] == "surface" and item["region"] == "CatalyticInterface"
        )
        arrays = np.load(run_dir / entry["npz"])
        return arrays["values__theta"][-1]

    low_theta = surface_theta(low, tmp_path / "gamma_low")
    high_theta = surface_theta(high, tmp_path / "gamma_high")
    assert low_theta.shape == high_theta.shape
    assert np.abs(low_theta).max() > 0.0
    np.testing.assert_allclose(high_theta, low_theta, rtol=1.0e-7, atol=1.0e-12)
    # ... and the field statistics agree too.
    _assert_close(_comparable(low), _comparable(high), rtol=1.0e-7)


def _one_d_interface_spec() -> ProjectSpec:
    """1D slab with a point species at ``position: max`` and one at the interface.

    Neither ``BoundarySpec.predicate`` carries a non-standard ``point`` hint:
    the coordinates come from the mesh's own 0D facet tags.
    """
    return ProjectSpec(
        name="1d-mesh-points",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_left", value=2.0, unit="mol/m^3"),
            ParameterDecl(name="S", value=2.0e-3, unit="mol/(m^3*s)"),
            ParameterDecl(name="k_a", value=2.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_d", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-6, unit="mol/m^2"),
        ],
        subdomains=[
            SubdomainSpec(name="Left", physical_tag=1),
            SubdomainSpec(name="Right", physical_tag=2),
        ],
        boundaries=[
            _plane("LeftEnd", "x", "min", tol=1e-12),
            BoundarySpec(
                name="RightEnd",
                predicate={"type": "plane", "axis": "x", "position": "max", "tol": 1e-9},
            ),
        ],
        interfaces=[
            InterfaceSideSpec(
                name="mid",
                plus_domain="Right",
                minus_domain="Left",
                species_sides={"c_A": "plus"},
                physical_tag=10,
            )
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Left", "Right"],
                diffusivity="D_A",
                initial_value="c_left",
                element_degree=1,
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta_right",
                interface="RightEnd",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-6, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            ),
            SurfaceFieldSpec(
                name="theta_mid",
                interface="mid",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-6, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            ),
        ],
        rate_laws=[
            RateLawSpec(
                kind="surface_source",
                target_field="theta_right",
                domain_or_interface="RightEnd",
                expr="k_a * c_A * (1 - theta_right) - k_d * theta_right",
                unit="1/s",
            ),
            RateLawSpec(
                kind="surface_source",
                target_field="theta_mid",
                domain_or_interface="mid",
                expr="k_a * c_A * (1 - theta_mid) - k_d * theta_mid",
                unit="1/s",
            ),
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Left",
                expr="-S",
                unit="mol/(m^3*s)",
            ),
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Right",
                expr="-S",
                unit="mol/(m^3*s)",
            ),
        ],
        bcs=[BCSpec(field="c_A", boundary="LeftEnd", kind="dirichlet", expr="c_left")],
        is_steady=True,
    )


def test_1d_point_coordinates_are_resolved_from_the_mesh(tmp_path):
    """``position: max`` and an internal interface resolve to the exact mesh points.

    The steady profile of the closed slab is ``c(x) = c_left + S/(2D)(x^2-2Lx)``,
    and each point species settles at the Langmuir value ``K c(x)/(1+K c(x))``
    evaluated at its own x.  Using the wrong coordinate (or the spec default 0)
    would give both species the same coverage.
    """
    spec = _one_d_interface_spec()
    from physim_mcp.symbolic.pint_checker import validate_spec

    ok, issues, _ = validate_spec(spec)
    assert ok, issues
    geometry = {
        "dimension": 1,
        "coordinate_system": "cartesian",
        "cross_section_area_m2": 1.0e-6,
        "regions": [
            {"name": "Left", "x0": 0.0, "x1": L_X / 2.0},
            {"name": "Right", "x0": L_X / 2.0, "x1": L_X},
        ],
    }
    mesh = _build_mesh(tmp_path, spec, geometry)
    result = _run(spec, mesh, tmp_path / "run")
    assert result.converged is True
    blocks = result.diagnostics["scalar_blocks"]
    assert blocks["theta_right"]["point_coord"] == pytest.approx(L_X)
    assert blocks["theta_mid"]["point_coord"] == pytest.approx(L_X / 2.0)

    d_a, c_left, source = 1.0e-9, 2.0, 2.0e-3
    k_a, k_d = 2.0e-4, 1.0e-3

    def analytic(x: float) -> float:
        c = c_left + source / (2.0 * d_a) * (x * x - 2.0 * L_X * x)
        return k_a * c / (k_a * c + k_d)

    assert blocks["theta_right"]["final"] == pytest.approx(analytic(L_X), rel=1.0e-6)
    assert blocks["theta_mid"]["final"] == pytest.approx(analytic(L_X / 2.0), rel=1.0e-6)
    assert abs(
        blocks["theta_right"]["final"] - blocks["theta_mid"]["final"]
    ) > 1.0e-3


def test_observable_scaling_area_scale_is_consumed_by_the_solver(tmp_path):
    """The analyzer's ``observable_scaling["area_scale"]`` patch drives 1D physics."""
    spec = _steady_diffusion_spec()
    spec.characteristic_scales = CharacteristicScales(L_x=L_X)
    spec.observable_scaling = {"area_scale": 4.0e-6, "area_scale_units": "m^2"}
    assert spec.characteristic_scales.area is None
    mesh = _build_mesh(tmp_path, spec, _one_d_geometry())
    result = _run(spec, mesh, tmp_path / "run")
    assert result.diagnostics["geometry"]["area_scale"] == pytest.approx(4.0e-6)
    # The Dirichlet value (c_left = 2) fills the closed slab: inventory = c*L*A.
    inventory = result.diagnostics["conservation_terms"]["bulk_c_A_inventory"]
    assert inventory == pytest.approx(2.0 * L_X * 4.0e-6, rel=1.0e-6, abs=0.0)


def _parameter_bc_spec() -> ProjectSpec:
    """Two-layer 2D model with a parameter-driven, spatially varying submesh BC."""
    return ProjectSpec(
        name="submesh-bc",
        domain="sensor_rd",
        dimension=2,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(
            L_x=L_X, L_y=L_SUBSTRATE + L_FILM, area=L_X * (L_SUBSTRATE + L_FILM)
        ),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
            ParameterDecl(name="x_ref", value=L_X, unit="m"),
        ],
        subdomains=[
            SubdomainSpec(name="Substrate", physical_tag=1),
            SubdomainSpec(name="SensingFilm", physical_tag=2),
        ],
        boundaries=[
            _plane("Bottom", "y", "min", bodies=["Substrate"]),
            _plane("Top", "y", "max", bodies=["SensingFilm"]),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["SensingFilm"],
                diffusivity="D_A",
                initial_value=0.0,
                element_degree=2,
            )
        ],
        bcs=[
            BCSpec(
                field="c_A",
                boundary="Top",
                kind="dirichlet",
                # parameter * space: c_bulk in [2, 3] across the top boundary
                expr="c_bulk * (2 + x / x_ref)",
            )
        ],
        observables=[
            ObservableSpec(
                name="c_top",
                kind="surface_average",
                field="c_A",
                region="Top",
                unit="mol/m^3",
            )
        ],
        default_zero_flux=True,
        is_steady=True,
    )


def test_parameter_driven_spatially_varying_dirichlet_bc_on_a_submesh(tmp_path):
    """A codim-0 submesh BC may be a parameter/coordinate expression.

    The imposed value is ``c_bulk*(2 + x/L)``, whose boundary average is
    ``2.5*c_bulk``; halving ``c_bulk`` must halve it (the Constant stays live).
    """
    spec = _parameter_bc_spec()
    from physim_mcp.symbolic.pint_checker import validate_spec

    ok, issues, _ = validate_spec(spec)
    assert ok, issues
    mesh = _build_mesh(tmp_path, spec, _two_domain_geometry())
    result = _run(spec, mesh, tmp_path / "run")
    assert result.converged is True
    # The top boundary spans x in [0, L] and y = L_substrate + L_film.
    expected = 2.5 * 1.0
    assert result.metrics["observable_c_top"] == pytest.approx(expected, rel=1.0e-3)

    halved = _parameter_bc_spec()
    for parameter in halved.parameters:
        if parameter.name == "c_bulk":
            parameter.value = 0.5
    half = _run(halved, mesh, tmp_path / "run_half")
    assert half.metrics["observable_c_top"] == pytest.approx(
        2.5 * 0.5, rel=1.0e-3
    )
    assert half.metrics["observable_c_top"] == pytest.approx(
        0.5 * result.metrics["observable_c_top"], rel=1.0e-3
    )


def _natural_bc_spec() -> ProjectSpec:
    """Steady 1D slab: Dirichlet inflow at x=0, declared Neumann flux at x=L."""
    return ProjectSpec(
        name="natural-bc-balance",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="cartesian",
        characteristic_scales=CharacteristicScales(L_x=L_X, area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_left", value=2.0, unit="mol/m^3"),
            ParameterDecl(name="J_out", value=1.0e-6, unit="mol/(m^2*s)"),
            # Volumetric generation: a *nonzero* source proves the Dirichlet
            # flux is the physical diffusive flux, not a residual-row artefact.
            ParameterDecl(name="k_gen", value=3.0e-3, unit="mol/(m^3*s)"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            _plane("Right", "x", "max", tol=1e-12),
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value="c_left",
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="bulk_source",
                target_field="c_A",
                domain_or_interface="Slab",
                expr="k_gen",
                unit="mol/(m^3*s)",
            )
        ],
        bcs=[
            BCSpec(field="c_A", boundary="Left", kind="dirichlet", expr="c_left"),
            BCSpec(field="c_A", boundary="Right", kind="neumann", expr="J_out"),
        ],
        default_zero_flux=True,
        is_steady=True,
    )


def test_conservation_includes_declared_bc_fluxes_and_the_dirichlet_reaction(
    tmp_path,
):
    """The essential-BC flux is the *physical* diffusive flux, source-independent.

    Steady 1D balance: ``-d/dx(D dc/dx) = k_gen`` with ``c(0) = c_left`` and an
    outward flux ``J_out`` at ``x = L``.  The outward fluxes must sum to the
    volumetric source, so ``flux_dirichlet + flux_neumann - reaction == 0``.
    Summing the unconstrained residual over the Dirichlet rows would instead
    still contain the ``k_gen`` source and could never close this identity.
    """
    spec = _natural_bc_spec()
    from physim_mcp.symbolic.pint_checker import validate_spec

    ok, issues, _ = validate_spec(spec)
    assert ok, issues
    # The discrete P1 boundary flux is O(h) accurate, so build the slab at
    # h = 1e-6 m (MESH_SIZE / 50) to close the identity well below one percent
    # of the source; `_build_mesh` pins MESH_SIZE.
    from physim_mcp.geometry.gmsh_native import build_native_geometry
    from physim_mcp.mesh.mesher import generate_mesh

    geometry = build_native_geometry(_one_d_geometry(), tmp_path / "geometry_refined")
    mesh = generate_mesh(
        tmp_path / "refined", spec, geometry, mesh_size=MESH_SIZE / 50.0
    )
    result = _run(spec, mesh, tmp_path / "run")
    assert result.converged is True
    terms = result.diagnostics["conservation_terms"]
    area = 1.0e-6
    # J_out(0) = J_out(L) - k_gen*L = 1e-6 - 3e-6 = -2e-6 -> outward is +2e-6.
    assert terms["bulk_c_A_flux_dirichlet_bc0"] == pytest.approx(
        2.0e-6 * area, rel=2.0e-3, abs=0.0
    )
    assert terms["bulk_c_A_flux_bc1"] == pytest.approx(1.0e-6 * area, rel=1.0e-9, abs=0.0)
    assert terms["bulk_c_A_reaction"] == pytest.approx(
        3.0e-6 * area, rel=1.0e-9, abs=0.0
    )
    assert result.diagnostics["conservation_has_dirichlet_bc"] == {"c_A": True}
    # Conservation: the essential + natural fluxes match the volumetric source.
    # A residual-row sum would carry the k_gen source on the boundary row and
    # could never satisfy this identity.
    assert (
        terms["bulk_c_A_flux_dirichlet_bc0"]
        + terms["bulk_c_A_flux_bc1"]
        - terms["bulk_c_A_reaction"]
    ) == pytest.approx(0.0, abs=2.0e-14)


@pytest.mark.parametrize(
    "factory",
    [
        _two_domain_spec,
        _one_d_point_spec,
        _steady_diffusion_spec,
        _competitive_spec,
        _two_point_spec,
        _recovering_bounds_spec,
        _out_of_bounds_spec,
        _box3d_spec,
        _one_d_interface_spec,
        _si_conversion_spec,
        _pure_surface_diffusion_spec,
        _parameter_bc_spec,
        _natural_bc_spec,
    ],
)
def test_solver_fixtures_pass_spec_validation(factory):
    """Every positive solver fixture must be a valid ``ProjectSpec``."""
    from physim_mcp.symbolic.pint_checker import validate_spec

    if factory is _si_conversion_spec:
        spec = factory(declared_mm=True)
    elif factory is _pure_surface_diffusion_spec:
        spec = factory(1.0e-5)
    else:
        spec = factory()
    ok, issues, _ = validate_spec(spec)
    assert ok, [issue.message for issue in issues]
