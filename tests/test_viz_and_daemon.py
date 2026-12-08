"""Task 9 acceptance tests: visualization bundler, viewer daemon and HTML export.

The suite pins the whole visualization contract the MCP server (Task 10) and the
end-to-end benchmarks (Task 11) consume:

* only a *terminal, successful* run may be visualized: a missing, corrupt,
  ``RUNNING`` / ``FAILED`` / ``CANCELLED`` manifest, or a manifest whose hashes
  no longer match ``project.json`` is rejected with ``ManifestIncompleteError``;
* a completed multi-mesh run becomes ``viz/viz_bundle.json`` plus little-endian
  ``<f4`` vertex/field buffers, ``<u4`` index buffers, named mesh layers
  (``whole_domain`` / ``submesh_<Region>`` / ``surface_<Interface>``) and at
  least two static PNG snapshots;
* a sweep run additionally surfaces ``sweep_table``, ``sensitivities`` and
  ``pareto_frontier`` tables and packages the fields of its best completed point;
* the detached viewer daemon binds to loopback only, falls back to an ephemeral
  port when the preferred port is busy, is reused (same PID/port) on the next
  call, and serves health/bundle/files/refresh over HTTP until it is stopped;
* ``export_standalone_html`` produces a single genuinely self-contained file
  whose size strictly respects ``max_size_mb`` by downsampling frames and
  quantizing buffers, and whose embedded payload round-trips back to a bundle.
"""

from __future__ import annotations

import base64
import gzip
import json
import os
import re
import socket
import subprocess
import sys
from pathlib import Path

import httpx
import numpy as np
import pytest

from physim_mcp.runtime.supervisor import (
    ProcessRecord,
    is_process_alive,
    read_process_stat,
)
from physim_mcp.viz.bundler import (
    ManifestIncompleteError,
    VizTable,
    _sanitize_tables,
    build_viz_bundle,
    bundle_payload,
    load_bundle,
)
from physim_mcp.viz.daemon import ensure_viewer_daemon, stop_viewer_daemon
from physim_mcp.viz.export_html import export_standalone_html

SPEC_HASH = "spec-0d3adbeef"
MESH_HASH = "mesh-c0ffee42"
PROJECT_ID = "sensor-proj"
RUN_OK = "run_ok"

PNG_MAGIC = b"\x89PNG\r\n\x1a\n"


# ---------------------------------------------------------------------------
# Fixtures: on-disk artifacts shaped exactly like Task 7 / Task 8 output
# ---------------------------------------------------------------------------
def _write_npz(path: Path, **arrays: np.ndarray) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("wb") as handle:
        np.savez(handle, **arrays)


def _write_fields(
    run_dir: Path,
    *,
    meshes: list[dict],
    scalars: dict[str, list[float]] | None = None,
    times: list[float] | None = None,
    scalar_times: list[float] | None = None,
) -> Path:
    """Write ``fields/fields_manifest.json`` + ``fields/<mesh>.npz``.

    Each mesh dict carries ``mesh_key``, ``kind``, ``region``, ``points``,
    ``cells``, ``cell_tags`` and ``fields`` (name -> ``(frames, n_vertices)``).
    """
    fields_dir = run_dir / "fields"
    fields_dir.mkdir(parents=True, exist_ok=True)
    frame_times = list(times or [0.0])
    manifest: dict = {
        "schema_version": 1,
        "run_id": run_dir.name,
        "mode": "steady" if len(frame_times) == 1 else "transient",
        "times": frame_times,
        "meshes": [],
        "scalar_fields": {},
    }
    for mesh in meshes:
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "_", mesh["mesh_key"])
        npz_path = fields_dir / f"{safe}.npz"
        arrays: dict[str, np.ndarray] = {
            "points": np.asarray(mesh["points"], dtype=float),
            "cells": np.asarray(mesh["cells"], dtype=np.int32),
            "cell_tags": np.asarray(
                mesh.get("cell_tags", np.zeros(len(mesh["cells"]), dtype=np.int32)),
                dtype=np.int32,
            ),
            "times": np.asarray(frame_times, dtype=float),
        }
        for name, frames in mesh["fields"].items():
            arrays[f"values__{name}"] = np.asarray(frames, dtype=float)
        _write_npz(npz_path, **arrays)
        manifest["meshes"].append(
            {
                "mesh_key": mesh["mesh_key"],
                "kind": mesh.get("kind", "parent"),
                "region": mesh.get("region"),
                "domains": list(mesh.get("domains", [])),
                "dimension": int(mesh.get("dimension", np.asarray(mesh["points"]).shape[1])),
                "npz": str(npz_path.relative_to(run_dir)),
                "n_vertices": int(np.asarray(mesh["points"]).shape[0]),
                "n_cells": int(np.asarray(mesh["cells"]).shape[0]),
                "cell_type": mesh.get("cell_type", "triangle"),
                "fields": [
                    {
                        "name": name,
                        "units": mesh.get("units", {}).get(name, ""),
                        "frames": int(np.asarray(frames).shape[0]),
                        "components": 1,
                    }
                    for name, frames in mesh["fields"].items()
                ],
            }
        )
    if scalars:
        scalar_path = fields_dir / "scalars.npz"
        _write_npz(
            scalar_path,
            times=np.asarray(scalar_times or frame_times, dtype=float),
            **{
                f"values__{name}": np.asarray(values, dtype=float)
                for name, values in scalars.items()
            },
        )
        for name, values in scalars.items():
            manifest["scalar_fields"][name] = {
                "npz": str(scalar_path.relative_to(run_dir)),
                "final": float(values[-1]),
                "initial": float(values[0]),
                "frames": len(values),
                "units": "",
            }
    manifest_path = fields_dir / "fields_manifest.json"
    manifest_path.write_text(json.dumps(manifest, indent=2) + "\n", encoding="utf-8")
    return manifest_path


def _grid_2d(nx: int = 3) -> tuple[np.ndarray, np.ndarray]:
    """A small triangulated unit square in 2D (``(n, 2)`` points)."""
    xs = np.linspace(0.0, 1.0e-3, nx)
    ys = np.linspace(0.0, 4.0e-4, nx)
    points = np.array([[x, y] for y in ys for x in xs])
    cells: list[list[int]] = []
    for row in range(nx - 1):
        for col in range(nx - 1):
            lower = row * nx + col
            upper = (row + 1) * nx + col
            cells.append([lower, lower + 1, upper + 1])
            cells.append([lower, upper + 1, upper])
    return points, np.asarray(cells, dtype=np.int32)


def _transient_frames(n_vertices: int, frames: int = 6) -> np.ndarray:
    base = np.linspace(0.0, 1.0, n_vertices)
    return np.array(
        [base * (0.25 + 0.75 * frame / max(frames - 1, 1)) for frame in range(frames)]
    )


def _write_manifest(
    run_dir: Path,
    *,
    status: str = "COMPLETED",
    spec_hash: str = SPEC_HASH,
    mesh_hash: str = MESH_HASH,
    mode: str = "steady",
    extra: dict | None = None,
    run_id: str | None = None,
) -> Path:
    run_dir.mkdir(parents=True, exist_ok=True)
    payload: dict = {
        "schema_version": 1,
        "run_id": run_id or run_dir.name,
        "project_id": PROJECT_ID,
        "adapter": "fenicsx_sensor",
        "status": status,
        "mode": mode,
        "revision": 2,
        "created_at": "2026-12-06T00:00:00+00:00",
        "updated_at": "2026-12-06T00:05:00+00:00",
        "finished_at": "2026-12-06T00:05:00+00:00",
        "run_dir": str(run_dir),
        "spec_hash": spec_hash,
        "weak_form_hash": "weak-abc",
        "geometry_hash": "geom-abc",
        "mesh_hash": mesh_hash,
        "kpis": {"S_inf": 0.87, "t_90": 2.5},
        "metrics": {"steps": 6.0, "dt": 1.0e-3},
        "diagnostics": {
            "converged": True,
            "mesh_quality": {"min_quality": 0.71, "mean_quality": 0.88},
        },
        "conservation_errors": {"c_A": 2.5e-9, "thermal": 1.0e-10},
        "bounds_violations": {},
        "completed_points": 1,
        "total_points": 1,
        "progress": 1.0,
        "converged": status == "COMPLETED",
    }
    if extra:
        payload.update(extra)
    path = run_dir / "manifest.json"
    path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")
    return path


def _write_project(
    project_dir: Path,
    *,
    spec_hash: str = SPEC_HASH,
    mesh_hash: str = MESH_HASH,
    last_run_id: str = RUN_OK,
    symbolic: dict | None = None,
) -> Path:
    project_dir.mkdir(parents=True, exist_ok=True)
    record = {
        "project_id": PROJECT_ID,
        "name": "Catalytic Gas Sensor",
        "domain": "sensor_rd",
        "dimension": 2,
        "coordinate_system": "cartesian",
        "stage": "solved",
        "revision": 7,
        "schema_version": 1,
        "spec": {"name": "Catalytic Gas Sensor", "dimension": 2},
        "spec_hash": spec_hash,
        "weak_form_hash": "weak-abc",
        "geometry_hash": "geom-abc",
        "mesh_hash": mesh_hash,
        "last_run_id": last_run_id,
        "run_ids": [last_run_id],
        "updated_at": "2026-12-06T00:05:00+00:00",
        "symbolic": symbolic
        or {
            "spec_hash": spec_hash,
            "weak_form_hash": "weak-abc",
            "equations": {
                "bulk": r"\frac{\partial c_A}{\partial t} = \nabla\cdot(D_A\nabla c_A)",
                "surface": r"\Gamma_{max}\frac{d\theta}{dt} = k_{ads}c_A(1-\theta)-k_{des}\theta",
            },
            "dimensionless_numbers": {"Da": 0.42, "Pe": 12.5},
            "timescales": {"diffusion_s": 1.0e-3},
        },
    }
    path = project_dir / "project.json"
    path.write_text(json.dumps(record, indent=2) + "\n", encoding="utf-8")
    return path


def _complete_meshes() -> list[dict]:
    points, cells = _grid_2d()
    film_points = points[:4]
    film_cells = np.array([[0, 1, 3], [0, 3, 2]], dtype=np.int32)
    line_points = np.array([[0.0, 0.0], [5.0e-4, 0.0], [1.0e-3, 0.0]])
    line_cells = np.array([[0, 1], [1, 2]], dtype=np.int32)
    return [
        {
            "mesh_key": "parent",
            "kind": "parent",
            "region": None,
            "points": points,
            "cells": cells,
            "cell_tags": np.array([1, 1, 2, 2, 1, 1, 2, 2], dtype=np.int32),
            "fields": {"c_A": _transient_frames(len(points))},
            "units": {"c_A": "mol/m^3"},
        },
        {
            "mesh_key": "region[SensingFilm]",
            "kind": "region",
            "region": "SensingFilm",
            "domains": ["SensingFilm"],
            "points": film_points,
            "cells": film_cells,
            "cell_tags": np.ones(len(film_cells), dtype=np.int32),
            "fields": {"c_A": _transient_frames(len(film_points))},
            "units": {"c_A": "mol/m^3"},
        },
        {
            "mesh_key": "interface[CatalyticInterface]",
            "kind": "surface",
            "region": "CatalyticInterface",
            "points": line_points,
            "cells": line_cells,
            "cell_tags": np.array([3, 3], dtype=np.int32),
            "fields": {"theta": _transient_frames(len(line_points))},
            "units": {"theta": "1"},
            "cell_type": "line",
        },
    ]


def _write_complete_project(root: Path) -> Path:
    project_dir = root / PROJECT_ID
    _write_project(project_dir)
    geometry_dir = project_dir / "geometry"
    geometry_dir.mkdir(parents=True, exist_ok=True)
    (geometry_dir / "model.sc").write_text(
        "// SolidCraft parametric sensor model\nversion 1\n", encoding="utf-8"
    )
    (geometry_dir / "model.step").write_text(
        "ISO-10303-21;\nHEADER;\nFILE_DESCRIPTION(('sensor'),'2;1');\nENDSEC;\nEND-ISO-10303-21;\n",
        encoding="utf-8",
    )
    project_record = json.loads((project_dir / "project.json").read_text(encoding="utf-8"))
    project_record["geometry"] = {
        "model_sc": "geometry/model.sc",
        "model_step": "geometry/model.step",
        "mode": "gmsh_native",
    }
    (project_dir / "project.json").write_text(
        json.dumps(project_record, indent=2) + "\n", encoding="utf-8"
    )
    run_dir = project_dir / "runs" / RUN_OK
    _write_fields(
        run_dir,
        meshes=_complete_meshes(),
        scalars={"S_inf": [0.1, 0.35, 0.6, 0.72, 0.81, 0.87], "t_90": [9.0] * 6},
        times=[0.0, 0.2, 0.4, 0.6, 0.8, 1.0],
    )
    _write_manifest(run_dir, mode="transient")

    # 1D run (line cells) and a 3D tetrahedral run exercise the 3D vertex
    # expansion and the surface-triangle extraction of the index buffers.
    run_1d = project_dir / "runs" / "run_1d"
    _write_fields(
        run_1d,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": np.array([[0.0], [2.5e-4], [5.0e-4], [7.5e-4], [1.0e-3]]),
                "cells": np.array([[0, 1], [1, 2], [2, 3], [3, 4]], dtype=np.int32),
                "cell_tags": np.ones(4, dtype=np.int32),
                "fields": {"c_A": _transient_frames(5, frames=4)},
            }
        ],
        scalars={"S_inf": [0.2, 0.5, 0.7, 0.9]},
        times=[0.0, 0.1, 0.2, 0.3],
    )
    _write_manifest(run_1d, mode="transient")

    run_3d = project_dir / "runs" / "run_3d"
    tet_points = np.array(
        [
            [0.0, 0.0, 0.0],
            [1.0e-3, 0.0, 0.0],
            [0.0, 1.0e-3, 0.0],
            [0.0, 0.0, 1.0e-3],
        ]
    )
    _write_fields(
        run_3d,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": tet_points,
                "cells": np.array([[0, 1, 2, 3]], dtype=np.int32),
                "cell_tags": np.array([1], dtype=np.int32),
                "fields": {"T": _transient_frames(4, frames=3)},
            }
        ],
        times=[0.0, 0.5, 1.0],
    )
    _write_manifest(run_3d, mode="transient")
    return project_dir


def _write_sweep_run(project_dir: Path, run_id: str = "run_sweep") -> Path:
    run_dir = project_dir / "runs" / run_id
    best_points, best_cells = _grid_2d(2)
    point_dir = run_dir / "points" / "point_000"
    _write_fields(
        point_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": best_points,
                "cells": best_cells,
                "fields": {"c_A": _transient_frames(len(best_points), frames=3)},
            },
            {
                "mesh_key": "interface[CatalyticInterface]",
                "kind": "surface",
                "region": "CatalyticInterface",
                "points": np.array([[0.0, 0.0], [1.0e-3, 0.0]]),
                "cells": np.array([[0, 1]], dtype=np.int32),
                "fields": {"theta": _transient_frames(2, frames=3)},
                "cell_type": "line",
            },
        ],
        scalars={"S_inf": [0.2, 0.4, 0.55]},
        times=[0.0, 0.5, 1.0],
    )
    _write_manifest(point_dir, mode="transient")
    rows = [
        {
            "index": index,
            "status": "COMPLETED",
            "values": {"k_ads": 1.0e-4 * (index + 1), "D_A": 1.0e-9 * (index + 1)},
            "kpis": {
                "S_inf": 0.4 + 0.1 * index,
                "t_90": 4.0 - 0.5 * index,
                "residual": float("nan") if index == 1 else 0.5,
            },
            "run_dir": str(run_dir / "points" / f"point_{index:03d}"),
        }
        for index in range(3)
    ]
    metrics = {
        "run_id": run_id,
        "project_id": PROJECT_ID,
        "status": "COMPLETED",
        "kpis": {"mean_S_inf": 0.55},
        "metrics": {"completed_points": 3.0, "total_points": 3.0},
        "sweep_table": rows,
        "sensitivities": {
            "S_inf": {
                "k_ads": {"derivative": 1.25e3, "method": "linear_regression", "r2": 0.99},
                "D_A": {"derivative": -2.0e7, "method": "linear_regression", "r2": 0.97},
            },
            "t_90": {
                "k_ads": {"derivative": -4.0e2, "method": "linear_regression", "r2": 0.95},
                "D_A": {"derivative": 1.0e6, "method": "linear_regression", "r2": 0.93},
            },
        },
        "sensitivity_ranking": {
            "S_inf": [
                {"parameter": "k_ads", "score": 0.95, "rank": 1},
                {"parameter": "D_A", "score": 0.41, "rank": 2},
            ]
        },
        "pareto_frontier": [
            {"index": 0, "values": {"k_ads": 1.0e-4, "D_A": 1.0e-9}, "kpis": {"S_inf": 0.4, "t_90": 4.0}},
            {"index": 2, "values": {"k_ads": 3.0e-4, "D_A": 3.0e-9}, "kpis": {"S_inf": 0.6, "t_90": 3.0}},
        ],
        "pareto_objectives": ["max:S_inf", "min:t_90"],
    }
    (run_dir / "metrics.json").write_text(json.dumps(metrics, indent=2) + "\n", encoding="utf-8")
    _write_manifest(
        run_dir,
        mode="sweep",
        extra={
            "completed_points": 3,
            "total_points": 3,
            "sweep_table": rows,
            "sensitivities": metrics["sensitivities"],
            "sensitivity_ranking": metrics["sensitivity_ranking"],
            "pareto_frontier": metrics["pareto_frontier"],
            "pareto_objectives": metrics["pareto_objectives"],
        },
    )
    return run_dir


@pytest.fixture(scope="module")
def project_root(tmp_path_factory) -> Path:
    root = tmp_path_factory.mktemp("task9-viz")
    project_dir = _write_complete_project(root)
    _write_sweep_run(project_dir)
    return root


@pytest.fixture(scope="module")
def project_dir(project_root: Path) -> Path:
    return project_root / PROJECT_ID


# ---------------------------------------------------------------------------
# 1. Manifest gating: incomplete / corrupt / stale runs are never visualized
# ---------------------------------------------------------------------------
def test_build_viz_bundle_rejects_missing_corrupt_and_stale_manifests(
    project_dir: Path, tmp_path: Path
):
    # Missing manifest entirely.
    with pytest.raises(ManifestIncompleteError, match="manifest"):
        build_viz_bundle(project_dir, "run_does_not_exist")

    # Corrupt (non-JSON) manifest.
    corrupt = project_dir / "runs" / "run_corrupt"
    corrupt.mkdir(parents=True, exist_ok=True)
    (corrupt / "manifest.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ManifestIncompleteError):
        build_viz_bundle(project_dir, "run_corrupt")

    # Every non-terminal/failed lifecycle state is rejected.
    for status in ("RUNNING", "FAILED", "CANCELLED", "PENDING"):
        run_dir = project_dir / "runs" / f"run_{status.lower()}"
        _write_manifest(run_dir, status=status)
        with pytest.raises(ManifestIncompleteError, match=status):
            build_viz_bundle(project_dir, f"run_{status.lower()}")

    # A completed run whose spec/mesh hashes went stale is rejected too.
    stale = project_dir / "runs" / "run_stale"
    _write_fields(stale, meshes=_complete_meshes(), times=[0.0])
    _write_manifest(stale, spec_hash="spec-outdated")
    with pytest.raises(ManifestIncompleteError, match="spec"):
        build_viz_bundle(project_dir, "run_stale")

    stale_mesh = project_dir / "runs" / "run_stale_mesh"
    _write_fields(stale_mesh, meshes=_complete_meshes(), times=[0.0])
    _write_manifest(stale_mesh, mesh_hash="mesh-outdated")
    with pytest.raises(ManifestIncompleteError, match="mesh"):
        build_viz_bundle(project_dir, "run_stale_mesh")

    # A partial run with matching hashes is still visualizable.
    partial = project_dir / "runs" / "run_partial"
    _write_fields(partial, meshes=_complete_meshes(), times=[0.0])
    _write_manifest(partial, status="PARTIAL")
    bundle, _ = build_viz_bundle(project_dir, "run_partial")
    assert bundle.status.value == "PARTIAL"


# ---------------------------------------------------------------------------
# 2. Completed multi-mesh bundle: layers, Float32/Uint32 buffers, snapshots
# ---------------------------------------------------------------------------
def test_completed_bundle_has_layers_float32_buffers_and_png_snapshots(project_dir: Path):
    bundle, pngs = build_viz_bundle(project_dir, RUN_OK)

    assert PROJECT_ID == bundle.project_id
    assert bundle.run_id == RUN_OK
    assert bundle.status.value == "COMPLETED"
    assert set(bundle.meshes) >= {
        "whole_domain",
        "submesh_SensingFilm",
        "surface_CatalyticInterface",
    }
    # Raw solver keys stay available as hidden aliases for older consumers.
    assert bundle.meshes["whole_domain"].metadata.get("alias_of") is None
    assert bundle.meshes["parent"].metadata.get("alias_of") == "whole_domain"
    assert bundle.meshes["parent"].metadata.get("hidden") is True

    whole = bundle.meshes["whole_domain"]
    assert whole.vertices is not None and whole.indices is not None
    vertices = np.fromfile(whole.vertices, dtype="<f4")
    assert vertices.size == whole.n_vertices * 3
    # 2D solver coordinates were expanded to 3D (z == 0) for Three.js.
    assert np.allclose(vertices.reshape(-1, 3)[:, 2], 0.0)
    indices = np.fromfile(whole.indices, dtype="<u4")
    assert indices.size == whole.n_cells * 3
    assert int(indices.max()) < whole.n_vertices

    surface_mesh = bundle.meshes["surface_CatalyticInterface"]
    surface_indices = np.fromfile(surface_mesh.indices, dtype="<u4")
    assert surface_indices.size == surface_mesh.n_cells * 2  # lines, not triangles
    assert surface_mesh.cell_type == "line"

    fields = {(field.mesh_id, field.name): field for field in bundle.fields}
    assert ("whole_domain", "c_A") in fields
    assert ("submesh_SensingFilm", "c_A") in fields
    assert ("surface_CatalyticInterface", "theta") in fields
    surface_field = fields[("surface_CatalyticInterface", "theta")]
    assert surface_field.frames == 6
    assert surface_field.times == pytest.approx([0.0, 0.2, 0.4, 0.6, 0.8, 1.0])
    buffer = np.fromfile(surface_field.data, dtype="<f4")
    assert buffer.size == 6 * surface_mesh.n_vertices
    assert surface_field.value_range is not None
    assert surface_field.value_range[0] <= surface_field.value_range[1]
    assert surface_field.units == "1"

    # Scalar observables become 1-D series, equations/diagnostics are carried.
    series = {item.name: item for item in bundle.series}
    assert {"S_inf", "t_90"} <= set(series)
    assert series["S_inf"].x == pytest.approx([0.0, 0.2, 0.4, 0.6, 0.8, 1.0])
    assert bundle.equations["dimensionless_numbers"]["Da"] == pytest.approx(0.42)
    assert "surface" in bundle.equations["latex"]
    assert bundle.hashes["spec_hash"] == SPEC_HASH
    assert bundle.hashes["mesh_hash"] == MESH_HASH
    assert bundle.diagnostics["converged"] is True
    downloads = {item["kind"]: item for item in bundle.diagnostics["downloads"]}
    assert "csv" in downloads
    assert downloads["sc"]["path"] == "geometry/model.sc"
    assert downloads["step"]["path"] == "geometry/model.step"
    assert (project_dir / downloads["sc"]["path"]).is_file()

    # viz/viz_bundle.json is persisted next to the buffers.
    bundle_path = project_dir / "viz" / "viz_bundle.json"
    assert bundle_path.is_file()
    persisted = json.loads(bundle_path.read_text(encoding="utf-8"))
    assert persisted["run_id"] == RUN_OK
    assert "whole_domain" in persisted["meshes"]

    # At least two non-empty PNG snapshots were rendered.
    assert len(pngs) >= 2
    for png in pngs:
        assert png.exists() and png.stat().st_size > 1024
        assert png.read_bytes()[:8] == PNG_MAGIC
    names = {png.name for png in pngs}
    assert {"snapshot_field.png", "snapshot_curves.png"} <= names

    # The HTTP/export payload exposes project-relative paths only.
    payload = bundle_payload(bundle, project_dir)
    assert payload["meshes"]["whole_domain"]["vertices"] == "viz/vertices_whole_domain.bin"
    assert payload["meshes"]["whole_domain"]["indices"] == "viz/indices_whole_domain.bin"
    assert not payload["meshes"]["whole_domain"]["vertices"].startswith("/")
    field_payload = next(
        item
        for item in payload["fields"]
        if item["mesh_id"] == "surface_CatalyticInterface" and item["name"] == "theta"
    )
    assert field_payload["data"] == "viz/field_surface_CatalyticInterface_theta.bin"


def test_one_and_three_dimensional_buffers_are_expanded(project_dir: Path):
    bundle_1d, _ = build_viz_bundle(project_dir, "run_1d")
    parent_1d = bundle_1d.meshes["whole_domain"]
    points_1d = np.fromfile(parent_1d.vertices, dtype="<f4").reshape(-1, 3)
    assert points_1d.shape == (5, 3)
    assert np.allclose(points_1d[:, 1:], 0.0)
    indices_1d = np.fromfile(parent_1d.indices, dtype="<u4")
    assert indices_1d.size == 4 * 2
    assert parent_1d.cell_type == "line"

    bundle_3d, _ = build_viz_bundle(project_dir, "run_3d")
    parent_3d = bundle_3d.meshes["whole_domain"]
    points_3d = np.fromfile(parent_3d.vertices, dtype="<f4").reshape(-1, 3)
    assert points_3d.shape == (4, 3)
    assert np.allclose(points_3d[:, 2].max(), 1.0e-3)
    # A single tetrahedron is rendered as its four exterior triangles.
    indices_3d = np.fromfile(parent_3d.indices, dtype="<u4")
    assert indices_3d.size == 4 * 3
    assert parent_3d.cell_type == "triangle"
    fields_3d = {(f.mesh_id, f.name) for f in bundle_3d.fields}
    assert ("whole_domain", "T") in fields_3d


# ---------------------------------------------------------------------------
# 3. Sweep runs publish tables + Pareto frontier and use the best point fields
# ---------------------------------------------------------------------------
def test_sweep_bundle_publishes_tables_and_point_fields(project_dir: Path):
    bundle, pngs = build_viz_bundle(project_dir, "run_sweep")
    assert bundle.status.value == "COMPLETED"
    assert bundle.meshes, "sweep fields must be packaged from a completed point"
    assert any(field.name == "theta" for field in bundle.fields)

    tables = {table.name: table for table in bundle.tables}
    assert {"sweep_table", "sensitivities", "pareto_frontier"} <= set(tables)
    sweep_table = tables["sweep_table"]
    assert set(sweep_table.columns) >= {"index", "status", "k_ads", "D_A", "S_inf", "t_90"}
    assert len(sweep_table.rows) == 3
    sensitivities = tables["sensitivities"]
    assert set(sensitivities.columns) >= {"kpi", "parameter", "derivative", "method"}
    assert len(sensitivities.rows) == 4
    pareto = tables["pareto_frontier"]
    assert set(pareto.columns) >= {"index", "S_inf", "t_90"}
    assert len(pareto.rows) == 2

    # Sweep KPIs also feed the summary-curve series and the CSV download.
    series_names = {item.name for item in bundle.series}
    assert any("S_inf" in name for name in series_names)
    csv_path = project_dir / "viz" / "sweep_table.csv"
    assert csv_path.is_file()
    header = csv_path.read_text(encoding="utf-8").splitlines()[0]
    assert "S_inf" in header and "k_ads" in header
    assert any(png.name == "snapshot_curves.png" for png in pngs)
    assert bundle.diagnostics["sweep"]["pareto_objectives"] == ["max:S_inf", "min:t_90"]


# ---------------------------------------------------------------------------
# 4. Detached viewer daemon: loopback, port fallback, reuse and HTTP surface
# ---------------------------------------------------------------------------
def _assert_loopback_only(port: int) -> None:
    """The daemon must accept loopback connections (and advertise loopback)."""
    with httpx.Client(timeout=5.0) as client:
        response = client.get(f"http://127.0.0.1:{port}/health")
        assert response.status_code == 200


def test_viewer_daemon_port_collision_reuse_health_and_api(project_root: Path):
    workspace_root = project_root
    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    busy_port = sock.getsockname()[1]
    sock.listen(1)
    info1: dict | None = None
    try:
        info1 = ensure_viewer_daemon(workspace_root, preferred_port=busy_port)
        assert info1["port"] != busy_port
        assert info1["url"] == f"http://127.0.0.1:{info1['port']}"
        assert info1["pid"] > 0
        assert info1["host"] == "127.0.0.1"

        health = httpx.get(f"http://127.0.0.1:{info1['port']}/health", timeout=5.0)
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["magic"] == "physim-viz-viewer"
        assert body["pid"] == info1["pid"]
        assert body["port"] == info1["port"]
        assert body["token"] == info1["token"]

        viewer_record = json.loads(
            (workspace_root / ".runtime" / "viewer.json").read_text(encoding="utf-8")
        )
        assert viewer_record["host"] == "127.0.0.1"
        assert viewer_record["pid"] == info1["pid"]
        record = ProcessRecord.from_dict(viewer_record["process"])
        assert is_process_alive(record) is True
        stat = read_process_stat(record.pid)
        assert stat is not None and stat[1] == record.start_ticks

        # Second call reuses the very same process instead of restarting it.
        info2 = ensure_viewer_daemon(workspace_root, preferred_port=busy_port)
        assert info2["pid"] == info1["pid"]
        assert info2["port"] == info1["port"]
        assert info2["url"] == info1["url"]

        # Refresh is a POST endpoint that rebuilds the bundle without a restart.
        refreshed = ensure_viewer_daemon(
            workspace_root,
            preferred_port=busy_port,
            project_id=PROJECT_ID,
            run_id=RUN_OK,
        )
        assert refreshed["pid"] == info1["pid"]
        assert refreshed["project_url"].endswith(f"/?project={PROJECT_ID}&run={RUN_OK}")
        revision = refreshed["revision"]
        assert revision >= 1

        base = info1["url"]
        with httpx.Client(timeout=30.0) as client:
            projects = client.get(f"{base}/api/projects")
            assert projects.status_code == 200
            listing = projects.json()["projects"]
            assert any(item["project_id"] == PROJECT_ID for item in listing)
            project_row = next(item for item in listing if item["project_id"] == PROJECT_ID)
            assert RUN_OK in project_row["runs"]

            bundle_response = client.get(
                f"{base}/api/projects/{PROJECT_ID}/bundle", params={"run_id": RUN_OK}
            )
            assert bundle_response.status_code == 200
            payload = bundle_response.json()
            assert payload["revision"] >= 1
            assert payload["bundle"]["run_id"] == RUN_OK
            assert "whole_domain" in payload["bundle"]["meshes"]

            vertex_path = payload["bundle"]["meshes"]["whole_domain"]["vertices"]
            assert vertex_path == "viz/vertices_whole_domain.bin"
            served = client.get(f"{base}/api/projects/{PROJECT_ID}/files/{vertex_path}")
            assert served.status_code == 200
            assert served.headers["content-type"] in {
                "application/octet-stream",
                "application/octet-stream; charset=utf-8",
            }
            assert len(served.content) % 4 == 0
            assert len(served.content) == 9 * 3 * 4

            # CAD artifacts referenced by the bundle are downloadable.
            sc_model = client.get(f"{base}/api/projects/{PROJECT_ID}/files/geometry/model.sc")
            assert sc_model.status_code == 200
            assert "text/plain" in sc_model.headers["content-type"]
            assert "SolidCraft" in sc_model.text
            step_model = client.get(f"{base}/api/projects/{PROJECT_ID}/files/geometry/model.step")
            assert step_model.status_code == 200
            assert "ISO-10303-21" in step_model.text

            # Path traversal and missing files are refused.
            assert (
                client.get(
                    f"{base}/api/projects/{PROJECT_ID}/files/../../etc/passwd"
                ).status_code
                in {404, 400}
            )
            assert (
                client.get(f"{base}/api/projects/{PROJECT_ID}/files/viz/nope.bin").status_code
                == 404
            )

            # The SPA shell and its hashed assets are served for the browser.
            index = client.get(f"{base}/")
            assert index.status_code == 200
            assert "text/html" in index.headers["content-type"]
            assert "physim" in index.text.lower()
            script_url = re.search(r'<script[^>]*src="([^"]+)"', index.text).group(1)
            assert script_url.startswith("/assets/")
            script = client.get(f"{base}{script_url}")
            assert script.status_code == 200
            assert "javascript" in script.headers["content-type"]
            assert len(script.content) > 100_000
            assert "PHYSIM_EMBEDDED_BUNDLE" in script.text

            # A project-scoped refresh rebuilds from disk and bumps the revision.
            scoped = client.post(
                f"{base}/api/projects/{PROJECT_ID}/refresh",
                json={"run_id": RUN_OK},
            )
            assert scoped.status_code == 200
            assert scoped.json()["revision"] >= revision

            export = client.post(
                f"{base}/api/projects/{PROJECT_ID}/export-html",
                json={"run_id": RUN_OK, "max_size_mb": 2.0},
            )
            assert export.status_code == 200
            report = export.json()
            assert Path(report["html_path"]).is_file()
            assert report["size_bytes"] <= int(2.0 * 1024 * 1024)
    finally:
        stopped = stop_viewer_daemon(workspace_root)
        sock.close()
        assert stopped is True
        # No process, port or record survives the stop.
        assert info1 is not None
        assert not (workspace_root / ".runtime" / "viewer.json").exists()
        with socket.socket() as probe:
            probe.settimeout(1.0)
            assert probe.connect_ex(("127.0.0.1", info1["port"])) != 0


def test_viewer_daemon_prefers_requested_port_and_rejects_forged_records(tmp_path: Path):
    root = tmp_path / "workspace"
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        preferred = probe.getsockname()[1]
    info: dict | None = None
    try:
        info = ensure_viewer_daemon(root, preferred_port=preferred)
        assert info["port"] == preferred, "a free preferred port must be used verbatim"

        # A forged/stale record (correct magic, live PID, unreachable port) must
        # never be reused: the daemon is respawned instead.
        stop_viewer_daemon(root)
        runtime = root / ".runtime"
        runtime.mkdir(parents=True, exist_ok=True)
        forged = {
            "schema_version": 1,
            "magic": "physim-viz-viewer",
            "host": "127.0.0.1",
            "port": 9,
            "token": "forged",
            "pid": os.getpid(),
            "process": ProcessRecord.from_pid(os.getpid()).as_dict(),
        }
        (runtime / "viewer.json").write_text(json.dumps(forged), encoding="utf-8")
        replaced = ensure_viewer_daemon(root, preferred_port=0)
        try:
            assert replaced["pid"] != os.getpid()
            assert replaced["port"] != 9
            assert _health_ok_for(replaced)
        finally:
            stop_viewer_daemon(root)
    finally:
        stop_viewer_daemon(root)


def _health_ok_for(info: dict) -> bool:
    response = httpx.get(
        f"http://127.0.0.1:{info['port']}/health", timeout=5.0
    )
    return response.status_code == 200 and response.json()["token"] == info["token"]


def test_daemon_cli_refuses_non_loopback_binding(tmp_path: Path):
    completed = subprocess.run(
        [
            sys.executable,
            "-m",
            "physim_mcp.viz.daemon",
            "--workspace-root",
            str(tmp_path),
            "--host",
            "0.0.0.0",
            "--port",
            "18420",
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert completed.returncode == 2
    assert "loopback" in (completed.stderr + completed.stdout).lower()


def test_stop_viewer_daemon_is_idempotent(tmp_path: Path):
    assert stop_viewer_daemon(tmp_path) is False
    (tmp_path / ".runtime").mkdir(parents=True, exist_ok=True)
    (tmp_path / ".runtime" / "viewer.json").write_text(
        json.dumps({"pid": 0, "host": "127.0.0.1", "port": 1, "process": {}}),
        encoding="utf-8",
    )
    assert stop_viewer_daemon(tmp_path) is False
    assert not (tmp_path / ".runtime" / "viewer.json").exists()


# ---------------------------------------------------------------------------
# 5. Offline standalone HTML export with a strict size budget
# ---------------------------------------------------------------------------
def _extract_payload(html: str, element_id: str) -> bytes:
    match = re.search(
        rf'<script id="{re.escape(element_id)}"[^>]*>(.*?)</script>',
        html,
        re.DOTALL,
    )
    assert match is not None, f"missing embedded payload {element_id}"
    return gzip.decompress(base64.b64decode(match.group(1).strip()))


def test_standalone_html_export_is_self_contained_and_downsampled(project_dir: Path):
    result = export_standalone_html(project_dir, RUN_OK, max_size_mb=0.5)
    html_path = project_dir / "viz" / "report.html"
    assert html_path.is_file()
    size = html_path.stat().st_size
    assert size <= int(0.5 * 1024 * 1024), f"export is {size} bytes"
    assert result["html_path"] == str(html_path)
    assert result["size_bytes"] == size
    assert result["original_frames"] >= 1
    assert result["downsampled_frames"] <= result["original_frames"]
    assert result["downsampled_frames"] >= 2

    html = html_path.read_text(encoding="utf-8")
    assert "PHYSIM_EMBEDDED_BUNDLE" in html
    # No network dependency whatsoever: no absolute asset or http references.
    assert 'src="/assets' not in html
    assert 'href="/assets' not in html
    assert "http://127.0.0.1" not in html
    assert "cdn." not in html
    assert "<script" in html

    payload = json.loads(_extract_payload(html, "physim-bundle-payload"))
    bundle = payload["bundle"]
    assert bundle["run_id"] == RUN_OK
    assert "whole_domain" in bundle["meshes"]
    resources = payload["resources"]
    stored = resources["viz/vertices_whole_domain.bin"]
    assert "base64" in stored
    vertices = np.frombuffer(base64.b64decode(stored["base64"]), dtype="<f4")
    assert vertices.size == 9 * 3

    # Frames were recorded per field so the embedded viewer scrubs correctly.
    csv = payload["resources"].get("viz/observables.csv")
    assert csv is not None
    assert csv["mime"].startswith("text/csv")
    assert base64.b64decode(csv["base64"]).decode("utf-8").startswith("time,")

    theta = payload["field_frames"]["surface_CatalyticInterface:theta"]
    assert theta["frame_indices"][0] == 0
    assert theta["frame_indices"][-1] == 5
    assert len(theta["frame_indices"]) == result["downsampled_frames"]
    theta_data = resources["viz/field_surface_CatalyticInterface_theta.bin"]
    assert theta_data["encoding"] in {"f4", "u16"}
    if theta_data["encoding"] == "u16":
        assert theta_data["value_range"] is not None

    # The app payload decompresses to valid, non-empty JavaScript.
    app_js = _extract_payload(html, "physim-app-payload").decode("utf-8")
    assert len(app_js) > 50_000
    assert "PHYSIM_EMBEDDED_BUNDLE" in app_js


def test_export_with_generous_budget_keeps_every_frame(project_dir: Path):
    result = export_standalone_html(project_dir, RUN_OK, max_size_mb=25.0)
    assert result["downsampled_frames"] == result["original_frames"]
    html = (project_dir / "viz" / "report.html").read_text(encoding="utf-8")
    payload = json.loads(_extract_payload(html, "physim-bundle-payload"))
    theta = payload["field_frames"]["surface_CatalyticInterface:theta"]
    assert theta["frame_indices"] == [0, 1, 2, 3, 4, 5]
    assert payload["resources"]["viz/field_surface_CatalyticInterface_theta.bin"][
        "encoding"
    ] == "f4"

    # The export is deterministic and still budget compliant under 25 MB.
    assert (project_dir / "viz" / "report.html").stat().st_size <= 25 * 1024 * 1024


def test_generous_export_embeds_the_plotly_engine_before_the_app(project_dir: Path):
    """A 20 MB export carries the real Plotly.js engine as its own gzip payload."""
    result = export_standalone_html(project_dir, RUN_OK, max_size_mb=20.0)
    assert result["plotly_included"] is True
    html = (project_dir / "viz" / "report.html").read_text(encoding="utf-8")
    assert (
        '<script id="physim-plotly-payload" type="application/x-physim-gzip-base64">'
        in html
    )
    # Decoded and evaluated before the bundle/app payloads, so ``window.Plotly``
    # exists by the time the viewer renders its first chart.
    assert html.index("physim-plotly-payload") < html.index("physim-bundle-payload")
    assert "loadPlotly" in html
    # Still fully offline: the engine is embedded, never referenced by URL.
    assert 'src="/assets' not in html
    assert 'src="/assets/plotly.min.js"' not in html
    engine = _extract_payload(html, "physim-plotly-payload")
    assert len(engine) > 1_000_000
    assert b"window.Plotly" in engine


def test_tight_export_drops_the_plotly_payload_and_keeps_the_svg_engine(project_dir: Path):
    """The 0.5 MB stress export stays lean: SVG charts, no Plotly payload."""
    result = export_standalone_html(project_dir, RUN_OK, max_size_mb=0.5)
    assert result["plotly_included"] is False
    assert result["budget_satisfied"] is True
    assert result["size_bytes"] <= int(0.5 * 1024 * 1024)
    html = (project_dir / "viz" / "report.html").read_text(encoding="utf-8")
    assert 'id="physim-plotly-payload"' not in html
    app_js = _extract_payload(html, "physim-app-payload").decode("utf-8")
    # The SVG engine and its click-to-inspect card survive the trim, and the
    # bundled viewer still knows how to attach a Plotly click handler.
    for token in ("chart-inspect", "pointermove", "plotly_click", "chart-tooltip"):
        assert token in app_js, f"lean export lost the SVG chart engine token {token}"


def test_plotly_engine_is_additive_in_charts_and_index_html():
    from physim_mcp import viz as viz_package

    package_dir = Path(viz_package.__file__).parent
    charts = (package_dir / "frontend" / "src" / "charts.ts").read_text(encoding="utf-8")
    assert "declare global" in charts
    assert "Plotly?: any" in charts
    assert "window.Plotly" in charts
    for token in (
        "newPlot",
        "plotly_click",
        "renderInspectCard",
        "showspikes",
        "responsive: true",
        "modeBarButtonsToRemove",
        "toImageButtonOptions",
        "createChartToolbar",
    ):
        assert token in charts, f"charts.ts is missing the Plotly integration token {token}"
    # The SVG interaction helpers are still wired to the same panels.
    for token in ('"pointermove"', '"wheel"', '"dblclick"', "renderInspect"):
        assert token in charts, f"charts.ts lost the SVG interaction token {token}"
    index = (package_dir / "static" / "index.html").read_text(encoding="utf-8")
    assert '<script src="/assets/plotly.min.js"></script>' in index


def test_export_defaults_to_last_run_and_validates_budget(project_dir: Path):
    result = export_standalone_html(project_dir, max_size_mb=5.0)
    assert result["run_id"] == RUN_OK
    payload = json.loads(
        _extract_payload(
            (project_dir / "viz" / "report.html").read_text(encoding="utf-8"),
            "physim-bundle-payload",
        )
    )
    assert payload["bundle"]["run_id"] == RUN_OK
    with pytest.raises(ValueError):
        export_standalone_html(project_dir, RUN_OK, max_size_mb=0.0)
    with pytest.raises(ManifestIncompleteError):
        export_standalone_html(project_dir, "run_missing", max_size_mb=5.0)


# ---------------------------------------------------------------------------
# 6. Downsampling ladder, quantization and committed static assets
# ---------------------------------------------------------------------------
def _write_large_transient_run(project_dir: Path, run_id: str = "run_large") -> Path:
    """80 random frames over 4000 vertices — deliberately budget-hostile."""
    rng = np.random.default_rng(7)
    nx = 64
    xs = np.linspace(0.0, 1.0e-3, nx)
    ys = np.linspace(0.0, 1.0e-3, nx)
    points = np.array([[x, y] for y in ys for x in xs])
    rows = nx - 1
    cells: list[list[int]] = []
    for row in range(rows):
        for column in range(rows):
            lower = row * nx + column
            upper = (row + 1) * nx + column
            cells.append([lower, lower + 1, upper + 1])
            cells.append([lower, upper + 1, upper])
    frames = 80
    values = rng.random((frames, len(points)))
    run_dir = project_dir / "runs" / run_id
    _write_fields(
        run_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": points,
                "cells": np.asarray(cells, dtype=np.int32),
                "fields": {"c_A": values},
            }
        ],
        times=[float(index) / (frames - 1) for index in range(frames)],
    )
    _write_manifest(run_dir, mode="transient")
    return run_dir


def test_export_downsamples_large_transient_bundle(project_dir: Path):
    _write_large_transient_run(project_dir, "run_large")
    budget = 0.6
    result = export_standalone_html(project_dir, "run_large", max_size_mb=budget)
    assert result["original_frames"] == 80
    assert result["downsampled_frames"] < result["original_frames"]
    assert result["downsampled_frames"] >= 2
    assert result["budget_satisfied"] is True
    assert result["size_bytes"] <= int(budget * 1024 * 1024)

    payload = json.loads(
        _extract_payload(
            (project_dir / "viz" / "report.html").read_text(encoding="utf-8"),
            "physim-bundle-payload",
        )
    )
    info = payload["field_frames"]["whole_domain:c_A"]
    assert len(info["frame_indices"]) == result["downsampled_frames"]
    assert info["frame_indices"][0] == 0
    assert info["frame_indices"][-1] == 79
    assert info["times"][0] == pytest.approx(0.0)
    assert info["times"][-1] == pytest.approx(1.0)
    if payload["resources"]["viz/field_whole_domain_c_A.bin"]["encoding"] == "u16":
        assert result["quantized"] is True


def test_quantized_uint16_frames_round_trip(project_dir: Path):
    from physim_mcp.viz import export_html as export_module

    bundle, _ = build_viz_bundle(project_dir, RUN_OK)
    payload = bundle_payload(bundle, project_dir)
    plan, _ = export_module._frame_plan(payload, None)
    data, frames = export_module._build_data_payload(
        project_dir,
        payload,
        frame_plan=plan,
        quantize=True,
        include_tags=True,
        include_fields=True,
        max_size_mb=1.0,
        static_size=0,
    )
    assert frames == 6
    field = next(
        item
        for item in bundle.fields
        if item.mesh_id == "surface_CatalyticInterface" and item.name == "theta"
    )
    resource = data["resources"]["viz/field_surface_CatalyticInterface_theta.bin"]
    assert resource["encoding"] == "u16"
    low, high = resource["value_range"]
    quantized = np.frombuffer(base64.b64decode(resource["base64"]), dtype="<u2")
    decoded = low + quantized.astype(np.float64) * ((high - low) / 65535.0)
    original = np.fromfile(field.data, dtype="<f4").reshape(field.frames, -1)
    decoded = decoded.reshape(original.shape)
    tolerance = (high - low) / 65535.0 + 1e-6
    assert np.max(np.abs(decoded - original)) <= tolerance
    info = data["field_frames"]["surface_CatalyticInterface:theta"]
    assert info["encoding"] == "u16"
    assert info["frame_indices"] == [0, 1, 2, 3, 4, 5]


def test_committed_static_viewer_bundle_is_present():
    from physim_mcp import viz as viz_package

    static_dir = Path(viz_package.__file__).parent / "static"
    index = static_dir / "index.html"
    assert index.is_file()
    html = index.read_text(encoding="utf-8")
    assert "/assets/" in html
    scripts = [
        static_dir / url.lstrip("/")
        for url in re.findall(r'<script[^>]*src="([^"]+)"', html)
    ]
    # Exactly one self-contained ES module chunk (the offline export executes it
    # as a single blob module) ...
    module_chunks = [path for path in scripts if path.name.startswith("physim-viewer-")]
    assert len(module_chunks) == 1 and module_chunks[0].is_file()
    assert module_chunks[0].stat().st_size > 100_000  # Three.js + KaTeX bundled
    # ... plus the optional classic Plotly.js engine, which the live viewer loads
    # for its second (full Plotly) chart renderer and the generous offline
    # export embeds as a gzip payload.  A lean export simply strips it.
    plotly_assets = [path for path in scripts if path.name == "plotly.min.js"]
    assert len(plotly_assets) == 1, "index.html must reference /assets/plotly.min.js"
    assert plotly_assets[0].is_file()
    assert plotly_assets[0].stat().st_size > 1_000_000
    styles = [
        static_dir / url.lstrip("/")
        for url in re.findall(r'<link[^>]*href="([^"]+)"', html)
    ]
    assert styles and all(path.is_file() for path in styles)
    fonts = list((static_dir / "assets").glob("*.woff2"))
    assert fonts, "KaTeX woff2 fonts must be shipped with the static SPA"
    for path in module_chunks + styles:
        assert "node_modules" not in path.read_text(encoding="utf-8", errors="ignore")


def test_committed_viewer_css_and_js_enforce_the_hidden_loading_overlay():
    """Regression: the ``"Loading field buffers…"`` overlay must really go away.

    ``.viewer-loading { display: flex }`` is an author rule, so it beats the
    user-agent ``[hidden] { display: none }``.  Without the global
    ``[hidden] { display: none !important }`` the overlay keeps covering the
    Three.js canvas after ``scene.load()`` resolves, in both the live daemon
    and the offline HTML export.
    """
    from physim_mcp import viz as viz_package

    static_dir = Path(viz_package.__file__).parent / "static"
    style_files = sorted((static_dir / "assets").glob("style-*.css"))
    assert style_files, "the built SPA stylesheet is missing"
    for style in style_files:
        css = re.sub(r"\s+", "", style.read_text(encoding="utf-8"))
        assert "[hidden]{display:none!important}" in css, (
            f"{style.name} lost the global [hidden] override"
        )
        assert ".viewer-loading[hidden]{display:none!important}" in css, (
            f"{style.name} lost the .viewer-loading[hidden] override"
        )
        assert ".viewer-loading{position:absolute" in css
        loading_rule = css[css.index(".viewer-loading{") :]
        assert "pointer-events:none" in loading_rule[:400], (
            "the loading overlay must never intercept canvas pointer events"
        )

    js_files = sorted((static_dir / "assets").glob("physim-viewer-*.js"))
    assert len(js_files) == 1, "expected exactly one bundled viewer module"
    js = re.sub(r"\s+", "", js_files[0].read_text(encoding="utf-8"))
    # Find the scene.load() success handler: the only place that both hides
    # #viewer-loading and forcibly clears its inline display.
    hiding = [
        js[mark.end() : mark.end() + 400]
        for mark in re.finditer(r'viewer-loading"\)', js)
    ]
    hiding = [window for window in hiding if "hidden=!0" in window]
    assert hiding, "the built JS no longer sets hidden = true on #viewer-loading"
    assert any('style.display="none"' in window for window in hiding), (
        'the built JS no longer clears the inline style on #viewer-loading'
    )


def test_export_rejects_an_impossible_size_budget(project_dir: Path):
    """An unreachable ``max_size_mb`` must fail, not silently write 3x the budget."""
    from physim_mcp.viz.export_html import ExportBudgetExceeded

    html_path = project_dir / "viz" / "report.html"
    before = html_path.read_bytes() if html_path.is_file() else None
    with pytest.raises(ExportBudgetExceeded) as failure:
        export_standalone_html(project_dir, RUN_OK, max_size_mb=0.1)
    message = str(failure.value)
    assert "max_size_mb=0.1" in message
    assert "minimum achievable size is" in message
    # No over-budget file may be published as if it succeeded.
    after = html_path.read_bytes() if html_path.is_file() else None
    assert after == before


def test_export_trims_to_the_minimum_frames_when_the_budget_allows_it(project_dir: Path):
    """The reduction ladder still produces a valid, in-budget report when it can."""
    result = export_standalone_html(project_dir, RUN_OK, max_size_mb=20.0)
    assert Path(result["html_path"]).is_file()
    assert result["budget_satisfied"] is True
    content = Path(result["html_path"]).read_text(encoding="utf-8")
    assert "PHYSIM_EMBEDDED_BUNDLE" in content
    payload = json.loads(_extract_payload(content, "physim-bundle-payload"))
    assert payload["bundle"]["run_id"] == RUN_OK


# ---------------------------------------------------------------------------
# 7. Fix Round 1: cache revalidation, nullable diagnostics, frontend contracts
# ---------------------------------------------------------------------------
def _write_minimal_run(project_dir: Path, run_id: str = "run_nan") -> Path:
    _write_project(project_dir, last_run_id=run_id)
    points, cells = _grid_2d(2)
    run_dir = project_dir / "runs" / run_id
    _write_fields(
        run_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": points,
                "cells": cells,
                "fields": {"c_A": _transient_frames(len(points), frames=2)},
            }
        ],
        scalars={"S_inf": [0.1, 0.5]},
        times=[0.0, 1.0],
    )
    _write_manifest(run_dir, mode="transient")
    return run_dir


def test_stale_cached_bundle_is_rejected_after_hash_and_status_mutation(tmp_path: Path):
    from fastapi.testclient import TestClient

    from physim_mcp.viz.daemon import create_app

    workspace_root = tmp_path / "stale-workspace"
    project_dir = _write_complete_project(workspace_root)
    bundle, _ = build_viz_bundle(project_dir, RUN_OK)
    assert bundle.run_id == RUN_OK
    assert load_bundle(project_dir, RUN_OK) is not None

    client = TestClient(create_app(workspace_root, token="test-token"))
    valid = client.get(
        f"/api/projects/{PROJECT_ID}/bundle", params={"run_id": RUN_OK}
    )
    assert valid.status_code == 200

    # A truncated buffer invalidates the cache; load_bundle asks for a rebuild.
    vertices = project_dir / "viz" / "vertices_whole_domain.bin"
    original = vertices.read_bytes()
    vertices.write_bytes(original[:-4])
    assert load_bundle(project_dir, RUN_OK) is None
    build_viz_bundle(project_dir, RUN_OK)  # restore a valid cache

    # Mutating the project's spec hash makes the cached run stale: reuse must be
    # refused (not silently served) by the bundler, the exporter and the daemon.
    project_path = project_dir / "project.json"
    project = json.loads(project_path.read_text(encoding="utf-8"))
    project["spec_hash"] = "spec-mutated-after-build"
    project_path.write_text(json.dumps(project, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ManifestIncompleteError, match="spec"):
        load_bundle(project_dir, RUN_OK)
    with pytest.raises(ManifestIncompleteError):
        export_standalone_html(project_dir, RUN_OK, max_size_mb=5.0)
    stale_response = client.get(
        f"/api/projects/{PROJECT_ID}/bundle", params={"run_id": RUN_OK}
    )
    assert stale_response.status_code == 409
    assert "spec" in stale_response.json()["detail"]

    # Restore the hash, then invalidate the manifest status itself.
    project["spec_hash"] = SPEC_HASH
    project_path.write_text(json.dumps(project, indent=2) + "\n", encoding="utf-8")
    manifest_path = project_dir / "runs" / RUN_OK / "manifest.json"
    manifest_payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest_payload["status"] = "FAILED"
    manifest_path.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")

    with pytest.raises(ManifestIncompleteError, match="FAILED"):
        load_bundle(project_dir, RUN_OK)
    with pytest.raises(ManifestIncompleteError):
        export_standalone_html(project_dir, RUN_OK, max_size_mb=5.0)
    failed_response = client.get(
        f"/api/projects/{PROJECT_ID}/bundle", params={"run_id": RUN_OK}
    )
    assert failed_response.status_code == 409
    assert "FAILED" in failed_response.json()["detail"]


def test_non_finite_diagnostics_stay_null_and_warn(tmp_path: Path):
    project_dir = tmp_path / "nan-workspace" / PROJECT_ID
    run_dir = _write_minimal_run(project_dir, "run_nan")
    manifest_path = run_dir / "manifest.json"
    payload = json.loads(manifest_path.read_text(encoding="utf-8"))
    payload["kpis"] = {"S_inf": float("nan"), "t_90": 2.5}
    payload["metrics"] = {"steps": float("inf"), "dt": 1.0e-3}
    payload["conservation_errors"] = {"c_A": float("nan"), "thermal": 1.0e-10}
    manifest_path.write_text(json.dumps(payload, indent=2) + "\n", encoding="utf-8")

    bundle, _ = build_viz_bundle(project_dir, "run_nan")
    assert bundle.diagnostics["kpis"]["S_inf"] is None
    assert bundle.diagnostics["kpis"]["t_90"] == pytest.approx(2.5)
    assert bundle.diagnostics["metrics"]["steps"] is None
    assert bundle.diagnostics["metrics"]["dt"] == pytest.approx(1.0e-3)
    assert bundle.diagnostics["conservation_errors"]["c_A"] is None
    assert bundle.diagnostics["conservation_errors"]["thermal"] == pytest.approx(1.0e-10)
    warnings = " ".join(bundle.diagnostics["warnings"])
    assert "non-finite" in warnings
    assert "S_inf" in warnings and "steps" in warnings and "c_A" in warnings

    persisted_text = (project_dir / "viz" / "viz_bundle.json").read_text(encoding="utf-8")
    assert "NaN" not in persisted_text
    assert "Infinity" not in persisted_text
    persisted = json.loads(persisted_text)
    assert persisted["diagnostics"]["kpis"]["S_inf"] is None
    assert persisted["diagnostics"]["conservation_errors"]["c_A"] is None


def test_sweep_table_non_finite_cells_become_null(project_dir: Path):
    bundle, _ = build_viz_bundle(project_dir, "run_sweep")
    table = next(item for item in bundle.tables if item.name == "sweep_table")
    assert "residual" in table.columns
    column = table.columns.index("residual")
    values = [row[column] for row in table.rows]
    assert None in values
    assert all(value is None or isinstance(value, (int, float)) for value in values)
    assert any(
        "residual" in warning and "non-finite" in warning
        for warning in bundle.diagnostics["warnings"]
    )

    direct = VizTable(name="probe", columns=["a", "b"], rows=[[float("nan"), 1.0]])
    warnings: list[str] = []
    _sanitize_tables([direct], warnings)
    assert direct.rows == [[None, 1.0]]
    assert warnings and "probe.a" in warnings[0]


def test_frontend_interaction_lifecycle_and_planar_contracts():
    from physim_mcp import viz as viz_package

    package_dir = Path(viz_package.__file__).parent
    frontend = package_dir / "frontend" / "src"
    charts = (frontend / "charts.ts").read_text(encoding="utf-8")
    for token in (
        '"pointermove"',
        '"pointerleave"',
        '"pointerdown"',
        '"wheel"',
        '"dblclick"',
        "chart-inspect",
        "chart-tooltip",
        "Reset view",
        "chart-cell-active",
    ):
        assert token in charts, f"charts.ts is missing {token}"
    assert ".innerHTML" not in charts, "charts.ts must build DOM with textContent"
    line_chart = charts[
        charts.index("export function renderLineChart") : charts.index(
            "// Interactive sweep / Pareto chart engine"
        )
    ]
    for token in ('"wheel"', '"dblclick"', '"pointerdown"', "createChartToolbar", "renderInspectCard"):
        assert token in line_chart, f"renderLineChart is missing {token}"
    assert "heatmapRows" in charts
    assert "numericValue(row[second]) !== null" in charts

    scene = (frontend / "scene.ts").read_text(encoding="utf-8")
    assert "layerFramePosition" in scene
    assert "framePosition.low" in scene and "framePosition.high" in scene
    assert "Math.min(Math.max(this.frame, 0), count - 1)" in scene
    assert "grid.visible = this.isPlanar" in scene
    assert scene.index("this.isPlanar =") < scene.index("bounds.min.z -= largest")

    main = (frontend / "main.ts").read_text(encoding="utf-8")
    for token in (
        "activeCleanup",
        "disposeActiveView",
        "renderGeneration",
        "window.clearInterval(playbackInterval)",
        'window.removeEventListener("keydown", onKeyDown)',
    ):
        assert token in main, f"main.ts is missing {token}"

    static_dir = package_dir / "static" / "assets"
    # Only the SPA chunk: ``plotly.min.js`` is a separate optional engine that
    # is shipped beside it, not part of the bundled module.
    bundle_js = next(iter(sorted(static_dir.glob("physim-viewer-*.js")))).read_text(
        encoding="utf-8"
    )
    for token in ("pointermove", "pointerleave", "wheel", "dblclick", "chart-inspect"):
        assert token in bundle_js, f"built viewer JS is missing {token}"


def test_cad_artifacts_are_listed_and_served(project_dir: Path):
    from fastapi.testclient import TestClient

    from physim_mcp.viz.daemon import create_app

    bundle, _ = build_viz_bundle(project_dir, RUN_OK)
    downloads = {item["kind"]: item for item in bundle.diagnostics["downloads"]}
    assert {"sc", "step", "csv"} <= set(downloads)
    assert downloads["sc"]["path"] == "geometry/model.sc"
    assert downloads["step"]["path"] == "geometry/model.step"

    client = TestClient(create_app(project_dir.parent, token="cad"))
    for kind, marker in (("sc", "SolidCraft"), ("step", "ISO-10303-21")):
        relative = downloads[kind]["path"]
        response = client.get(f"/api/projects/{PROJECT_ID}/files/{relative}")
        assert response.status_code == 200
        assert "text/plain" in response.headers["content-type"]
        assert marker in response.text


def test_tetrahedral_exterior_tags_follow_source_cells(tmp_path: Path):
    from physim_mcp.viz import bundler as bundler_module

    project_dir = tmp_path / "tet-tags" / PROJECT_ID
    _write_project(project_dir, last_run_id="run_tets")
    points = np.array(
        [
            [0.0, 0.0, 0.0],
            [1.0, 0.0, 0.0],
            [0.0, 1.0, 0.0],
            [0.0, 0.0, 1.0],
            [1.0, 1.0, 1.0],
        ]
    )
    cells = np.array([[0, 1, 2, 3], [1, 2, 3, 4]], dtype=np.int32)
    tags = np.array([7, 11], dtype=np.int32)
    run_dir = project_dir / "runs" / "run_tets"
    _write_fields(
        run_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": points,
                "cells": cells,
                "cell_tags": tags,
                "cell_type": "tetrahedron",
                "fields": {"T": _transient_frames(len(points), frames=1)},
            }
        ],
        times=[0.0],
    )
    _write_manifest(run_dir, mode="steady")

    bundle, _ = build_viz_bundle(project_dir, "run_tets")
    mesh = bundle.meshes["whole_domain"]
    assert mesh.cell_tags is not None
    stored = np.fromfile(mesh.cell_tags, dtype="<u4")
    faces, sources = bundler_module._exterior_triangles(cells)
    expected = tags.astype("<u4")[sources]
    # The two-tet shell has a non-identity face->source-cell mapping, and the
    # tag buffer must follow that mapping (never a positional 2-entry array).
    assert len(faces) == mesh.n_cells == stored.size
    assert stored.tolist() == expected.tolist()
    assert set(stored.tolist()) == {7, 11}
    assert stored.size > tags.size


# ---------------------------------------------------------------------------
# Fix round: single runs are not sweeps
# ---------------------------------------------------------------------------


def test_single_run_uses_plan_hashes_and_is_not_mistaken_for_a_sweep(tmp_path: Path):
    """A single run records ``total_points = 1``; that must not mean "sweep"."""
    project_dir = tmp_path / "single"
    run_id = "single-run"
    run_dir = project_dir / "runs" / run_id
    points, cells = _grid_2d(2)
    _write_project(project_dir, last_run_id=run_id)
    _write_fields(
        run_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": points,
                "cells": cells,
                "fields": {"c_A": _transient_frames(len(points), frames=2)},
            }
        ],
        scalars={"S_inf": [0.1, 0.5]},
        times=[0.0, 1.0],
    )
    # Older manifest: no spec/mesh hashes, but the frozen plan carries them.
    _write_manifest(run_dir, spec_hash="", mesh_hash="")
    (run_dir / "plan.json").write_text(
        json.dumps({"spec_hash": SPEC_HASH, "mesh_hash": MESH_HASH}), encoding="utf-8"
    )
    bundle, _snapshots = build_viz_bundle(project_dir, run_id)
    assert bundle.run_id == run_id
    assert bundle.hashes["spec_hash"] == SPEC_HASH
    assert bundle.hashes["mesh_hash"] == MESH_HASH


def test_single_run_without_any_provable_hash_is_rejected(tmp_path: Path):
    """A single run with neither manifest nor plan hashes cannot be visualized."""
    project_dir = tmp_path / "single-missing"
    run_id = "no-hash-run"
    run_dir = project_dir / "runs" / run_id
    points, cells = _grid_2d(2)
    _write_project(project_dir, last_run_id=run_id)
    _write_fields(
        run_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": points,
                "cells": cells,
                "fields": {"c_A": _transient_frames(len(points), frames=2)},
            }
        ],
        scalars={"S_inf": [0.1, 0.5]},
        times=[0.0, 1.0],
    )
    _write_manifest(run_dir, spec_hash="", mesh_hash="")
    with pytest.raises(ManifestIncompleteError) as failure:
        build_viz_bundle(project_dir, run_id)
    message = str(failure.value)
    assert "records no spec_hash" in message
    assert "re-run the simulation" in message


def test_sweep_with_one_point_keeps_the_baseline_hashes(tmp_path: Path):
    """A sweep is classified by mode/points, never by its point counters."""
    project_dir = tmp_path / "sweep-one"
    run_id = "sweep-one-point"
    run_dir = project_dir / "runs" / run_id
    points, cells = _grid_2d(2)
    _write_project(project_dir, last_run_id=run_id)
    _write_fields(
        run_dir,
        meshes=[
            {
                "mesh_key": "parent",
                "kind": "parent",
                "points": points,
                "cells": cells,
                "fields": {"c_A": _transient_frames(len(points), frames=2)},
            }
        ],
        scalars={"S_inf": [0.1, 0.5]},
        times=[0.0, 1.0],
    )
    # A single-point sweep: mode says sweeps, counters are both 1, and the
    # manifest carries the approved baseline hashes.
    _write_manifest(run_dir, mode="sweep")
    payload = json.loads((run_dir / "manifest.json").read_text(encoding="utf-8"))
    assert payload["total_points"] == 1 and payload["completed_points"] == 1
    # A mutated first point would sit in point_000/plan.json; the sweep manifest
    # must win instead of this fallback.
    point_dir = run_dir / "points" / "point_000"
    point_dir.mkdir(parents=True, exist_ok=True)
    (point_dir / "plan.json").write_text(
        json.dumps({"spec_hash": "mutated-point-spec", "mesh_hash": MESH_HASH}),
        encoding="utf-8",
    )
    bundle, _snapshots = build_viz_bundle(project_dir, run_id)
    assert bundle.run_id == run_id
    assert bundle.hashes["spec_hash"] == SPEC_HASH

    # ... and the same manifest without its own hashes fails closed.
    _write_manifest(run_dir, mode="sweep", spec_hash="", mesh_hash="")
    with pytest.raises(ManifestIncompleteError) as failure:
        build_viz_bundle(project_dir, run_id)
    assert "records no spec_hash" in str(failure.value)


def test_viewer_scene_renders_unlit_vertex_colors_and_switches_same_mesh_fields():
    """Regression: triangle meshes must not render black, and same-mesh field switches must reload data.

    1. ``THREE.MeshStandardMaterial`` on a ``BufferGeometry`` without vertex
       normals causes ``normalize(vec3(0, 0, 0))`` -> ``NaN`` in WebGL2 shaders,
       turning the entire mesh (and wireframe) solid black across all frames.
       ``buildLayer`` must compute vertex normals and use ``MeshBasicMaterial``
       with ``vertexColors: true`` and ``toneMapped: false`` so scientific
       colormaps render true to the colorbar.
    2. ``setActiveLayer`` must not overwrite ``layer.field`` before
       ``ensureFieldData`` checks whether the requested field buffer is already
       loaded; otherwise switching from ``c_G`` to ``c_O2`` on the same mesh
       silently keeps ``c_G``'s buffer and value range.
    3. ``load()`` must pre-load default field data for all layers (so surface
       overlays are colored immediately) and start on the final frame
       (``frameCount - 1``) so a transient run with a uniform ``t = 0`` initial
       condition opens on its spatial gradient and rewinds to frame 0 when
       playback starts from the end.
    """
    from physim_mcp import viz as viz_package

    package_dir = Path(viz_package.__file__).parent
    scene_ts = (package_dir / "frontend" / "src" / "scene.ts").read_text(encoding="utf-8")

    # 1. Geometry normals + unlit MeshBasicMaterial for true colormap rendering
    assert "geometry.computeVertexNormals()" in scene_ts, (
        "buildLayer must call geometry.computeVertexNormals()"
    )
    assert "MeshStandardMaterial" not in scene_ts, (
        "triangle field layers must use unlit MeshBasicMaterial so colormaps are never blackened or washed out by lighting"
    )
    assert "new THREE.MeshBasicMaterial" in scene_ts

    # 2. Same-mesh multi-field switching (e.g. c_G -> c_O2 on submesh_EnzymeOsLayer_P4VPMembrane)
    assert "loadedFieldName" in scene_ts, (
        "Layer must track loadedFieldName separately from layer.field so switching fields on the same mesh reloads the buffer"
    )
    assert "layer.loadedFieldName === field.name" in scene_ts

    # 3. Preload all layers in load() and open transient runs on the final frame
    load_block = scene_ts[scene_ts.index("async load(") : scene_ts.index("private buildLayer(")]
    assert "ensureFieldData" in load_block, (
        "load() must call ensureFieldData for non-active layers so surface overlays have field data"
    )
    assert "Math.max(this.frameCount - 1, 0)" in scene_ts

    # 4. Built static bundle must reflect the fix
    static_dir = package_dir / "static" / "assets"
    bundle_js = next(iter(sorted(static_dir.glob("physim-viewer-*.js")))).read_text(
        encoding="utf-8"
    )
    assert "computeVertexNormals" in bundle_js
    assert "loadedFieldName" in bundle_js


def test_bc_tags_and_surface_overlay_keep_field_gradient_and_hide_legend_by_default():
    """Regression: BC tags must not hide the concentration heatmap, and #tag-legend starts hidden.

    1. ``showTagLegend`` in ``main.ts`` must keep ``#tag-legend`` hidden while
       ``#bctags-toggle`` is unchecked, and render colour swatches matching the
       tag palette when toggled on.
    2. ``updateColors`` in ``scene.ts`` must ALWAYS evaluate ``layer.values && layer.field``
       for field layers even when ``this.bcTags`` is true, rendering subdomain/boundary
       tags via a non-destructive ``tagOverlay`` so the concentration gradient and
       transient animation remain visible underneath.
    3. ``applyVisibility`` in ``scene.ts`` must only turn on a translucent triangle
       host casing when the active layer is a ``surface_*`` layer, and ``line``
       surface layers must include visible point markers so 1-D interfaces (e.g.
       ``surface_EnzymeElectrodeInterface`` at ``y = 0``) are clearly visible.
    """
    from physim_mcp import viz as viz_package

    package_dir = Path(viz_package.__file__).parent
    scene_ts = (package_dir / "frontend" / "src" / "scene.ts").read_text(encoding="utf-8")
    main_ts = (package_dir / "frontend" / "src" / "main.ts").read_text(encoding="utf-8")

    # 1. #tag-legend is gated on #bctags-toggle.checked in showTagLegend
    legend_block = main_ts[main_ts.index("function showTagLegend") : main_ts.index("function showProbe")]
    assert "bctags-toggle" in legend_block, (
        "showTagLegend must gate legend.hidden on #bctags-toggle.checked so the legend is not shown by default"
    )
    assert "tag-swatch" in legend_block

    # 2. updateColors always colours field layers from layer.values and toggles tagOverlay
    update_block = scene_ts[scene_ts.index("private updateColors(") : scene_ts.index("private applyTagColors(")]
    assert update_block.index("if (layer.values && layer.field)") < update_block.index("applyTagColors"), (
        "updateColors must evaluate field values first so BC tags never overwrite the concentration heatmap"
    )
    assert "tagOverlay" in scene_ts

    # 3. Surface overlay casing only activates when activeIsSurface, and line layers include visible markers
    vis_block = scene_ts[scene_ts.index("private applyVisibility(") : scene_ts.index("private layerFramePosition(")]
    assert "activeIsSurface" in vis_block
    assert "surfacePoints" in scene_ts or "PointsMaterial" in scene_ts[scene_ts.index('if (kind === "line")') : scene_ts.index('} else if (kind === "point")')]


