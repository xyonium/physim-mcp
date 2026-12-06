"""Tests for conformal multi-region meshing and declarative BC/interface binding.

The suite exercises the public ``mesh.mesher``/``mesh.predicates`` surface only:

* a 2D two-layer native geometry with an internal interface, four exterior
  boundaries, and a surface species (so both previews are rendered);
* a 3D two-box STEP import (SolidCraft millimetres) that must be scaled to SI
  metres exactly once and fragmented into conformal volumes;
* a 1D layered stack whose BCs are 0D point groups;
* the strict binding failures (``matched 0`` / uncovered exterior facets);
* the individual predicate kinds (``volume_by_name``, ``plane``, ``bbox``,
  ``cylinder``, ``sphere``, ``interface``).

Every generated ``.msh`` is re-read through ``dolfinx.io.gmsh.read_from_msh``
so the tests fail loudly if cell or facet tags would not survive DOLFINx.
"""

from __future__ import annotations

import json
import math
import subprocess
import sys
import textwrap
from pathlib import Path

import pytest

from physim_mcp.geometry.gmsh_native import build_native_geometry
from physim_mcp.geometry.service import geometry_build
from physim_mcp.mesh.mesher import MeshBindingError, generate_mesh
from physim_mcp.mesh.predicates import (
    _plane_matches_entity,
    build_predicate_context,
    match_predicate,
    normalise_entity_name,
    resolve_tags,
)
from physim_mcp.schemas.artifacts import GeometryArtifact
from physim_mcp.schemas.spec import (
    BCSpec,
    BoundarySpec,
    InterfaceSideSpec,
    ParameterDecl,
    ProjectSpec,
    SubdomainSpec,
    SurfaceFieldSpec,
)

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _read_mesh(path: Path, dimension: int):
    """Read a ``.msh`` through DOLFINx, keeping Gmsh's terminal quiet."""
    import gmsh
    from dolfinx.io import gmsh as gmsh_io
    from mpi4py import MPI

    if not gmsh.isInitialized():
        gmsh.initialize()
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.option.setNumber("General.Verbosity", 2)
    return gmsh_io.read_from_msh(str(path), MPI.COMM_WORLD, gdim=dimension)


def _tag_values(meshtags) -> set[int]:
    assert meshtags is not None, "expected MeshTags, got None"
    return {int(value) for value in meshtags.values}


def _facet_cell_link_counts(data, tag: int) -> set[int]:
    """How many cells each facet tagged ``tag`` is incident to (2 = conformal)."""
    mesh = data.mesh
    tdim = mesh.topology.dim
    mesh.topology.create_connectivity(tdim - 1, tdim)
    facet_to_cell = mesh.topology.connectivity(tdim - 1, tdim)
    counts: set[int] = set()
    for facet, value in zip(data.facet_tags.indices, data.facet_tags.values):
        if int(value) == int(tag):
            counts.add(len(facet_to_cell.links(int(facet))))
    return counts


def _plane(name: str, axis: str, position, bodies=None, tol: float = 1e-9) -> BoundarySpec:
    predicate: dict[str, object] = {
        "type": "plane",
        "axis": axis,
        "position": position,
        "tol": tol,
    }
    if bodies is not None:
        predicate["bodies"] = list(bodies)
    return BoundarySpec(name=name, predicate=predicate)


# ---------------------------------------------------------------------------
# Geometry fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def geom_2d(tmp_path):
    """Two touching 1 mm x (200 um + 50 um) layers in SI metres."""
    return build_native_geometry(
        {
            "dimension": 2,
            "coordinate_system": "cartesian",
            "thickness_m": 1e-3,
            "regions": [
                {"name": "Substrate", "x0": 0.0, "x1": 1e-3, "y0": 0.0, "y1": 2e-4},
                {"name": "SensingFilm", "x0": 0.0, "x1": 1e-3, "y0": 2e-4, "y1": 2.5e-4},
            ],
        },
        tmp_path / "geometry",
    )


@pytest.fixture
def geom_1d(tmp_path):
    """Two touching layers along x with a 1 mm^2 cross-section."""
    return build_native_geometry(
        {
            "dimension": 1,
            "coordinate_system": "cartesian",
            "cross_section_area_m2": 1e-6,
            "regions": [
                {"name": "Substrate", "x0": 0.0, "x1": 1e-3},
                {"name": "SensingFilm", "x0": 1e-3, "x1": 1.25e-3},
            ],
        },
        tmp_path / "geometry",
    )


_SOLIDCRAFT_PAYLOAD = {
    "parameters": {"film_h": "1 mm", "width": "10 mm"},
    "commands": [
        {
            "command": "solid.box",
            "params": {
                "body_name": "Substrate",
                "corner": [0, 0, 0],
                "length": "width",
                "width": "width",
                "height": "2 mm",
            },
        },
        {
            "command": "solid.box",
            "params": {
                "body_name": "SensingFilm",
                "corner": [0, 0, "2 mm"],
                "length": "width",
                "width": "width",
                "height": "film_h",
            },
        },
    ],
}


_STEP_SCRIPT = textwrap.dedent(
    """
    import gmsh

    def write(path, film_z):
        gmsh.initialize()
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.model.add("physim_step_fixture")
        substrate = gmsh.model.occ.addBox(0.0, 0.0, 0.0, 10.0, 10.0, 2.0)
        film = gmsh.model.occ.addBox(0.0, 0.0, film_z, 10.0, 10.0, 1.0)
        gmsh.model.occ.synchronize()
        gmsh.model.setEntityName(3, substrate, "Substrate")
        gmsh.model.setEntityName(3, film, "SensingFilm")
        gmsh.write(path)
        gmsh.finalize()

    write({touching!r}, 2.0)
    write({gapped!r}, 3.0)
    """
)


@pytest.fixture(scope="session")
def step_files(tmp_path_factory):
    """Two real SolidCraft-style STEP files (millimetres, two named solids)."""
    root = tmp_path_factory.mktemp("step_models")
    touching = root / "touching.step"
    gapped = root / "gap.step"
    script = _STEP_SCRIPT.format(touching=str(touching), gapped=str(gapped))
    result = subprocess.run(
        [sys.executable, "-c", script],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert touching.stat().st_size > 0 and gapped.stat().st_size > 0
    return {"touching": touching, "gapped": gapped}


def _step_artifact(step_path: Path, *, film_z: list[float], total_z: float) -> GeometryArtifact:
    bodies = [
        {
            "name": "Substrate",
            "volume_m3": 2e-7,
            "bounding_box_m": {"x": [0.0, 1e-2], "y": [0.0, 1e-2], "z": [0.0, 2e-3]},
            "closed": True,
            "faces": 6,
        },
        {
            "name": "SensingFilm",
            "volume_m3": 1e-7,
            "bounding_box_m": {"x": [0.0, 1e-2], "y": [0.0, 1e-2], "z": film_z},
            "closed": True,
            "faces": 6,
        },
    ]
    return GeometryArtifact(
        geometry_hash="step-fixture",
        mode="external_import",
        source_kind="step",
        cad_unit="mm",
        body_names=["Substrate", "SensingFilm"],
        total_volume_m3=3e-7,
        bounding_box_m={"x": [0.0, 1e-2], "y": [0.0, 1e-2], "z": [0.0, total_z]},
        model_step=step_path,
        source_meta={"cad_unit": "mm", "bodies": bodies},
        notes="test STEP fixture in millimetres",
    )


@pytest.fixture(scope="session")
def geom_3d_step(step_files):
    return _step_artifact(step_files["touching"], film_z=[2e-3, 3e-3], total_z=3e-3)


@pytest.fixture(scope="session")
def geom_3d_gap_step(step_files):
    return _step_artifact(step_files["gapped"], film_z=[3e-3, 4e-3], total_z=4e-3)


# ---------------------------------------------------------------------------
# Spec fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def spec_2d():
    return ProjectSpec(
        name="layered-2d",
        dimension=2,
        subdomains=[
            SubdomainSpec(
                name="Substrate",
                predicate={"type": "volume_by_name", "name": "Substrate"},
            ),
            SubdomainSpec(
                name="SensingFilm",
                predicate={"name": "SensingFilm"},
            ),
        ],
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
                species_sides={"theta_CO": "plus", "c_A": "both"},
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta_CO",
                interface="CatalyticInterface",
                gamma_max=ParameterDecl(name="Gamma_CO", value=1e-5, unit="mol/m^2"),
            )
        ],
        bcs=[
            BCSpec(field="c_A", boundary="Top", kind="dirichlet", expr="c_0"),
            BCSpec(field="c_A", boundary="CatalyticInterface", kind="neumann", expr="0.0"),
        ],
    )


@pytest.fixture
def spec_1d():
    return ProjectSpec(
        name="layered-1d",
        dimension=1,
        subdomains=[
            # Empty predicate: falls back to the subdomain's own name.
            SubdomainSpec(name="Substrate"),
            SubdomainSpec(name="SensingFilm", predicate={"type": "volume_by_name"}),
        ],
        boundaries=[
            _plane("Left", "x", "min", tol=1e-12),
            _plane("Right", "x", "max", tol=1e-12),
        ],
        interfaces=[
            InterfaceSideSpec(
                name="LayerInterface",
                plus_domain="SensingFilm",
                minus_domain="Substrate",
            )
        ],
    )


def _solid_boundaries(*, include_top: bool = True) -> list[BoundarySpec]:
    boundaries = [
        _plane("Bottom", "z", "min"),
        _plane("WallXMin", "x", "min"),
        _plane("WallXMax", "x", "max"),
        _plane("WallYMin", "y", "min"),
        _plane("WallYMax", "y", "max"),
    ]
    if include_top:
        boundaries.append(_plane("Top", "z", "max"))
    return boundaries


def _solid_spec(
    *,
    include_top: bool = True,
    default_zero_flux: bool = False,
) -> ProjectSpec:
    return ProjectSpec(
        name="solid-stack",
        dimension=3,
        default_zero_flux=default_zero_flux,
        subdomains=[
            SubdomainSpec(name="Substrate", predicate={"type": "volume_by_name", "name": "Substrate"}),
            SubdomainSpec(name="SensingFilm", predicate={"type": "volume_by_name", "name": "SensingFilm"}),
        ],
        boundaries=_solid_boundaries(include_top=include_top),
        interfaces=[
            InterfaceSideSpec(
                name="FilmSubInterface",
                plus_domain="SensingFilm",
                minus_domain="Substrate",
                species_sides={"c_A": "both"},
            )
        ],
    )


@pytest.fixture
def spec_3d():
    return _solid_spec()


@pytest.fixture
def spec_3d_missing_bc():
    return _solid_spec(include_top=False)


# ---------------------------------------------------------------------------
# 2D conformal multi-region mesh
# ---------------------------------------------------------------------------


def test_conformal_2d_multiregion_and_interface_predicate(tmp_path, spec_2d, geom_2d):
    art = generate_mesh(tmp_path, spec_2d, geom_2d, mesh_size=5e-5)

    assert (tmp_path / "mesh/domain.msh").exists()
    assert (tmp_path / "mesh/submeshes.json").exists()
    assert (tmp_path / "mesh/bc_preview.png").exists()
    assert (tmp_path / "mesh/interface_callout.png").exists()
    assert art.msh_path.exists() and art.submeshes_path.exists()
    assert art.bc_preview_png.exists() and art.interface_callout_png.exists()

    assert art.dimension == 2
    assert art.subdomain_tags["Substrate"] > 0
    assert art.subdomain_tags["SensingFilm"] > 0
    assert art.boundary_tags["Bottom"] > 0
    assert art.boundary_tags["Top"] > 0
    assert art.interface_tags["CatalyticInterface"] > 0
    assert art.interface_sides["CatalyticInterface"]["plus_domain"] == "SensingFilm"
    assert art.interface_sides["CatalyticInterface"]["minus_domain"] == "Substrate"
    assert art.interface_sides["CatalyticInterface"]["species_sides"]["theta_CO"] == "plus"
    assert art.quality["min_sicn"] > 0.2
    assert art.quality["n_elements"] > 0
    assert art.exterior_coverage_fraction == pytest.approx(1.0)

    # Area / length checksums from OCC getMass (SI metres).
    assert art.tagged_measures["Substrate"] == pytest.approx(2e-7, rel=1e-9)
    assert art.tagged_measures["SensingFilm"] == pytest.approx(5e-8, rel=1e-9)
    assert art.tagged_measures["CatalyticInterface"] == pytest.approx(1e-3, rel=1e-9)
    assert art.subdomain_volumes["Substrate"] == pytest.approx(2e-10, rel=1e-9)

    # Physical tags are unique positive integers across every group.
    all_tags = [
        *art.subdomain_tags.values(),
        *art.boundary_tags.values(),
        *art.interface_tags.values(),
    ]
    assert len(all_tags) == len(set(all_tags))
    assert all(tag > 0 for tag in all_tags)

    # DOLFINx must read cell and facet tags, including the internal interface.
    data = _read_mesh(art.msh_path, 2)
    assert data.cell_tags is not None
    assert _tag_values(data.cell_tags).issuperset(art.subdomain_tags.values())
    assert data.facet_tags is not None
    facet_values = _tag_values(data.facet_tags)
    assert facet_values.issuperset({*art.boundary_tags.values(), *art.interface_tags.values()})
    # Conformal internal facets are shared by exactly two adjacent cells.
    assert _facet_cell_link_counts(data, art.interface_tags["CatalyticInterface"]) == {2}

    payload = json.loads((tmp_path / "mesh/submeshes.json").read_text(encoding="utf-8"))
    assert payload["mesh_hash"] == art.mesh_hash
    assert payload["dimension"] == 2
    assert payload["interface_sides"]["CatalyticInterface"]["plus_domain"] == "SensingFilm"
    assert payload["interfaces"]["CatalyticInterface"]["physical_tag"] == art.interface_tags[
        "CatalyticInterface"
    ]
    assert payload["predicate_report"]["subdomains"]["Substrate"]["matched"] > 0
    assert payload["exterior_coverage"]["fraction"] == pytest.approx(1.0)
    assert payload["tagged_measures"]["CatalyticInterface"] == pytest.approx(1e-3, rel=1e-9)
    assert payload["quality"]["min_sicn"] == pytest.approx(art.quality["min_sicn"])


# ---------------------------------------------------------------------------
# 3D STEP round-trip, uncovered BC, detached interface
# ---------------------------------------------------------------------------


def test_step_roundtrip_and_topology_change_fails_loudly(
    tmp_path, spec_3d, geom_3d_step, spec_3d_missing_bc, geom_3d_gap_step
):
    art_3d = generate_mesh(tmp_path / "ok", spec_3d, geom_3d_step, mesh_size=1e-3)
    assert art_3d.interface_tags["FilmSubInterface"] > 0
    assert art_3d.tagged_measures["FilmSubInterface"] > 0.0
    assert art_3d.tagged_measures["FilmSubInterface"] == pytest.approx(1e-4, rel=1e-6)
    assert art_3d.tagged_measures["Substrate"] == pytest.approx(2e-7, rel=1e-6)
    assert art_3d.tagged_measures["SensingFilm"] == pytest.approx(1e-7, rel=1e-6)
    assert art_3d.exterior_coverage_fraction == pytest.approx(1.0)
    assert art_3d.interface_sides["FilmSubInterface"]["plus_domain"] == "SensingFilm"
    assert art_3d.interface_sides["FilmSubInterface"]["minus_domain"] == "Substrate"

    # The STEP is authored in millimetres: OCCScaling must apply 1e-3 exactly once.
    data = _read_mesh(art_3d.msh_path, 3)
    coordinates = data.mesh.geometry.x
    assert coordinates[:, 0].max() == pytest.approx(1e-2, rel=1e-9)
    assert coordinates[:, 1].max() == pytest.approx(1e-2, rel=1e-9)
    assert coordinates[:, 2].max() == pytest.approx(3e-3, rel=1e-9)
    assert coordinates[:, 2].min() == pytest.approx(0.0, abs=1e-12)

    assert data.cell_tags is not None
    assert _tag_values(data.cell_tags).issuperset(art_3d.subdomain_tags.values())
    assert data.facet_tags is not None
    assert _tag_values(data.facet_tags).issuperset(
        {*art_3d.boundary_tags.values(), *art_3d.interface_tags.values()}
    )
    assert _facet_cell_link_counts(data, art_3d.interface_tags["FilmSubInterface"]) == {2}

    with pytest.raises(MeshBindingError, match="uncovered"):
        generate_mesh(tmp_path / "uncovered", spec_3d_missing_bc, geom_3d_step, mesh_size=1e-3)
    assert not (tmp_path / "uncovered/mesh/domain.msh").exists()

    with pytest.raises(MeshBindingError, match="matched 0"):
        generate_mesh(tmp_path / "detached", spec_3d, geom_3d_gap_step, mesh_size=1e-3)
    assert not (tmp_path / "detached/mesh/domain.msh").exists()


def test_mesher_falls_back_to_project_source_meta(tmp_path, spec_3d, step_files):
    """Without artifact metadata the mesher reads geometry/source_meta.json."""
    geometry = tmp_path / "geometry"
    geometry.mkdir(parents=True)
    step_copy = geometry / "model.step"
    step_copy.write_bytes(step_files["touching"].read_bytes())
    source_meta = {
        "cad_unit": "mm",
        "body_names": ["Substrate", "SensingFilm"],
        "bodies": [
            {
                "name": "Substrate",
                "volume_m3": 2e-7,
                "bounding_box_m": {"x": [0.0, 1e-2], "y": [0.0, 1e-2], "z": [0.0, 2e-3]},
            },
            {
                "name": "SensingFilm",
                "volume_m3": 1e-7,
                "bounding_box_m": {"x": [0.0, 1e-2], "y": [0.0, 1e-2], "z": [2e-3, 3e-3]},
            },
        ],
    }
    (geometry / "source_meta.json").write_text(json.dumps(source_meta), encoding="utf-8")

    artifact = GeometryArtifact(
        mode="external_import",
        source_kind="step",
        cad_unit="",  # forces the source_meta.json fallback
        model_step=step_copy,
        source_meta={},
    )
    art = generate_mesh(tmp_path, spec_3d, artifact, mesh_size=1e-3)
    assert art.subdomain_tags["Substrate"] > 0
    assert art.interface_tags["FilmSubInterface"] > 0
    assert art.warnings  # missing artifact names are reported, never silent


@pytest.mark.asyncio
async def test_real_solidcraft_step_meshes_conformally(tmp_path, spec_3d):
    """End-to-end: real solidcraft-cli build -> STEP import -> conformal 3D mesh."""
    geom = await geometry_build(
        tmp_path,
        mode="solidcraft_commands",
        payload=_SOLIDCRAFT_PAYLOAD,
        spec=None,
    )
    assert geom.source_kind == "sc"
    assert geom.cad_unit == "mm"
    assert geom.model_step is not None and geom.model_step.exists()

    art = generate_mesh(tmp_path, spec_3d, geom, mesh_size=1e-3)
    assert art.dimension == 3
    assert set(art.subdomain_tags) == {"Substrate", "SensingFilm"}
    assert art.interface_tags["FilmSubInterface"] > 0
    assert art.tagged_measures["Substrate"] == pytest.approx(2e-7, rel=1e-6)
    assert art.tagged_measures["SensingFilm"] == pytest.approx(1e-7, rel=1e-6)
    assert art.tagged_measures["FilmSubInterface"] == pytest.approx(1e-4, rel=1e-6)
    assert art.exterior_coverage_fraction == pytest.approx(1.0)

    data = _read_mesh(art.msh_path, 3)
    coordinates = data.mesh.geometry.x
    assert coordinates[:, 2].max() == pytest.approx(3e-3, rel=1e-9)
    assert coordinates[:, 2].min() == pytest.approx(0.0, abs=1e-12)
    assert _tag_values(data.cell_tags).issuperset(art.subdomain_tags.values())
    assert _facet_cell_link_counts(data, art.interface_tags["FilmSubInterface"]) == {2}


# ---------------------------------------------------------------------------
# 1D layered stack
# ---------------------------------------------------------------------------


def test_1d_layered_mesh_boundaries_and_interface(tmp_path, spec_1d, geom_1d):
    art = generate_mesh(tmp_path, spec_1d, geom_1d, mesh_size=2e-5)

    assert art.dimension == 1
    assert (tmp_path / "mesh/domain.msh").exists()
    assert (tmp_path / "mesh/bc_preview.png").exists()
    assert art.interface_callout_png is None  # no surface species in 1D
    assert art.exterior_coverage_fraction == pytest.approx(1.0)
    assert art.interface_tags["LayerInterface"] > 0
    assert art.interface_sides["LayerInterface"]["plus_domain"] == "SensingFilm"
    assert art.tagged_measures["Substrate"] == pytest.approx(1e-3, rel=1e-9)
    assert art.tagged_measures["SensingFilm"] == pytest.approx(2.5e-4, rel=1e-9)
    assert art.subdomain_volumes["Substrate"] == pytest.approx(1e-9, rel=1e-9)
    assert art.subdomain_volumes["SensingFilm"] == pytest.approx(2.5e-10, rel=1e-9)

    data = _read_mesh(art.msh_path, 1)
    assert data.cell_tags is not None
    assert _tag_values(data.cell_tags) == set(art.subdomain_tags.values())
    assert data.facet_tags is not None
    facet_values = _tag_values(data.facet_tags)
    assert facet_values.issuperset({*art.boundary_tags.values(), *art.interface_tags.values()})


def test_axisymmetric_annulus_subdomain_volumes(tmp_path):
    """2D axisymmetric meshes integrate 2*pi*r over each subdomain exactly."""
    geometry = build_native_geometry(
        {
            "dimension": 2,
            "coordinate_system": "axisymmetric",
            "regions": [
                {"name": "Core", "x0": 0.0, "x1": 1e-3, "y0": 0.0, "y1": 1e-3},
                {"name": "Shell", "x0": 1e-3, "x1": 2e-3, "y0": 0.0, "y1": 1e-3},
            ],
        },
        tmp_path / "geometry",
    )
    spec = ProjectSpec(
        name="axisymmetric-stack",
        dimension=2,
        coordinate_system="axisymmetric",
        subdomains=[SubdomainSpec(name="Core"), SubdomainSpec(name="Shell")],
        boundaries=[
            _plane("Bottom", "y", "min"),
            _plane("Top", "y", "max"),
            _plane("Axis", "x", "min"),
            _plane("Outer", "x", "max"),
        ],
        interfaces=[
            InterfaceSideSpec(name="RadialInterface", plus_domain="Shell", minus_domain="Core")
        ],
    )
    art = generate_mesh(tmp_path, spec, geometry, mesh_size=1e-4)
    assert art.subdomain_volumes["Core"] == pytest.approx(math.pi * 1e-9, rel=1e-9)
    assert art.subdomain_volumes["Shell"] == pytest.approx(math.pi * 3e-9, rel=1e-9)
    assert art.tagged_measures["RadialInterface"] == pytest.approx(1e-3, rel=1e-9)
    assert art.exterior_coverage_fraction == pytest.approx(1.0)


# ---------------------------------------------------------------------------
# default_zero_flux / coverage semantics
# ---------------------------------------------------------------------------


def test_default_zero_flux_waives_coverage_and_tags_remaining_facets(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.boundaries = [boundary for boundary in spec.boundaries if boundary.name != "Top"]
    spec.default_zero_flux = True

    art = generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)
    assert 0.0 < art.exterior_coverage_fraction < 1.0
    assert "Top" not in art.boundary_tags
    zero_flux_tag = art.predicate_report["zero_flux"]["physical_tag"]
    assert zero_flux_tag > 0
    assert art.predicate_report["zero_flux"]["facet_count"] > 0

    data = _read_mesh(art.msh_path, 2)
    assert zero_flux_tag in _tag_values(data.facet_tags)


def test_surface_field_on_exterior_boundary_emits_callout(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.surface_fields = [
        SurfaceFieldSpec(name="theta_edge", interface="Top", representation="coverage")
    ]
    art = generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)
    assert art.interface_callout_png is not None
    assert art.interface_callout_png.exists()
    assert (tmp_path / "mesh/interface_callout.png").exists()

    payload = json.loads((tmp_path / "mesh/submeshes.json").read_text(encoding="utf-8"))
    assert payload["surface_fields"] == [
        {"field": "theta_edge", "region": "Top", "kind": "boundary", "side": ""}
    ]
    assert payload["predicate_report"]["surface_fields"][0]["kind"] == "boundary"


def test_unknown_surface_field_region_raises(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.surface_fields = [SurfaceFieldSpec(name="theta_bad", interface="GhostInterface")]
    with pytest.raises(
        MeshBindingError, match="neither a declared interface nor a boundary"
    ):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)
    assert not (tmp_path / "mesh/domain.msh").exists()


def test_uncovered_exterior_facets_raise_without_default_zero_flux(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.boundaries = [boundary for boundary in spec.boundaries if boundary.name != "Top"]
    with pytest.raises(MeshBindingError, match="uncovered"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


# ---------------------------------------------------------------------------
# Strict binding failures
# ---------------------------------------------------------------------------


def test_unknown_subdomain_name_matches_zero(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.subdomains[0].predicate = {"type": "volume_by_name", "name": "NoSuchBody"}
    with pytest.raises(MeshBindingError, match="matched 0"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


def test_empty_boundary_predicate_matches_zero(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.boundaries[0].predicate = {}
    with pytest.raises(MeshBindingError, match="matched 0"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


def test_interface_between_non_touching_domains_matches_zero(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    # A declared (plus, minus) pair that does not share facets must not bind.
    spec.interfaces[0].minus_domain = "GhostBody"
    spec.interfaces[0].predicate = {}
    with pytest.raises(MeshBindingError, match="matched 0"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


def test_interface_between_must_match_declared_plus_minus_pair(tmp_path, spec_2d, geom_2d):
    conflicting = spec_2d.model_copy(deep=True)
    conflicting.interfaces[0].predicate = {
        "type": "interface",
        "between": ["SensingFilm", "GhostBody"],
    }
    with pytest.raises(MeshBindingError, match="conflicts with"):
        generate_mesh(tmp_path / "conflict", conflicting, geom_2d, mesh_size=1e-4)

    # A reversed pair is the same interface: it must be accepted, and the
    # published plus/minus sides stay those of the declaration.
    reversed_spec = spec_2d.model_copy(deep=True)
    reversed_spec.interfaces[0].predicate = {
        "type": "interface",
        "between": ["Substrate", "SensingFilm"],
    }
    art = generate_mesh(tmp_path / "reversed", reversed_spec, geom_2d, mesh_size=1e-4)
    assert art.interface_sides["CatalyticInterface"]["plus_domain"] == "SensingFilm"
    assert art.interface_sides["CatalyticInterface"]["minus_domain"] == "Substrate"
    assert art.interface_tags["CatalyticInterface"] > 0


def test_interface_between_non_sequence_raises_binding_error(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.interfaces[0].predicate = {"type": "interface", "between": 1}
    with pytest.raises(MeshBindingError, match="list or tuple of two"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)
    assert not (tmp_path / "mesh/domain.msh").exists()


def test_overlapping_subdomains_raise(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.subdomains[1].predicate = {"type": "volume_by_name", "name": "Substrate"}
    with pytest.raises(MeshBindingError, match="overlap"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


def test_boundary_claiming_an_interface_facet_raises(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.boundaries.append(_plane("Mid", "y", 2e-4))
    with pytest.raises(MeshBindingError, match="overlap"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


def test_duplicate_and_overlapping_declarations_raise(tmp_path, spec_2d, geom_2d):
    duplicate_subdomain = spec_2d.model_copy(deep=True)
    duplicate_subdomain.subdomains.append(
        duplicate_subdomain.subdomains[0].model_copy(deep=True)
    )
    with pytest.raises(MeshBindingError, match="duplicate subdomain"):
        generate_mesh(tmp_path / "dup_sub", duplicate_subdomain, geom_2d, mesh_size=1e-4)

    duplicate_interface = spec_2d.model_copy(deep=True)
    duplicate_interface.interfaces.append(
        duplicate_interface.interfaces[0].model_copy(deep=True)
    )
    with pytest.raises(MeshBindingError, match="duplicate interface"):
        generate_mesh(tmp_path / "dup_itf", duplicate_interface, geom_2d, mesh_size=1e-4)

    overlapping_interface = spec_2d.model_copy(deep=True)
    overlapping_interface.interfaces.append(
        InterfaceSideSpec(
            name="SecondInterface",
            plus_domain="SensingFilm",
            minus_domain="Substrate",
        )
    )
    with pytest.raises(MeshBindingError, match="interface overlap"):
        generate_mesh(tmp_path / "overlap_itf", overlapping_interface, geom_2d, mesh_size=1e-4)


def test_unsupported_predicate_type_raises(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.subdomains[0].predicate = {"type": "hyperbolic_paraboloid"}
    with pytest.raises(MeshBindingError, match="unsupported predicate"):
        generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)


# ---------------------------------------------------------------------------
# Individual predicate kinds
# ---------------------------------------------------------------------------


@pytest.fixture
def predicate_model():
    """A cylinder, a sphere, and a box in one OCC model (millimetres -> metres)."""
    import gmsh

    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    gmsh.option.setNumber("General.Verbosity", 2)
    gmsh.option.setNumber("Geometry.OCCScaling", 1.0)
    gmsh.model.add("predicate-fixture")
    cylinder = gmsh.model.occ.addCylinder(0.0, 0.0, 0.0, 0.0, 0.0, 2e-3, 1e-3)
    sphere = gmsh.model.occ.addSphere(5e-3, 0.0, 1e-3, 5e-4)
    box = gmsh.model.occ.addBox(-3e-3, -3e-3, 0.0, 1e-3, 1e-3, 1e-3)
    gmsh.model.occ.synchronize()
    gmsh.model.setEntityName(3, cylinder, "Cylinder")
    gmsh.model.setEntityName(3, sphere, "Sphere")
    gmsh.model.setEntityName(3, box, "Box")
    surfaces = {t: gmsh.model.getType(2, t) for _, t in gmsh.model.getEntities(2)}

    def corner_points(tag: int):
        return [
            gmsh.model.getValue(0, point_tag, [])
            for _, point_tag in gmsh.model.getBoundary(
                [(2, tag)], combined=False, oriented=False, recursive=True
            )
        ]

    def plane_at_z_zero(surface_type: str) -> list[int]:
        matches: list[int] = []
        if surface_type != "Plane":
            return matches
        for tag, kind in surfaces.items():
            if kind != "Plane":
                continue
            points = corner_points(tag)
            if points and all(abs(float(point[2])) < 1e-12 for point in points):
                matches.append(tag)
        return matches

    z_zero_planes = plane_at_z_zero("Plane")
    try:
        yield {
            "model": gmsh.model,
            "volumes": {"Cylinder": cylinder, "Sphere": sphere, "Box": box},
            "lateral": [t for t, kind in surfaces.items() if kind == "Cylinder"],
            "sphere_surface": [t for t, kind in surfaces.items() if kind == "Sphere"],
            "bottom_cap": [
                tag
                for tag in z_zero_planes
                if all(abs(float(point[0])) <= 1.0001e-3 for point in corner_points(tag))
            ],
            "box_bottom": [
                tag
                for tag in z_zero_planes
                if all(float(point[0]) <= -1.9999e-3 for point in corner_points(tag))
            ],
        }
    finally:
        gmsh.finalize()


def test_predicate_kinds_match_expected_entities(predicate_model):
    model = predicate_model["model"]
    volumes = predicate_model["volumes"]
    context = build_predicate_context(
        model,
        3,
        {
            "Cylinder": [volumes["Cylinder"]],
            "Sphere": [volumes["Sphere"]],
            "Box": [volumes["Box"]],
        },
    )

    lateral = match_predicate(
        context,
        {
            "type": "cylinder",
            "axis": "z",
            "origin": [0.0, 0.0, 0.0],
            "radius": 1e-3,
            "tol": 1e-9,
            "z_min": -1e-9,
            "z_max": 2e-3 + 1e-9,
        },
    )
    assert lateral == predicate_model["lateral"]

    sphere = match_predicate(
        context,
        {
            "type": "sphere",
            "center": [5e-3, 0.0, 1e-3],
            "radius": 5e-4,
            "tol": 1e-9,
        },
    )
    assert sphere == predicate_model["sphere_surface"]

    assert (
        match_predicate(
            context,
            {
                "type": "cylinder",
                "axis": "z",
                "origin": [0.0, 0.0, 0.0],
                "radius": 2e-3,
                "tol": 1e-9,
            },
        )
        == []
    )

    z_zero = match_predicate(context, {"type": "plane", "axis": "z", "position": 0.0, "tol": 1e-9})
    assert set(z_zero) == {*predicate_model["bottom_cap"], *predicate_model["box_bottom"]}

    # The cylindrical wall's seam vertices all sit on x = r, but the wall is
    # not planar: a plane predicate there must reject it (and the caps, whose
    # centre of mass is on the axis rather than at x = r).
    seam_plane = match_predicate(
        context, {"type": "plane", "axis": "x", "position": 1e-3, "tol": 1e-9}
    )
    assert predicate_model["lateral"][0] not in seam_plane
    assert seam_plane == []

    box_volume = match_predicate(
        context,
        {
            "type": "bbox",
            "min": [-3.1e-3, -3.1e-3, -1e-6],
            "max": [-1.9e-3, -1.9e-3, 1.1e-3],
            "tol": 1e-9,
        },
        target_dim=3,
    )
    assert box_volume == [volumes["Box"]]

    # Case-insensitive and STEP-prefix tolerant name matching.
    assert match_predicate(
        context, {"type": "volume_by_name", "name": "shapes/cylinder"}
    ) == [volumes["Cylinder"]]
    assert match_predicate(context, {"name": "Sphere"}, target_dim=3) == [volumes["Sphere"]]
    assert normalise_entity_name("Shapes/Substrate") == "Substrate"
    assert normalise_entity_name("  Film ") == "Film"
    assert normalise_entity_name("") == ""


def test_plane_predicate_rejects_curved_2d_arc_with_endpoints_on_plane():
    """A semicircular arc whose endpoints lie on y=0 must not be tagged as a BC."""
    import gmsh

    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    gmsh.option.setNumber("General.Verbosity", 2)
    try:
        gmsh.model.add("arc-fixture")
        radius = 1e-3
        center = gmsh.model.occ.addPoint(0.0, 0.0, 0.0)
        start = gmsh.model.occ.addPoint(radius, 0.0, 0.0)
        end = gmsh.model.occ.addPoint(-radius, 0.0, 0.0)
        gmsh.model.occ.addCircleArc(start, center, end)  # endpoints on y=0, bulges off it
        chord = gmsh.model.occ.addLine(start, end)
        gmsh.model.occ.synchronize()
        types = {tag: gmsh.model.getType(1, tag) for _, tag in gmsh.model.getEntities(1)}
        arcs = [tag for tag, kind in types.items() if kind == "Circle"]
        lines = [tag for tag, kind in types.items() if kind == "Line"]
        assert arcs and lines and chord in lines

        context = build_predicate_context(gmsh.model, 2, {})
        matches = match_predicate(
            context, {"type": "plane", "axis": "y", "position": 0.0, "tol": 1e-9}
        )
        assert set(matches) == set(lines)
        assert not set(arcs) & set(matches)
    finally:
        gmsh.finalize()


def test_plane_rejects_untyped_curved_entity_and_missing_center_of_mass(
    predicate_model, monkeypatch
):
    from physim_mcp.mesh import predicates as predicates_module

    context = build_predicate_context(
        predicate_model["model"],
        3,
        {name: [tag] for name, tag in predicate_model["volumes"].items()},
    )
    lateral = predicate_model["lateral"][0]

    # No type information: the bounding extent alone must reject the wall.
    context._types[(2, lateral)] = "Unknown"
    assert (
        _plane_matches_entity(
            context, 2, lateral, "x", (0.0, 0.0, 0.0), 1e-3, 1e-9
        )
        is False
    )

    # The planar cap passes the extent/point checks, so it isolates the
    # centre-of-mass guard rather than being rejected earlier by its bbox.
    cap = predicate_model["bottom_cap"][0]
    context._types[(2, cap)] = "Unknown"
    assert (
        _plane_matches_entity(
            context, 2, cap, "z", (0.0, 0.0, 0.0), 0.0, 1e-9
        )
        is True
    )

    # If the centre of mass cannot be queried, a non-Plane type is unproven.
    monkeypatch.setattr(
        predicates_module, "_center_of_mass", lambda *args, **kwargs: None
    )
    context._types[(2, cap)] = "Unknown"
    assert (
        _plane_matches_entity(
            context, 2, cap, "z", (0.0, 0.0, 0.0), 0.0, 1e-9
        )
        is False
    )

    # An explicit OCC Plane remains accepted when the centre of mass is missing.
    context._types[(2, cap)] = "Plane"
    assert (
        _plane_matches_entity(
            context, 2, cap, "z", (0.0, 0.0, 0.0), 0.0, 1e-9
        )
        is True
    )


def test_resolve_tags_reports_coverage_and_zero_flux(predicate_model):
    model = predicate_model["model"]
    volumes = predicate_model["volumes"]
    spec = ProjectSpec(
        name="predicate-report",
        dimension=3,
        default_zero_flux=True,
        subdomains=[
            SubdomainSpec(name="Cylinder"),
            SubdomainSpec(name="Sphere", predicate={"type": "volume_by_name", "name": "Sphere"}),
        ],
        boundaries=[
            _plane("Base", "z", "min"),
        ],
    )
    report = resolve_tags(
        model,
        3,
        spec,
        {name: [tag] for name, tag in volumes.items()},
    )
    assert report.subdomains["Cylinder"].tags == (volumes["Cylinder"],)
    assert report.subdomains["Sphere"].tags == (volumes["Sphere"],)
    assert report.boundaries["Base"].tags  # cylinder cap + box bottom + sphere seam
    assert 0.0 < report.exterior_coverage_fraction < 1.0
    assert report.zero_flux_facets
    payload = report.as_dict()
    assert payload["subdomains"]["Cylinder"]["measure"] > 0
    assert payload["zero_flux"]["facet_count"] == len(report.zero_flux_facets)


# ---------------------------------------------------------------------------
# Local refinements, defaults, determinism
# ---------------------------------------------------------------------------


def test_local_refinements_are_applied_and_recorded(tmp_path, spec_2d, geom_2d):
    baseline = generate_mesh(tmp_path / "baseline", spec_2d, geom_2d, mesh_size=1e-4)
    art = generate_mesh(
        tmp_path,
        spec_2d,
        geom_2d,
        mesh_size=1e-4,
        local_refinements=[{"type": "interface", "name": "CatalyticInterface", "size": 2e-5}],
    )
    assert art.local_refinements
    assert art.local_refinements[0]["name"] == "CatalyticInterface"
    assert art.local_refinements[0]["size"] == pytest.approx(2e-5)
    assert art.local_refinements[0]["entity_count"] > 0
    assert art.msh_path.exists()
    # Refining the interface with the same global mesh_size must add cells.
    assert art.quality["n_cells"] > baseline.quality["n_cells"]


def test_local_refinement_with_unknown_name_raises(tmp_path, spec_2d, geom_2d):
    with pytest.raises(MeshBindingError, match="matched 0"):
        generate_mesh(
            tmp_path,
            spec_2d,
            geom_2d,
            mesh_size=1e-4,
            local_refinements=[{"type": "interface", "name": "Missing", "size": 2e-5}],
        )


def test_default_mesh_size_is_derived_from_geometry(tmp_path, spec_2d, geom_2d):
    art = generate_mesh(tmp_path, spec_2d, geom_2d)
    assert art.mesh_size is not None and art.mesh_size > 0
    assert art.quality["n_cells"] > 0
    assert art.mesh_hash


def test_generation_is_deterministic_across_repeated_calls(tmp_path, spec_2d, geom_2d):
    first = generate_mesh(tmp_path / "first", spec_2d, geom_2d, mesh_size=1e-4)
    second = generate_mesh(tmp_path / "second", spec_2d, geom_2d, mesh_size=1e-4)
    assert first.mesh_hash == second.mesh_hash
    assert first.subdomain_tags == second.subdomain_tags
    assert first.boundary_tags == second.boundary_tags
    assert first.interface_tags == second.interface_tags


def test_unbound_bc_reference_is_reported_as_warning(tmp_path, spec_2d, geom_2d):
    spec = spec_2d.model_copy(deep=True)
    spec.bcs.append(BCSpec(field="c_A", boundary="Ghost", kind="dirichlet", expr="0.0"))
    art = generate_mesh(tmp_path, spec, geom_2d, mesh_size=1e-4)
    assert any("Ghost" in warning for warning in art.warnings)
    assert art.msh_path.exists()
