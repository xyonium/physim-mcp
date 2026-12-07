"""Multi-mesh visualization bundler for PhySim simulation runs.

:func:`build_viz_bundle` is the single bridge between the solver's on-disk
artifacts (``runs/<run_id>/manifest.json`` + ``fields/fields_manifest.json`` and
its ``.npz`` archives) and the browser viewer.  It deliberately imports no
solver runtime: only NumPy, Pydantic and the shared artifact schemas are needed,
so the MCP server, a detached worker and unit tests can call it alike.

The bundle is a *renderer contract*, not a copy of the solver data:

* every mesh is normalized to little-endian ``Float32`` 3D vertex coordinates
  (``(x, y, z)``) plus a little-endian ``Uint32`` index buffer, so a Three.js
  ``BufferAttribute(buffer, 3)`` works identically for 1D, 2D and 3D runs;
* every field is a ``(frames, n_vertices)`` C-order ``Float32`` buffer, which is
  exactly what ``BufferAttribute`` wants for per-vertex scalar coloring;
* tetrahedral bulk meshes are reduced to their exterior triangle shell (Three.js
  has no volumetric primitive), and the shell keeps its source-cell tags;
  hexahedral/wedge cells (not produced by the gmsh mesher) degrade to a point
  cloud instead of rendering corrupt connectivity;
* sweep runs additionally publish the ``sweep_table``, ``sensitivities``,
  ``pareto_frontier`` (-and ranking) tables, and package the field archives of
  their best completed sample point.

Manifest gating is strict: a missing, corrupt, still-``RUNNING`` or failed
manifest raises :class:`ManifestIncompleteError`, as does a run whose recorded
``spec_hash``/``mesh_hash`` no longer match ``project.json`` (a stale run must
never be presented as the current result).
"""

from __future__ import annotations

import csv
import json
import math
import re
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import numpy as np

from physim_mcp.schemas.artifacts import (
    RunManifest,
    RunStatus,
    VizBundle,
    VizField,
    VizMesh,
    VizSeries,
    VizTable,
    utcnow,
)
from physim_mcp.store.workspace import read_json, write_json_atomic

__all__ = [
    "ManifestIncompleteError",
    "build_viz_bundle",
    "bundle_payload",
    "load_bundle",
    "validate_run_id",
    "VIZ_DIRNAME",
]

VIZ_DIRNAME = "viz"
#: Only a terminal *successful* run may be visualized.
_VISUALIZABLE_STATUSES = frozenset({RunStatus.COMPLETED, RunStatus.PARTIAL})

#: Colormaps assigned to fields by name heuristics (all offered by the viewer).
_COLORMAP_HINTS = {
    "t": "inferno",
    "theta": "plasma",
    "c_": "viridis",
    "s": "coolwarm",
    "stress": "coolwarm",
    "von": "coolwarm",
    "density": "viridis",
}
_TABLE_ORDER = ("index", "status", "ok", "error")


class ManifestIncompleteError(RuntimeError):
    """A run cannot be visualized: missing/corrupt/failed/stale manifest."""


# ---------------------------------------------------------------------------
# Paths / small helpers
# ---------------------------------------------------------------------------
def _safe_token(value: str, *, fallback: str = "mesh") -> str:
    """Reduce an arbitrary mesh/field name to a filesystem-safe token."""
    cleaned = "".join(
        character if (character.isalnum() or character in "._-") else "_"
        for character in str(value or "")
    ).strip("._-")
    return cleaned or fallback


def _finite_float(value: Any, default: float = 0.0) -> float:
    """Coerce a value to a finite float *for coordinates/timestamps*.

    Diagnostics deliberately use :func:`_optional_float` instead: a diverged
    run must never look like it had a perfect (zero) conservation residual.
    """
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _optional_float(value: Any) -> float | None:
    """Finite float or ``None`` (JSON ``null``) for NaN/Infinity/garbage."""
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) else None


def _sanitize_number_map(
    values: Mapping[str, Any] | None,
    *,
    label: str,
    warnings: list[str],
) -> dict[str, float | None]:
    """Map a metric dict to finite floats / ``None`` and warn about the latter."""
    sanitized: dict[str, float | None] = {}
    flagged: list[str] = []
    for key, value in (values or {}).items():
        number = _optional_float(value)
        sanitized[str(key)] = number
        if number is None:
            flagged.append(str(key))
    if flagged:
        warnings.append(
            f"{label} contains non-finite values (reported as null): "
            + ", ".join(sorted(flagged))
        )
    return sanitized


def _sanitize_tables(tables: Sequence[VizTable], warnings: list[str]) -> None:
    """Replace NaN/Inf table cells with ``None`` (never a physical zero)."""
    flagged: set[str] = set()
    for table in tables:
        for row in table.rows:
            for index, value in enumerate(row):
                if isinstance(value, float) and not math.isfinite(value):
                    row[index] = None
                    flagged.add(f"{table.name}.{table.columns[index]}")
    if flagged:
        warnings.append(
            "sweep tables contain non-finite values (reported as null): "
            + ", ".join(sorted(flagged))
        )


def _coerce_times(times: Sequence[float] | np.ndarray, frames: int) -> list[float]:
    """Return exactly ``frames`` finite timestamps (0..1 ramp when unavailable)."""
    values = [_finite_float(item) for item in np.asarray(times).reshape(-1)]
    if len(values) >= frames:
        return values[:frames]
    if values:
        while len(values) < frames:
            values.append(values[-1])
        return values
    if frames == 1:
        return [0.0]
    return [float(index) / max(frames - 1, 1) for index in range(frames)]


def _json_safe(value: Any) -> Any:
    """Replace non-finite floats so bundle JSON stays standards-compliant."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, Mapping):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    return value


def _colormap_for(name: str) -> str:
    lowered = str(name).lower()
    for prefix, colormap in _COLORMAP_HINTS.items():
        if lowered.startswith(prefix):
            return colormap
    return "viridis"


# ---------------------------------------------------------------------------
# Manifest loading / gating
# ---------------------------------------------------------------------------
#: A run id is a single directory under ``runs/`` (no separators or traversal).
_RUN_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


def validate_run_id(project_dir: Path | str, run_id: str) -> str:
    """Return ``run_id`` if it is a safe single path component, else raise."""
    text = str(run_id or "").strip()
    if not _RUN_ID_RE.match(text) or ".." in text:
        raise ManifestIncompleteError(
            f"invalid run_id {run_id!r}: expected a single path component matching "
            "^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$ (no '/', '\\' or '..')"
        )
    runs_root = (Path(project_dir) / "runs").resolve()
    candidate = (runs_root / text).resolve()
    if not candidate.is_relative_to(runs_root):  # pragma: no cover - regex blocks it
        raise ManifestIncompleteError(
            f"invalid run_id {run_id!r}: it escapes the project's runs/ directory"
        )
    return text


def _manifest_path(project_dir: Path, run_id: str) -> Path:
    return Path(project_dir) / "runs" / validate_run_id(project_dir, run_id) / "manifest.json"


def _load_manifest(project_dir: Path, run_id: str) -> tuple[RunManifest, Path, dict]:
    run_dir = Path(project_dir) / "runs" / validate_run_id(project_dir, run_id)
    path = run_dir / "manifest.json"
    if not path.is_file():
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: no manifest.json at {path}"
        )
    try:
        payload = read_json(path)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: corrupt manifest.json ({exc})"
        ) from exc
    except OSError as exc:  # pragma: no cover - unreadable file
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: unreadable manifest.json ({exc})"
        ) from exc
    try:
        manifest = RunManifest.model_validate(payload)
    except Exception as exc:  # pydantic ValidationError + anything exotic
        raw_status = payload.get("status") if isinstance(payload, Mapping) else None
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: invalid manifest.json "
            f"(status={raw_status!r}: {exc})"
        ) from exc
    status = manifest.status
    if status not in _VISUALIZABLE_STATUSES:
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: manifest status is {status.value}; "
            "only COMPLETED or PARTIAL runs may be published"
        )
    return manifest, run_dir, payload


def _plan_hashes(run_dir: Path) -> tuple[str, str]:
    """Best-effort ``(spec_hash, mesh_hash)`` from point or run plan files."""
    candidates: list[Path] = [run_dir / "plan.json"]
    points_dir = run_dir / "points"
    if points_dir.is_dir():
        candidates.extend(sorted(points_dir.glob("point_*/plan.json")))
    for plan_path in candidates:
        if not plan_path.is_file():
            continue
        try:
            payload = read_json(plan_path)
        except (json.JSONDecodeError, OSError, ValueError):
            continue
        spec = str(payload.get("spec_hash") or "")
        mesh = str(payload.get("mesh_hash") or "")
        if spec or mesh:
            return spec, mesh
    return "", ""


def _is_sweep_run(
    manifest: RunManifest, run_dir: Path, payload: Mapping[str, Any] | None = None
) -> bool:
    """True only for a real multi-point sweep run.

    Every ordinary single-run manifest also records ``total_points = 1`` and
    ``completed_points = 1``, so those counters cannot be used to classify a
    run.  A sweep is identified by its mode, its published ``points`` table or
    the presence of per-point directories.
    """
    if str(manifest.mode or "").strip().lower() == "sweep":
        return True
    if payload is None:
        payload = {}
        manifest_path = Path(run_dir) / "manifest.json"
        if manifest_path.is_file():
            try:
                payload = read_json(manifest_path)
            except (json.JSONDecodeError, OSError, ValueError):
                payload = {}
    if payload.get("points"):
        return True
    return (Path(run_dir) / "points").is_dir()


def _check_project_hashes(
    project_dir: Path,
    manifest: RunManifest,
    run_dir: Path,
    payload: Mapping[str, Any] | None = None,
) -> list[str]:
    """Reject stale runs whose hashes disagree with the current project record."""
    project_path = Path(project_dir) / "project.json"
    if not project_path.is_file():
        return []
    try:
        project = read_json(project_path)
    except (json.JSONDecodeError, UnicodeDecodeError, ValueError) as exc:
        raise ManifestIncompleteError(
            f"cannot verify run hashes: corrupt project.json ({exc})"
        ) from exc
    expected_spec = str(project.get("spec_hash") or "")
    expected_mesh = str(project.get("mesh_hash") or "")
    manifest_spec = str(manifest.spec_hash or "")
    manifest_mesh = str(manifest.mesh_hash or "")
    # A multi-point sweep records the *approved baseline* identity on its own
    # manifest.  Falling back to ``point_000/plan.json`` would compare the
    # mutated first grid point (e.g. a reversed parameter grid) with the
    # project hashes and reject a perfectly valid sweep as stale.  A *single*
    # run, on the other hand, may legitimately rely on its frozen plan when an
    # older manifest did not record the hashes.
    if _is_sweep_run(manifest, run_dir, payload):
        plan_spec, plan_mesh = "", ""
    else:
        plan_spec, plan_mesh = _plan_hashes(run_dir)
    actual_spec = manifest_spec or plan_spec
    actual_mesh = manifest_mesh or plan_mesh

    warnings: list[str] = []
    for label, expected, actual, recorded in (
        ("spec", expected_spec, actual_spec, "spec_hash"),
        ("mesh", expected_mesh, actual_mesh, "mesh_hash"),
    ):
        if not expected:
            continue
        if not actual:
            raise ManifestIncompleteError(
                f"run {manifest.run_id or run_dir.name!r} cannot be visualized: it "
                f"records no {recorded} and no plan hash could be read, so it cannot "
                "be proven to match the current project (re-run the simulation)"
            )
        if actual != expected:
            raise ManifestIncompleteError(
                f"run {manifest.run_id or run_dir.name!r} cannot be visualized: its "
                f"{label} hash {actual!r} does not match the current project {label} "
                f"hash {expected!r} (stale run)"
            )
    return warnings


# ---------------------------------------------------------------------------
# Field archive discovery
# ---------------------------------------------------------------------------
def _point_field_dirs(run_dir: Path) -> list[Path]:
    points_dir = run_dir / "points"
    if not points_dir.is_dir():
        return []
    return sorted(
        path for path in points_dir.glob("point_*") if path.is_dir()
    )


def _completed_point_dirs(run_dir: Path, manifest: RunManifest) -> list[Path]:
    """Completed sweep points, Pareto winners first, then by ascending index."""
    candidates = _point_field_dirs(run_dir)
    completed: list[Path] = []
    for point_dir in candidates:
        manifest_path = point_dir / "manifest.json"
        if manifest_path.is_file():
            try:
                point_manifest = RunManifest.model_validate(read_json(manifest_path))
            except Exception:
                continue
            if point_manifest.status != RunStatus.COMPLETED:
                continue
        elif not (point_dir / "fields" / "fields_manifest.json").is_file():
            continue
        completed.append(point_dir)
    if not completed:
        return []

    frontier = getattr(manifest, "pareto_frontier", None) or []
    preferred: list[int] = []
    for row in frontier if isinstance(frontier, list) else []:
        if isinstance(row, Mapping):
            try:
                preferred.append(int(row.get("index")))  # type: ignore[arg-type]
            except (TypeError, ValueError):
                continue
    ordered: list[Path] = []
    by_index: dict[int, Path] = {}
    for path in completed:
        try:
            by_index[int(path.name.rsplit("_", 1)[-1])] = path
        except ValueError:
            continue
    for index in preferred:
        if index in by_index and by_index[index] not in ordered:
            ordered.append(by_index[index])
    ordered.extend(path for path in completed if path not in ordered)
    return ordered


def _locate_fields(
    run_dir: Path, manifest: RunManifest
) -> tuple[Path | None, Path | None]:
    """Return ``(fields_dir, point_dir)`` for the run's best available fields."""
    explicit = manifest.fields_dir
    if explicit:
        candidate = Path(explicit)
        if not candidate.is_absolute():
            candidate = run_dir / candidate
        if (candidate / "fields_manifest.json").is_file():
            return candidate, None
    run_level = run_dir / "fields"
    if (run_level / "fields_manifest.json").is_file():
        return run_level, None
    for point_dir in _completed_point_dirs(run_dir, manifest):
        point_fields = point_dir / "fields"
        if (point_fields / "fields_manifest.json").is_file():
            return point_fields, point_dir
    return None, None


# ---------------------------------------------------------------------------
# Mesh geometry: ids, 3D vertices, index buffers, exterior shells
# ---------------------------------------------------------------------------
def mesh_id_for(key: str, kind: str = "", region: str | None = None) -> str:
    """Map a solver mesh key to the viewer's stable layer id.

    ``parent`` -> ``whole_domain``; ``region[Name]`` -> ``submesh_Name``;
    ``interface[Name]`` / ``boundary[Name]`` / ``facet[Name]`` ->
    ``surface_Name``.
    """
    key = str(key or "")
    kind = str(kind or "")
    region = str(region or "")
    if key == "parent" or kind == "parent":
        return "whole_domain"
    for prefix in ("interface[", "boundary[", "facet[", "surface["):
        if key.startswith(prefix) and key.endswith("]"):
            return f"surface_{_safe_token(key[len(prefix) : -1], fallback='surface')}"
    if key.startswith("region[") and key.endswith("]"):
        return f"submesh_{_safe_token(key[len('region[') : -1], fallback='region')}"
    if kind == "surface" and region:
        return f"surface_{_safe_token(region, fallback='surface')}"
    if kind == "region" and region:
        return f"submesh_{_safe_token(region, fallback='region')}"
    return _safe_token(key, fallback="mesh")


def _expand_points(points: Any) -> np.ndarray:
    """Normalize solver coordinates to a contiguous ``(n, 3)`` Float32 array."""
    array = np.asarray(points, dtype=np.float64)
    if array.ndim == 1:
        array = array.reshape(-1, 1)
    if array.ndim != 2:
        raise ValueError(f"points must be 2-D, got shape {array.shape}")
    if array.shape[1] > 3:
        array = array[:, :3]
    elif array.shape[1] < 3:
        padding = np.zeros((array.shape[0], 3 - array.shape[1]), dtype=np.float64)
        array = np.hstack([array, padding])
    return np.ascontiguousarray(array, dtype="<f4")


def _exterior_triangles(cells: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """Boundary triangle shell of a tetrahedral mesh + each triangle's source cell."""
    tetra_faces = np.array(
        [[0, 1, 2], [0, 1, 3], [0, 2, 3], [1, 2, 3]], dtype=np.int64
    )
    cells = np.asarray(cells, dtype=np.int64)
    faces = cells[:, tetra_faces].reshape(-1, 3)
    source_cell = np.repeat(np.arange(cells.shape[0], dtype=np.int64), 4)
    sorted_faces = np.sort(faces, axis=1)
    _, inverse, counts = np.unique(
        sorted_faces, axis=0, return_inverse=True, return_counts=True
    )
    boundary_mask = counts[inverse] == 1
    # Winding is cosmetic: the viewer materials render double-sided.
    boundary_faces = faces[boundary_mask]
    boundary_sources = source_cell[boundary_mask]
    return boundary_faces.astype(np.uint32), boundary_sources.astype(np.int64)


def _primitive_geometry(
    cells: Any, n_vertices: int, cell_type_hint: str = ""
) -> tuple[np.ndarray, np.ndarray, str]:
    """Return ``(flat_indices, source_cell_per_primitive, primitive_kind)``.

    ``source_cell_per_primitive`` holds exactly one original cell index per
    rendered triangle/line/point, so per-cell tags can be mapped to the rendered
    primitives without silently becoming per-vertex attributes.
    """
    array = np.asarray(cells, dtype=np.int64)
    if array.size == 0:
        return np.empty(0, dtype=np.uint32), np.empty(0, dtype=np.int64), "point"
    if array.ndim == 1:
        array = array.reshape(-1, 1)
    hint = str(cell_type_hint or "").lower()
    width = int(array.shape[1])
    n_cells = int(array.shape[0])
    source_all = np.arange(n_cells, dtype=np.int64)

    if width == 3:
        return array.reshape(-1).astype(np.uint32), source_all, "triangle"
    if width == 2:
        return array.reshape(-1).astype(np.uint32), source_all, "line"
    if width == 1:
        return array.reshape(-1).astype(np.uint32), source_all, "point"
    if width == 4 and hint not in {"quad", "quadrilateral", "quadrangle", "quad4"}:
        triangles, sources = _exterior_triangles(array)
        return triangles.reshape(-1).astype(np.uint32), sources, "triangle"
    if width == 4:
        # Two triangles per quadrilateral, same winding as the quad.
        quads = array
        first = quads[:, [0, 1, 2]]
        second = quads[:, [0, 2, 3]]
        triangles = np.stack([first, second], axis=1).reshape(-1, 3)
        sources = np.repeat(source_all, 2)
        return triangles.reshape(-1).astype(np.uint32), sources, "triangle"
    # Hexahedra / wedges / prisms / pyramids: no cheap triangulation here, so
    # render their vertices as a point cloud rather than corrupting the scene.
    return (
        np.arange(n_vertices, dtype=np.uint32),
        np.arange(n_vertices, dtype=np.int64),
        "point",
    )


def _write_mesh_buffers(
    viz_dir: Path,
    mesh_id: str,
    *,
    points: Any,
    cells: Any,
    cell_tags: Any,
    cell_type_hint: str,
    metadata: Mapping[str, Any],
) -> tuple[VizMesh, dict[str, Any]]:
    vertices = _expand_points(points)
    n_vertices = int(vertices.shape[0])
    indices, source_cells, primitive_kind = _primitive_geometry(
        cells, n_vertices, cell_type_hint
    )
    tag_tokens: np.ndarray | None = None
    if cell_tags is not None:
        tags = np.asarray(cell_tags).reshape(-1)
        if tags.size and source_cells.size:
            rendered_cells = int(source_cells.size)
            # Exterior shells (tets in particular) map each rendered primitive to
            # an arbitrary source cell: prefer the indexed mapping whenever the
            # source-cell array can address the tag array, even when the counts
            # happen to be equal.  Only fall back to positional assignment when
            # indexing is impossible.
            if tags.size > int(source_cells.max(initial=-1)):
                tag_tokens = tags[source_cells]
            elif tags.size == rendered_cells:
                tag_tokens = tags
            elif tags.size == n_vertices:
                tag_tokens = tags[source_cells]

    vertices_path = viz_dir / f"vertices_{mesh_id}.bin"
    indices_path = viz_dir / f"indices_{mesh_id}.bin"
    vertices.astype("<f4").tofile(vertices_path)
    indices.astype("<u4").tofile(indices_path)
    tags_path: Path | None = None
    if tag_tokens is not None and tag_tokens.size:
        tags_path = viz_dir / f"tags_{mesh_id}.bin"
        tag_tokens.astype("<u4").tofile(tags_path)

    mesh = VizMesh(
        mesh_id=mesh_id,
        vertices=vertices_path,
        indices=indices_path,
        cell_tags=tags_path,
        n_vertices=n_vertices,
        n_cells=int(indices.size // {"triangle": 3, "line": 2}.get(primitive_kind, 1)),
        cell_type=primitive_kind,
        metadata={
            **dict(metadata),
            "primitive_kind": primitive_kind,
            "n_primitives": int(
                indices.size // {"triangle": 3, "line": 2}.get(primitive_kind, 1)
            ),
            "source_cells": int(np.asarray(cells).shape[0]),
            "dimension": int(np.asarray(points).shape[1])
            if np.asarray(points).ndim == 2
            else 1,
        },
    )
    return mesh, {
        "vertices": vertices,
        "indices": indices,
        "source_cells": source_cells,
        "tags": tag_tokens,
        "primitive_kind": primitive_kind,
    }


# ---------------------------------------------------------------------------
# Fields
# ---------------------------------------------------------------------------
def _field_frames(values: Any, n_vertices: int) -> np.ndarray:
    """Normalize a solver field payload to ``(frames, n_vertices)`` float64."""
    array = np.asarray(values, dtype=np.float64)
    if array.ndim == 1:
        array = array.reshape(1, -1) if array.size == n_vertices else array.reshape(-1, 1)
    if array.ndim != 2:
        array = array.reshape(1, -1)
    if array.shape[1] != n_vertices:
        if array.shape[0] == n_vertices:
            array = array.T
        else:
            # Ragged/partial archive: pad or truncate so the buffer stays valid.
            fixed = np.full((array.shape[0], n_vertices), np.nan, dtype=np.float64)
            width = min(n_vertices, array.shape[1])
            fixed[:, :width] = array[:, :width]
            array = fixed
    return np.ascontiguousarray(array, dtype=np.float64)


def _write_field_buffer(
    viz_dir: Path, mesh_id: str, name: str, frames: np.ndarray
) -> tuple[VizField, np.ndarray]:
    token = _safe_token(name, fallback="field")
    path = viz_dir / f"field_{mesh_id}_{token}.bin"
    contiguous = np.ascontiguousarray(frames, dtype="<f4")
    contiguous.tofile(path)
    finite = contiguous[np.isfinite(contiguous)]
    if finite.size:
        low = float(finite.min())
        high = float(finite.max())
    else:
        low = high = 0.0
    field = VizField(
        name=str(name),
        mesh_id=mesh_id,
        kind="scalar",
        units="",
        value_range=(low, high),
        frames=int(contiguous.shape[0]),
        times=[],
        data=path,
        components=1,
        colormap=_colormap_for(str(name)),
        description=f"{name} on {mesh_id}",
    )
    return field, contiguous


# ---------------------------------------------------------------------------
# Tables / series from sweep + scalar artifacts
# ---------------------------------------------------------------------------
def _flatten_row(row: Mapping[str, Any], prefix: str = "") -> dict[str, Any]:
    flat: dict[str, Any] = {}
    for key, value in row.items():
        if key in {"run_dir", "plan", "manifest"}:
            continue
        if isinstance(value, Mapping):
            nested_prefix = "" if key in {"values", "kpis", "parameters"} else f"{prefix}{key}_"
            flat.update(_flatten_row(value, prefix=nested_prefix))
        elif isinstance(value, list):
            flat[f"{prefix}{key}"] = json.dumps(value) if value else ""
        else:
            flat[f"{prefix}{key}"] = value
    return flat


def _ordered_columns(rows: Iterable[Mapping[str, Any]]) -> list[str]:
    seen: list[str] = []
    discovered: set[str] = set()
    for row in rows:
        for key in row:
            if key not in discovered:
                discovered.add(key)
                seen.append(key)
    leading = [name for name in _TABLE_ORDER if name in discovered]
    return leading + [name for name in seen if name not in leading]


def _table(name: str, rows: Sequence[Mapping[str, Any]]) -> VizTable:
    columns = _ordered_columns(rows)
    return VizTable(
        name=name,
        columns=columns,
        rows=[[row.get(column) for column in columns] for row in rows],
    )


def _sweep_tables(
    rows: Sequence[Mapping[str, Any]],
    sensitivities: Mapping[str, Any] | None,
    frontier: Sequence[Mapping[str, Any]] | None,
    ranking: Mapping[str, Any] | None = None,
) -> list[VizTable]:
    tables: list[VizTable] = []
    if rows:
        tables.append(_table("sweep_table", [_flatten_row(row) for row in rows]))
    sensitivity_rows: list[dict[str, Any]] = []
    for kpi, per_parameter in (sensitivities or {}).items():
        if not isinstance(per_parameter, Mapping):
            continue
        for parameter, entry in per_parameter.items():
            row: dict[str, Any] = {"kpi": kpi, "parameter": parameter}
            if isinstance(entry, Mapping):
                row.update(_flatten_row(entry))
            else:
                row["derivative"] = entry
            sensitivity_rows.append(row)
    if sensitivity_rows:
        tables.append(_table("sensitivities", sensitivity_rows))
    if frontier:
        tables.append(
            _table(
                "pareto_frontier",
                [_flatten_row(row) for row in frontier if isinstance(row, Mapping)],
            )
        )
    ranking_rows: list[dict[str, Any]] = []
    for kpi, entries in (ranking or {}).items():
        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, Mapping):
                ranking_rows.append({"kpi": kpi, **_flatten_row(entry)})
    if ranking_rows:
        tables.append(_table("sensitivity_ranking", ranking_rows))
    return tables


def _observable_units(project_dir: Path) -> dict[str, str]:
    """Declared units of the project's observables (``""`` when unknown)."""
    spec = _project_record(project_dir).get("spec")
    if not isinstance(spec, Mapping):
        return {}
    units: dict[str, str] = {}
    for entry in spec.get("observables") or []:
        if isinstance(entry, Mapping) and entry.get("name"):
            units[str(entry["name"])] = str(entry.get("unit") or "")
    return units


def _transient_series(manifest: Any, project_dir: Path) -> list[VizSeries]:
    """Per-frame scalar observables -> 1-D time series for a transient run.

    The solver records the observable history in ``manifest.diagnostics``
    (``observables`` + ``observable_times``).  Without this a *single* transient
    run has fields but no signal curves at all, so the viewer's chart panel and
    the exported report would show "no scalar observables recorded" - the one
    plot a sensor demo must have.  A steady run stores a single frame, which is
    not a curve, so nothing is emitted for it.
    """
    diagnostics = getattr(manifest, "diagnostics", None)
    if not isinstance(diagnostics, Mapping):
        return []
    history = diagnostics.get("observables") or []
    times = diagnostics.get("observable_times") or []
    if not isinstance(history, Sequence) or not isinstance(times, Sequence):
        return []
    count = min(len(history), len(times))
    if count < 2:
        return []
    names: list[str] = []
    for record in history[:count]:
        if isinstance(record, Mapping):
            for name in record:
                if str(name) not in names:
                    names.append(str(name))
    if not names:
        return []
    units = _observable_units(project_dir)
    x_values = [_optional_float(times[index]) for index in range(count)]
    series: list[VizSeries] = []
    for name in names:
        pairs: list[tuple[float, float]] = []
        for index in range(count):
            record = history[index]
            if not isinstance(record, Mapping):
                continue
            x_value = x_values[index]
            y_value = _optional_float(record.get(name))
            if x_value is None or y_value is None:
                continue
            pairs.append((x_value, y_value))
        if len(pairs) < 2:
            continue
        series.append(
            VizSeries(
                name=name,
                x=[pair[0] for pair in pairs],
                y=[pair[1] for pair in pairs],
                x_label="t [s]",
                y_label=name,
                units=units.get(name, ""),
            )
        )
    return series


def _sweep_series(rows: Sequence[Mapping[str, Any]]) -> list[VizSeries]:
    completed = [
        row
        for row in rows
        if str(row.get("status", "")).upper() == RunStatus.COMPLETED.value
    ]
    if not completed:
        return []
    parameters: list[str] = []
    kpis: list[str] = []
    for row in completed:
        values = row.get("values") if isinstance(row.get("values"), Mapping) else {}
        for name in values:
            if name not in parameters:
                parameters.append(name)
        for name in row.get("kpis") or {}:
            if name not in kpis:
                kpis.append(name)
    series: list[VizSeries] = []
    for kpi in kpis:
        pairs: list[tuple[float, float]] = []
        for row in completed:
            values = row.get("values")
            kpi_values = row.get("kpis")
            if not isinstance(values, Mapping) or not isinstance(kpi_values, Mapping):
                continue
            for parameter in parameters[:1]:
                if parameter not in values or kpi not in kpi_values:
                    continue
                x_value = _optional_float(values[parameter])
                y_value = _optional_float(kpi_values[kpi])
                if x_value is not None and y_value is not None:
                    pairs.append((x_value, y_value))
        if len(pairs) >= 2:
            pairs.sort(key=lambda pair: pair[0])
            series.append(
                VizSeries(
                    name=f"{kpi} vs {parameters[0]}",
                    x=[pair[0] for pair in pairs],
                    y=[pair[1] for pair in pairs],
                    x_label=parameters[0],
                    y_label=kpi,
                    units="",
                )
            )
    # One "run order" curve per KPI keeps the summary plot meaningful even for
    # multi-parameter LHS sweeps.
    for kpi in kpis:
        values = [
            number
            for row in completed
            if isinstance(row.get("kpis"), Mapping)
            for number in [_optional_float(row["kpis"].get(kpi))]
            if number is not None
        ]
        if len(values) >= 2:
            series.append(
                VizSeries(
                    name=f"{kpi} along sweep",
                    x=[float(index) for index in range(len(values))],
                    y=values,
                    x_label="sweep point",
                    y_label=kpi,
                )
            )
    return series


def _write_sweep_csv(viz_dir: Path, table: VizTable) -> Path:
    path = viz_dir / "sweep_table.csv"
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(table.columns)
        for row in table.rows:
            writer.writerow(["" if value is None else value for value in row])
    return path


def _write_observables_csv(viz_dir: Path, series: Sequence[VizSeries]) -> Path | None:
    """Export the scalar observable time series as a flat CSV download."""
    if not series:
        return None
    path = viz_dir / "observables.csv"
    length = max(len(item.y) for item in series)
    with path.open("w", encoding="utf-8", newline="") as handle:
        writer = csv.writer(handle)
        writer.writerow(["time"] + [item.name for item in series])
        for index in range(length):
            row: list[Any] = [series[0].x[index] if index < len(series[0].x) else index]
            for item in series:
                row.append(item.y[index] if index < len(item.y) else "")
            writer.writerow(row)
    return path


# ---------------------------------------------------------------------------
# Project context: downloads, equations, tags
# ---------------------------------------------------------------------------
def _project_record(project_dir: Path) -> dict[str, Any]:
    path = Path(project_dir) / "project.json"
    if not path.is_file():
        return {}
    try:
        return read_json(path)
    except (json.JSONDecodeError, OSError, ValueError):
        return {}


def _relative(project_dir: Path, value: Any) -> str | None:
    if value in (None, ""):
        return None
    path = Path(str(value))
    if path.is_absolute():
        try:
            return path.resolve().relative_to(Path(project_dir).resolve()).as_posix()
        except ValueError:
            return path.as_posix()
    return path.as_posix()


def _downloads(
    project_dir: Path,
    project: Mapping[str, Any],
    tables: Sequence[VizTable],
    extra_csv: str | None = None,
) -> list[dict]:
    downloads: list[dict] = []
    geometry = project.get("geometry") if isinstance(project.get("geometry"), Mapping) else {}
    for key, label, kind in (
        ("model_sc", "SolidCraft model", "sc"),
        ("model_step", "STEP model", "step"),
    ):
        relative = _relative(project_dir, geometry.get(key))
        if relative and (Path(project_dir) / relative).is_file():
            downloads.append({"label": label, "path": relative, "kind": kind})
    if any(table.name == "sweep_table" for table in tables):
        downloads.append(
            {"label": "Sweep table", "path": f"{VIZ_DIRNAME}/sweep_table.csv", "kind": "csv"}
        )
    if extra_csv is not None:
        downloads.append(
            {"label": "Observables", "path": extra_csv, "kind": "csv"}
        )
    return downloads


def _equations(
    project: Mapping[str, Any],
    payload: Mapping[str, Any],
    warnings: list[str],
) -> dict[str, Any]:
    symbolic = project.get("symbolic") if isinstance(project.get("symbolic"), Mapping) else {}
    equations = symbolic.get("equations") if isinstance(symbolic.get("equations"), Mapping) else {}
    dimensionless = (
        symbolic.get("dimensionless_numbers")
        if isinstance(symbolic.get("dimensionless_numbers"), Mapping)
        else {}
    )
    timescales = (
        symbolic.get("timescales") if isinstance(symbolic.get("timescales"), Mapping) else {}
    )
    # Manifests may carry solver-side equations (e.g. weak-form annotations).
    manifest_equations = payload.get("equations")
    if isinstance(manifest_equations, Mapping) and manifest_equations:
        equations = {**equations, **manifest_equations}
    def _finite_entries(
        source: Mapping[str, Any], label: str
    ) -> dict[str, float]:
        clean: dict[str, float] = {}
        dropped: list[str] = []
        for key, value in source.items():
            number = _optional_float(value)
            if number is None:
                dropped.append(str(key))
            else:
                clean[str(key)] = number
        if dropped:
            warnings.append(
                f"{label} contains non-finite values (omitted): "
                + ", ".join(sorted(dropped))
            )
        return clean

    return {
        "latex": {str(key): str(value) for key, value in equations.items()},
        "dimensionless_numbers": _finite_entries(
            dimensionless, "dimensionless_numbers"
        ),
        "timescales": _finite_entries(timescales, "timescales"),
        "active_simplifications": list(symbolic.get("physics_reductions") or []),
    }


def _hashes(project: Mapping[str, Any], manifest: RunManifest) -> dict[str, str]:
    return {
        "spec_hash": str(manifest.spec_hash or project.get("spec_hash") or ""),
        "weak_form_hash": str(manifest.weak_form_hash or project.get("weak_form_hash") or ""),
        "geometry_hash": str(manifest.geometry_hash or project.get("geometry_hash") or ""),
        "mesh_hash": str(manifest.mesh_hash or project.get("mesh_hash") or ""),
    }


# ---------------------------------------------------------------------------
# Static snapshots
# ---------------------------------------------------------------------------
def _mesh_polydata(points: np.ndarray, indices: np.ndarray, kind: str):
    """Build a PyVista ``PolyData`` for a triangle/line/point buffer."""
    import pyvista as pv

    vertices = np.ascontiguousarray(points, dtype=np.float64)
    if kind == "triangle" and indices.size >= 3:
        faces = indices.reshape(-1, 3).astype(np.int64)
        prefix = np.full((faces.shape[0], 1), 3, dtype=np.int64)
        polydata = pv.PolyData(vertices, np.hstack([prefix, faces]).reshape(-1))
    elif kind == "line" and indices.size >= 2:
        lines = indices.reshape(-1, 2).astype(np.int64)
        prefix = np.full((lines.shape[0], 1), 2, dtype=np.int64)
        polydata = pv.PolyData(vertices, lines=np.hstack([prefix, lines]).reshape(-1))
    else:
        polydata = pv.PolyData(vertices)
    return polydata


def _render_field_snapshot(
    png_path: Path,
    *,
    mesh_data: Mapping[str, Any],
    field_values: np.ndarray,
    field_name: str,
    units: str,
    run_id: str,
) -> Path:
    """Render a static field snapshot via PyVista (Matplotlib fallback).

    The snapshot always shows the *final* frame: for a transient run frame 0 is
    the (usually flat) initial condition, so publishing it would hand the user a
    picture of nothing.  A steady run has exactly one frame either way.
    """
    vertices = np.asarray(mesh_data["vertices"], dtype=np.float64)
    indices = np.asarray(mesh_data["indices"], dtype=np.int64)
    kind = str(mesh_data.get("primitive_kind", "triangle"))
    frames = np.asarray(field_values, dtype=np.float64)
    values = frames[-1] if frames.ndim > 1 else frames
    title = f"{run_id} · {field_name}" + (f" [{units}]" if units else "")
    try:
        import pyvista as pv

        pv.OFF_SCREEN = True
        plotter = pv.Plotter(off_screen=True, window_size=(960, 640))
        try:
            plotter.set_background("#0b1220")
            polydata = _mesh_polydata(vertices, indices, kind)
            polydata.point_data[field_name] = values
            plotter.add_text(
                title,
                position="upper_left",
                font_size=10,
                color="#e2e8f0",
                shadow=True,
            )
            plotter.add_mesh(
                polydata,
                scalars=field_name,
                cmap=_colormap_for(field_name),
                show_edges=kind == "triangle",
                edge_color="#1e293b",
                line_width=2 if kind == "line" else 1,
                point_size=14 if kind == "point" else 8,
                render_points_as_spheres=kind == "point",
                scalar_bar_args={
                    "title": "",
                    "color": "#e2e8f0",
                    "vertical": False,
                    "position_x": 0.14,
                    "position_y": 0.04,
                    "width": 0.72,
                    "height": 0.06,
                    "n_labels": 5,
                    "label_font_size": 10,
                },
                smooth_shading=kind == "triangle",
                lighting=True,
                ambient=0.35,
                diffuse=0.8,
            )
            dimension = int(dict(mesh_data.get("metadata") or {}).get("dimension") or 0)
            if kind == "line" or dimension == 2:
                plotter.view_xy()
            elif kind == "triangle":
                plotter.view_isometric()
            plotter.camera.zoom(1.05)
            png_path.parent.mkdir(parents=True, exist_ok=True)
            plotter.screenshot(str(png_path))
        finally:
            plotter.close()
        if png_path.is_file() and png_path.stat().st_size > 512:
            return png_path
    except Exception:  # pragma: no cover - headless GL is optional
        pass
    return _render_field_snapshot_matplotlib(
        png_path,
        vertices=vertices,
        indices=indices,
        kind=kind,
        values=values,
        title=title,
    )


def _render_field_snapshot_matplotlib(
    png_path: Path,
    *,
    vertices: np.ndarray,
    indices: np.ndarray,
    kind: str,
    values: np.ndarray,
    title: str,
) -> Path:
    """Portable Matplotlib fallback for the field snapshot."""
    import matplotlib

    matplotlib.use("Agg", force=False)
    import matplotlib.pyplot as plt
    from matplotlib.collections import LineCollection
    from matplotlib.tri import Triangulation

    png_path.parent.mkdir(parents=True, exist_ok=True)
    figure = plt.figure(figsize=(8.0, 5.2), dpi=140)
    try:
        figure.patch.set_facecolor("#0b1220")
        axis = figure.add_subplot(111)
        axis.set_facecolor("#0b1220")
        dims = vertices.shape[1]
        low = float(np.nanmin(values)) if np.isfinite(values).any() else 0.0
        high = float(np.nanmax(values)) if np.isfinite(values).any() else 1.0
        if kind == "triangle" and indices.size >= 3:
            triangles = indices.reshape(-1, 3)
            triangulation = Triangulation(vertices[:, 0], vertices[:, 1], triangles)
            image = axis.tripcolor(
                triangulation, values, shading="gouraud", cmap=_colormap_for(title)
            )
            axis.triplot(triangulation, color="#334155", linewidth=0.4)
            figure.colorbar(image, ax=axis, shrink=0.8, pad=0.02).set_label(title)
        elif kind == "line" and indices.size >= 2:
            segments = vertices[indices.reshape(-1, 2)]
            collection = LineCollection(
                segments, cmap=_colormap_for(title), linewidths=3.0
            )
            collection.set_array(
                np.mean(values[indices.reshape(-1, 2)], axis=1)
            )
            axis.add_collection(collection)
            axis.autoscale_view()
            figure.colorbar(collection, ax=axis, shrink=0.8, pad=0.02).set_label(title)
        else:
            scatter = axis.scatter(
                vertices[:, 0],
                vertices[:, 1],
                c=values,
                cmap=_colormap_for(title),
                s=28,
            )
            figure.colorbar(scatter, ax=axis, shrink=0.8, pad=0.02).set_label(title)
        axis.set_title(title, color="#e2e8f0", fontsize=11)
        axis.set_xlabel("x [m]", color="#cbd5f5")
        axis.set_ylabel("y [m]" if dims > 1 else "", color="#cbd5f5")
        axis.tick_params(colors="#94a3b8", labelsize=8)
        for spine in axis.spines.values():
            spine.set_color("#334155")
        axis.set_aspect("equal" if kind != "line" else "auto")
        figure.tight_layout()
        figure.savefig(png_path, facecolor=figure.get_facecolor())
    finally:
        plt.close(figure)
    return png_path


def _readable_series(
    series: Sequence[VizSeries], *, decades: float = 3.0
) -> list[VizSeries]:
    """Drop series that would be invisible next to the first one.

    The preview panel is a single linear axis, so a nanoampere current drawn
    next to a mol/m^3 concentration is just a flat line.  Keep the first series
    as the reference magnitude and only add the ones within ``decades`` orders
    of magnitude of it - the interactive viewer still has every series.
    """
    chosen: list[VizSeries] = []
    reference: float | None = None
    for item in series:
        peak = max(
            (abs(float(value)) for value in item.y if math.isfinite(float(value))),
            default=0.0,
        )
        if not chosen:
            chosen.append(item)
            reference = peak if peak > 0.0 else None
            continue
        if reference is None:
            chosen.append(item)
            continue
        if peak == 0.0:
            chosen.append(item)
            continue
        ratio = peak / reference
        if ratio > 10.0**decades or ratio < 10.0 ** (-decades):
            continue
        chosen.append(item)
    return chosen


def _render_curves_snapshot(
    png_path: Path,
    *,
    bundle: VizBundle,
    sweep_rows: Sequence[Mapping[str, Any]],
    objectives: Sequence[str],
    run_id: str,
) -> Path:
    """Render observable curves / sweep curves / KPI bars as one PNG."""
    import matplotlib

    matplotlib.use("Agg", force=False)
    import matplotlib.pyplot as plt

    png_path.parent.mkdir(parents=True, exist_ok=True)
    figure, axes = plt.subplots(2, 2, figsize=(11.0, 6.4), dpi=140)
    try:
        figure.patch.set_facecolor("#0b1220")
        for axis in axes.reshape(-1):
            axis.set_facecolor("#0f172a")
            axis.tick_params(colors="#94a3b8", labelsize=8)
            for spine in axis.spines.values():
                spine.set_color("#334155")
            axis.grid(color="#1e293b", linewidth=0.7)
            axis.set_axisbelow(True)

        palette = ["#38bdf8", "#a78bfa", "#f472b6", "#facc15", "#34d399", "#fb7185"]
        # 1. Transient observables (signal curves).
        signal_axis = axes[0, 0]
        plotted = 0
        scalar_series = [
            series
            for series in bundle.series
            if " vs " not in series.name and " along sweep" not in series.name
        ]
        plotted_series = _readable_series(scalar_series or list(bundle.series))
        for color, series in zip(palette, plotted_series):
            if len(series.x) < 2:
                continue
            label = series.name.split(" vs ")[0]
            signal_axis.plot(
                series.x,
                series.y,
                color=color,
                linewidth=1.6,
                marker="o" if len(series.x) < 12 else None,
                markersize=3.0,
                label=label,
            )
            plotted += 1
            if plotted >= 4:
                break
        signal_axis.set_title("Observables", color="#e2e8f0", fontsize=10)
        signal_axis.set_xlabel(
            (plotted_series[0].x_label if plotted_series else "") or "time / sample",
            color="#cbd5f5",
            fontsize=8,
        )
        if plotted:
            legend = signal_axis.legend(fontsize=7, facecolor="#0f172a", edgecolor="#334155")
            for text in legend.get_texts():
                text.set_color("#cbd5f5")
        else:
            signal_axis.text(
                0.5,
                0.5,
                "no scalar observables recorded",
                ha="center",
                va="center",
                color="#94a3b8",
                fontsize=9,
                transform=signal_axis.transAxes,
            )

        # 2. KPI distribution bars (or sweep KPI curve).
        kpi_axis = axes[0, 1]
        kpis = bundle.diagnostics.get("kpis") or {}
        finite_kpis = {
            str(name): float(value)
            for name, value in kpis.items()
            if isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        }
        if finite_kpis:
            names = list(finite_kpis)[:8]
            kpi_axis.bar(
                range(len(names)),
                [finite_kpis[name] for name in names],
                color="#38bdf8",
                width=0.6,
            )
            kpi_axis.set_xticks(range(len(names)))
            kpi_axis.set_xticklabels(names, rotation=25, ha="right", fontsize=7)
            kpi_axis.set_title("Key performance indicators", color="#e2e8f0", fontsize=10)
        else:
            kpi_axis.text(
                0.5,
                0.5,
                "no KPIs recorded",
                ha="center",
                va="center",
                color="#94a3b8",
                fontsize=9,
                transform=kpi_axis.transAxes,
            )

        # 3. Sweep KPI vs first swept parameter, Pareto points highlighted.
        sweep_axis = axes[1, 0]
        completed = [
            row
            for row in sweep_rows
            if str(row.get("status", "")).upper() == RunStatus.COMPLETED.value
        ]
        parameters = sorted(
            {
                name
                for row in completed
                if isinstance(row.get("values"), Mapping)
                for name in row["values"]
            }
        )
        kpi_names = sorted(
            {
                name
                for row in completed
                if isinstance(row.get("kpis"), Mapping)
                for name in row["kpis"]
            }
        )
        if completed and parameters and kpi_names:
            parameter = parameters[0]
            kpi = kpi_names[0]
            frontier_indices = {
                int(row.get("index", -1))
                for row in bundle.diagnostics.get("sweep", {}).get("pareto_frontier", [])
                if isinstance(row, Mapping) and str(row.get("index", "")).lstrip("-").isdigit()
            }
            plottable = [
                row
                for row in completed
                if _optional_float(row["values"].get(parameter)) is not None
                and _optional_float(row["kpis"].get(kpi)) is not None
            ]
            xs = [float(row["values"][parameter]) for row in plottable]
            ys = [float(row["kpis"][kpi]) for row in plottable]
            colors = [
                "#f472b6" if int(row.get("index", -1)) in frontier_indices else "#38bdf8"
                for row in plottable
            ]
            sweep_axis.scatter(xs, ys, c=colors, s=36, edgecolors="#0b1220")
            sweep_axis.set_title(
                f"Sweep: {kpi} vs {parameter}", color="#e2e8f0", fontsize=10
            )
            sweep_axis.set_xlabel(parameter, color="#cbd5f5", fontsize=8)
            sweep_axis.set_ylabel(kpi, color="#cbd5f5", fontsize=8)
        else:
            field_curves = 0
            for color, field in zip(palette, bundle.fields):
                if field.data is None or not Path(field.data).is_file():
                    continue
                try:
                    values = np.fromfile(
                        Path(field.data), dtype="<f4"
                    ).reshape(field.frames, -1)
                except (OSError, ValueError):
                    continue
                if field.frames < 2:
                    continue
                sweep_axis.plot(
                    np.arange(field.frames),
                    np.nanmax(values, axis=1),
                    color=color,
                    linewidth=1.5,
                    marker="o",
                    markersize=3.0,
                    label=f"{field.name} max",
                )
                field_curves += 1
                if field_curves >= 3:
                    break
            if field_curves:
                sweep_axis.set_title(
                    "Field maxima over frames", color="#e2e8f0", fontsize=10
                )
                sweep_axis.set_xlabel("frame", color="#cbd5f5", fontsize=8)
                legend = sweep_axis.legend(
                    fontsize=7, facecolor="#0f172a", edgecolor="#334155"
                )
                for text in legend.get_texts():
                    text.set_color("#cbd5f5")
            else:
                sweep_axis.text(
                    0.5,
                    0.5,
                    "no sweep samples",
                    ha="center",
                    va="center",
                    color="#94a3b8",
                    fontsize=9,
                    transform=sweep_axis.transAxes,
                )

        # 4. Pareto frontier (or conservation diagnostics).
        pareto_axis = axes[1, 1]
        frontier = bundle.diagnostics.get("sweep", {}).get("pareto_frontier", [])
        objective_names = [
            str(item).split(":", 1)[-1] for item in objectives if str(item)
        ]
        frontier_rows = [
            row
            for row in frontier
            if isinstance(row, Mapping)
            and isinstance(row.get("kpis"), Mapping)
            and objective_names[0] in row["kpis"]
            and objective_names[1] in row["kpis"]
        ] if len(objective_names) >= 2 else []
        if frontier_rows:
            xs = [float(row["kpis"][objective_names[0]]) for row in frontier_rows]
            ys = [float(row["kpis"][objective_names[1]]) for row in frontier_rows]
            order = np.argsort(np.asarray(xs, dtype=float))
            pareto_axis.plot(
                np.asarray(xs, dtype=float)[order],
                np.asarray(ys, dtype=float)[order],
                color="#f472b6",
                linewidth=1.4,
                linestyle="--",
            )
            pareto_axis.scatter(xs, ys, color="#f472b6", s=40, edgecolors="#0b1220")
            pareto_axis.set_title("Pareto frontier", color="#e2e8f0", fontsize=10)
            pareto_axis.set_xlabel(objective_names[0], color="#cbd5f5", fontsize=8)
            pareto_axis.set_ylabel(objective_names[1], color="#cbd5f5", fontsize=8)
        else:
            conservation = {
                name: value
                for name, value in (bundle.diagnostics.get("conservation_errors") or {}).items()
                if isinstance(value, (int, float))
                and not isinstance(value, bool)
                and math.isfinite(float(value))
            }
            if conservation:
                labels = list(conservation)[:6]
                values = [abs(float(conservation[name])) for name in labels]
                pareto_axis.barh(
                    range(len(labels)), values, color="#facc15", height=0.55
                )
                pareto_axis.set_yticks(range(len(labels)))
                pareto_axis.set_yticklabels(labels, fontsize=7)
                pareto_axis.set_xscale("symlog", linthresh=1e-12)
                pareto_axis.set_title(
                    "Conservation residuals |error|", color="#e2e8f0", fontsize=10
                )
            else:
                pareto_axis.text(
                    0.5,
                    0.5,
                    "no Pareto objectives",
                    ha="center",
                    va="center",
                    color="#94a3b8",
                    fontsize=9,
                    transform=pareto_axis.transAxes,
                )

        figure.suptitle(
            f"PhySim · {run_id}",
            color="#e2e8f0",
            fontsize=12,
            x=0.02,
            ha="left",
        )
        figure.tight_layout(rect=(0, 0, 1, 0.95))
        figure.savefig(png_path, facecolor=figure.get_facecolor())
    finally:
        plt.close(figure)
    return png_path


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
def build_viz_bundle(
    project_dir: Path | str, run_id: str
) -> tuple[VizBundle, list[Path]]:
    """Build ``viz/viz_bundle.json`` + binary buffers + PNG snapshots for a run.

    Raises :class:`ManifestIncompleteError` for a missing, corrupt, unfinished,
    failed or stale run.  Returns the bundle and the rendered PNG paths.
    """
    project_dir = Path(project_dir)
    manifest, run_dir, manifest_payload = _load_manifest(project_dir, run_id)
    hash_warnings = _check_project_hashes(
        project_dir, manifest, run_dir, manifest_payload
    )

    fields_dir, point_dir = _locate_fields(run_dir, manifest)
    if fields_dir is None:
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: no field archives found "
            f"(looked in {run_dir / 'fields'} and {run_dir / 'points'}); "
            "re-run with write_fields enabled"
        )
    try:
        fields_manifest = read_json(fields_dir / "fields_manifest.json")
    except (json.JSONDecodeError, OSError, ValueError) as exc:
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: corrupt fields_manifest.json ({exc})"
        ) from exc

    viz_dir = project_dir / VIZ_DIRNAME
    viz_dir.mkdir(parents=True, exist_ok=True)

    # Sweep-level artifacts (present on both the manifest extra fields and
    # metrics.json; metrics.json wins because it is the richer record).
    metrics: dict[str, Any] = {}
    if (run_dir / "metrics.json").is_file():
        try:
            metrics = read_json(run_dir / "metrics.json")
        except (json.JSONDecodeError, OSError, ValueError):
            metrics = {}
    sweep_rows = list(
        metrics.get("sweep_table") or getattr(manifest, "sweep_table", None) or []
    )
    sensitivities = (
        metrics.get("sensitivities")
        or getattr(manifest, "sensitivities", None)
        or {}
    )
    frontier = list(
        metrics.get("pareto_frontier")
        or getattr(manifest, "pareto_frontier", None)
        or []
    )
    ranking = (
        metrics.get("sensitivity_ranking")
        or getattr(manifest, "sensitivity_ranking", None)
        or {}
    )
    objectives = list(
        metrics.get("pareto_objectives")
        or getattr(manifest, "pareto_objectives", None)
        or []
    )
    nonfinite_warnings: list[str] = []
    tables = _sweep_tables(sweep_rows, sensitivities, frontier, ranking)
    _sanitize_tables(tables, nonfinite_warnings)
    if tables:
        _write_sweep_csv(viz_dir, tables[0])

    bundle = VizBundle(
        project_id=manifest.project_id or project_dir.name,
        run_id=run_id,
        status=manifest.status,
        created_at=utcnow(),
    )

    mesh_payloads: dict[str, dict[str, Any]] = {}
    archive_warnings: list[str] = []
    frame_count = 1
    times: list[float] = []
    for entry in fields_manifest.get("meshes") or []:
        if not isinstance(entry, Mapping):
            continue
        key = str(entry.get("mesh_key") or "")
        if not key:
            continue
        mesh_id = mesh_id_for(
            key, str(entry.get("kind") or ""), entry.get("region")
        )
        npz_relative = entry.get("npz")
        if not npz_relative:
            continue
        npz_path = Path(npz_relative)
        if not npz_path.is_absolute():
            # ``fields_manifest.json`` paths are relative to the run directory
            # that wrote them: the point directory for a sweep point, else the
            # run directory itself (``fields_dir.parent`` covers both).
            npz_path = fields_dir.parent / npz_path
        if not npz_path.is_file():
            archive_warnings.append(
                f"field archive for mesh {key!r} is missing: {npz_path.name}"
            )
            continue
        try:
            with np.load(npz_path, allow_pickle=False) as archive:
                points = np.array(archive["points"])
                cells = np.array(archive["cells"])
                cell_tags = (
                    np.array(archive["cell_tags"]) if "cell_tags" in archive.files else None
                )
                mesh_times = (
                    np.array(archive["times"]) if "times" in archive.files else np.array([])
                )
                values_by_field = {
                    name[len("values__") :]: np.array(archive[name])
                    for name in archive.files
                    if name.startswith("values__")
                }
        except Exception as exc:
            raise ManifestIncompleteError(
                f"run {run_id!r} cannot be visualized: unreadable field archive "
                f"{npz_path} ({exc})"
            ) from exc
        if not times:
            declared_times = fields_manifest.get("times") or []
            if declared_times:
                times = _coerce_times(declared_times, max(len(declared_times), 1))
            else:
                times = _coerce_times(mesh_times, max(len(mesh_times), 1))
        metadata = {
            "source_key": key,
            "kind": str(entry.get("kind") or ""),
            "region": entry.get("region"),
            "domains": list(entry.get("domains") or []),
            "dimension": int(entry.get("dimension") or 0),
            "units": {
                str(item.get("name")): str(item.get("units") or "")
                for item in entry.get("fields") or []
                if isinstance(item, Mapping)
            },
        }
        mesh, mesh_data = _write_mesh_buffers(
            viz_dir,
            mesh_id,
            points=points,
            cells=cells,
            cell_tags=cell_tags,
            cell_type_hint=str(entry.get("cell_type") or ""),
            metadata=metadata,
        )
        bundle.meshes[mesh_id] = mesh
        mesh_payloads[mesh_id] = {**mesh_data, "metadata": metadata}

        # Hidden aliases keep the raw solver keys resolvable for older callers.
        if key != mesh_id:
            alias = VizMesh(
                mesh_id=key,
                vertices=mesh.vertices,
                indices=mesh.indices,
                cell_tags=mesh.cell_tags,
                n_vertices=mesh.n_vertices,
                n_cells=mesh.n_cells,
                cell_type=mesh.cell_type,
                metadata={
                    "alias_of": mesh_id,
                    "hidden": True,
                    "source_key": key,
                },
            )
            bundle.meshes[key] = alias

        for field_name, raw_values in values_by_field.items():
            frames = _field_frames(raw_values, mesh.n_vertices)
            field, _ = _write_field_buffer(viz_dir, mesh_id, field_name, frames)
            field.units = str(metadata["units"].get(field_name, ""))
            field.frames = int(frames.shape[0])
            field.times = _coerce_times(times, field.frames)
            field.description = (
                f"{field_name} on {mesh_id} ({mesh.cell_type}, {mesh.n_vertices} vertices)"
            )
            bundle.fields.append(field)
            frame_count = max(frame_count, field.frames)
    if not bundle.meshes:
        raise ManifestIncompleteError(
            f"run {run_id!r} cannot be visualized: field archives contained no meshes"
        )

    # Scalar observables -> 1-D series.
    scalar_fields = fields_manifest.get("scalar_fields") or {}
    scalar_series: list[VizSeries] = []
    scalar_archives: dict[Path, tuple[np.ndarray, dict[str, np.ndarray]]] = {}
    for name, entry in scalar_fields.items():
        if not isinstance(entry, Mapping):
            continue
        npz_relative = entry.get("npz")
        if not npz_relative:
            continue
        npz_path = Path(npz_relative)
        if not npz_path.is_absolute():
            npz_path = fields_dir.parent / npz_path
        if not npz_path.is_file():
            continue
        if npz_path not in scalar_archives:
            try:
                with np.load(npz_path, allow_pickle=False) as archive:
                    scalar_times = (
                        np.array(archive["times"])
                        if "times" in archive.files
                        else np.array([])
                    )
                    payload_values = {
                        candidate[len("values__") :]: np.array(candidate_values, dtype=float).reshape(-1)
                        for candidate, candidate_values in (
                            (key, archive[key])
                            for key in archive.files
                            if key.startswith("values__")
                        )
                    }
            except Exception:
                scalar_archives[npz_path] = (np.array([]), {})
                continue
            scalar_archives[npz_path] = (scalar_times, payload_values)
        scalar_times, payload_values = scalar_archives[npz_path]
        if name not in payload_values:
            continue
        values = payload_values[name]
        x_values = _coerce_times(scalar_times, len(values))
        if len(x_values) != len(values):
            x_values = [float(index) for index in range(len(values))]
        pairs = [
            (float(x_value), float(y_value))
            for x_value, y_value in zip(x_values, values)
            if math.isfinite(float(x_value)) and math.isfinite(float(y_value))
        ]
        if len(pairs) != len(values):
            nonfinite_warnings.append(
                f"observable {name} contains non-finite samples (omitted)"
            )
        if pairs:
            scalar_series.append(
                VizSeries(
                    name=str(name),
                    x=[pair[0] for pair in pairs],
                    y=[pair[1] for pair in pairs],
                    x_label="t [s]" if scalar_times.size else "frame",
                    y_label=str(name),
                    units=str(entry.get("units") or ""),
                )
            )
    transient_series = _transient_series(manifest, project_dir)
    bundle.series.extend(scalar_series)
    bundle.series.extend(transient_series)
    bundle.series.extend(_sweep_series(sweep_rows))
    observables_csv = _write_observables_csv(
        viz_dir, [*scalar_series, *transient_series]
    )

    bundle.tables.extend(tables)
    project = _project_record(project_dir)
    bundle.equations = _equations(project, manifest_payload, nonfinite_warnings)
    bundle.hashes = _hashes(project, manifest)
    downloads = _downloads(
        project_dir,
        project,
        tables,
        extra_csv=(
            observables_csv.relative_to(project_dir).as_posix()
            if observables_csv is not None
            else None
        ),
    )
    bundle.diagnostics = {
        "mode": manifest.mode,
        "converged": manifest.converged,
        "kpis": _sanitize_number_map(
            manifest.kpis, label="kpis", warnings=nonfinite_warnings
        ),
        "metrics": _sanitize_number_map(
            manifest.metrics, label="metrics", warnings=nonfinite_warnings
        ),
        "conservation_errors": _sanitize_number_map(
            manifest.conservation_errors,
            label="conservation_errors",
            warnings=nonfinite_warnings,
        ),
        "bounds_violations": dict(manifest.bounds_violations or {}),
        "mesh_quality": (manifest.diagnostics or {}).get("mesh_quality", {}),
        "geometry": {
            "dimension": int((project.get("mesh") or {}).get("dimension") or 0)
            if isinstance(project.get("mesh"), Mapping)
            else 0,
            "tags": {
                "subdomain": dict((project.get("mesh") or {}).get("subdomain_tags") or {})
                if isinstance(project.get("mesh"), Mapping)
                else {},
                "boundary": dict((project.get("mesh") or {}).get("boundary_tags") or {})
                if isinstance(project.get("mesh"), Mapping)
                else {},
                "interface": dict((project.get("mesh") or {}).get("interface_tags") or {})
                if isinstance(project.get("mesh"), Mapping)
                else {},
            },
        },
        "warnings": list(manifest.warnings or [])
        + hash_warnings
        + archive_warnings
        + nonfinite_warnings,
        "hash_warnings": hash_warnings,
        "field_archives": str(fields_dir.relative_to(run_dir)) if fields_dir.is_relative_to(run_dir) else str(fields_dir),
        "source_point": point_dir.name if point_dir is not None else None,
        "frames": frame_count,
        "times": _coerce_times(times, frame_count),
        "downloads": downloads,
        "sweep": {
            "completed_points": int(manifest.completed_points),
            "total_points": int(manifest.total_points),
            "parameter_names": sorted(
                {
                    name
                    for row in sweep_rows
                    if isinstance(row.get("values"), Mapping)
                    for name in row["values"]
                }
            ),
            "kpi_names": sorted(
                {
                    name
                    for row in sweep_rows
                    if isinstance(row.get("kpis"), Mapping)
                    for name in row["kpis"]
                }
            ),
            "pareto_objectives": objectives,
            "pareto_frontier": frontier,
            "sensitivity_ranking": ranking,
            "diagnostics": (manifest.diagnostics or {}).get("sweep", {}),
        }
        if manifest.mode == "sweep" or sweep_rows
        else {},
    }

    # Persist the bundle before rendering snapshots so the metadata is usable
    # even if an optional headless renderer is unavailable.  Non-finite floats
    # (a divergent KPI, a NaN residual) become ``null`` rather than invalid JSON.
    write_json_atomic(
        viz_dir / "viz_bundle.json", _json_safe(bundle.model_dump(mode="json"))
    )

    pngs = _render_snapshots(
        viz_dir,
        bundle=bundle,
        mesh_payloads=mesh_payloads,
        sweep_rows=sweep_rows,
        objectives=objectives,
        run_id=run_id,
    )
    bundle.diagnostics["snapshots"] = [path.name for path in pngs]
    write_json_atomic(
        viz_dir / "viz_bundle.json", _json_safe(bundle.model_dump(mode="json"))
    )
    return bundle, pngs


def _render_snapshots(
    viz_dir: Path,
    *,
    bundle: VizBundle,
    mesh_payloads: Mapping[str, Mapping[str, Any]],
    sweep_rows: Sequence[Mapping[str, Any]],
    objectives: Sequence[str],
    run_id: str,
) -> list[Path]:
    pngs: list[Path] = []
    field_png = viz_dir / "snapshot_field.png"
    # Prefer the largest non-alias mesh carrying a field, favouring surfaces for
    # their visual clarity when several meshes have comparable sizes.
    chosen: tuple[str, VizField] | None = None
    for field in bundle.fields:
        mesh_data = mesh_payloads.get(field.mesh_id)
        if mesh_data is None:
            continue
        score = int(np.asarray(mesh_data["vertices"]).shape[0]) * 10
        if field.mesh_id.startswith("surface_"):
            score += 5
        if chosen is None or score > chosen[0]:  # type: ignore[operator]
            chosen = (score, field)  # type: ignore[assignment]
    if chosen is not None:
        field = chosen[1]
        mesh_data = mesh_payloads[field.mesh_id]
        data = Path(field.data) if field.data else None
        if data is not None and data.is_file():
            values = np.fromfile(data, dtype="<f4").reshape(field.frames, -1)
            _render_field_snapshot(
                field_png,
                mesh_data=mesh_data,
                field_values=values,
                field_name=field.name,
                units=field.units,
                run_id=run_id,
            )
            pngs.append(field_png)
    if not pngs:
        # Degenerate bundle: an explicit placeholder keeps the contract honest.
        _render_placeholder(field_png, f"{run_id}\nno field data")
        pngs.append(field_png)

    curves_png = viz_dir / "snapshot_curves.png"
    _render_curves_snapshot(
        curves_png,
        bundle=bundle,
        sweep_rows=sweep_rows,
        objectives=objectives,
        run_id=run_id,
    )
    pngs.append(curves_png)
    return pngs


def _render_placeholder(path: Path, message: str) -> Path:
    import matplotlib

    matplotlib.use("Agg", force=False)
    import matplotlib.pyplot as plt

    path.parent.mkdir(parents=True, exist_ok=True)
    figure = plt.figure(figsize=(6.0, 3.2), dpi=120)
    try:
        figure.patch.set_facecolor("#0b1220")
        figure.text(
            0.5,
            0.5,
            message,
            ha="center",
            va="center",
            color="#94a3b8",
            fontsize=12,
            family="monospace",
        )
        figure.savefig(path, facecolor=figure.get_facecolor())
    finally:
        plt.close(figure)
    return path


def bundle_payload(bundle: VizBundle, project_dir: Path | str) -> dict[str, Any]:
    """JSON-ready bundle with every path made relative to ``project_dir``.

    The HTTP API, the viewer and the offline export all speak this dialect so no
    absolute host path ever leaks into a browser or a shared HTML report.
    """
    project_dir = Path(project_dir)
    payload = bundle.model_dump(mode="json")

    def relative(value: Any) -> Any:
        if value in (None, ""):
            return value
        path = Path(str(value))
        if path.is_absolute():
            try:
                return path.resolve().relative_to(project_dir.resolve()).as_posix()
            except ValueError:
                return path.as_posix()
        return path.as_posix()

    for mesh in payload.get("meshes", {}).values():
        for key in ("vertices", "indices", "cell_tags"):
            if key in mesh:
                mesh[key] = relative(mesh[key])
    for field in payload.get("fields", []):
        if "data" in field:
            field["data"] = relative(field["data"])
    diagnostics = payload.get("diagnostics") or {}
    if isinstance(diagnostics, dict):
        diagnostics["downloads"] = [
            {**entry, "path": relative(entry.get("path"))}
            for entry in diagnostics.get("downloads") or []
            if isinstance(entry, dict)
        ]
        if isinstance(diagnostics.get("snapshots"), list):
            diagnostics["snapshots"] = [
                relative(name) for name in diagnostics["snapshots"]
            ]
    payload["downloads"] = diagnostics.get("downloads", []) if isinstance(diagnostics, dict) else []
    return _json_safe(payload)


def load_bundle(project_dir: Path | str, run_id: str | None = None) -> VizBundle | None:
    """Load a persisted ``viz/viz_bundle.json`` only while it is still valid.

    Reuse is gated on the *current* run state, not just on file existence:

    * the run manifest must still be ``COMPLETED``/``PARTIAL`` and its
      ``spec_hash``/``mesh_hash`` must still match ``project.json`` (the same
      gate :func:`build_viz_bundle` applies), otherwise
      :class:`ManifestIncompleteError` is raised — a stale cache is never served;
    * the cached bundle's hashes and status must match the revalidated manifest;
    * every referenced buffer must exist and have exactly the expected byte
      length (``n_vertices * 3 * 4`` vertices, ``n_cells * 3|2 * 4`` indices,
      ``frames * n_vertices * 4`` fields).

    Returns ``None`` for a missing/corrupt cache or a buffer-size mismatch so
    callers can transparently rebuild; raises for an invalidated run.
    """
    project_dir = Path(project_dir)
    path = project_dir / VIZ_DIRNAME / "viz_bundle.json"
    if not path.is_file():
        return None
    try:
        payload = read_json(path)
    except (json.JSONDecodeError, OSError, ValueError):
        return None
    cached_run = str(payload.get("run_id") or "")
    if run_id is not None and cached_run != str(run_id):
        return None
    resolved_run = str(run_id) if run_id is not None else cached_run
    if not resolved_run:
        return None

    # 1. Revalidate the manifest (status + hashes against project.json).
    manifest, run_dir, cached_manifest_payload = _load_manifest(
        project_dir, resolved_run
    )
    _check_project_hashes(project_dir, manifest, run_dir, cached_manifest_payload)

    try:
        bundle = VizBundle.model_validate(payload)
    except Exception:
        return None
    if bundle.status != manifest.status:
        return None

    # 2. The cached hashes must still describe the manifest/project pair.
    project = _project_record(project_dir)
    expected_hashes = _hashes(project, manifest)
    cached_hashes = dict(bundle.hashes or {})
    for key in ("spec_hash", "mesh_hash"):
        expected_value = str(expected_hashes.get(key) or "")
        cached_value = str(cached_hashes.get(key) or "")
        if expected_value and cached_value != expected_value:
            raise ManifestIncompleteError(
                f"cached visualization bundle for run {resolved_run!r} is stale: "
                f"{key} {cached_value!r} does not match the current run {key} "
                f"{expected_value!r}"
            )
        if not expected_value and cached_value:
            return None  # cannot prove the cache matches; rebuild

    def _cache_file(value: Any) -> Path | None:
        if value in (None, ""):
            return None
        candidate = Path(str(value))
        if not candidate.is_absolute():
            candidate = project_dir / candidate
        return candidate

    # 3. Every referenced buffer must exist with the exact expected length.
    for mesh in bundle.meshes.values():
        vertices = _cache_file(mesh.vertices)
        indices = _cache_file(mesh.indices)
        if vertices is None or indices is None:
            return None
        if not vertices.is_file() or not indices.is_file():
            return None
        if mesh.n_vertices > 0 and vertices.stat().st_size != mesh.n_vertices * 3 * 4:
            return None
        per_primitive = {"triangle": 3, "line": 2}.get(mesh.cell_type, 1)
        if mesh.n_cells > 0 and indices.stat().st_size != mesh.n_cells * per_primitive * 4:
            return None
        if mesh.cell_tags is not None:
            tags = _cache_file(mesh.cell_tags)
            if tags is None or not tags.is_file():
                return None
            if mesh.n_cells > 0 and tags.stat().st_size != mesh.n_cells * 4:
                return None
    for field in bundle.fields:
        data = _cache_file(field.data)
        if data is None or not data.is_file():
            return None
        mesh = bundle.meshes.get(field.mesh_id)
        if mesh is not None and mesh.n_vertices > 0:
            expected = field.frames * mesh.n_vertices * 4
            if data.stat().st_size != expected:
                return None
    return bundle
