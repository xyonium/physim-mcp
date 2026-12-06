"""Tests for the three-mode geometry engine.

The SolidCraft cases drive a real ``solidcraft-cli mcp --headless`` server, so
they are slower than the native-Gmsh cases; every test still exercises the
public ``geometry.service`` surface that the MCP server exposes.
"""

from __future__ import annotations

import json

import pytest

from physim_mcp.geometry.service import geometry_build, geometry_import, geometry_inspect
from physim_mcp.geometry.solidcraft_bridge import SolidCraftSession
from physim_mcp.schemas.spec import CharacteristicScales, ProjectSpec

PARAMETRIC_PAYLOAD = {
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


def _small_scale_spec() -> ProjectSpec:
    """A spec whose declared scales are far below the 10 mm CAD part."""
    return ProjectSpec(
        name="scale-mismatch",
        dimension=3,
        characteristic_scales=CharacteristicScales(
            L_x=1e-5,
            L_y=1e-5,
            L_z=1e-5,
            units="m",
        ),
    )


@pytest.mark.asyncio
async def test_solidcraft_parametric_build_and_parameter_change(tmp_path):
    art = await geometry_build(
        tmp_path,
        mode="solidcraft_commands",
        payload=PARAMETRIC_PAYLOAD,
        spec=None,
    )
    assert art.mode == "solidcraft_commands"
    assert art.source_kind == "sc"
    assert art.cad_unit == "mm"
    assert (tmp_path / "geometry/model.sc").exists()
    assert (tmp_path / "geometry/model.step").exists()
    assert (tmp_path / "geometry/source_meta.json").exists()
    assert len(art.preview_pngs) >= 1 and all(p.exists() for p in art.preview_pngs)
    assert art.sweep_eligibility["geometry_parametric"] is True
    assert art.sweep_eligibility["material_operating"] is True
    assert set(art.body_names) >= {"Substrate", "SensingFilm"}
    assert art.total_volume_m3 == pytest.approx(300e-9, rel=1e-6)
    assert art.bounding_box_m["z"] == pytest.approx([0.0, 0.003], abs=1e-12)
    assert art.parameters["film_h"] == "1 mm"
    assert art.parameters["width"] == "10 mm"

    # Re-open .sc, change film_h to 2 mm, verify updated STEP volume increases cleanly
    async with SolidCraftSession(tmp_path / "geometry") as sc:
        res = await sc.update_parameters_and_export(
            tmp_path / "geometry/model.sc",
            {"film_h": "2 mm"},
            tmp_path / "geometry/model_v2.step",
        )
    assert (tmp_path / "geometry/model_v2.step").exists()
    assert res["total_volume_m3"] == pytest.approx(400e-9, rel=1e-6)
    assert res["total_volume_m3"] > art.total_volume_m3
    assert res["parameters"]["film_h"] == "2 mm"
    assert res["geometry_hash"] != art.geometry_hash


@pytest.mark.asyncio
async def test_external_import_sc_vs_step_sweep_eligibility_and_scale_warning(tmp_path):
    # A real .sc and .step to import, produced by the headless SolidCraft bridge.
    source_dir = tmp_path / "source"
    await geometry_build(
        source_dir,
        mode="solidcraft_commands",
        payload=PARAMETRIC_PAYLOAD,
        spec=None,
    )
    sc_file = source_dir / "geometry/model.sc"
    step_file = source_dir / "geometry/model.step"
    assert sc_file.exists() and step_file.exists()

    spec_with_small_L = _small_scale_spec()
    proj_sc = tmp_path / "project_sc"
    proj_step = tmp_path / "project_step"

    art_sc = await geometry_import(proj_sc, sc_file, spec=spec_with_small_L)
    assert art_sc.mode == "external_import"
    assert art_sc.source_kind == "sc"
    assert art_sc.sweep_eligibility["geometry_parametric"] is True
    assert art_sc.sweep_eligibility["material_operating"] is True
    assert art_sc.parameters["film_h"] == "1 mm"
    assert (proj_sc / "geometry/model.sc").exists()
    assert (proj_sc / "geometry/model.step").exists()

    art_step = await geometry_import(proj_step, step_file, spec=spec_with_small_L)
    assert art_step.mode == "external_import"
    assert art_step.source_kind == "step"
    assert art_step.sweep_eligibility["geometry_parametric"] is False
    assert art_step.sweep_eligibility["material_operating"] is True
    assert "parametric timeline" in art_step.sweep_eligibility["reason"].lower()
    assert art_step.parameters == {}
    assert (proj_step / "geometry/model.step").exists()

    report = await geometry_inspect(proj_step, spec=spec_with_small_L)
    assert len(report["scale_warnings"]) >= 1
    assert report["mode"] == "external_import"
    assert report["source_kind"] == "step"
    assert report["total_volume_m3"] == pytest.approx(300e-9, rel=1e-6)
    assert report["bounding_box_m"]["x"] == pytest.approx([0.0, 0.01], abs=1e-12)
    warning = report["scale_warnings"][0]
    assert warning["axis"] in {"x", "y", "z"}
    assert "diverges" in warning["message"].lower()

    # A spec that agrees with the CAD must not warn.
    matching = ProjectSpec(
        dimension=3,
        characteristic_scales=CharacteristicScales(
            L_x=0.01, L_y=0.01, L_z=0.003, units="m"
        ),
    )
    clean = await geometry_inspect(proj_step, spec=matching)
    assert clean["scale_warnings"] == []


@pytest.mark.asyncio
async def test_gmsh_native_1d_and_2d_layered(tmp_path):
    art_2d = await geometry_build(
        tmp_path / "project_2d",
        mode="gmsh_native",
        payload={
            "dimension": 2,
            "coordinate_system": "axisymmetric",
            "regions": [
                {"name": "Substrate", "x0": 0.0, "x1": 1e-3, "y0": 0.0, "y1": 2e-4},
                {"name": "SensingFilm", "x0": 0.0, "x1": 1e-3, "y0": 2e-4, "y1": 2.5e-4},
            ],
        },
        spec=None,
    )
    assert art_2d.mode == "gmsh_native"
    assert art_2d.source_kind == "native"
    assert (tmp_path / "project_2d/geometry/native_spec.json").exists()
    assert len(art_2d.preview_pngs) >= 1 and art_2d.preview_pngs[0].exists()
    assert art_2d.sweep_eligibility["geometry_parametric"] is True
    assert art_2d.body_names == ["Substrate", "SensingFilm"]
    # Axisymmetric volume = pi * (r1^2 - r0^2) * (y1 - y0) per region.
    expected = pytest.approx(3.141592653589793 * (1e-3) ** 2 * 2.5e-4, rel=1e-9)
    assert art_2d.total_volume_m3 == expected

    art_1d = await geometry_build(
        tmp_path / "project_1d",
        mode="gmsh_native",
        payload={
            "dimension": 1,
            "coordinate_system": "cartesian",
            "cross_section_area_m2": 1e-6,
            "regions": [
                {"name": "Substrate", "x0": 0.0, "x1": 1e-3},
                {"name": "SensingFilm", "x0": 1e-3, "x1": 1.25e-3},
            ],
        },
        spec=None,
    )
    assert art_1d.mode == "gmsh_native"
    assert (tmp_path / "project_1d/geometry/native_spec.json").exists()
    assert (tmp_path / "project_1d/geometry/native_schematic.png").exists()
    assert art_1d.body_names == ["Substrate", "SensingFilm"]
    assert art_1d.total_volume_m3 == pytest.approx(1.25e-9, rel=1e-12)
    assert art_1d.bounding_box_m["x"] == pytest.approx([0.0, 1.25e-3], abs=1e-15)


@pytest.mark.asyncio
async def test_geometry_inspect_normalizes_characteristic_scale_units(tmp_path):
    payload = {
        "dimension": 2,
        "coordinate_system": "cartesian",
        "thickness_m": 1e-3,
        "regions": [
            {"name": "Substrate", "x0": 0.0, "x1": 0.01, "y0": 0.0, "y1": 0.002},
            {"name": "SensingFilm", "x0": 0.0, "x1": 0.01, "y0": 0.002, "y1": 0.0025},
        ],
    }
    await geometry_build(tmp_path, mode="gmsh_native", payload=payload, spec=None)

    in_mm = ProjectSpec(
        dimension=2,
        characteristic_scales=CharacteristicScales(
            L_x=10.0, L_y=2.5, units="mm"
        ),
    )
    report_mm = await geometry_inspect(tmp_path, spec=in_mm)
    assert report_mm["scale_warnings"] == []
    assert report_mm["characteristic_scales"]["units"] == "mm"
    assert report_mm["characteristic_scales"]["normalized_m"]["x"] == pytest.approx(0.01)

    in_m = ProjectSpec(
        dimension=2,
        characteristic_scales=CharacteristicScales(L_x=10.0, L_y=2.5, units="m"),
    )
    report_m = await geometry_inspect(tmp_path, spec=in_m)
    axes = {warning["axis"] for warning in report_m["scale_warnings"]}
    assert axes == {"x", "y"}


@pytest.mark.asyncio
async def test_geometry_import_rejects_missing_or_unsupported_sources(tmp_path):
    with pytest.raises(FileNotFoundError, match="not found"):
        await geometry_import(tmp_path / "a", tmp_path / "missing.step", spec=None)

    bad = tmp_path / "model.txt"
    bad.write_text("not a CAD file", encoding="utf-8")
    with pytest.raises(ValueError, match="unsupported"):
        await geometry_import(tmp_path / "b", bad, spec=None)

    with pytest.raises(ValueError, match="mode"):
        await geometry_build(
            tmp_path / "c", mode="mystery", payload={}, spec=None
        )

    # No geometry yet: inspecting must explain the missing prerequisite.
    with pytest.raises(FileNotFoundError, match="geometry_build"):
        await geometry_inspect(tmp_path / "c", spec=None)


@pytest.mark.asyncio
async def test_geometry_metadata_files_are_si_and_json_safe(tmp_path):
    art = await geometry_build(
        tmp_path,
        mode="gmsh_native",
        payload={
            "dimension": 1,
            "regions": [{"name": "LayerA", "x0": 0.0, "x1": 1e-3}],
        },
        spec=None,
    )
    meta = json.loads((tmp_path / "geometry/source_meta.json").read_text(encoding="utf-8"))
    assert meta["mode"] == "gmsh_native"
    assert meta["cad_unit"] == "m"
    assert meta["geometry_hash"] == art.geometry_hash
    assert meta["total_volume_m3"] == pytest.approx(1e-3, rel=1e-12)
    assert meta["bodies"][0]["volume_m3"] == pytest.approx(1e-3, rel=1e-12)
    assert meta["sweep_eligibility"]["geometry_parametric"] is True
    assert all(isinstance(value, str) for value in meta["parameters"].values())
    # The artifact itself must serialize through Pydantic's JSON writer.
    json.loads(art.model_dump_json())
    assert art.preview_pngs[0].suffix == ".png"


@pytest.mark.asyncio
async def test_solidcraft_parameters_resolve_out_of_order_dependencies(tmp_path):
    art = await geometry_build(
        tmp_path,
        mode="solidcraft_commands",
        payload={
            # film_h is declared after the parameter that references it.
            "parameters": {"film_h2": "film_h * 2", "film_h": "1 mm", "width": "10 mm"},
            "commands": [
                {
                    "command": "solid.box",
                    "params": {
                        "body_name": "Film",
                        "length": "width",
                        "width": "width",
                        "height": "film_h2",
                    },
                }
            ],
        },
        spec=None,
    )
    assert art.parameters["film_h2"] == "film_h * 2"
    assert art.total_volume_m3 == pytest.approx(200e-9, rel=1e-6)

    # An identical rebuild is not a geometry change: the semantic hash is stable.
    rebuilt = await geometry_build(
        tmp_path / "rebuilt",
        mode="solidcraft_commands",
        payload={
            "parameters": {"film_h2": "film_h * 2", "film_h": "1 mm", "width": "10 mm"},
            "commands": [
                {
                    "command": "solid.box",
                    "params": {
                        "body_name": "Film",
                        "length": "width",
                        "width": "width",
                        "height": "film_h2",
                    },
                }
            ],
        },
        spec=None,
    )
    assert rebuilt.geometry_hash == art.geometry_hash


@pytest.mark.asyncio
async def test_gmsh_native_named_dimension_expressions(tmp_path):
    art = await geometry_build(
        tmp_path,
        mode="gmsh_native",
        payload={
            "dimension": 1,
            "coordinate_system": "cartesian",
            "dimensions": {"base": "1 mm", "film": "base / 4"},
            "cross_section_area_m2": 1e-6,
            "regions": [
                {"name": "Substrate", "x0": 0, "x1": "base"},
                {"name": "SensingFilm", "x0": "base", "x1": "base + film"},
            ],
        },
        spec=None,
    )
    assert art.total_volume_m3 == pytest.approx(1.25e-9, rel=1e-12)
    assert art.bounding_box_m["x"] == pytest.approx([0.0, 1.25e-3], abs=1e-15)
    assert art.parameters["base"] == "0.001"
    assert art.parameters["Substrate.x1"] == "0.001"


@pytest.mark.asyncio
async def test_axisymmetric_annulus_uses_outer_radius_for_scale_check(tmp_path):
    art = await geometry_build(
        tmp_path,
        mode="gmsh_native",
        payload={
            "dimension": 2,
            "coordinate_system": "axisymmetric",
            "regions": [
                {
                    "name": "Annulus",
                    "shape": "ring",
                    "r0": 9e-3,
                    "r1": 10e-3,
                    "z0": 0.0,
                    "z1": 1e-3,
                }
            ],
        },
        spec=None,
    )
    expected = 3.141592653589793 * (10e-3**2 - 9e-3**2) * 1e-3
    assert art.total_volume_m3 == pytest.approx(expected, rel=1e-12)
    assert art.bounding_box_m["x"] == pytest.approx([9e-3, 10e-3], abs=1e-15)

    spec = ProjectSpec(
        dimension=2,
        coordinate_system="axisymmetric",
        characteristic_scales=CharacteristicScales(radius=10e-3, units="m"),
    )
    report = await geometry_inspect(tmp_path, spec=spec)
    # r1 (10 mm) matches the declared radius; r1 - r0 must not be reported as radius.
    assert report["scale_warnings"] == []
    assert report["characteristic_scales"]["normalized_m"]["radius"] == pytest.approx(
        10e-3
    )


@pytest.mark.asyncio
async def test_gmsh_native_rejects_negative_axisymmetric_radii(tmp_path):
    for index, region in enumerate(
        (
            {"name": "Ring", "shape": "ring", "r0": -2e-3, "r1": -1e-3, "z0": 0.0, "z1": 1e-3},
            {"name": "Rect", "x0": -2e-3, "x1": -1e-3, "y0": 0.0, "y1": 1e-3},
        )
    ):
        with pytest.raises(ValueError, match="inner radius"):
            await geometry_build(
                tmp_path / f"negative_{index}",
                mode="gmsh_native",
                payload={
                    "dimension": 2,
                    "coordinate_system": "axisymmetric",
                    "regions": [region],
                },
                spec=None,
            )
        # No native_spec.json may be written for rejected geometry.
        assert not (
            tmp_path / f"negative_{index}" / "geometry/native_spec.json"
        ).exists()


@pytest.mark.asyncio
async def test_gmsh_native_rejects_bad_dimensions_and_cross_section_areas(tmp_path):
    base_region = {"name": "Layer", "x0": 0.0, "x1": 1e-3}

    for index, dimension in enumerate((1.9, True, "1.9")):
        with pytest.raises(ValueError, match="dimension"):
            await geometry_build(
                tmp_path / f"dimension_{index}",
                mode="gmsh_native",
                payload={"dimension": dimension, "regions": [base_region]},
                spec=None,
            )

    bad_areas = (0, -1e-6, "1 mm")
    for index, area in enumerate(bad_areas):
        with pytest.raises(ValueError, match="area"):
            await geometry_build(
                tmp_path / f"area_{index}",
                mode="gmsh_native",
                payload={
                    "dimension": 1,
                    "cross_section_area_m2": area,
                    "regions": [base_region],
                },
                spec=None,
            )

    with pytest.raises(ValueError, match="positive"):
        await geometry_build(
            tmp_path / "depth_zero",
            mode="gmsh_native",
            payload={
                "dimension": 2,
                "thickness_m": 0.0,
                "regions": [
                    {"name": "Plate", "x0": 0.0, "x1": 1e-3, "y0": 0.0, "y1": 1e-3}
                ],
            },
            spec=None,
        )

    # An explicit area unit is accepted and converted to SI.
    art = await geometry_build(
        tmp_path / "area_unit",
        mode="gmsh_native",
        payload={
            "dimension": 1,
            "cross_section_area_m2": "1 mm^2",
            "regions": [base_region],
        },
        spec=None,
    )
    assert art.total_volume_m3 == pytest.approx(1e-9, rel=1e-12)
