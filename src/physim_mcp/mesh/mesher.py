"""Conformal multi-region Gmsh meshing with declarative BC/interface binding.

The mesher turns one :class:`~physim_mcp.schemas.spec.ProjectSpec` plus one
:class:`~physim_mcp.schemas.artifacts.GeometryArtifact` into a DOLFINx-readable
mesh::

    mesh/domain.msh           conformal, fragmented Gmsh 4.1 mesh
    mesh/submeshes.json       semantic metadata (parents, interfaces, measures)
    mesh/bc_preview.png       colour-coded subdomain/boundary verification image
    mesh/interface_callout.png  interface detail, when surface species exist

Design rules enforced here:

* Gmsh is initialised and finalised inside a ``try/finally`` with
  ``General.Terminal = 0`` so repeated calls in one process never leak terminal
  noise or clash.
* A STEP authored in millimetres gets ``Geometry.OCCScaling = 1e-3`` *before*
  ``importShapes`` exactly once, so ``domain.msh`` coordinates are SI metres.
* Original STEP solid names are captured before ``occ.fragment`` and children
  are mapped through ``outDimTagsMap``; unnamed STEP solids are matched to the
  artifact's per-body bounding boxes instead of being silently renamed.
* ``occ.fragment`` is always run across every domain so touching regions share
  conformal internal facets with exactly two adjacent cells.
* Exterior facets (incident to one domain) are separated from internal
  interfaces (incident to two domains), and every exterior facet must be
  covered by a declared boundary unless ``spec.default_zero_flux`` is true.
* Every physical group receives a globally unique positive tag, and the written
  ``.msh`` is re-read through ``dolfinx.io.gmsh.read_from_msh`` to prove both
  ``cell_tags`` and ``facet_tags`` survive.
"""

from __future__ import annotations

import contextlib
import hashlib
import itertools
import json
import math
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

import gmsh
import numpy as np

from physim_mcp.mesh.predicates import (
    MeshBindingError,
    TagResolutionReport,
    match_predicate,
    normalise_entity_name,
    resolve_tags,
)
from physim_mcp.schemas.artifacts import GeometryArtifact, MeshArtifact, utcnow
from physim_mcp.schemas.spec import ProjectSpec

__all__ = [
    "BC_PREVIEW_FILENAME",
    "INTERFACE_CALLOUT_FILENAME",
    "MESH_DIRNAME",
    "MSH_FILENAME",
    "SUBMESHES_FILENAME",
    "MeshBindingError",
    "generate_mesh",
]

MESH_DIRNAME = "mesh"
MSH_FILENAME = "domain.msh"
SUBMESHES_FILENAME = "submeshes.json"
BC_PREVIEW_FILENAME = "bc_preview.png"
INTERFACE_CALLOUT_FILENAME = "interface_callout.png"
SCHEMA_VERSION = 1
ZERO_FLUX_NAME = "ZeroFlux"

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
}

_COLORS = (
    "#8fb8de",
    "#e8a87c",
    "#a8d5a2",
    "#d8b4e2",
    "#f2d785",
    "#9fd6d2",
    "#c7b7a3",
    "#b9c6d8",
)
_BC_COLORS = (
    "#1f77b4",
    "#ff7f0e",
    "#2ca02c",
    "#9467bd",
    "#8c564b",
    "#17becf",
)
_INTERFACE_COLOR = "#d62728"

_MODEL_COUNTER = itertools.count(1)


# ---------------------------------------------------------------------------
# Geometry source discovery
# ---------------------------------------------------------------------------
@dataclass(frozen=True)
class _BodyMeta:
    name: str
    bbox: tuple[float, float, float, float, float, float] | None = None
    volume_m3: float = 0.0


@dataclass
class _GeometrySource:
    kind: str
    dimension: int
    cad_unit: str
    coordinate_system: str = "cartesian"
    native: dict[str, Any] | None = None
    step_path: Path | None = None
    bodies: list[_BodyMeta] = field(default_factory=list)
    body_names: list[str] = field(default_factory=list)
    thickness_m: float | None = None
    cross_section_area_m2: float | None = None
    warnings: list[str] = field(default_factory=list)

    @property
    def axisymmetric(self) -> bool:
        return self.coordinate_system.lower() == "axisymmetric"


def _write_json(path: Path, payload: Mapping[str, Any]) -> None:
    text = json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False, default=str)
    temporary = path.with_name(path.name + ".tmp")
    temporary.write_text(text + "\n", encoding="utf-8")
    temporary.replace(path)


def _read_json(path: Path) -> dict[str, Any]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise MeshBindingError(f"corrupt JSON at {path}: {exc}") from exc
    if not isinstance(payload, dict):
        raise MeshBindingError(f"corrupt JSON at {path}: expected an object")
    return payload


def _coerce_spec(spec: ProjectSpec | Mapping[str, Any] | None) -> ProjectSpec:
    if isinstance(spec, ProjectSpec):
        return spec
    if isinstance(spec, Mapping):
        return ProjectSpec.model_validate(dict(spec))
    raise MeshBindingError(
        "generate_mesh requires a ProjectSpec (or a mapping), got "
        f"{type(spec).__name__}"
    )


def _unit_scale(cad_unit: str) -> float:
    key = str(cad_unit or "").strip().lower()
    if key not in _UNIT_TO_M:
        raise MeshBindingError(
            f"cannot determine STEP CAD unit from {cad_unit!r}; expected one of "
            f"{sorted(_UNIT_TO_M)}"
        )
    return _UNIT_TO_M[key]


def _bbox_tuple(raw: Any) -> tuple[float, float, float, float, float, float] | None:
    """Normalise ``{"x": [..], "y": [..], "z": [..]}`` or min/max bboxes."""
    if not isinstance(raw, Mapping) or not raw:
        return None
    low = [0.0, 0.0, 0.0]
    high = [0.0, 0.0, 0.0]
    for index, axis in enumerate(("x", "y", "z")):
        bounds = raw.get(axis)
        if isinstance(bounds, (list, tuple)) and len(bounds) == 2:
            low[index] = float(bounds[0])
            high[index] = float(bounds[1])
    minimum = raw.get("min")
    maximum = raw.get("max")
    if isinstance(minimum, (list, tuple)) and isinstance(maximum, (list, tuple)):
        for index in range(min(3, len(minimum), len(maximum))):
            low[index] = float(minimum[index])
            high[index] = float(maximum[index])
    return (low[0], low[1], low[2], high[0], high[1], high[2])


def _body_from_mapping(entry: Mapping[str, Any]) -> _BodyMeta | None:
    name = str(entry.get("name") or "").strip()
    if not name:
        return None
    return _BodyMeta(
        name=name,
        bbox=_bbox_tuple(entry.get("bounding_box_m") or entry.get("bounds_m") or {}),
        volume_m3=float(entry.get("volume_m3") or 0.0),
    )


def _project_source_meta(project: Path) -> dict[str, Any] | None:
    path = project / "geometry" / "source_meta.json"
    if not path.exists():
        return None
    return _read_json(path)


def _resolve_project_path(project: Path, raw: Any) -> Path | None:
    """Resolve an artifact path, accepting paths relative to the project."""
    text = str(raw or "").strip()
    if not text:
        return None
    path = Path(text).expanduser()
    if not path.is_absolute():
        path = project / path
    return path


def _native_document(
    project: Path, geom: GeometryArtifact
) -> dict[str, Any] | None:
    if isinstance(geom.native_spec, dict) and geom.native_spec:
        return dict(geom.native_spec)
    candidates: list[Path] = []
    resolved = _resolve_project_path(project, geom.native_spec_path)
    if resolved is not None:
        candidates.append(resolved)
    candidates.append(project / "geometry" / "native_spec.json")
    for candidate in candidates:
        if candidate.exists():
            return _read_json(candidate)
    return None


def _load_geometry_source(
    project: Path, spec: ProjectSpec, geom: GeometryArtifact
) -> _GeometrySource:
    if geom is None:
        raise MeshBindingError("generate_mesh requires a GeometryArtifact")
    source_kind = str(geom.source_kind or "").strip().lower()
    step_candidate = _resolve_project_path(project, geom.model_step)
    if (step_candidate is not None and step_candidate.exists()) or source_kind in {"step", "stp"}:
        return _step_source(project, spec, geom)
    if source_kind == "native":
        return _native_source(project, spec, geom)
    native = _native_document(project, geom)
    if native is not None:
        return _native_source(project, spec, geom, native=native)
    project_step = project / "geometry" / "model.step"
    if project_step.exists():
        return _step_source(project, spec, geom, step_path=project_step)
    raise MeshBindingError(
        "no geometry source found for meshing: expected GeometryArtifact.native_spec, "
        "GeometryArtifact.model_step, geometry/model.step, or geometry/native_spec.json"
    )


def _native_source(
    project: Path,
    spec: ProjectSpec,
    geom: GeometryArtifact,
    *,
    native: dict[str, Any] | None = None,
) -> _GeometrySource:
    document = native if native is not None else _native_document(project, geom)
    if document is None:
        raise MeshBindingError("native geometry document is missing")
    dimension = int(document.get("dimension", spec.dimension))
    warnings: list[str] = []
    if int(spec.dimension) != dimension:
        warnings.append(
            f"spec.dimension={spec.dimension} is overridden by the native geometry's "
            f"{dimension}D layout"
        )
    regions = document.get("regions") or []
    bodies: list[_BodyMeta] = []
    body_names: list[str] = []
    for region in regions:
        body = _body_from_mapping(region)
        if body is None:
            continue
        body_names.append(body.name)
        bodies.append(body)
    thickness = document.get("thickness_m")
    area = document.get("cross_section_area_m2")
    return _GeometrySource(
        kind="native",
        dimension=dimension,
        cad_unit=str(document.get("cad_unit") or "m"),
        coordinate_system=str(document.get("coordinate_system") or "cartesian"),
        native=document,
        bodies=bodies,
        body_names=body_names or [body.name for body in bodies],
        thickness_m=float(thickness) if thickness is not None else None,
        cross_section_area_m2=float(area) if area is not None else None,
        warnings=warnings,
    )


def _step_source(
    project: Path,
    spec: ProjectSpec,
    geom: GeometryArtifact,
    *,
    step_path: Path | None = None,
) -> _GeometrySource:
    warnings: list[str] = []
    path = step_path
    if path is None:
        path = _resolve_project_path(project, geom.model_step)
    if path is None:
        path = project / "geometry" / "model.step"
    if not path.exists():
        raise MeshBindingError(
            f"STEP geometry not found at {path}; build or import geometry before meshing"
        )
    meta = _project_source_meta(project)
    cad_unit = str(geom.cad_unit or "").strip()
    if not cad_unit and meta is not None:
        cad_unit = str(meta.get("cad_unit") or "").strip()
        if cad_unit:
            warnings.append(
                "cad_unit was not recorded on the GeometryArtifact; "
                "geometry/source_meta.json was used instead"
            )
    if not cad_unit:
        raise MeshBindingError(
            "cannot determine the STEP CAD unit; set GeometryArtifact.cad_unit "
            "(for example 'mm' for SolidCraft exports)"
        )

    raw_bodies: Sequence[Any] = ()
    if isinstance(geom.source_meta, Mapping) and geom.source_meta.get("bodies"):
        raw_bodies = geom.source_meta["bodies"]  # type: ignore[assignment]
    elif meta is not None and meta.get("bodies"):
        raw_bodies = meta["bodies"]  # type: ignore[assignment]
        warnings.append(
            "per-body metadata was not recorded on the GeometryArtifact; "
            "geometry/source_meta.json was used instead"
        )
    bodies: list[_BodyMeta] = []
    for entry in raw_bodies:
        if isinstance(entry, Mapping):
            body = _body_from_mapping(entry)
            if body is not None:
                bodies.append(body)
    body_names = [str(name) for name in (geom.body_names or []) if str(name).strip()]
    if not body_names and meta is not None:
        body_names = [str(name) for name in (meta.get("body_names") or []) if str(name).strip()]
    if not body_names:
        body_names = [body.name for body in bodies]
    if int(spec.dimension) == 1:
        raise MeshBindingError("STEP imports support dimension 2 or 3, not 1")
    return _GeometrySource(
        kind="step",
        dimension=int(spec.dimension),
        cad_unit=cad_unit,
        coordinate_system="cartesian",
        step_path=path,
        bodies=bodies,
        body_names=body_names,
        warnings=warnings,
    )


# ---------------------------------------------------------------------------
# Gmsh session + geometry builders
# ---------------------------------------------------------------------------
@contextlib.contextmanager
def _gmsh_session():
    """Initialise an isolated Gmsh model and always release it again."""
    owned = not gmsh.isInitialized()
    if owned:
        gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    gmsh.option.setNumber("General.Verbosity", 2)
    previous = ""
    if not owned:
        try:
            previous = str(gmsh.model.getCurrent() or "")
        except Exception:  # pragma: no cover - defensive
            previous = ""
    name = f"physim_mesh_{next(_MODEL_COUNTER)}"
    gmsh.model.add(name)
    try:
        yield gmsh.model
    finally:
        try:
            gmsh.model.setCurrent(name)
            gmsh.model.remove()
        except Exception:  # pragma: no cover - defensive teardown
            pass
        if owned:
            if gmsh.isInitialized():
                try:
                    gmsh.finalize()
                except Exception:  # pragma: no cover - defensive teardown
                    pass
        elif previous:
            try:
                gmsh.model.setCurrent(previous)
            except Exception:  # pragma: no cover - defensive teardown
                pass


def _build_native_1d(model: Any, document: Mapping[str, Any]) -> dict[str, list[int]]:
    regions = list(document.get("regions") or [])
    if not regions:
        raise MeshBindingError("native 1D geometry has no regions")
    intervals: list[tuple[str, float, float]] = []
    for region in regions:
        name = str(region.get("name") or "").strip()
        bounds = region.get("bounds_m") or {}
        x_bounds = bounds.get("x") if isinstance(bounds, Mapping) else None
        if not name or not isinstance(x_bounds, (list, tuple)) or len(x_bounds) != 2:
            raise MeshBindingError(f"native 1D region {region!r} has no x bounds")
        intervals.append((name, float(x_bounds[0]), float(x_bounds[1])))
    ordered = sorted(intervals, key=lambda item: item[1])
    for previous, current in zip(ordered, ordered[1:]):
        if current[1] < previous[2] - 1e-15:
            raise MeshBindingError(
                f"native 1D regions {previous[0]!r} and {current[0]!r} overlap along x"
            )

    point_tags: dict[float, int] = {}

    def point(x: float) -> int:
        key = round(float(x), 15)
        if key not in point_tags:
            point_tags[key] = int(model.occ.addPoint(key, 0.0, 0.0))
        return point_tags[key]

    body_name_map: dict[str, list[int]] = {}
    lines: list[tuple[str, int]] = []
    for name, x0, x1 in intervals:
        if not x1 > x0:
            raise MeshBindingError(
                f"native 1D region {name!r} has a non-positive length ({x1 - x0!r} m)"
            )
        start, end = point(x0), point(x1)
        if start == end:
            raise MeshBindingError(f"native 1D region {name!r} has zero length")
        lines.append((name, int(model.occ.addLine(start, end))))
    model.occ.synchronize()
    for name, line in lines:
        model.setEntityName(1, line, name)
        body_name_map.setdefault(name, []).append(line)
    return {name: sorted(tags) for name, tags in body_name_map.items()}


def _build_native_2d(model: Any, document: Mapping[str, Any]) -> dict[str, list[int]]:
    regions = list(document.get("regions") or [])
    if not regions:
        raise MeshBindingError("native 2D geometry has no regions")
    names: dict[int, str] = {}
    surfaces: list[int] = []
    for region in regions:
        name = str(region.get("name") or "").strip()
        bounds = region.get("bounds_m") or {}
        if not name or not isinstance(bounds, Mapping):
            raise MeshBindingError(f"native 2D region {region!r} has no bounds")
        x_bounds = bounds.get("x") or [None, None]
        y_bounds = bounds.get("y") or [None, None]
        if x_bounds[0] is None or y_bounds[0] is None:
            raise MeshBindingError(f"native 2D region {name!r} has incomplete bounds")
        dx = float(x_bounds[1]) - float(x_bounds[0])
        dy = float(y_bounds[1]) - float(y_bounds[0])
        if dx <= 0.0 or dy <= 0.0:
            raise MeshBindingError(
                f"native 2D region {name!r} has non-positive extents ({dx!r}, {dy!r}) m"
            )
        surface = int(
            model.occ.addRectangle(
                float(x_bounds[0]), float(y_bounds[0]), 0.0, dx, dy
            )
        )
        names[surface] = name
        surfaces.append(surface)
    model.occ.synchronize()
    return _fragment_and_map(model, 2, surfaces, names)


def _build_step(model: Any, source: _GeometrySource) -> dict[str, list[int]]:
    rank = source.dimension
    scale = _unit_scale(source.cad_unit)
    # OCCScaling must be set *before* importShapes: STEP files written by
    # SolidCraft are millimetres, while domain.msh must be SI metres.  Preserve
    # and restore the caller's value so this one import cannot change any later
    # OCC operation in the same process.
    previous_scaling = gmsh.option.getNumber("Geometry.OCCScaling")
    assert source.step_path is not None
    gmsh.option.setNumber("Geometry.OCCScaling", scale)
    try:
        model.occ.importShapes(str(source.step_path), highestDimOnly=True)
    finally:
        gmsh.option.setNumber("Geometry.OCCScaling", previous_scaling)
    model.occ.synchronize()

    available = {dim: [int(t) for _, t in model.getEntities(dim)] for dim in (3, 2, 1)}
    highest = next((dim for dim in (3, 2, 1) if available[dim]), 0)
    if highest == 0:
        raise MeshBindingError(f"STEP file {source.step_path} contains no solid/surface entities")
    if highest != rank:
        kind = "3D volumes" if rank == 3 else f"{rank}D entities"
        raise MeshBindingError(
            f"STEP file {source.step_path} has highest dimension {highest}, but the spec "
            f"requests {kind}; import a matching geometry or change spec.dimension"
        )
    tags = available[rank]
    names, warnings = _assign_step_names(model, rank, tags, source)
    source.warnings.extend(warnings)
    return _fragment_and_map(model, rank, tags, names)


def _assign_step_names(
    model: Any, dim: int, tags: Sequence[int], source: _GeometrySource
) -> tuple[dict[int, str], list[str]]:
    """Recover solid names, falling back to per-body bounding boxes."""
    names: dict[int, str] = {}
    unmatched: list[int] = []
    for tag in tags:
        raw = ""
        try:
            raw = model.getEntityName(dim, tag)
        except Exception:  # pragma: no cover - defensive
            raw = ""
        normalised = normalise_entity_name(raw)
        if normalised:
            names[int(tag)] = normalised
        else:
            unmatched.append(int(tag))

    warnings: list[str] = []
    bodies = [body for body in source.bodies if body.bbox is not None]
    if unmatched and bodies:
        overall = model.getBoundingBox(-1, -1)
        diagonal = math.dist(
            (float(overall[0]), float(overall[1]), float(overall[2])),
            (float(overall[3]), float(overall[4]), float(overall[5])),
        )
        tolerance = max(2e-7, 1e-6 * diagonal)
        used: set[str] = set()
        for tag in unmatched:
            bbox = model.getBoundingBox(dim, tag)
            lowest_score = math.inf
            best_name: str | None = None
            for body in bodies:
                assert body.bbox is not None
                score = 0.0
                for axis in range(dim):
                    score = max(
                        score,
                        abs(float(bbox[axis]) - body.bbox[axis]),
                        abs(float(bbox[axis + 3]) - body.bbox[axis + 3]),
                    )
                if score < lowest_score:
                    lowest_score = score
                    best_name = body.name
            if best_name is not None and lowest_score <= tolerance:
                names[tag] = best_name
                used.add(best_name)
        if used:
            warnings.append(
                "STEP solids carry no embedded entity names; matched "
                f"{len(used)} body/bodies to GeometryArtifact bounding boxes "
                f"({', '.join(sorted(used))})"
            )
    unresolved = [tag for tag in tags if int(tag) not in names]
    if unresolved:
        for tag in unresolved:
            names[int(tag)] = f"Body{int(tag)}"
        warnings.append(
            f"{len(unresolved)} STEP solid(s) could not be identified; falling back to "
            f"'Body<tag>' names ({', '.join(names[tag] for tag in unresolved)})"
        )
    return names, warnings


def _fragment_and_map(
    model: Any, dim: int, tags: Iterable[int], names: Mapping[int, str]
) -> dict[str, list[int]]:
    """Fragment every domain together and preserve body names deterministically."""
    inputs = [(dim, int(tag)) for tag in sorted(tags)]
    if not inputs:
        raise MeshBindingError("geometry builder produced no domains to fragment")
    _out, mapping = model.occ.fragment(inputs, [])
    model.occ.synchronize()

    final_names: dict[int, str] = {}
    for (input_dim, input_tag), children in zip(inputs, mapping):
        name = names.get(int(input_tag)) or f"Body{int(input_tag)}"
        for child_dim, child_tag in children:
            if int(child_dim) == dim:
                final_names[int(child_tag)] = str(name)

    for _dim, tag in model.getEntities(dim):
        tag = int(tag)
        if tag not in final_names:
            raw = ""
            try:
                raw = model.getEntityName(dim, tag)
            except Exception:  # pragma: no cover - defensive
                raw = ""
            final_names[tag] = normalise_entity_name(raw) or f"Body{tag}"

    for tag, name in sorted(final_names.items()):
        model.setEntityName(dim, tag, name)

    body_name_map: dict[str, list[int]] = {}
    for tag, name in sorted(final_names.items()):
        body_name_map.setdefault(name, []).append(tag)
    return {name: sorted(entity_tags) for name, entity_tags in body_name_map.items()}


def _build_geometry(model: Any, source: _GeometrySource) -> dict[str, list[int]]:
    gmsh.option.setNumber("Geometry.OCCScaling", 1.0)
    if source.kind == "native":
        document = source.native or {}
        if source.dimension == 1:
            return _build_native_1d(model, document)
        if source.dimension == 2:
            return _build_native_2d(model, document)
        raise MeshBindingError("native geometry supports dimension 1 or 2; use a STEP for 3D")
    if source.kind == "step":
        return _build_step(model, source)
    raise MeshBindingError(f"unsupported geometry source kind {source.kind!r}")


# ---------------------------------------------------------------------------
# Physical groups, meshing, quality
# ---------------------------------------------------------------------------
def _check_physical_name_collisions(
    report: TagResolutionReport, zero_flux: bool
) -> None:
    facet_dim = report.dimension - 1
    seen: dict[tuple[int, str], str] = {}
    entries: list[tuple[int, str, str]] = []
    for name in report.subdomains:
        entries.append((report.dimension, name, "subdomain"))
    for name in report.boundaries:
        entries.append((max(facet_dim, 0), name, "boundary"))
    for name in report.interfaces:
        entries.append((max(facet_dim, 0), name, "interface"))
    if zero_flux:
        entries.append((max(facet_dim, 0), ZERO_FLUX_NAME, "zero-flux group"))
    for dim, name, kind in entries:
        key = (dim, name)
        if key in seen:
            raise MeshBindingError(
                f"physical group name {name!r} is declared twice in dimension {dim} "
                f"({seen[key]} and {kind}); Gmsh requires unique names per dimension"
            )
        seen[key] = kind


def _assign_physical_groups(
    model: Any, report: TagResolutionReport
) -> tuple[dict[str, dict[str, int]], int | None]:
    dim = report.dimension
    facet_dim = max(dim - 1, 0)
    _check_physical_name_collisions(report, bool(report.zero_flux_facets))
    counter = itertools.count(1)
    tags: dict[str, dict[str, int]] = {
        "subdomains": {},
        "boundaries": {},
        "interfaces": {},
    }

    def add(group_dim: int, entities: Sequence[int], name: str) -> int:
        tag = next(counter)
        model.addPhysicalGroup(group_dim, [int(entity) for entity in entities], tag)
        model.setPhysicalName(group_dim, tag, name)
        return tag

    for name, record in report.subdomains.items():
        tags["subdomains"][name] = add(dim, record.tags, name)
    for name, record in report.boundaries.items():
        tags["boundaries"][name] = add(facet_dim, record.tags, name)
    for name, record in report.interfaces.items():
        tags["interfaces"][name] = add(facet_dim, record.tags, name)
    zero_flux_tag: int | None = None
    if report.zero_flux_facets:
        zero_flux_tag = add(facet_dim, report.zero_flux_facets, ZERO_FLUX_NAME)
    return tags, zero_flux_tag


def _mesh_options(mesh_size: float) -> None:
    gmsh.option.setNumber("General.NumThreads", 1)
    gmsh.option.setNumber("Mesh.MeshSizeMin", max(mesh_size * 0.1, 1e-15))
    gmsh.option.setNumber("Mesh.MeshSizeMax", mesh_size)
    gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 0)
    gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
    gmsh.option.setNumber("Mesh.ElementOrder", 1)
    gmsh.option.setNumber("Mesh.MshFileVersion", 4.1)
    gmsh.option.setNumber("Mesh.Binary", 0)
    gmsh.option.setNumber("Mesh.SaveAll", 0)


def _derive_mesh_size(report: TagResolutionReport) -> float:
    context = report.context
    assert context is not None
    extents: list[float] = []
    for tag in context.dim_tags:
        bbox = context.bbox(context.dimension, tag)
        for axis in range(context.dimension):
            extent = bbox[axis + 3] - bbox[axis]
            if extent > 0.0:
                extents.append(extent)
    diagonal = context.reference_length
    candidates = [diagonal / 40.0]
    if extents:
        candidates.append(min(extents) / 3.0)
    return max(min(candidates), diagonal * 1e-4, 1e-15)


def _apply_local_refinements(
    report: TagResolutionReport,
    refinements: Sequence[Mapping[str, Any]],
    mesh_size: float,
) -> list[dict[str, Any]]:
    """Seed point sizes and build Distance/Threshold background fields.

    Point sizes alone refine only immediately around a vertex; the threshold
    field makes the requested size apply over the whole selected entity and
    fade back to ``mesh_size`` with distance.
    """
    context = report.context
    assert context is not None
    applied: list[dict[str, Any]] = []
    threshold_fields: list[int] = []
    for index, refinement in enumerate(refinements):
        if not isinstance(refinement, Mapping):
            raise MeshBindingError(
                f"local_refinements[{index}] must be a mapping, got {type(refinement).__name__}"
            )
        if "size" not in refinement:
            raise MeshBindingError(f"local_refinements[{index}] needs a 'size' in metres")
        size = float(refinement["size"])
        if not math.isfinite(size) or size <= 0.0:
            raise MeshBindingError(
                f"local_refinements[{index}].size must be finite and positive, got {refinement['size']!r}"
            )
        # Refinements only ever make the mesh finer than the global target.
        size = min(size, mesh_size)
        targets = _refinement_targets(report, refinement, index)
        point_tags: set[int] = set()
        for entity_dim, entity_tag in targets:
            point_tags.update(context.point_tags(entity_dim, entity_tag))
        if not point_tags:
            raise MeshBindingError(f"local_refinements[{index}] matched 0 mesh points")
        gmsh.model.mesh.setSize([(0, tag) for tag in sorted(point_tags)], size)

        distance_targets: dict[int, set[int]] = {}
        for entity_dim, entity_tag in targets:
            if entity_dim == context.dimension and entity_dim >= 2:
                for boundary_dim, boundary_tag in gmsh.model.getBoundary(
                    [(entity_dim, entity_tag)], combined=False, oriented=False
                ):
                    distance_targets.setdefault(int(boundary_dim), set()).add(
                        int(boundary_tag)
                    )
            else:
                distance_targets.setdefault(entity_dim, set()).add(entity_tag)

        distance_field = 2 * index + 1
        threshold_field = 2 * index + 2
        gmsh.model.mesh.field.add("Distance", distance_field)
        list_names = {0: "PointsList", 1: "CurvesList", 2: "SurfacesList"}
        for entity_dim, tags in distance_targets.items():
            list_name = list_names.get(entity_dim)
            if list_name is not None:
                gmsh.model.mesh.field.setNumbers(
                    distance_field, list_name, sorted(tags)
                )
        if any(entity_dim >= 1 for entity_dim in distance_targets):
            gmsh.model.mesh.field.setNumber(distance_field, "Sampling", 200)

        gmsh.model.mesh.field.add("Threshold", threshold_field)
        gmsh.model.mesh.field.setNumber(threshold_field, "InField", distance_field)
        gmsh.model.mesh.field.setNumber(threshold_field, "SizeMin", size)
        gmsh.model.mesh.field.setNumber(threshold_field, "SizeMax", mesh_size)
        gmsh.model.mesh.field.setNumber(threshold_field, "DistMin", 0.0)
        gmsh.model.mesh.field.setNumber(
            threshold_field, "DistMax", max(4.0 * size, mesh_size)
        )
        threshold_fields.append(threshold_field)
        applied.append(
            {
                "type": str(refinement.get("type") or "entity"),
                "name": refinement.get("name"),
                "size": size,
                "entity_count": len(targets),
                "point_count": len(point_tags),
                "field_tag": threshold_field,
            }
        )

    if threshold_fields:
        combined_field = 2 * len(refinements) + 1
        gmsh.model.mesh.field.add("Min", combined_field)
        gmsh.model.mesh.field.setNumbers(combined_field, "FieldsList", threshold_fields)
        gmsh.model.mesh.field.setAsBackgroundMesh(combined_field)
        gmsh.option.setNumber("Mesh.MeshSizeFromPoints", 0)
        gmsh.option.setNumber("Mesh.MeshSizeFromCurvature", 0)
        gmsh.option.setNumber("Mesh.MeshSizeExtendFromBoundary", 0)
    return applied


def _refinement_targets(
    report: TagResolutionReport, refinement: Mapping[str, Any], index: int
) -> list[tuple[int, int]]:
    context = report.context
    assert context is not None
    facet_dim = context.facet_dimension
    if "entity" in refinement:
        entity = refinement["entity"]
        if (
            not isinstance(entity, (list, tuple))
            or len(entity) != 2
        ):
            raise MeshBindingError(
                f"local_refinements[{index}].entity must be [dimension, tag]"
            )
        return [(int(entity[0]), int(entity[1]))]
    kind = str(refinement.get("type") or "").strip().lower()
    name = refinement.get("name")
    if name is not None:
        records: list[tuple[Mapping[str, Any], int]] = [
            (report.subdomains, context.dimension),
            (report.boundaries, facet_dim),
            (report.interfaces, facet_dim),
        ]
        if kind == "interface":
            records = [(report.interfaces, facet_dim)]
        elif kind == "boundary":
            records = [(report.boundaries, facet_dim)]
        elif kind in {"subdomain", "volume"}:
            records = [(report.subdomains, context.dimension)]
        for group, group_dim in records:
            if str(name) in group:
                return [(group_dim, tag) for tag in group[str(name)].tags]
        raise MeshBindingError(
            f"local_refinements[{index}] name {name!r} matched 0 declared groups"
        )
    if "bbox" in refinement:
        bbox = refinement["bbox"]
        if not isinstance(bbox, Mapping):
            raise MeshBindingError(f"local_refinements[{index}].bbox must be a mapping")
        predicate = {
            "type": "bbox",
            "min": bbox.get("min"),
            "max": bbox.get("max"),
            "tol": refinement.get("tol", 1e-9),
        }
        matches = match_predicate(context, predicate, target_dim=facet_dim)
        if not matches:
            raise MeshBindingError(f"local_refinements[{index}].bbox matched 0 entities")
        return [(facet_dim, tag) for tag in matches]
    raise MeshBindingError(
        f"local_refinements[{index}] needs an 'entity', 'name', or 'bbox' selector"
    )


def _node_coordinate_map() -> dict[int, tuple[float, float, float]]:
    node_tags, coordinates, _ = gmsh.model.mesh.getNodes()
    if len(node_tags) == 0:
        return {}
    array = np.asarray(coordinates, dtype=float).reshape(-1, 3)
    return {
        int(tag): (float(point[0]), float(point[1]), float(point[2]))
        for tag, point in zip(node_tags, array)
    }


def _collect_quality(dimension: int) -> dict[str, float]:
    element_types, element_tags, node_blocks = gmsh.model.mesh.getElements(dimension)
    element_count = int(sum(len(tags) for tags in element_tags))
    node_tags, _, _ = gmsh.model.mesh.getNodes()
    quality: dict[str, float] = {
        "n_cells": float(element_count),
        "n_elements": float(element_count),
        "n_nodes": float(len(node_tags)),
    }
    if dimension >= 2:
        values: list[float] = []
        for tags in element_tags:
            if len(tags) == 0:
                continue
            qualities = gmsh.model.mesh.getElementQualities(tags, "minSICN")
            values.extend(float(value) for value in np.asarray(qualities).ravel())
        if not values:
            values = [0.0]
        quality["min_sicn"] = float(min(values))
        quality["mean_sicn"] = float(sum(values) / len(values))
        quality["max_sicn"] = float(max(values))
    else:
        quality["min_sicn"] = 1.0
        quality["mean_sicn"] = 1.0
        quality["max_sicn"] = 1.0
        coordinate_map = _node_coordinate_map()
        lengths: list[float] = []
        for element_type, node_block in zip(element_types, node_blocks):
            properties = gmsh.model.mesh.getElementProperties(int(element_type))
            node_count = int(properties[3])
            connectivity = np.asarray(node_block, dtype=np.int64).reshape(-1, node_count)
            for row in connectivity:
                points = [coordinate_map[int(tag)] for tag in row if int(tag) in coordinate_map]
                for first, second in zip(points, points[1:]):
                    lengths.append(math.dist(first, second))
        if lengths:
            quality["min_edge_length"] = float(min(lengths))
            quality["max_edge_length"] = float(max(lengths))
    return quality


def _collect_entity_polys(
    dimension: int,
    entity_tags: Iterable[int],
    coordinate_map: Mapping[int, tuple[float, float, float]],
) -> list[tuple[tuple[float, float, float], ...]]:
    """Meshed polygons (triangles/quads/lines/points) of explicit entities."""
    polygons: list[tuple[tuple[float, float, float], ...]] = []
    for entity in entity_tags:
        element_types, _element_tags, node_blocks = gmsh.model.mesh.getElements(
            dimension, tag=int(entity)
        )
        for element_type, node_block in zip(element_types, node_blocks):
            properties = gmsh.model.mesh.getElementProperties(int(element_type))
            node_count = int(properties[3])
            connectivity = np.asarray(node_block, dtype=np.int64).reshape(-1, node_count)
            for row in connectivity:
                polygon = tuple(
                    coordinate_map[int(tag)] for tag in row if int(tag) in coordinate_map
                )
                if polygon:
                    polygons.append(polygon)
    return polygons


def _collect_group_polys(
    dimension: int,
    physical_tag: int,
    coordinate_map: Mapping[int, tuple[float, float, float]],
) -> list[tuple[tuple[float, float, float], ...]]:
    """Machine-readable polygons (triangles/quads/lines/points) of one group."""
    entities = gmsh.model.getEntitiesForPhysicalGroup(dimension, physical_tag)
    return _collect_entity_polys(dimension, entities, coordinate_map)


# ---------------------------------------------------------------------------
# DOLFINx interoperability verification
# ---------------------------------------------------------------------------
def _verify_with_dolfinx(
    msh_path: Path,
    dimension: int,
    cell_tags: Iterable[int],
    facet_tags: Iterable[int],
) -> dict[str, int]:
    try:
        from dolfinx.io import gmsh as dolfinx_gmsh
        from mpi4py import MPI
    except ImportError as exc:  # pragma: no cover - toolchain guarantees DOLFINx
        raise MeshBindingError(
            "DOLFINx is required to verify that domain.msh carries readable cell and "
            f"facet tags: {exc}"
        ) from exc

    if not gmsh.isInitialized():
        gmsh.initialize()
        gmsh.option.setNumber("General.Terminal", 0)
        gmsh.option.setNumber("General.Verbosity", 2)
    try:
        try:
            data = dolfinx_gmsh.read_from_msh(str(msh_path), MPI.COMM_WORLD, gdim=dimension)
        except Exception as exc:
            raise MeshBindingError(
                f"dolfinx.io.gmsh.read_from_msh could not load {msh_path}: {exc}"
            ) from exc
    finally:
        # read_from_msh finalises Gmsh itself on success; clean up on failure.
        if gmsh.isInitialized():
            try:
                gmsh.finalize()
            except Exception:  # pragma: no cover - defensive teardown
                pass

    if data.cell_tags is None:
        raise MeshBindingError(
            f"{msh_path} was written without cell tags; subdomain physical groups are missing"
        )
    cell_values = {int(value) for value in data.cell_tags.values}
    expected_cells = {int(tag) for tag in cell_tags}
    missing_cells = sorted(expected_cells - cell_values)
    if missing_cells:
        raise MeshBindingError(
            f"subdomain physical tags {missing_cells} are missing from the cell tags "
            f"read out of {msh_path}"
        )

    facet_count = 0
    if dimension >= 1:
        if data.facet_tags is None:
            raise MeshBindingError(
                f"{msh_path} was written without facet tags; boundary/interface "
                "physical groups could not be read"
            )
        facet_values = {int(value) for value in data.facet_tags.values}
        expected_facets = {int(tag) for tag in facet_tags}
        missing_facets = sorted(expected_facets - facet_values)
        if missing_facets:
            raise MeshBindingError(
                f"boundary/interface physical tags {missing_facets} are missing from the "
                f"facet tags read out of {msh_path}"
            )
        facet_count = int(len(data.facet_tags.values))
    return {
        "cells": int(data.mesh.topology.index_map(dimension).size_local),
        "facets": facet_count,
    }


# ---------------------------------------------------------------------------
# Preview rendering
# ---------------------------------------------------------------------------
@dataclass
class _PreviewData:
    dimension: int
    coordinate_system: str
    subdomains: dict[str, dict[str, Any]] = field(default_factory=dict)
    boundaries: dict[str, dict[str, Any]] = field(default_factory=dict)
    interfaces: dict[str, dict[str, Any]] = field(default_factory=dict)
    interface_sides: dict[str, dict[str, Any]] = field(default_factory=dict)
    zero_flux: dict[str, Any] = field(default_factory=dict)
    surface_fields: list[str] = field(default_factory=list)
    surface_field_bindings: list[dict[str, Any]] = field(default_factory=list)
    quality: dict[str, float] = field(default_factory=dict)
    exterior_coverage_fraction: float = 0.0

    def as_flat_xy(self) -> tuple[list[float], list[float]]:
        xs: list[float] = []
        ys: list[float] = []
        groups: list[dict[str, dict[str, Any]]] = [
            self.subdomains,
            self.boundaries,
            self.interfaces,
        ]
        if self.zero_flux:
            groups.append({"ZeroFlux": self.zero_flux})
        for group in groups:
            for entry in group.values():
                for polygon in entry["polys"]:
                    for point in polygon:
                        xs.append(point[0])
                        ys.append(point[1] if len(point) > 1 else 0.0)
        return xs, ys


def _figure_size(
    data: _PreviewData, *, width: float = 8.8, min_height: float = 3.1, max_height: float = 8.5
) -> tuple[float, float]:
    """Pick a figure height matching the data aspect ratio (legend eats the rest)."""
    xs, ys = data.as_flat_xy()
    if not xs:
        return width, min_height
    span_x = max(xs) - min(xs)
    span_y = max(ys) - min(ys)
    if span_y <= 0.0:
        return width, min_height
    aspect = max(span_x / span_y, 0.15)
    height = width / aspect * 0.62 + 1.7
    return width, min(max(height, min_height), max_height)


def _render_1d_preview(data: _PreviewData, path: Path) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch, Rectangle

    figure = Figure(figsize=(8.8, 3.4), dpi=150)
    FigureCanvasAgg(figure)
    axes = figure.add_subplot(111)
    handles: list[Any] = []
    labels: list[str] = []

    scale = 1000.0  # render millimetres
    for index, (name, entry) in enumerate(data.subdomains.items()):
        colour = _COLORS[index % len(_COLORS)]
        xs = [point[0] * scale for polygon in entry["polys"] for point in polygon]
        if not xs:
            continue
        axes.add_patch(
            Rectangle(
                (min(xs), 0.0),
                max(xs) - min(xs),
                1.0,
                facecolor=colour,
                edgecolor="#222222",
                linewidth=1.0,
                alpha=0.85,
            )
        )
        axes.text(
            (min(xs) + max(xs)) / 2.0,
            0.5,
            name,
            ha="center",
            va="center",
            fontsize=9,
        )
        handles.append(Patch(facecolor=colour, label=f"Subdomain {name}"))
        labels.append(f"Subdomain {name}")

    for index, (name, entry) in enumerate(data.boundaries.items()):
        colour = _BC_COLORS[index % len(_BC_COLORS)]
        for polygon in entry["polys"]:
            for point in polygon:
                axes.axvline(point[0] * scale, color=colour, linewidth=2.6)
        handles.append(Line2D([0], [0], color=colour, linewidth=2.6, label=f"BC {name}"))
        labels.append(f"BC {name}")

    for name, entry in data.interfaces.items():
        for polygon in entry["polys"]:
            for point in polygon:
                axes.axvline(
                    point[0] * scale,
                    color=_INTERFACE_COLOR,
                    linewidth=2.8,
                    linestyle="--",
                )
        handles.append(
            Line2D(
                [0],
                [0],
                color=_INTERFACE_COLOR,
                linewidth=2.8,
                linestyle="--",
                label=f"Interface {name}",
            )
        )
        labels.append(f"Interface {name}")

    if data.zero_flux:
        for polygon in data.zero_flux.get("polys", ()):
            for point in polygon:
                axes.axvline(
                    point[0] * scale,
                    color="#6b7280",
                    linewidth=2.0,
                    linestyle=":",
                )
        handles.append(
            Line2D(
                [0],
                [0],
                color="#6b7280",
                linewidth=2.0,
                linestyle=":",
                label="Zero flux (uncovered)",
            )
        )
        labels.append("Zero flux (uncovered)")

    xs, _ = data.as_flat_xy()
    if xs:
        low, high = min(xs) * scale, max(xs) * scale
        padding = max((high - low) * 0.05, 1e-6)
        axes.set_xlim(low - padding, high + padding)
    axes.set_ylim(-0.12, 1.12)
    axes.set_yticks([])
    axes.set_xlabel("x [mm]")
    axes.set_title(
        f"1D conformal mesh verification - exterior coverage "
        f"{100.0 * data.exterior_coverage_fraction:.1f}%",
        fontsize=10,
    )
    axes.grid(True, axis="x", linestyle=":", linewidth=0.5, alpha=0.6)
    figure.subplots_adjust(left=0.06, right=0.99, top=0.90, bottom=0.34)
    figure.legend(
        handles,
        labels,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.01),
        ncol=3,
        fontsize=7.5,
        frameon=False,
    )
    figure.savefig(path, format="png", bbox_inches="tight", facecolor="white")


def _render_2d_preview(data: _PreviewData, path: Path) -> None:
    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.collections import PolyCollection
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    figure = Figure(figsize=_figure_size(data), dpi=150)
    FigureCanvasAgg(figure)
    axes = figure.add_subplot(111)
    handles: list[Any] = []
    labels: list[str] = []
    scale = 1000.0

    for index, (name, entry) in enumerate(data.subdomains.items()):
        colour = _COLORS[index % len(_COLORS)]
        polygons = [
            [(point[0] * scale, point[1] * scale) for point in polygon]
            for polygon in entry["polys"]
            if len(polygon) >= 3
        ]
        if polygons:
            axes.add_collection(
                PolyCollection(
                    polygons,
                    facecolors=colour,
                    edgecolors="#33415c",
                    linewidths=0.15,
                    alpha=0.9,
                )
            )
        handles.append(Patch(facecolor=colour, label=f"Subdomain {name}"))
        labels.append(f"Subdomain {name}")

    for index, (name, entry) in enumerate(data.boundaries.items()):
        colour = _BC_COLORS[index % len(_BC_COLORS)]
        for polygon in entry["polys"]:
            xs = [point[0] * scale for point in polygon]
            ys = [point[1] * scale for point in polygon]
            axes.plot(xs, ys, color=colour, linewidth=2.4, solid_capstyle="round")
        handles.append(Line2D([0], [0], color=colour, linewidth=2.4, label=f"BC {name}"))
        labels.append(f"BC {name}")

    for name, entry in data.interfaces.items():
        for polygon in entry["polys"]:
            xs = [point[0] * scale for point in polygon]
            ys = [point[1] * scale for point in polygon]
            axes.plot(
                xs,
                ys,
                color=_INTERFACE_COLOR,
                linewidth=2.8,
                linestyle="--",
                solid_capstyle="round",
            )
        handles.append(
            Line2D(
                [0],
                [0],
                color=_INTERFACE_COLOR,
                linewidth=2.8,
                linestyle="--",
                label=f"Interface {name}",
            )
        )
        labels.append(f"Interface {name}")

    if data.zero_flux:
        for polygon in data.zero_flux.get("polys", ()):
            axes.plot(
                [point[0] * scale for point in polygon],
                [point[1] * scale for point in polygon],
                color="#6b7280",
                linewidth=2.0,
                linestyle=":",
            )
        handles.append(
            Line2D(
                [0],
                [0],
                color="#6b7280",
                linewidth=2.0,
                linestyle=":",
                label="Zero flux (uncovered)",
            )
        )
        labels.append("Zero flux (uncovered)")

    xs, ys = data.as_flat_xy()
    if xs:
        low_x, high_x = min(xs) * scale, max(xs) * scale
        low_y, high_y = min(ys) * scale, max(ys) * scale
        pad_x = max((high_x - low_x) * 0.06, 1e-6)
        pad_y = max((high_y - low_y) * 0.10, 1e-6)
        axes.set_xlim(low_x - pad_x, high_x + pad_x)
        axes.set_ylim(low_y - pad_y, high_y + pad_y)
    axes.set_aspect("equal", adjustable="box")
    axes.set_xlabel("x [mm]")
    axes.set_ylabel("y [mm]")
    axes.set_title(
        f"2D conformal mesh verification - exterior coverage "
        f"{100.0 * data.exterior_coverage_fraction:.1f}% "
        f"(minSICN {data.quality.get('min_sicn', 0.0):.3f})",
        fontsize=10,
    )
    axes.grid(True, linestyle=":", linewidth=0.5, alpha=0.5)
    # ``mode="expand"`` across the full figure width: a multi-region model with
    # long interface names otherwise pushes the last legend column past the
    # saved canvas (``bbox_inches="tight"`` does not recover text that spills
    # out of an equal-width column).  The bottom margin follows the legend row
    # count so 4 columns of entries never sit under a band of dead space.
    legend_rows = max(1, math.ceil(len(labels) / 4))
    figure.subplots_adjust(
        left=0.09, right=0.99, top=0.90, bottom=min(0.42, 0.11 + 0.065 * legend_rows)
    )
    figure.legend(
        handles,
        labels,
        loc="lower center",
        bbox_to_anchor=(0.005, 0.005, 0.99, 0.10),
        ncol=4,
        mode="expand",
        fontsize=7.5,
        frameon=False,
    )
    figure.savefig(path, format="png", bbox_inches="tight", facecolor="white")


def _polydata(polygons: Sequence[Sequence[Sequence[float]]]):
    """Build a PyVista surface from coordinate polygons."""
    import pyvista as pv

    points: list[tuple[float, float, float]] = []
    faces: list[int] = []
    index: dict[tuple[float, float, float], int] = {}
    for polygon in polygons:
        if len(polygon) < 3:
            continue
        faces.append(len(polygon))
        for point in polygon:
            key = (float(point[0]), float(point[1]), float(point[2]) if len(point) > 2 else 0.0)
            if key not in index:
                index[key] = len(points)
                points.append(key)
            faces.append(index[key])
    if not faces:
        return None
    return pv.PolyData(np.asarray(points, dtype=float), np.asarray(faces, dtype=np.int64))


def _render_3d_pyvista(
    data: _PreviewData,
    path: Path,
    *,
    title: str,
    interfaces: bool,
    show_subdomains: bool = False,
) -> bool:
    import pyvista as pv

    pv.OFF_SCREEN = True
    shape = (1, 2) if show_subdomains else (1, 1)
    plotter = pv.Plotter(
        shape=shape,
        off_screen=True,
        window_size=(1500, 760) if show_subdomains else (1000, 720),
    )
    added = False
    try:
        if show_subdomains:
            plotter.subplot(0, 0)
            legend: list[list[str]] = []
            for index, (name, entry) in enumerate(data.subdomains.items()):
                poly = _polydata(entry.get("exterior_polys") or entry["polys"])
                if poly is None:
                    continue
                colour = _COLORS[index % len(_COLORS)]
                plotter.add_mesh(
                    poly,
                    color=colour,
                    opacity=1.0,
                    show_edges=True,
                    edge_color="#333333",
                    line_width=0.4,
                )
                legend.append([f"Subdomain {name}", colour])
                added = True
            if legend:
                plotter.add_legend(legend, bcolor="white", face="rectangle", loc="upper right")
            plotter.add_text("Subdomains", position="upper_left", font_size=10)
            plotter.camera_position = "iso"
            plotter.subplot(0, 1)

        legend = []
        for index, (name, entry) in enumerate(data.boundaries.items()):
            poly = _polydata(entry["polys"])
            if poly is None:
                continue
            colour = _BC_COLORS[index % len(_BC_COLORS)]
            plotter.add_mesh(
                poly,
                color=colour,
                opacity=1.0,
                show_edges=True,
                edge_color="#333333",
                line_width=0.4,
            )
            legend.append([f"BC {name}", colour])
            added = True
        if interfaces:
            for name, entry in data.interfaces.items():
                poly = _polydata(entry["polys"])
                if poly is None:
                    continue
                plotter.add_mesh(poly, color=_INTERFACE_COLOR, opacity=0.45, show_edges=False)
                legend.append([f"Interface {name}", _INTERFACE_COLOR])
                added = True
        if data.zero_flux:
            poly = _polydata(data.zero_flux.get("polys", ()))
            if poly is not None:
                plotter.add_mesh(
                    poly,
                    color="#9ca3af",
                    opacity=1.0,
                    show_edges=True,
                    edge_color="#4b5563",
                    line_width=0.4,
                )
                legend.append(["Zero flux (uncovered)", "#9ca3af"])
                added = True
        if not added:
            return False
        if legend:
            plotter.add_legend(legend, bcolor="white", face="rectangle", loc="upper right")
        if show_subdomains:
            plotter.add_text("Boundary conditions", position="upper_left", font_size=10)
        else:
            plotter.add_text(title, font_size=9)
        plotter.camera_position = "iso"
        path.parent.mkdir(parents=True, exist_ok=True)
        plotter.screenshot(str(path))
        return True
    finally:
        plotter.close()


def _render_3d_matplotlib(data: _PreviewData, path: Path, *, title: str) -> None:
    from mpl_toolkits.mplot3d.art3d import Poly3DCollection

    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch

    figure = Figure(figsize=(8.6, 6.2), dpi=150)
    FigureCanvasAgg(figure)
    axes = figure.add_subplot(111, projection="3d")
    handles: list[Any] = []
    scale = 1000.0
    for index, (name, entry) in enumerate(data.boundaries.items()):
        colour = _BC_COLORS[index % len(_BC_COLORS)]
        polygons = [
            [(point[0] * scale, point[1] * scale, point[2] * scale) for point in polygon]
            for polygon in entry["polys"]
            if len(polygon) >= 3
        ]
        if polygons:
            axes.add_collection3d(
                Poly3DCollection(polygons, facecolors=colour, edgecolors="#333333", linewidths=0.2)
            )
        handles.append(Patch(facecolor=colour, label=f"BC {name}"))
    for name, entry in data.interfaces.items():
        polygons = [
            [(point[0] * scale, point[1] * scale, point[2] * scale) for point in polygon]
            for polygon in entry["polys"]
            if len(polygon) >= 3
        ]
        if polygons:
            axes.add_collection3d(
                Poly3DCollection(
                    polygons,
                    facecolors=_INTERFACE_COLOR,
                    edgecolors=_INTERFACE_COLOR,
                    linewidths=0.2,
                    alpha=0.6,
                )
            )
        handles.append(
            Line2D([0], [0], color=_INTERFACE_COLOR, linewidth=2.5, label=f"Interface {name}")
        )
    if data.zero_flux:
        polygons = [
            [(point[0] * scale, point[1] * scale, point[2] * scale) for point in polygon]
            for polygon in data.zero_flux.get("polys", ())
            if len(polygon) >= 3
        ]
        if polygons:
            axes.add_collection3d(
                Poly3DCollection(
                    polygons,
                    facecolors="#9ca3af",
                    edgecolors="#4b5563",
                    linewidths=0.2,
                    alpha=0.8,
                )
            )
        handles.append(Patch(facecolor="#9ca3af", label="Zero flux (uncovered)"))
    xs, ys = data.as_flat_xy()
    zs = [
        point[2]
        for group in (data.subdomains, data.boundaries, data.interfaces)
        for entry in group.values()
        for polygon in entry["polys"]
        for point in polygon
        if len(point) > 2
    ]
    if xs:
        axes.set_xlim(min(xs) * scale, max(xs) * scale)
        axes.set_ylim(min(ys) * scale, max(ys) * scale)
    if zs:
        axes.set_zlim(min(zs) * scale, max(zs) * scale)
    axes.set_xlabel("x [mm]")
    axes.set_ylabel("y [mm]")
    axes.set_zlabel("z [mm]")
    axes.set_title(title, fontsize=10)
    if handles:
        figure.subplots_adjust(left=0.02, right=0.98, top=0.94, bottom=0.12)
        figure.legend(
            handles=handles,
            loc="lower center",
            bbox_to_anchor=(0.5, 0.01),
            ncol=3,
            fontsize=7.5,
            frameon=False,
        )
    figure.savefig(path, format="png", bbox_inches="tight", facecolor="white")


def _render_bc_preview(data: _PreviewData, path: Path) -> list[str]:
    warnings: list[str] = []
    title = (
        f"{data.dimension}D conformal mesh - exterior coverage "
        f"{100.0 * data.exterior_coverage_fraction:.1f}%"
    )
    if data.dimension == 1:
        _render_1d_preview(data, path)
    elif data.dimension == 2:
        _render_2d_preview(data, path)
    else:
        try:
            if not _render_3d_pyvista(
                data, path, title=title, interfaces=True, show_subdomains=True
            ):
                _render_3d_matplotlib(data, path, title=title)
        except Exception as exc:
            warnings.append(
                f"PyVista offscreen rendering failed ({exc}); fell back to Matplotlib"
            )
            _render_3d_matplotlib(data, path, title=title)
    return warnings


def _surface_field_callout_lines(data: _PreviewData) -> list[str]:
    lines: list[str] = []
    for binding in data.surface_field_bindings:
        if binding["kind"] == "interface":
            text = (
                f"{binding['field']} on interface {binding['region']} "
                f"(plus={binding.get('plus_domain')}, minus={binding.get('minus_domain')})"
            )
        else:
            text = f"{binding['field']} on exterior boundary {binding['region']}"
        if binding.get("side"):
            text += f" [side={binding['side']}]"
        lines.append(text)
    return lines


def _render_3d_surface_fields(data: _PreviewData, path: Path, *, title: str) -> bool:
    import pyvista as pv

    pv.OFF_SCREEN = True
    plotter = pv.Plotter(off_screen=True, window_size=(1000, 720))
    legend: list[list[str]] = []
    added = False
    try:
        for index, binding in enumerate(data.surface_field_bindings):
            poly = _polydata(binding["polys"])
            if poly is None:
                continue
            colour = _BC_COLORS[index % len(_BC_COLORS)]
            plotter.add_mesh(
                poly,
                color=colour,
                opacity=0.95,
                show_edges=True,
                edge_color="#333333",
                line_width=0.6,
            )
            legend.append([f"{binding['field']} @ {binding['region']}", colour])
            added = True
        if not added:
            return False
        if legend:
            plotter.add_legend(legend, bcolor="white", face="rectangle", loc="upper right")
        plotter.add_text(title, font_size=8)
        plotter.camera_position = "iso"
        path.parent.mkdir(parents=True, exist_ok=True)
        plotter.screenshot(str(path))
        return True
    finally:
        plotter.close()


def _render_interface_callout(data: _PreviewData, path: Path) -> list[str]:
    """Zoomed surface-field callout for interfaces *and* exterior boundaries."""
    bindings = data.surface_field_bindings
    if not bindings:
        return []
    warnings: list[str] = []
    scale = 1000.0
    lines = _surface_field_callout_lines(data)
    title = "Surface-field callout - " + "; ".join(lines)

    if data.dimension == 3:
        try:
            if _render_3d_surface_fields(data, path, title=title):
                return warnings
        except Exception as exc:
            warnings.append(
                f"PyVista surface-field callout failed ({exc}); fell back to Matplotlib"
            )
        _render_3d_matplotlib(data, path, title=title)
        return warnings

    from matplotlib.backends.backend_agg import FigureCanvasAgg
    from matplotlib.figure import Figure
    from matplotlib.lines import Line2D
    from matplotlib.patches import Patch, Rectangle

    active_points = [
        point for binding in bindings for polygon in binding["polys"] for point in polygon
    ]
    figure_height = 3.4
    if data.dimension == 2 and active_points:
        active_xs = [point[0] * scale for point in active_points]
        active_ys = [point[1] * scale for point in active_points]
        full_xs, full_ys = data.as_flat_xy()
        full_span_x = (max(full_xs) - min(full_xs)) * scale if full_xs else 0.0
        full_span_y = (max(full_ys) - min(full_ys)) * scale if full_ys else 0.0
        pad_x = max((max(active_xs) - min(active_xs)) * 0.15, full_span_x * 0.05, 1e-9)
        pad_y = max((max(active_ys) - min(active_ys)) * 0.50, full_span_y * 0.12, 1e-9)
        window_x = (max(active_xs) - min(active_xs)) + 2.0 * pad_x
        window_y = (max(active_ys) - min(active_ys)) + 2.0 * pad_y
        aspect = max(window_x / max(window_y, 1e-12), 0.15)
        figure_height = min(max(8.8 / aspect * 0.62 + 1.7, 3.0), 8.5)
    figure = Figure(figsize=(8.8, figure_height), dpi=150)
    FigureCanvasAgg(figure)
    axes = figure.add_subplot(111)
    handles: list[Any] = []
    labels: list[str] = []

    for index, (name, entry) in enumerate(data.subdomains.items()):
        colour = _COLORS[index % len(_COLORS)]
        if data.dimension == 2:
            from matplotlib.collections import PolyCollection

            polygons = [
                [(point[0] * scale, point[1] * scale) for point in polygon]
                for polygon in entry["polys"]
                if len(polygon) >= 3
            ]
            if polygons:
                axes.add_collection(
                    PolyCollection(
                        polygons, facecolors=colour, edgecolors="none", alpha=0.3
                    )
                )
        else:
            xs = [point[0] * scale for polygon in entry["polys"] for point in polygon]
            if xs:
                axes.add_patch(
                    Rectangle(
                        (min(xs), 0.0),
                        max(xs) - min(xs),
                        1.0,
                        facecolor=colour,
                        edgecolor="none",
                        alpha=0.3,
                    )
                )
        handles.append(Patch(facecolor=colour, alpha=0.3, label=f"Subdomain {name}"))
        labels.append(f"Subdomain {name}")

    # Full-mesh context in grey, then the active surface-field regions in colour.
    for entry in data.boundaries.values():
        if data.dimension == 2:
            for polygon in entry["polys"]:
                axes.plot(
                    [point[0] * scale for point in polygon],
                    [point[1] * scale for point in polygon],
                    color="#9ca3af",
                    linewidth=1.0,
                )
        else:
            for polygon in entry["polys"]:
                for point in polygon:
                    axes.axvline(point[0] * scale, color="#9ca3af", linewidth=1.0)
    for entry in data.interfaces.values():
        if data.dimension == 2:
            for polygon in entry["polys"]:
                axes.plot(
                    [point[0] * scale for point in polygon],
                    [point[1] * scale for point in polygon],
                    color="#9ca3af",
                    linewidth=1.2,
                    linestyle=":",
                )
        else:
            for polygon in entry["polys"]:
                for point in polygon:
                    axes.axvline(
                        point[0] * scale, color="#9ca3af", linewidth=1.2, linestyle=":"
                    )

    for index, binding in enumerate(bindings):
        colour = _BC_COLORS[index % len(_BC_COLORS)]
        if data.dimension == 2:
            for polygon in binding["polys"]:
                axes.plot(
                    [point[0] * scale for point in polygon],
                    [point[1] * scale for point in polygon],
                    color=colour,
                    linewidth=4.0,
                    solid_capstyle="round",
                )
        else:
            for polygon in binding["polys"]:
                for point in polygon:
                    axes.axvline(point[0] * scale, color=colour, linewidth=4.0)
        label = f"{binding['field']} on {binding['kind']} {binding['region']}"
        handles.append(Line2D([0], [0], color=colour, linewidth=4.0, label=label))
        labels.append(label)

    if active_points:
        active_xs = [point[0] * scale for point in active_points]
        active_ys = [point[1] * scale for point in active_points]
        full_xs, full_ys = data.as_flat_xy()
        full_span_x = (max(full_xs) - min(full_xs)) * scale if full_xs else 0.0
        full_span_y = (max(full_ys) - min(full_ys)) * scale if full_ys else 0.0
        pad_x = max((max(active_xs) - min(active_xs)) * 0.15, full_span_x * 0.05, 1e-9)
        pad_y = max((max(active_ys) - min(active_ys)) * 0.50, full_span_y * 0.12, 1e-9)
        axes.set_xlim(min(active_xs) - pad_x, max(active_xs) + pad_x)
        if data.dimension == 2:
            axes.set_ylim(min(active_ys) - pad_y, max(active_ys) + pad_y)
    if data.dimension == 2:
        axes.set_aspect("equal", adjustable="box")
        axes.set_xlabel("x [mm]")
        axes.set_ylabel("y [mm]")
    else:
        axes.set_ylim(-0.12, 1.12)
        axes.set_yticks([])
        axes.set_xlabel("x [mm]")
    axes.set_title(title, fontsize=8.5, wrap=True)
    axes.grid(True, linestyle=":", linewidth=0.5, alpha=0.5)
    figure.subplots_adjust(left=0.09, right=0.99, top=0.86, bottom=0.24)
    figure.legend(
        handles,
        labels,
        loc="lower center",
        bbox_to_anchor=(0.5, 0.01),
        ncol=3,
        fontsize=7.5,
        frameon=False,
    )
    figure.savefig(path, format="png", bbox_inches="tight", facecolor="white")
    return warnings


# ---------------------------------------------------------------------------
# Subdomain volumes
# ---------------------------------------------------------------------------
def _polygon_area_and_centroid_x(
    polygon: Sequence[Sequence[float]],
) -> tuple[float, float]:
    count = len(polygon)
    if count < 3:
        return 0.0, 0.0
    area = 0.0
    c_x = 0.0
    for index in range(count):
        x0, y0 = float(polygon[index][0]), float(polygon[index][1])
        x1, y1 = float(polygon[(index + 1) % count][0]), float(polygon[(index + 1) % count][1])
        cross = x0 * y1 - x1 * y0
        area += cross
        c_x += (x0 + x1) * cross
    area *= 0.5
    if abs(area) < 1e-30:
        return 0.0, 0.0
    return abs(area), c_x / (6.0 * area)


def _subdomain_volumes(
    report: TagResolutionReport,
    source: _GeometrySource,
    preview: _PreviewData,
) -> dict[str, float]:
    dimensions = report.dimension
    volumes: dict[str, float] = {}
    for name, record in report.subdomains.items():
        if dimensions == 3:
            volumes[name] = float(record.measure)
        elif dimensions == 2:
            if source.axisymmetric:
                entry = preview.subdomains.get(name, {})
                integral = 0.0
                for polygon in entry.get("polys", ()):  # type: ignore[union-attr]
                    area, centroid_x = _polygon_area_and_centroid_x(polygon)
                    integral += area * centroid_x
                volumes[name] = float(2.0 * math.pi * integral)
            elif source.thickness_m:
                volumes[name] = float(record.measure) * float(source.thickness_m)
        elif dimensions == 1 and source.cross_section_area_m2:
            volumes[name] = float(record.measure) * float(source.cross_section_area_m2)
    return volumes


# ---------------------------------------------------------------------------
# Public entry point
# ---------------------------------------------------------------------------
def generate_mesh(
    project_dir: str | Path,
    spec: ProjectSpec | Mapping[str, Any],
    geom: GeometryArtifact,
    mesh_size: float | None = None,
    local_refinements: list[dict[str, Any]] | None = None,
) -> MeshArtifact:
    """Build a conformal multi-region mesh and bind every declared BC/interface.

    Raises :class:`MeshBindingError` - before writing ``domain.msh`` - when a
    declaration cannot be bound to the geometry, when exterior facets are left
    uncovered (and ``spec.default_zero_flux`` is false), or when the generated
    mesh cannot be read back through DOLFINx with both cell and facet tags.
    """
    project = Path(project_dir).expanduser().resolve()
    spec_model = _coerce_spec(spec)
    if not spec_model.subdomains:
        raise MeshBindingError(
            "the spec declares no subdomains; at least one is required to tag cells"
        )
    mesh_dir = project / MESH_DIRNAME
    mesh_dir.mkdir(parents=True, exist_ok=True)
    msh_path = mesh_dir / MSH_FILENAME

    source = _load_geometry_source(project, spec_model, geom)
    dimension = source.dimension
    warnings: list[str] = list(source.warnings)
    refinements = list(local_refinements or [])

    body_name_map: dict[str, list[int]] = {}
    report: TagResolutionReport | None = None
    physical_tags: dict[str, dict[str, int]] = {}
    zero_flux_tag: int | None = None
    quality: dict[str, float] = {}
    preview = _PreviewData(
        dimension=dimension,
        coordinate_system=source.coordinate_system,
    )

    with _gmsh_session():
        body_name_map = _build_geometry(gmsh.model, source)
        report = resolve_tags(gmsh.model, dimension, spec_model, body_name_map)
        warnings.extend(report.warnings)
        # A surface species must live on a declared internal interface or an
        # exterior boundary; silently ignoring a typo would produce a mesh whose
        # Gate B review cannot represent the species.
        declared_surface_regions = {*report.interfaces, *report.boundaries}
        for surface_field in spec_model.surface_fields:
            if surface_field.interface not in declared_surface_regions:
                raise MeshBindingError(
                    f"surface field {surface_field.name!r} references "
                    f"{surface_field.interface!r}, which is neither a declared interface "
                    "nor a boundary on this mesh"
                )
        if mesh_size is None:
            resolved_mesh_size = _derive_mesh_size(report)
        else:
            resolved_mesh_size = float(mesh_size)
            if not math.isfinite(resolved_mesh_size) or resolved_mesh_size <= 0.0:
                raise MeshBindingError(
                    f"mesh_size must be finite and positive, got {mesh_size!r}"
                )

        physical_tags, zero_flux_tag = _assign_physical_groups(gmsh.model, report)
        _mesh_options(resolved_mesh_size)
        applied_refinements = _apply_local_refinements(
            report, refinements, resolved_mesh_size
        )
        gmsh.model.mesh.generate(dimension)
        quality = _collect_quality(dimension)

        coordinate_map = _node_coordinate_map()
        facet_dimension = max(dimension - 1, 0)
        context = report.context
        assert context is not None
        for name, tag in physical_tags["subdomains"].items():
            volume_tags = set(report.subdomains[name].tags)
            exterior_facets = [
                facet
                for facet in context.facet_tags
                if len(context.adjacency.get(facet, ())) == 1
                and context.adjacency[facet][0] in volume_tags
            ]
            preview.subdomains[name] = {
                "physical_tag": tag,
                # 3D cell polygons are never rendered; collecting them would
                # waste memory on large meshes. Exterior faces are enough.
                "polys": (
                    _collect_group_polys(dimension, tag, coordinate_map)
                    if dimension < 3
                    else []
                ),
                "exterior_polys": _collect_entity_polys(
                    facet_dimension, exterior_facets, coordinate_map
                ),
                "measure": report.subdomains[name].measure,
            }
        for name, tag in physical_tags["boundaries"].items():
            preview.boundaries[name] = {
                "physical_tag": tag,
                "polys": _collect_group_polys(facet_dimension, tag, coordinate_map),
                "measure": report.boundaries[name].measure,
            }
        for name, tag in physical_tags["interfaces"].items():
            preview.interfaces[name] = {
                "physical_tag": tag,
                "polys": _collect_group_polys(facet_dimension, tag, coordinate_map),
                "measure": report.interfaces[name].measure,
            }
        if zero_flux_tag is not None:
            preview.zero_flux = {
                "physical_tag": zero_flux_tag,
                "polys": _collect_group_polys(facet_dimension, zero_flux_tag, coordinate_map),
                "measure": 0.0,
            }
        preview.interface_sides = dict(report.interface_sides)
        preview.surface_fields = [field.name for field in spec_model.surface_fields]
        bindings: list[dict[str, Any]] = []
        for surface_field in spec_model.surface_fields:
            region = surface_field.interface
            if region in preview.interfaces:
                entry = preview.interfaces[region]
                sides = report.interface_sides.get(region, {})
                bindings.append(
                    {
                        "field": surface_field.name,
                        "region": region,
                        "kind": "interface",
                        "side": (sides.get("species_sides") or {}).get(
                            surface_field.name, ""
                        ),
                        "plus_domain": sides.get("plus_domain"),
                        "minus_domain": sides.get("minus_domain"),
                        "polys": entry["polys"],
                    }
                )
            else:
                bindings.append(
                    {
                        "field": surface_field.name,
                        "region": region,
                        "kind": "boundary",
                        "side": "",
                        "plus_domain": None,
                        "minus_domain": None,
                        "polys": preview.boundaries[region]["polys"],
                    }
                )
        preview.surface_field_bindings = bindings
        preview.quality = dict(quality)
        preview.exterior_coverage_fraction = report.exterior_coverage_fraction
        gmsh.write(str(msh_path))

    assert report is not None
    facet_dimension = max(dimension - 1, 0)

    # DOLFINx must be able to read the mesh back with both tag arrays.
    verification = _verify_with_dolfinx(
        msh_path,
        dimension,
        [physical_tags["subdomains"][name] for name in report.subdomains],
        [
            *[physical_tags["boundaries"][name] for name in report.boundaries],
            *[physical_tags["interfaces"][name] for name in report.interfaces],
            *([zero_flux_tag] if zero_flux_tag is not None else []),
        ],
    )

    # Cross-check BC and surface-field references against declared groups.
    known_regions = {*report.boundaries, *report.interfaces}
    for boundary_condition in spec_model.bcs:
        if boundary_condition.boundary not in known_regions:
            warnings.append(
                f"BC for field {boundary_condition.field!r} references "
                f"{boundary_condition.boundary!r}, which is not a declared boundary or "
                "interface on this mesh"
            )
    warnings = list(dict.fromkeys(warnings))

    subdomain_volumes = _subdomain_volumes(report, source, preview)
    tagged_measures: dict[str, float] = {}
    for records in (report.subdomains, report.boundaries, report.interfaces):
        for name, record in records.items():
            tagged_measures[name] = float(record.measure)

    # Enrich each interface side record with the physical tags downstream
    # adapters (FenicsxMixedDomainSensorAdapter, SweepRunner) resolve directly.
    interface_sides: dict[str, dict[str, Any]] = {}
    for name, sides in report.interface_sides.items():
        enriched = dict(sides)
        enriched["physical_tag"] = physical_tags["interfaces"][name]
        enriched["plus_tag"] = physical_tags["subdomains"].get(sides["plus_domain"], 0)
        enriched["minus_tag"] = physical_tags["subdomains"].get(sides["minus_domain"], 0)
        interface_sides[name] = enriched

    predicate_report = report.as_dict()
    predicate_report["interface_sides"] = {
        name: dict(sides) for name, sides in interface_sides.items()
    }
    predicate_report["zero_flux"]["physical_tag"] = zero_flux_tag
    predicate_report["local_refinements"] = applied_refinements
    predicate_report["mesh_size"] = resolved_mesh_size
    predicate_report["dolfinx"] = verification
    predicate_report["surface_fields"] = [
        {
            "field": binding["field"],
            "region": binding["region"],
            "kind": binding["kind"],
            "side": binding["side"],
        }
        for binding in preview.surface_field_bindings
    ]
    predicate_report["source"] = {
        "kind": source.kind,
        "cad_unit": source.cad_unit,
        "coordinate_system": source.coordinate_system,
        "step_path": str(source.step_path) if source.step_path is not None else None,
        "body_names": list(source.body_names),
    }

    semantic = {
        "dimension": dimension,
        "physical_tags": physical_tags,
        "zero_flux_tag": zero_flux_tag,
        "tagged_measures": {
            name: _rounded(value) for name, value in sorted(tagged_measures.items())
        },
        "exterior_coverage_fraction": _rounded(report.exterior_coverage_fraction),
        "n_cells": int(quality.get("n_cells", 0)),
        "n_nodes": int(quality.get("n_nodes", 0)),
        "quality": {
            key: _rounded(value)
            for key, value in sorted(quality.items())
            if key not in {"n_cells", "n_elements", "n_nodes"}
        },
    }
    mesh_bytes = msh_path.read_bytes()
    mesh_file_sha256 = hashlib.sha256(mesh_bytes).hexdigest()
    # Recorded so Gate B can prove the on-disk domain.msh is still the one that
    # was approved (mesh_hash is a semantic hash; this is the raw file digest).
    predicate_report["mesh_file_sha256"] = mesh_file_sha256
    predicate_report["cad_file_sha256"] = dict(geom.file_sha256 or {})
    digest = hashlib.sha256()
    digest.update(mesh_bytes)
    digest.update(
        json.dumps(semantic, sort_keys=True, separators=(",", ":"), default=str).encode(
            "utf-8"
        )
    )
    mesh_hash = digest.hexdigest()

    bc_preview_path = mesh_dir / BC_PREVIEW_FILENAME
    warnings.extend(_render_bc_preview(preview, bc_preview_path))

    interface_callout_path: Path | None = None
    if spec_model.surface_fields:
        interface_callout_path = mesh_dir / INTERFACE_CALLOUT_FILENAME
        warnings.extend(_render_interface_callout(preview, interface_callout_path))

    submeshes_payload = {
        "schema_version": SCHEMA_VERSION,
        "dimension": dimension,
        "coordinate_system": source.coordinate_system,
        "msh_path": f"{MESH_DIRNAME}/{MSH_FILENAME}",
        "mesh_hash": mesh_hash,
        "mesh_file_sha256": mesh_file_sha256,
        "mesh_size": resolved_mesh_size,
        "local_refinements": applied_refinements,
        "geometry": {
            "kind": source.kind,
            "cad_unit": source.cad_unit,
            "geometry_hash": geom.geometry_hash,
            "body_names": list(source.body_names),
            "step_path": str(source.step_path) if source.step_path is not None else None,
        },
        "physical_tags": physical_tags,
        "parent_physical_tags": {
            "subdomains": dict(physical_tags["subdomains"]),
            "boundaries": dict(physical_tags["boundaries"]),
            "interfaces": dict(physical_tags["interfaces"]),
        },
        "subdomains": {
            name: {
                "physical_tag": physical_tags["subdomains"][name],
                "dimension": dimension,
                **report.subdomains[name].as_dict(),
            }
            for name in report.subdomains
        },
        "boundaries": {
            name: {
                "physical_tag": physical_tags["boundaries"][name],
                "dimension": facet_dimension,
                **report.boundaries[name].as_dict(),
            }
            for name in report.boundaries
        },
        "interfaces": {
            name: {
                "physical_tag": physical_tags["interfaces"][name],
                "dimension": facet_dimension,
                **report.interfaces[name].as_dict(),
                "plus_domain": interface_sides[name]["plus_domain"],
                "minus_domain": interface_sides[name]["minus_domain"],
                "plus_tag": interface_sides[name]["plus_tag"],
                "minus_tag": interface_sides[name]["minus_tag"],
                "species_sides": dict(interface_sides[name]["species_sides"]),
                "coupling": interface_sides[name]["coupling"],
            }
            for name in report.interfaces
        },
        "interface_sides": {
            name: dict(sides) for name, sides in interface_sides.items()
        },
        "surface_fields": [
            {
                "field": binding["field"],
                "region": binding["region"],
                "kind": binding["kind"],
                "side": binding["side"],
            }
            for binding in preview.surface_field_bindings
        ],
        "tagged_measures": {
            name: _rounded(value) for name, value in tagged_measures.items()
        },
        "subdomain_volumes": {
            name: _rounded(value) for name, value in subdomain_volumes.items()
        },
        "predicate_report": predicate_report,
        "exterior_coverage": predicate_report["exterior_coverage"],
        "zero_flux": {
            "physical_tag": zero_flux_tag,
            "facet_count": len(report.zero_flux_facets),
            "facets": list(report.zero_flux_facets),
        },
        "quality": {key: _rounded(value) for key, value in quality.items()},
        "warnings": list(warnings),
        "created_at": utcnow().isoformat(),
    }
    submeshes_path = mesh_dir / SUBMESHES_FILENAME
    _write_json(submeshes_path, submeshes_payload)

    return MeshArtifact(
        mesh_hash=mesh_hash,
        msh_path=msh_path,
        submeshes_path=submeshes_path,
        dimension=dimension,
        subdomain_tags={
            name: physical_tags["subdomains"][name] for name in report.subdomains
        },
        boundary_tags={
            name: physical_tags["boundaries"][name] for name in report.boundaries
        },
        interface_tags={
            name: physical_tags["interfaces"][name] for name in report.interfaces
        },
        interface_sides={name: dict(sides) for name, sides in interface_sides.items()},
        tagged_measures=tagged_measures,
        subdomain_volumes=subdomain_volumes,
        quality=quality,
        exterior_coverage_fraction=float(report.exterior_coverage_fraction),
        predicate_report=predicate_report,
        mesh_size=resolved_mesh_size,
        local_refinements=applied_refinements,
        bc_preview_png=bc_preview_path,
        interface_callout_png=interface_callout_path,
        warnings=warnings,
    )


def _rounded(value: Any, digits: int = 12) -> float:
    try:
        return float(f"{float(value):.{digits}g}")
    except (TypeError, ValueError):
        return 0.0
