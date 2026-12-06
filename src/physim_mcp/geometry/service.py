"""Geometry stage orchestration for the three supported input modes.

``solidcraft_commands`` and ``gmsh_native`` are *builds*: the agent supplies a
declarative model and the stage writes ``geometry/model.sc`` + ``model.step`` or
``geometry/native_spec.json``.  ``external_import`` adopts a desktop-edited
``.sc`` or ``.step`` file, copies it into the project, and records whether its
parametric timeline allows geometric sweeps.

Every persisted value is SI: volumes in m^3, bounding boxes in metres.  The CAD
unit (``"mm"`` for SolidCraft, ``"m"`` for native definitions) is recorded in
``geometry/source_meta.json`` so downstream stages never guess.
"""

from __future__ import annotations

import json
import math
import re
import shutil
from pathlib import Path
from typing import Any, Mapping

from physim_mcp.geometry.gmsh_native import build_native_geometry
from physim_mcp.geometry.solidcraft_bridge import SolidCraftSession
from physim_mcp.schemas.artifacts import GeometryArtifact, utcnow
from physim_mcp.schemas.spec import CharacteristicScales, ProjectSpec

__all__ = [
    "GEOMETRY_MODES",
    "SOURCE_META_FILENAME",
    "geometry_build",
    "geometry_import",
    "geometry_inspect",
]

GEOMETRY_MODES = ("solidcraft_commands", "gmsh_native", "external_import")
SOURCE_META_FILENAME = "source_meta.json"
SCHEMA_VERSION = 1

_UNIT_TO_M: dict[str, float] = {
    "m": 1.0,
    "metre": 1.0,
    "metres": 1.0,
    "meter": 1.0,
    "meters": 1.0,
    "cm": 1e-2,
    "centimetre": 1e-2,
    "centimetres": 1e-2,
    "mm": 1e-3,
    "millimetre": 1e-3,
    "millimetres": 1e-3,
    "um": 1e-6,
    "µm": 1e-6,
    "micron": 1e-6,
    "microns": 1e-6,
    "nm": 1e-9,
    "in": 0.0254,
    "inch": 0.0254,
    "inches": 0.0254,
    "ft": 0.3048,
}

_AXES = ("x", "y", "z")
_DRIVE_PATH = re.compile(r"^([A-Za-z]):[\\/](.*)$")


# ---------------------------------------------------------------------------
# Small filesystem / serialisation helpers
# ---------------------------------------------------------------------------
def _geometry_dir(project_dir: str | Path) -> Path:
    root = Path(project_dir).expanduser().resolve()
    geometry = root / "geometry"
    geometry.mkdir(parents=True, exist_ok=True)
    return geometry


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False, default=str)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text + "\n", encoding="utf-8")
    temporary.replace(path)


def _project_paths(project_dir: Path) -> dict[str, Path]:
    geometry = project_dir / "geometry"
    return {
        "geometry": geometry,
        "source_meta": geometry / SOURCE_META_FILENAME,
        "model_sc": geometry / "model.sc",
        "model_step": geometry / "model.step",
        "native_spec": geometry / "native_spec.json",
    }


def _coerce_spec(spec: ProjectSpec | Mapping[str, Any] | None) -> ProjectSpec | None:
    if spec is None:
        return None
    if isinstance(spec, ProjectSpec):
        return spec
    if isinstance(spec, Mapping):
        return ProjectSpec.model_validate(dict(spec))
    raise TypeError(
        "spec must be a ProjectSpec, a mapping, or None; "
        f"got {type(spec).__name__}"
    )


def _unit_factor(units: str) -> float:
    key = str(units or "m").strip().lower()
    key = key.rstrip(".")
    return _UNIT_TO_M.get(key, 1.0)


def _explicit_axis_scale(scales: CharacteristicScales, axis: str) -> float | None:
    """Axis length without the ``CharacteristicScales.extent`` radius fallback.

    ``extent(axis)`` falls back to ``radius`` for every axis, which turns a
    declared outer radius into a bogus axial/radial *extent*.  Radius is checked
    separately against the outer radial bound, so only explicitly declared axis
    lengths participate in the per-axis comparison here.
    """
    for attribute in (f"L_{axis}", f"W_{axis}"):
        candidate = getattr(scales, attribute, None)
        if candidate is not None:
            return candidate
    fallback = {
        "x": ("length", "width"),
        "y": ("width", "height", "thickness"),
        "z": ("height", "thickness"),
    }[axis]
    for attribute in fallback:
        candidate = getattr(scales, attribute, None)
        if candidate is not None:
            return candidate
    return None


def _outer_radial_bound(bounding_box: Mapping[str, Any]) -> float | None:
    """Largest |radial coordinate| in the bounding box (``r1``, not ``r1 - r0``)."""
    if not bounding_box:
        return None
    if "x" in bounding_box:
        bounds = bounding_box["x"]
        if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
            return max(abs(float(bounds[0])), abs(float(bounds[1])))
        return None
    low = bounding_box.get("min")
    high = bounding_box.get("max")
    if low is None or high is None or len(low) < 1 or len(high) < 1:
        return None
    return max(abs(float(low[0])), abs(float(high[0])))


def _axis_extent(bounding_box: Mapping[str, Any], axis: str) -> float | None:
    """Extent along ``axis`` from ``{"x": [min, max]}`` (or min/max arrays)."""
    if not bounding_box:
        return None
    if axis in bounding_box:
        bounds = bounding_box[axis]
        if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
            return float(bounds[1]) - float(bounds[0])
        return None
    low = bounding_box.get("min")
    high = bounding_box.get("max")
    if low is None or high is None:
        return None
    index = {"x": 0, "y": 1, "z": 2}.get(axis)
    if index is None or len(low) <= index or len(high) <= index:
        return None
    return float(high[index]) - float(low[index])


def _scale_report(
    bounding_box: Mapping[str, Any],
    spec: ProjectSpec | None,
) -> tuple[dict[str, Any], list[dict[str, Any]]]:
    """Compare CAD extents with ``spec.characteristic_scales`` (SI-aware)."""
    if spec is None:
        return {}, []
    scales: CharacteristicScales = spec.characteristic_scales
    factor = _unit_factor(scales.units)
    normalized: dict[str, float] = {}
    warnings: list[dict[str, Any]] = []

    for axis in _AXES:
        declared = _explicit_axis_scale(scales, axis)
        if declared is None:
            continue
        declared_m = float(declared) * factor
        normalized[axis] = declared_m
        actual_m = _axis_extent(bounding_box, axis)
        if actual_m is None or actual_m <= 0.0 or declared_m <= 0.0:
            continue
        ratio = actual_m / declared_m
        if ratio > 2.0 or ratio < 0.5:
            warnings.append(
                {
                    "severity": "warning",
                    "code": "geometry_scale_mismatch",
                    "axis": axis,
                    "declared_m": declared_m,
                    "actual_m": actual_m,
                    "ratio": ratio,
                    "message": (
                        f"CAD {axis} extent {actual_m:.6g} m diverges from the "
                        f"characteristic scale {declared_m:.6g} m by {ratio:.3g}x "
                        "(tolerance 0.5x to 2x); confirm the model is at the intended scale"
                    ),
                }
            )

    if scales.radius is not None:
        radius_m = float(scales.radius) * factor
        normalized["radius"] = radius_m
        if spec.coordinate_system == "axisymmetric":
            # x is the radial coordinate: use the outer bound r1, never r1 - r0.
            actual_radius = _outer_radial_bound(bounding_box)
        else:
            x_extent = _axis_extent(bounding_box, "x") or 0.0
            y_extent = _axis_extent(bounding_box, "y") or 0.0
            actual_radius = max(x_extent, y_extent) / 2.0
        if actual_radius is not None and actual_radius > 0.0 and radius_m > 0.0:
            ratio = actual_radius / radius_m
            if ratio > 2.0 or ratio < 0.5:
                warnings.append(
                    {
                        "severity": "warning",
                        "code": "geometry_scale_mismatch",
                        "axis": "radius",
                        "declared_m": radius_m,
                        "actual_m": actual_radius,
                        "ratio": ratio,
                        "message": (
                            f"CAD radius {actual_radius:.6g} m diverges from the "
                            f"characteristic radius {radius_m:.6g} m by {ratio:.3g}x "
                            "(tolerance 0.5x to 2x); confirm the model is at the intended scale"
                        ),
                    }
                )

    report = {
        "declared": scales.as_dict(),
        "units": scales.units,
        "normalized_m": normalized,
        "characteristic_length_m": (
            scales.characteristic_length() * factor
            if scales.characteristic_length() is not None
            else None
        ),
    }
    return report, warnings


# ---------------------------------------------------------------------------
# Source-meta persistence
# ---------------------------------------------------------------------------
def _bodies_meta(artifact: GeometryArtifact) -> list[dict[str, Any]]:
    """Recover per-body SI metadata recorded by the bridge/native builder."""
    raw = artifact.source_meta.get("bodies") if artifact.source_meta else None
    if isinstance(raw, list):
        bodies: list[dict[str, Any]] = []
        for entry in raw:
            if not isinstance(entry, Mapping):
                continue
            bbox = entry.get("bounding_box_m") or {}
            bodies.append(
                {
                    "name": str(entry.get("name") or ""),
                    "volume_m3": float(entry.get("volume_m3") or 0.0),
                    "bounding_box_m": {
                        axis: [float(value) for value in values]
                        for axis, values in bbox.items()
                        if isinstance(values, (list, tuple)) and len(values) == 2
                    },
                    "closed": bool(entry.get("closed", True)),
                    "faces": int(entry.get("faces") or 0),
                }
            )
        return bodies
    # Native geometry records regions rather than measured bodies.
    raw_regions = artifact.source_meta.get("regions") if artifact.source_meta else None
    if isinstance(raw_regions, list):
        return [
            {
                "name": str(entry.get("name") or ""),
                "volume_m3": float(entry.get("volume_m3") or 0.0),
                "bounding_box_m": {
                    axis: [float(value) for value in values]
                    for axis, values in (entry.get("bounds_m") or {}).items()
                    if isinstance(values, (list, tuple)) and len(values) == 2
                },
                "closed": True,
                "faces": 0,
            }
            for entry in raw_regions
            if isinstance(entry, Mapping)
        ]
    return []


def _source_meta(
    artifact: GeometryArtifact,
    *,
    project_dir: Path,
    original_source: str | None = None,
) -> dict[str, Any]:
    paths = _project_paths(project_dir)
    meta: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "mode": artifact.mode,
        "source_kind": artifact.source_kind,
        "cad_unit": artifact.cad_unit,
        "geometry_hash": artifact.geometry_hash,
        "body_names": list(artifact.body_names),
        "bodies": _bodies_meta(artifact),
        "total_volume_m3": float(artifact.total_volume_m3),
        "bounding_box_m": artifact.bounding_box_m,
        "parameters": dict(artifact.parameters),
        "sweep_eligibility": artifact.sweep_eligibility,
        "preview_pngs": [str(path) for path in artifact.preview_pngs],
        "model_sc": str(artifact.model_sc) if artifact.model_sc else None,
        "model_step": str(artifact.model_step) if artifact.model_step else None,
        "native_spec_path": (
            str(artifact.native_spec_path) if artifact.native_spec_path else None
        ),
        "file_sha256": dict(artifact.file_sha256),
        "notes": artifact.notes,
        "warnings": list(artifact.warnings),
        "source_meta": artifact.source_meta,
        "created_at": utcnow().isoformat(),
        "project_geometry_dir": str(paths["geometry"]),
    }
    if original_source is not None:
        meta["original_source"] = original_source
    return meta


def _persist(
    artifact: GeometryArtifact,
    project_dir: Path,
    *,
    original_source: str | None = None,
) -> dict[str, Any]:
    """Write ``geometry/source_meta.json`` and attach it to the artifact."""
    paths = _project_paths(project_dir)
    paths["geometry"].mkdir(parents=True, exist_ok=True)
    meta = _source_meta(
        artifact, project_dir=project_dir, original_source=original_source
    )
    _write_json(paths["source_meta"], meta)
    artifact.source_meta = meta
    return meta


def _append_scale_warnings(artifact: GeometryArtifact, spec: ProjectSpec | None) -> None:
    _, warnings = _scale_report(artifact.bounding_box_m, spec)
    for warning in warnings:
        artifact.warnings.append(warning["message"])


# ---------------------------------------------------------------------------
# Import path resolution (WSL / Windows drive paths)
# ---------------------------------------------------------------------------
def _resolve_source_path(source_path: str | Path) -> Path:
    raw = str(source_path).strip()
    if not raw:
        raise FileNotFoundError("geometry source path is empty")
    expanded = Path(raw).expanduser()
    if expanded.exists():
        if expanded.is_dir():
            raise ValueError(
                f"geometry source {raw} is a directory; pass the .sc or .step file itself"
            )
        return expanded.resolve()

    # A Windows drive path supplied from WSL: C:\models\part.step -> /mnt/c/models/part.step
    drive_match = _DRIVE_PATH.match(raw)
    if drive_match is not None:
        candidate = Path(f"/mnt/{drive_match.group(1).lower()}") / drive_match.group(
            2
        ).replace("\\", "/")
        if candidate.exists():
            return candidate.resolve()
        raise FileNotFoundError(
            f"geometry source not found: {raw} (also checked {candidate})"
        )

    raise FileNotFoundError(
        f"geometry source not found: {raw}; pass an existing .sc or .step path "
        "(WSL paths and /mnt/<drive>/... Windows mounts are accepted)"
    )


# ---------------------------------------------------------------------------
# Public API
# ---------------------------------------------------------------------------
async def geometry_build(
    project_dir: str | Path,
    mode: str,
    payload: Mapping[str, Any] | None,
    spec: ProjectSpec | Mapping[str, Any] | None = None,
) -> GeometryArtifact:
    """Build parametric geometry in ``project_dir/geometry``.

    ``solidcraft_commands`` runs ``payload["commands"]`` in a headless SolidCraft
    session after declaring ``payload["parameters"]``; ``gmsh_native`` accepts a
    structured 1D/2D native definition.  ``external_import`` is handled by
    :func:`geometry_import`.
    """
    normalized_mode = str(mode or "").strip().lower()
    if normalized_mode == "external_import":
        raise ValueError(
            "geometry_build does not build external imports; call geometry_import with a .sc or .step path"
        )
    if normalized_mode not in ("solidcraft_commands", "gmsh_native"):
        raise ValueError(
            f"unknown geometry mode {mode!r}; expected one of {sorted(GEOMETRY_MODES)}"
        )
    if not isinstance(payload, Mapping):
        raise ValueError(f"geometry payload must be a mapping, got {type(payload).__name__}")

    geometry = _geometry_dir(project_dir)
    project = geometry.parent
    spec_model = _coerce_spec(spec)

    if normalized_mode == "solidcraft_commands":
        parameters = payload.get("parameters") or {}
        commands = payload.get("commands") or []
        if not isinstance(parameters, Mapping):
            raise ValueError("payload['parameters'] must be a mapping of name -> expression")
        if not isinstance(commands, (list, tuple)):
            raise ValueError("payload['commands'] must be a list of command steps")
        async with SolidCraftSession(geometry) as session:
            artifact = await session.build_parametric(parameters, commands, geometry)
    else:  # gmsh_native
        artifact = build_native_geometry(dict(payload), geometry)

    _append_scale_warnings(artifact, spec_model)
    _persist(artifact, project)
    return artifact


async def geometry_import(
    project_dir: str | Path,
    source_path: str | Path,
    spec: ProjectSpec | Mapping[str, Any] | None = None,
) -> GeometryArtifact:
    """Adopt a desktop-edited ``.sc`` or ``.step`` file into the project.

    ``.sc`` imports keep their parametric timeline (and are exported to a STEP
    companion); ``.step`` imports are treated as frozen B-reps and are therefore
    ineligible for geometric parameter sweeps.
    """
    source = _resolve_source_path(source_path)
    suffix = source.suffix.lower()
    if suffix in {".sc", ".solidcraft"}:
        source_kind = "sc"
        destination = _geometry_dir(Path(project_dir).expanduser()) / "model.sc"
    elif suffix in {".step", ".stp"}:
        source_kind = "step"
        destination = _geometry_dir(Path(project_dir).expanduser()) / "model.step"
    else:
        raise ValueError(
            f"unsupported geometry source {source.suffix!r}; expected one of "
            ".sc, .solidcraft, .step, .stp"
        )

    geometry = _geometry_dir(project_dir)
    project = geometry.parent
    destination.parent.mkdir(parents=True, exist_ok=True)
    if destination.resolve() != source.resolve():
        shutil.copy2(source, destination)

    spec_model = _coerce_spec(spec)
    async with SolidCraftSession(geometry) as session:
        if source_kind == "sc":
            artifact = await session.inspect_sc(destination, geometry)
        else:
            artifact = await session.inspect_step(destination, geometry)

    artifact.source_meta = dict(artifact.source_meta or {})
    artifact.source_meta["original_source"] = str(source)
    _append_scale_warnings(artifact, spec_model)
    _persist(artifact, project, original_source=str(source))
    return artifact


async def geometry_inspect(
    project_dir: str | Path,
    spec: ProjectSpec | Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Report persisted geometry facts and scale divergence against the spec.

    The report is the authoritative SI view of the built/imported geometry:
    bodies with volumes in m^3 and bounding boxes in metres, the SolidCraft
    parameter expressions, sweep eligibility, and one warning per axis whose
    CAD extent differs from ``characteristic_scales`` by more than 2x.
    """
    project = Path(project_dir).expanduser().resolve()
    paths = _project_paths(project)
    meta_path = paths["source_meta"]
    if not meta_path.exists():
        raise FileNotFoundError(
            f"no geometry metadata at {meta_path}; run geometry_build or "
            "geometry_import before geometry_inspect"
        )
    try:
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ValueError(f"corrupt geometry metadata at {meta_path}: {exc}") from exc
    if not isinstance(meta, dict):
        raise ValueError(f"corrupt geometry metadata at {meta_path}: expected an object")

    spec_model = _coerce_spec(spec)
    scale_report, scale_warnings = _scale_report(
        meta.get("bounding_box_m") or {}, spec_model
    )
    preview_pngs = [
        Path(item)
        for item in meta.get("preview_pngs") or []
        if isinstance(item, str) and item
    ]
    warnings = list(meta.get("warnings") or [])
    missing_previews = [str(path) for path in preview_pngs if not path.exists()]
    if missing_previews:
        warnings.append(
            "geometry preview PNGs are missing: " + ", ".join(missing_previews)
        )

    bodies = list(meta.get("bodies") or [])
    total_volume_m3 = float(
        meta.get("total_volume_m3")
        if meta.get("total_volume_m3") is not None
        else math.fsum(float(body.get("volume_m3") or 0.0) for body in bodies)
    )
    return {
        "geometry_hash": str(meta.get("geometry_hash") or ""),
        "mode": str(meta.get("mode") or ""),
        "source_kind": str(meta.get("source_kind") or ""),
        "cad_unit": str(meta.get("cad_unit") or ""),
        "body_names": list(meta.get("body_names") or []),
        "bodies": bodies,
        "body_count": len(bodies),
        "total_volume_m3": total_volume_m3,
        "bounding_box_m": dict(meta.get("bounding_box_m") or {}),
        "parameters": dict(meta.get("parameters") or {}),
        "parameter_names": sorted(meta.get("parameters") or {}),
        "sweep_eligibility": dict(meta.get("sweep_eligibility") or {}),
        "characteristic_scales": scale_report,
        "scale_warnings": scale_warnings,
        "preview_pngs": [str(path) for path in preview_pngs],
        "model_sc": meta.get("model_sc"),
        "model_step": meta.get("model_step"),
        "native_spec_path": meta.get("native_spec_path"),
        "file_sha256": dict(meta.get("file_sha256") or {}),
        "original_source": meta.get("original_source"),
        "warnings": warnings,
        "notes": str(meta.get("notes") or ""),
        "source_meta_path": str(meta_path),
    }
