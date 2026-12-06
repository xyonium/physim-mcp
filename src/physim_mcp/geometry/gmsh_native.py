"""Native 1D/2D Gmsh geometry definitions for reduced-order models.

Reduced 1D layered stacks and 2D planar/axisymmetric cross-sections do not need
a CAD kernel: their geometry is fully described by named regions and a handful
of dimensions.  This module normalises such a definition into SI metres, writes
``geometry/native_spec.json`` (the file the mesher will consume as the
authoritative geometry contract), and renders a labeled Matplotlib schematic.

The definition accepted here is deliberately structural::

    {
      "dimension": 1 or 2,
      "coordinate_system": "cartesian" or "axisymmetric",
      "dimensions": {"t_film": "1 um", "width": 10e-3},   # optional named dims
      "cross_section_area_m2": 1e-6,                       # 1D only (default 1 m^2)
      "thickness_m": 25e-6,                                # 2D cartesian only
      "regions": [
        {"name": "Substrate", "x0": 0, "x1": "width", "y0": 0, "y1": "t_film"},
        {"name": "Film", "shape": "cylinder", "r0": 0, "r1": "width", "z0": 0, "height": "t_film"},
      ],
    }

Lengths are SI numbers when given as numbers, or strings with an explicit unit
(``"1 mm"``, ``"2 um"``).  A bare string is a reference to another named
dimension in ``dimensions``.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from datetime import timezone
from pathlib import Path
from typing import Any, Mapping, Sequence

from physim_mcp.geometry.solidcraft_bridge import compute_geometry_hash, file_sha256 as _file_sha256
from physim_mcp.schemas.artifacts import GeometryArtifact, utcnow

__all__ = [
    "NATIVE_SCHEMATIC_FILENAME",
    "NATIVE_SPEC_FILENAME",
    "build_native_geometry",
    "normalise_native_definition",
]

NATIVE_SPEC_FILENAME = "native_spec.json"
NATIVE_SCHEMATIC_FILENAME = "native_schematic.png"
NATIVE_SCHEMA_VERSION = 1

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
    "micrometre": 1e-6,
    "micrometres": 1e-6,
    "nm": 1e-9,
    "in": 0.0254,
    "inch": 0.0254,
    "inches": 0.0254,
    "ft": 0.3048,
    "feet": 0.3048,
}

_LENGTH_PATTERN = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-zµ]+)?\s*$"
)
_AREA_PATTERN = re.compile(
    r"^\s*([+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*([A-Za-zµ0-9^²]*)\s*$"
)
_AREA_UNIT_TO_M2: dict[str, float] = {
    "m^2": 1.0,
    "m2": 1.0,
    "m²": 1.0,
    "cm^2": 1e-4,
    "cm2": 1e-4,
    "cm²": 1e-4,
    "mm^2": 1e-6,
    "mm2": 1e-6,
    "mm²": 1e-6,
    "um^2": 1e-12,
    "um2": 1e-12,
    "µm^2": 1e-12,
    "µm2": 1e-12,
    "µm²": 1e-12,
    "nm^2": 1e-18,
    "nm2": 1e-18,
    "nm²": 1e-18,
    "in^2": 0.0254**2,
    "in2": 0.0254**2,
    "in²": 0.0254**2,
    "ft^2": 0.3048**2,
    "ft2": 0.3048**2,
    "ft²": 0.3048**2,
}
_IDENTIFIER_PATTERN = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_UNIT_ALTERNATION = "|".join(
    sorted((re.escape(unit) for unit in _UNIT_TO_M), key=len, reverse=True)
)
_UNIT_TOKEN_PATTERN = re.compile(
    rf"(?<![\w.])((?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?)\s*"
    rf"({_UNIT_ALTERNATION})\b",
    re.IGNORECASE,
)
_MAX_EXPRESSION_NODES = 128

_REGION_COLORS = (
    "#8fb8de",
    "#e8a87c",
    "#a8d5a2",
    "#d8b4e2",
    "#f2d785",
    "#9fd6d2",
    "#c7b7a3",
    "#b9c6d8",
)


class _UnresolvedReference(Exception):
    """Internal: a dimension value names another dimension not yet resolved."""


def _seconds_timestamp() -> str:
    return utcnow().astimezone(timezone.utc).isoformat()


def _write_json(path: Path, payload: Any) -> None:
    text = json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False, default=str)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text + "\n", encoding="utf-8")
    temporary.replace(path)


def _replace_unit_tokens(text: str) -> str:
    """Rewrite ``"2 mm"``-style tokens as SI-metre numeric literals."""

    def replacement(match: re.Match[str]) -> str:
        magnitude = float(match.group(1))
        unit = match.group(2).lower()
        return f"({magnitude * _UNIT_TO_M[unit]!r})"

    return _UNIT_TOKEN_PATTERN.sub(replacement, text)


def _evaluate_length_expression(text: str, names: Mapping[str, float]) -> float:
    """Evaluate a small arithmetic expression over named lengths and unit literals.

    Only ``+ - * /``, parentheses, numeric literals and named dimensions are
    allowed; this keeps native geometry definitions data, never executable code.
    """
    try:
        parsed = ast.parse(_replace_unit_tokens(text), mode="eval")
    except SyntaxError:
        raise ValueError(
            f"cannot parse length expression {text!r}; use a number (SI metres), "
            "a unit string such as '1 mm', or arithmetic over named dimensions"
        ) from None
    node_count = 0

    def walk(node: ast.AST) -> float:
        nonlocal node_count
        node_count += 1
        if node_count > _MAX_EXPRESSION_NODES:
            raise ValueError(f"length expression {text!r} is too complex")
        if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
            value = float(node.value)
            if not math.isfinite(value):
                raise ValueError(f"length expression {text!r} is not finite")
            return value
        if isinstance(node, ast.Name):
            if node.id in names:
                return float(names[node.id])
            raise _UnresolvedReference(node.id)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.UAdd, ast.USub)):
            operand = walk(node.operand)
            return operand if isinstance(node.op, ast.UAdd) else -operand
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.Div)):
            left = walk(node.left)
            right = walk(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            if right == 0.0:
                raise ValueError(f"length expression {text!r} divides by zero")
            return left / right
        raise ValueError(
            f"length expression {text!r} may only use + - * /, parentheses, "
            "numbers and named dimensions"
        )

    return walk(parsed.body)


def _parse_area(value: Any, *, context: str) -> float:
    """Parse a cross-sectional area into square metres (never a bare length)."""
    if isinstance(value, bool):
        raise ValueError(f"{context}: expected an area, got a boolean")
    if isinstance(value, (int, float)):
        magnitude = float(value)
        unit_factor = 1.0
    elif isinstance(value, str):
        match = _AREA_PATTERN.match(value)
        if match is None:
            raise ValueError(
                f"{context}: cannot parse area {value!r}; use a number (SI m^2) "
                "or a unit string such as '1 mm^2'"
            )
        magnitude = float(match.group(1))
        unit = (match.group(2) or "m^2").strip().lower()
        if unit in _UNIT_TO_M:
            raise ValueError(
                f"{context}: {value!r} uses a length unit; cross_section_area_m2 "
                "needs an area unit such as '1 mm^2'"
            )
        if unit not in _AREA_UNIT_TO_M2:
            raise ValueError(
                f"{context}: unknown area unit {unit!r} in {value!r}; use m^2, cm^2, "
                "mm^2, um^2, nm^2, in^2 or ft^2"
            )
        unit_factor = _AREA_UNIT_TO_M2[unit]
    else:
        raise ValueError(f"{context}: expected an area, got {type(value).__name__}")
    area = magnitude * unit_factor
    if not math.isfinite(area) or area <= 0.0:
        raise ValueError(f"{context}: area must be finite and positive, got {value!r}")
    return area


def _optional_area(
    definition: Mapping[str, Any], keys: Sequence[str], *, context: str
) -> float | None:
    for key in keys:
        if key in definition and definition[key] is not None:
            return _parse_area(definition[key], context=context)
    return None


def _parse_length(
    value: Any,
    *,
    context: str,
    names: Mapping[str, float] | None = None,
) -> float:
    """Parse a length into metres (number, unit string, expression, or name)."""
    if isinstance(value, bool):
        raise ValueError(f"{context}: expected a length, got a boolean")
    if isinstance(value, (int, float)):
        magnitude = float(value)
        if not math.isfinite(magnitude):
            raise ValueError(f"{context}: length must be finite, got {value!r}")
        return magnitude
    if isinstance(value, str):
        text = value.strip()
        if not text:
            raise ValueError(f"{context}: length must not be empty")
        if names is not None and text in names:
            return float(names[text])
        match = _LENGTH_PATTERN.match(text)
        if match is not None:
            magnitude = float(match.group(1))
            unit = (match.group(2) or "m").lower()
            if unit not in _UNIT_TO_M:
                raise ValueError(f"{context}: unknown length unit {unit!r} in {value!r}")
            return magnitude * _UNIT_TO_M[unit]
        try:
            resolved = _evaluate_length_expression(text, names or {})
        except _UnresolvedReference as exc:
            raise _UnresolvedReference(str(exc)) from None
        except ValueError as exc:
            raise ValueError(f"{context}: {exc}") from None
        if not math.isfinite(resolved):
            raise ValueError(f"{context}: length {value!r} is not finite")
        return resolved
    raise ValueError(f"{context}: expected a length, got {type(value).__name__}")


def _resolve_dimensions(definition: Mapping[str, Any]) -> dict[str, float]:
    raw = definition.get("dimensions")
    if raw is None:
        raw = definition.get("parameters")
    if raw is None:
        return {}
    if not isinstance(raw, Mapping):
        raise ValueError("'dimensions' must be a mapping of name -> length")
    pending: dict[str, Any] = {str(name): value for name, value in raw.items()}
    resolved: dict[str, float] = {}
    while pending:
        progressed = False
        for name, value in list(pending.items()):
            try:
                resolved[name] = _parse_length(
                    value, context=f"dimension {name!r}", names=resolved
                )
            except _UnresolvedReference:
                continue
            del pending[name]
            progressed = True
        if not progressed:
            unresolved = ", ".join(sorted(pending))
            raise ValueError(
                f"dimensions reference unknown or circular names: {unresolved}"
            )
    return resolved


def _optional_length(
    region: Mapping[str, Any],
    keys: Sequence[str],
    *,
    names: Mapping[str, float],
    context: str,
) -> float | None:
    for key in keys:
        if key in region and region[key] is not None:
            return _parse_length(region[key], context=f"{context}.{key}", names=names)
    return None


def _required_length(
    region: Mapping[str, Any],
    keys: Sequence[str],
    *,
    names: Mapping[str, float],
    context: str,
) -> float:
    value = _optional_length(region, keys, names=names, context=context)
    if value is None:
        aliases = "/".join(keys)
        raise ValueError(f"{context}: missing required length ({aliases})")
    return value


def _region_parameter_entries(
    region: Mapping[str, Any], name: str
) -> dict[str, Any]:
    """Expose the extents a region actually declares, for later sweeps."""
    entries: dict[str, float] = {}
    for key in ("x0", "x1", "y0", "y1", "r0", "r1", "z0", "z1", "height", "radius", "thickness"):
        if key in region and region[key] is not None:
            entries[f"{name}.{key}"] = region[key]  # type: ignore[assignment]
    return entries


def normalise_native_definition(definition: Mapping[str, Any]) -> dict[str, Any]:
    """Validate and convert a native geometry definition into an SI document."""
    if not isinstance(definition, Mapping):
        raise ValueError("native geometry definition must be a mapping")
    raw_dimension = definition.get("dimension", 2)
    if isinstance(raw_dimension, bool):
        raise ValueError(
            f"native 'dimension' must be an integer 1 or 2, got {raw_dimension!r}"
        )
    if isinstance(raw_dimension, float) and not raw_dimension.is_integer():
        raise ValueError(
            f"native 'dimension' must be an integer 1 or 2, got {raw_dimension!r}"
        )
    try:
        dimension = int(raw_dimension)
    except (TypeError, ValueError):
        raise ValueError(
            f"native 'dimension' must be an integer 1 or 2, got {raw_dimension!r}"
        ) from None
    if dimension not in (1, 2):
        raise ValueError(f"native geometry supports dimension 1 or 2, got {dimension}")

    coordinate_system = str(definition.get("coordinate_system", "cartesian")).strip().lower()
    aliases = {
        "axisym": "axisymmetric",
        "axisymmetric_2d": "axisymmetric",
        "2d_axisymmetric": "axisymmetric",
        "planar": "cartesian",
        "2d": "cartesian",
    }
    coordinate_system = aliases.get(coordinate_system, coordinate_system)
    if coordinate_system not in ("cartesian", "axisymmetric"):
        raise ValueError(
            "native 'coordinate_system' must be 'cartesian' or 'axisymmetric', "
            f"got {coordinate_system!r}"
        )
    if coordinate_system == "axisymmetric" and dimension != 2:
        raise ValueError("axisymmetric native geometry must have dimension 2")

    raw_regions = definition.get("regions")
    if raw_regions is None:
        raw_regions = definition.get("layers")
    if not isinstance(raw_regions, Sequence) or isinstance(raw_regions, (str, bytes)):
        raise ValueError("native definition needs a 'regions' (or 'layers') list")
    if not raw_regions:
        raise ValueError("native geometry needs at least one region")

    resolution = _resolve_dimensions(definition)
    parameter_values: dict[str, float] = dict(resolution)

    # Out-of-plane assumptions are recorded, never implicit.
    thickness: float | None = None
    area: float | None = None
    notes: list[str] = []
    if dimension == 1:
        area = _optional_area(
            definition,
            ("cross_section_area_m2", "cross_section_area", "area_m2"),
            context="cross_section_area_m2",
        )
        if area is None:
            area = 1.0
            notes.append(
                "No cross_section_area_m2 supplied: 1 m^2 assumed, so 1D volume equals layer length."
            )
    elif coordinate_system == "cartesian":
        thickness = _optional_length(
            definition,
            ("thickness_m", "out_of_plane_depth_m", "thickness", "depth_m"),
            names=resolution,
            context="thickness_m",
        )
        if thickness is None:
            thickness = 1.0
            notes.append(
                "No out-of-plane thickness_m supplied: 1 m assumed for the 2D planar volume."
            )
        if not math.isfinite(thickness) or thickness <= 0.0:
            raise ValueError(
                f"thickness_m must be finite and positive, got {thickness!r}"
            )

    resolved_regions: list[dict[str, Any]] = []
    names_seen: set[str] = set()
    cursor = 0.0
    for index, raw_region in enumerate(raw_regions):
        if not isinstance(raw_region, Mapping):
            raise ValueError(f"regions[{index}] must be a mapping")
        name = str(raw_region.get("name") or "").strip()
        if not name:
            raise ValueError(f"regions[{index}] needs a non-empty name")
        if name in names_seen:
            raise ValueError(f"duplicate native region name {name!r}")
        names_seen.add(name)
        context = f"region {name!r}"

        shape = str(raw_region.get("shape") or "").strip().lower()
        radial = shape in {"cylinder", "ring", "annulus"} or (
            "radius" in raw_region or "r1" in raw_region
        ) and "x0" not in raw_region and "y0" not in raw_region

        for key, value in _region_parameter_entries(raw_region, name).items():
            if isinstance(value, (int, float)) and not isinstance(value, bool):
                parameter_values[key] = float(value)
            elif isinstance(value, str):
                try:
                    parameter_values[key] = _parse_length(
                        value, context=f"{context}.{key}", names=resolution
                    )
                except (ValueError, _UnresolvedReference):
                    parameter_values.pop(key, None)

        if dimension == 1:
            x0 = _optional_length(
                raw_region, ("x0", "start", "z0"), names=resolution, context=context
            )
            x1 = _optional_length(
                raw_region, ("x1", "end", "z1"), names=resolution, context=context
            )
            thickness_key = _optional_length(
                raw_region,
                ("thickness", "length", "height", "size"),
                names=resolution,
                context=context,
            )
            if x0 is None:
                x0 = cursor
            if x1 is None:
                if thickness_key is None:
                    raise ValueError(f"{context}: needs x1 (or thickness/length)")
                x1 = x0 + thickness_key
            if not x1 > x0:
                raise ValueError(f"{context}: x1 must be greater than x0")
            cursor = x1
            volume = (x1 - x0) * float(area)
            bounds = {"x": [x0, x1], "y": [0.0, 0.0], "z": [0.0, 0.0]}
            resolved = {"name": name, "shape": "interval", "bounds_m": bounds, "volume_m3": volume}
        else:
            if radial:
                r0 = _optional_length(
                    raw_region, ("r0", "inner_radius"), names=resolution, context=context
                ) or 0.0
                r1 = _optional_length(
                    raw_region,
                    ("r1", "radius", "outer_radius"),
                    names=resolution,
                    context=context,
                )
                if r1 is None:
                    r1 = r0 + _required_length(
                        raw_region,
                        ("thickness", "wall"),
                        names=resolution,
                        context=context,
                    )
                z0 = _optional_length(
                    raw_region, ("z0", "y0", "base", "z_start"), names=resolution, context=context
                ) or 0.0
                z1 = _optional_length(
                    raw_region, ("z1", "y1", "z_end"), names=resolution, context=context
                )
                height = _optional_length(
                    raw_region, ("height", "length"), names=resolution, context=context
                )
                if z1 is None:
                    if height is None:
                        raise ValueError(f"{context}: needs z1/y1 or height")
                    z1 = z0 + height
                if coordinate_system == "axisymmetric" and r0 < 0.0:
                    raise ValueError(
                        f"{context}: axisymmetric inner radius r0 must be >= 0, got {r0!r}"
                    )
                if not r1 > r0:
                    raise ValueError(f"{context}: r1/radius must be greater than r0")
                if not z1 > z0:
                    raise ValueError(f"{context}: z1 must be greater than z0")
                bounds = {"x": [r0, r1], "y": [z0, z1], "z": [0.0, 0.0]}
                if coordinate_system == "axisymmetric":
                    volume = math.pi * (r1 * r1 - r0 * r0) * (z1 - z0)
                else:
                    volume = (r1 - r0) * (z1 - z0) * float(thickness)
                resolved = {
                    "name": name,
                    "shape": "cylinder",
                    "bounds_m": bounds,
                    "volume_m3": volume,
                }
            else:
                x0 = _required_length(
                    raw_region, ("x0", "r0"), names=resolution, context=context
                )
                x1 = _required_length(
                    raw_region, ("x1", "r1"), names=resolution, context=context
                )
                y0 = _required_length(
                    raw_region, ("y0", "z0"), names=resolution, context=context
                )
                y1 = _required_length(
                    raw_region, ("y1", "z1"), names=resolution, context=context
                )
                if not x1 > x0:
                    raise ValueError(f"{context}: x1 must be greater than x0")
                if not y1 > y0:
                    raise ValueError(f"{context}: y1 must be greater than y0")
                if coordinate_system == "axisymmetric":
                    if x0 < 0.0:
                        raise ValueError(
                            f"{context}: axisymmetric inner radius x0/r0 must be >= 0, got {x0!r}"
                        )
                    volume = math.pi * (x1 * x1 - x0 * x0) * (y1 - y0)
                    bounds = {"x": [x0, x1], "y": [y0, y1], "z": [0.0, 0.0]}
                else:
                    volume = (x1 - x0) * (y1 - y0) * float(thickness)
                    bounds = {"x": [x0, x1], "y": [y0, y1], "z": [0.0, float(thickness)]}
                resolved = {
                    "name": name,
                    "shape": "rectangle",
                    "bounds_m": bounds,
                    "volume_m3": volume,
                }
        volume = float(resolved["volume_m3"])
        if not math.isfinite(volume) or volume <= 0.0:
            raise ValueError(
                f"{context}: computed volume {volume!r} m^3 must be finite and positive"
            )
        resolved["volume_m3"] = volume

        # Flatten the SI bounds as well, so consumers can read either shape.
        bounds = resolved["bounds_m"]
        resolved.update(
            {
                "x0": bounds["x"][0],
                "x1": bounds["x"][1],
                "y0": bounds["y"][0],
                "y1": bounds["y"][1],
            }
        )
        resolved_regions.append(resolved)

    xs = [bound for region in resolved_regions for bound in region["bounds_m"]["x"]]
    ys = [bound for region in resolved_regions for bound in region["bounds_m"]["y"]]
    zs = [bound for region in resolved_regions for bound in region["bounds_m"]["z"]]
    bounding_box = {
        "x": [min(xs), max(xs)],
        "y": [min(ys), max(ys)],
        "z": [min(zs), max(zs)],
    }
    total_volume = math.fsum(float(region["volume_m3"]) for region in resolved_regions)
    parameters = {
        str(name): f"{value:.12g}" for name, value in sorted(parameter_values.items())
    }
    document = {
        "schema_version": NATIVE_SCHEMA_VERSION,
        "mode": "gmsh_native",
        "dimension": dimension,
        "coordinate_system": coordinate_system,
        "units": "m",
        "cad_unit": "m",
        "regions": resolved_regions,
        "dimensions_m": {name: value for name, value in sorted(resolution.items())},
        "parameters": parameters,
        "bounding_box_m": bounding_box,
        "total_volume_m3": total_volume,
        "thickness_m": thickness,
        "cross_section_area_m2": area,
        "notes": notes,
        "definition": dict(definition),
        "created_at": _seconds_timestamp(),
    }
    return document


def _render_schematic(document: Mapping[str, Any], path: Path) -> None:
    """Draw a labeled 2D schematic in millimetres (no pyplot global state)."""
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.patches import Rectangle

    dimension = int(document["dimension"])
    axisymmetric = document["coordinate_system"] == "axisymmetric"
    regions = list(document["regions"])
    to_mm = 1000.0

    figure = Figure(figsize=(8.0, 4.6 if dimension == 2 else 2.6), dpi=150)
    FigureCanvasAgg(figure)
    axes = figure.add_subplot(111)
    axes.set_title(
        f"gmsh_native geometry ({dimension}D, {document['coordinate_system']})",
        fontsize=11,
    )

    if dimension == 1:
        for index, region in enumerate(regions):
            x0, x1 = (value * to_mm for value in region["bounds_m"]["x"])
            axes.add_patch(
                Rectangle(
                    (x0, 0.0),
                    x1 - x0,
                    1.0,
                    facecolor=_REGION_COLORS[index % len(_REGION_COLORS)],
                    edgecolor="#222222",
                    linewidth=1.1,
                    alpha=0.75,
                )
            )
            axes.text(
                (x0 + x1) / 2.0,
                0.5,
                f"{region['name']}\n{x1 - x0:.4g} mm",
                ha="center",
                va="center",
                fontsize=9,
            )
        axes.set_xlim(document["bounding_box_m"]["x"][0] * to_mm, document["bounding_box_m"]["x"][1] * to_mm)
        axes.set_ylim(-0.15, 1.15)
        axes.set_yticks([])
        axes.set_xlabel("x [mm]")
        axes.grid(True, axis="x", linestyle=":", linewidth=0.5, alpha=0.6)
    else:
        for index, region in enumerate(regions):
            x0, x1 = (value * to_mm for value in region["bounds_m"]["x"])
            y0, y1 = (value * to_mm for value in region["bounds_m"]["y"])
            axes.add_patch(
                Rectangle(
                    (x0, y0),
                    x1 - x0,
                    y1 - y0,
                    facecolor=_REGION_COLORS[index % len(_REGION_COLORS)],
                    edgecolor="#222222",
                    linewidth=1.1,
                    alpha=0.75,
                )
            )
            axes.text(
                (x0 + x1) / 2.0,
                (y0 + y1) / 2.0,
                f"{region['name']}\n{x1 - x0:.3g} x {y1 - y0:.3g} mm",
                ha="center",
                va="center",
                fontsize=8,
            )
        x_low, x_high = (value * to_mm for value in document["bounding_box_m"]["x"])
        y_low, y_high = (value * to_mm for value in document["bounding_box_m"]["y"])
        padding_x = max((x_high - x_low) * 0.08, 1e-9)
        padding_y = max((y_high - y_low) * 0.08, 1e-9)
        axes.set_xlim(x_low - padding_x, x_high + padding_x)
        axes.set_ylim(y_low - padding_y, y_high + padding_y)
        axes.set_aspect("equal", adjustable="box")
        axes.set_xlabel("r [mm]" if axisymmetric else "x [mm]")
        axes.set_ylabel("z [mm]" if axisymmetric else "y [mm]")
        axes.grid(True, linestyle=":", linewidth=0.5, alpha=0.6)

    figure.tight_layout()
    figure.savefig(path, format="png", bbox_inches="tight", facecolor="white")


def build_native_geometry(definition: dict, out_dir: Path) -> GeometryArtifact:
    """Build ``native_spec.json`` and a labeled schematic for a 1D/2D model."""
    out = Path(out_dir).expanduser().resolve()
    out.mkdir(parents=True, exist_ok=True)
    document = normalise_native_definition(definition)

    spec_path = out / NATIVE_SPEC_FILENAME
    schematic_path = out / NATIVE_SCHEMATIC_FILENAME

    deterministic = {key: value for key, value in document.items() if key != "created_at"}
    spec_digest = hashlib.sha256(
        json.dumps(deterministic, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    parameters = dict(document["parameters"])
    body_names = [str(region["name"]) for region in document["regions"]]
    file_hashes = {"native_spec": spec_digest}
    geometry_hash = compute_geometry_hash(
        "gmsh_native", body_names, parameters, file_hashes
    )
    sweep_eligibility = {
        "geometry_parametric": True,
        "material_operating": True,
        "reason": (
            "native parametric geometry is rebuilt directly from its named dimensions"
        ),
        "parameters": sorted(parameters),
        "supported_sweeps": ["material", "operating", "geometry"],
    }
    # Validate the artifact before touching disk: an invalid volume or bbox must
    # never leave a native_spec.json behind that downstream stages might consume.
    artifact = GeometryArtifact(
        geometry_hash=geometry_hash,
        mode="gmsh_native",
        source_kind="native",
        cad_unit="m",
        body_names=body_names,
        total_volume_m3=float(document["total_volume_m3"]),
        bounding_box_m=document["bounding_box_m"],
        preview_pngs=[schematic_path],
        sweep_eligibility=sweep_eligibility,
        parameters=parameters,
        native_spec_path=spec_path,
        native_spec=document,
        file_sha256=file_hashes,
        source_meta={
            "cad_unit": "m",
            "regions": document["regions"],
            "notes": document["notes"],
        },
        notes=(
            f"Native {document['dimension']}D {document['coordinate_system']} geometry; "
            "all lengths stored in SI metres"
        ),
    )

    _render_schematic(document, schematic_path)
    _write_json(spec_path, document)
    # The gate check compares raw file bytes, so record the concrete digest of
    # ``native_spec.json`` (the hash above uses the deterministic document
    # digest so an unchanged rebuild keeps its geometry identity).
    artifact.file_sha256 = {
        **artifact.file_sha256,
        "native_spec": _file_sha256(spec_path),
    }
    return artifact
