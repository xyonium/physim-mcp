"""Declarative, name-based Gmsh entity predicates for BC/interface binding.

A :class:`~physim_mcp.schemas.spec.ProjectSpec` never records Gmsh tags: it
declares *semantic* regions (``Substrate``, ``CatalyticInterface``, ...) and
leaves tag discovery to this module.  That keeps a project portable across
geometry rebuilds, and lets the mesher prove - before it meshes - that every
declared region really exists on the current CAD model.

Supported predicate shapes::

    {"type": "volume_by_name", "name": "SensingFilm"}
    {"name": "SensingFilm"}                       # implied volume_by_name
    {}                                            # fall back to the declared name
    {"type": "plane", "axis": "z"|"y"|"x"|"r",
     "position": "min"|"max"|0.001, "tol": 1e-9, "bodies": ["Substrate"]}
    {"type": "bbox", "min": [x0, y0, z0], "max": [x1, y1, z1], "tol": 1e-9}
    {"type": "interface", "between": ["SensingFilm", "Substrate"]}
    {"type": "cylinder", "axis": "z", "origin": [x, y, z], "radius": 1e-3,
     "tol": 1e-9, "z_min": 0.0, "z_max": 2e-3}
    {"type": "sphere", "center": [x, y, z], "radius": 1e-3, "tol": 1e-9}

Geometric membership is evaluated on the *corner points* of each candidate
entity (recursively collected through ``gmsh.model.getBoundary``), not on its
OCC bounding box: OCC inflates boxes by its own tolerance (~1e-7 model units),
which is larger than the features of MEMS-scale models.  Corner points are
exact, so a ``plane`` predicate is a precise test.

:func:`resolve_tags` is the strict gate the mesher calls: every declared
subdomain/boundary/interface must match at least one entity, declared groups may
not overlap, interfaces must be shared by exactly the declared plus/minus
domains, and every exterior facet must be covered by a declared boundary unless
``spec.default_zero_flux`` is true.  Violations raise :class:`MeshBindingError`.
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

__all__ = [
    "MeshBindingError",
    "MatchRecord",
    "PredicateContext",
    "TagResolutionReport",
    "build_predicate_context",
    "match_predicate",
    "normalise_entity_name",
    "resolve_tags",
]

_MEASURE_KIND = {3: "volume", 2: "area", 1: "length", 0: "point"}
_AXIS_INDEX = {"x": 0, "y": 1, "z": 2}
_DIMENSION_NAMES = {1: "point", 2: "curve", 3: "surface"}


class MeshBindingError(RuntimeError):
    """A declared region, BC, or interface could not be bound to the CAD model."""


# ---------------------------------------------------------------------------
# Small helpers
# ---------------------------------------------------------------------------
def normalise_entity_name(name: Any) -> str:
    """Strip STEP/CAD name decoration (``"Shapes/Substrate"`` -> ``"Substrate"``)."""
    text = str(name or "").strip()
    if not text:
        return ""
    return text.split("/")[-1].strip()


def _name_key(name: Any) -> str:
    return normalise_entity_name(name).casefold()


def _as_point(value: Any, *, context: str) -> tuple[float, float, float]:
    if isinstance(value, (str, bytes)) or not isinstance(value, Sequence):
        raise MeshBindingError(f"{context}: expected a coordinate list, got {value!r}")
    values = [float(item) for item in value]
    if any(not math.isfinite(item) for item in values):
        raise MeshBindingError(f"{context}: coordinates must be finite, got {value!r}")
    if len(values) == 2:
        values.append(0.0)
    if len(values) != 3:
        raise MeshBindingError(f"{context}: expected 2 or 3 coordinates, got {value!r}")
    return values[0], values[1], values[2]


def _as_finite_float(value: Any, *, context: str) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float, str)):
        raise MeshBindingError(f"{context}: expected a number, got {value!r}")
    try:
        result = float(value)
    except (TypeError, ValueError):
        raise MeshBindingError(f"{context}: expected a number, got {value!r}") from None
    if not math.isfinite(result):
        raise MeshBindingError(f"{context}: expected a finite number, got {value!r}")
    return result


def _as_tolerance(predicate: Mapping[str, Any], default: float, *, context: str) -> float:
    raw = predicate.get("tol", predicate.get("tolerance"))
    if raw is None:
        return max(default, 1e-12)
    tolerance = _as_finite_float(raw, context=f"{context} tol")
    if tolerance < 0.0:
        raise MeshBindingError(f"{context}: tol must be >= 0, got {raw!r}")
    return max(tolerance, 1e-15)


@dataclass(frozen=True)
class MatchRecord:
    """The entities and SI measure matched by one declared group."""

    tags: tuple[int, ...]
    measure: float = 0.0
    measure_kind: str = ""

    @property
    def matched(self) -> int:
        return len(self.tags)

    def as_dict(self) -> dict[str, Any]:
        return {
            "matched": len(self.tags),
            "entities": list(self.tags),
            "measure": float(self.measure),
            "measure_kind": self.measure_kind,
        }


# ---------------------------------------------------------------------------
# Predicate context
# ---------------------------------------------------------------------------
@dataclass
class PredicateContext:
    """A cached view of the Gmsh model used by every predicate evaluation."""

    model: Any
    dimension: int
    entity_names: dict[int, str] = field(default_factory=dict)
    name_to_tags: dict[str, tuple[int, ...]] = field(default_factory=dict)
    dim_tags: tuple[int, ...] = ()
    facet_tags: tuple[int, ...] = ()
    adjacency: dict[int, tuple[int, ...]] = field(default_factory=dict)
    _points: dict[tuple[int, int], tuple[tuple[float, float, float], ...]] = field(
        default_factory=dict, repr=False
    )
    _point_tags: dict[tuple[int, int], tuple[int, ...]] = field(
        default_factory=dict, repr=False
    )
    _types: dict[tuple[int, int], str] = field(default_factory=dict, repr=False)
    _reference_length: float | None = field(default=None, repr=False)

    @property
    def facet_dimension(self) -> int:
        """Codimension-1 entity dimension (0 for 1D meshes)."""
        return max(self.dimension - 1, 0)

    def entity_type(self, dim: int, tag: int) -> str:
        """OCC geometry type (``"Plane"``, ``"Cylinder"``, ``"Sphere"``, ...)."""
        key = (dim, tag)
        if key not in self._types:
            try:
                self._types[key] = str(self.model.getType(dim, tag))
            except Exception:  # pragma: no cover - exotic kernels without type info
                self._types[key] = ""
        return self._types[key]

    def point_tags(self, dim: int, tag: int) -> tuple[int, ...]:
        """All 0D point tags composing an entity (used for local mesh sizes)."""
        key = (int(dim), int(tag))
        if key not in self._point_tags:
            if dim == 0:
                self._point_tags[key] = (int(tag),)
            else:
                try:
                    boundary = self.model.getBoundary(
                        [(int(dim), int(tag))],
                        combined=False,
                        oriented=False,
                        recursive=True,
                    )
                except Exception:  # pragma: no cover - defensive
                    boundary = ()
                self._point_tags[key] = tuple(
                    sorted(
                        {
                            int(boundary_tag)
                            for boundary_dim, boundary_tag in boundary
                            if boundary_dim == 0
                        }
                    )
                )
        return self._point_tags[key]

    def boundary_points(self, dim: int, tag: int) -> tuple[tuple[float, float, float], ...]:
        """Exact corner points of an entity, collected recursively down to points."""
        key = (dim, tag)
        if key not in self._points:
            points: list[tuple[float, float, float]] = []
            for point_tag in self.point_tags(dim, tag):
                try:
                    coordinates = self.model.getValue(0, point_tag, [])
                except Exception:  # pragma: no cover - defensive
                    continue
                if len(coordinates) >= 3:
                    points.append(
                        (
                            float(coordinates[0]),
                            float(coordinates[1]),
                            float(coordinates[2]),
                        )
                    )
            if not points:
                points.extend(_bbox_corners(self._raw_bbox(dim, tag)))
            self._points[key] = tuple(points)
        return self._points[key]

    def _raw_bbox(self, dim: int, tag: int) -> tuple[float, float, float, float, float, float]:
        try:
            values = self.model.getBoundingBox(dim, tag)
        except Exception:  # pragma: no cover - defensive
            return (0.0, 0.0, 0.0, 0.0, 0.0, 0.0)
        return tuple(float(value) for value in values)  # type: ignore[return-value]

    def occ_bbox(
        self, dim: int, tag: int
    ) -> tuple[float, float, float, float, float, float]:
        """Raw OCC bounding box (inflated by OCC's own ~1e-7 model-unit tolerance)."""
        return self._raw_bbox(int(dim), int(tag))

    def bbox(self, dim: int, tag: int) -> tuple[float, float, float, float, float, float]:
        """Tight bounding box derived from exact corner points."""
        points = self.boundary_points(dim, tag)
        if not points:
            return self._raw_bbox(dim, tag)
        xs = [point[0] for point in points]
        ys = [point[1] for point in points]
        zs = [point[2] for point in points]
        return (min(xs), min(ys), min(zs), max(xs), max(ys), max(zs))

    def entity_name(self, tag: int) -> str:
        return self.entity_names.get(int(tag), "")

    @property
    def reference_length(self) -> float:
        """Model diagonal, used for default geometric tolerances."""
        if self._reference_length is None:
            points = [
                point
                for tag in self.dim_tags
                for point in self.boundary_points(self.dimension, tag)
            ]
            if not points:
                points = [
                    point
                    for tag in self.facet_tags
                    for point in self.boundary_points(self.facet_dimension, tag)
                ]
            if points:
                xs = [point[0] for point in points]
                ys = [point[1] for point in points]
                zs = [point[2] for point in points]
                diagonal = math.dist((min(xs), min(ys), min(zs)), (max(xs), max(ys), max(zs)))
            else:
                diagonal = 1.0
            self._reference_length = max(diagonal, 1e-12)
        return self._reference_length

    def default_tolerance(self) -> float:
        return max(1e-12, 1e-9 * self.reference_length)

    def tags_by_name(self, name: Any) -> tuple[int, ...]:
        return self.name_to_tags.get(_name_key(name), ())


def _bbox_corners(bbox: Sequence[float]) -> list[tuple[float, float, float]]:
    xmin, ymin, zmin, xmax, ymax, zmax = bbox
    return [
        (x, y, z)
        for x in (xmin, xmax)
        for y in (ymin, ymax)
        for z in (zmin, zmax)
    ]


def build_predicate_context(
    model: Any,
    dimension: int,
    body_name_map: Mapping[str, Iterable[int]] | None = None,
    *,
    entity_names: Mapping[int, str] | None = None,
) -> PredicateContext:
    """Snapshot the model's entities, adjacency, names and geometry.

    ``body_name_map`` maps declared body names to the ``dimension``-dimensional
    entity tags that realise them (usually from the fragment mapping); names
    embedded in the CAD file are read as a secondary source.
    """
    dimension = int(dimension)
    if dimension not in (1, 2, 3):
        raise MeshBindingError(f"dimension must be 1, 2 or 3, got {dimension!r}")
    dim_tags = tuple(sorted(int(tag) for _, tag in model.getEntities(dimension)))
    facet_dimension = max(dimension - 1, 0)
    facet_tags = tuple(sorted(int(tag) for _, tag in model.getEntities(facet_dimension)))

    adjacency: dict[int, list[int]] = {tag: [] for tag in facet_tags}
    for dim_tag in dim_tags:
        try:
            boundary = model.getBoundary(
                [(dimension, dim_tag)], combined=False, oriented=False
            )
        except Exception:  # pragma: no cover - defensive
            boundary = ()
        for boundary_dim, boundary_tag in boundary:
            boundary_tag = int(boundary_tag)
            if boundary_dim == facet_dimension and boundary_tag in adjacency:
                adjacency[boundary_tag].append(dim_tag)

    names: dict[int, str] = {}
    for tag in dim_tags:
        raw_name = ""
        if entity_names and tag in entity_names:
            raw_name = entity_names[tag]
        else:
            try:
                raw_name = model.getEntityName(dimension, tag)
            except Exception:  # pragma: no cover - defensive
                raw_name = ""
        normalised = normalise_entity_name(raw_name)
        if normalised:
            names[tag] = normalised
    if entity_names:
        for tag, raw_name in entity_names.items():
            normalised = normalise_entity_name(raw_name)
            if normalised:
                names[int(tag)] = normalised

    name_to_tags: dict[str, list[int]] = {}
    for tag, name in names.items():
        name_to_tags.setdefault(_name_key(name), []).append(tag)
    for declared_name, tags in (body_name_map or {}).items():
        key = _name_key(declared_name)
        bucket = name_to_tags.setdefault(key, [])
        for tag in tags:
            tag = int(tag)
            if tag not in bucket:
                bucket.append(tag)
            names.setdefault(tag, normalise_entity_name(declared_name))
    for bucket in name_to_tags.values():
        bucket.sort()

    return PredicateContext(
        model=model,
        dimension=dimension,
        entity_names=names,
        name_to_tags={key: tuple(tags) for key, tags in name_to_tags.items()},
        dim_tags=dim_tags,
        facet_tags=facet_tags,
        adjacency={tag: tuple(tags) for tag, tags in adjacency.items()},
    )


# ---------------------------------------------------------------------------
# Individual predicate evaluation
# ---------------------------------------------------------------------------
def _infer_kind(predicate: Mapping[str, Any]) -> str:
    raw = predicate.get("type", predicate.get("kind"))
    if raw:
        return str(raw).strip().lower().replace("-", "_")
    if "between" in predicate:
        return "interface"
    if "min" in predicate and "max" in predicate:
        return "bbox"
    if "position" in predicate:
        return "plane"
    if "radius" in predicate:
        return "cylinder" if "axis" in predicate else "sphere"
    if "name" in predicate or "body" in predicate or "volume" in predicate:
        return "volume_by_name"
    return ""


def _resolve_declared_bodies(
    context: PredicateContext, bodies: Iterable[Any], *, context_label: str
) -> frozenset[int]:
    allowed: set[int] = set()
    for body in bodies:
        tags = context.tags_by_name(body)
        if not tags:
            raise MeshBindingError(
                f"{context_label}: bodies entry {body!r} matched 0 subdomains; "
                f"known bodies are {sorted(set(context.entity_names.values()))}"
            )
        allowed.update(tags)
    return frozenset(allowed)


def _candidate_tags(context: PredicateContext, target_dim: int) -> tuple[int, ...]:
    if target_dim == context.dimension:
        return context.dim_tags
    if target_dim == context.facet_dimension:
        return context.facet_tags
    return tuple(
        sorted(int(tag) for dim, tag in context.model.getEntities(target_dim))
    )


def _match_volume_by_name(
    context: PredicateContext,
    predicate: Mapping[str, Any],
    *,
    target_dim: int,
    default_name: str | None,
) -> list[int]:
    if target_dim != context.dimension:
        raise MeshBindingError(
            "volume_by_name may only select "
            f"{context.dimension}D subdomains, not {target_dim}D entities"
        )
    name = predicate.get("name", predicate.get("body", predicate.get("volume")))
    if name is None or not str(name).strip():
        name = default_name
    if name is None or not str(name).strip():
        raise MeshBindingError(
            "volume_by_name predicate needs a 'name' (or a declared subdomain name)"
        )
    return list(context.tags_by_name(name))


def _axis_coordinate(
    point: Sequence[float], axis: str, origin: Sequence[float]
) -> float:
    if axis == "r":
        if len(point) >= 2:
            return math.hypot(point[0] - origin[0], point[1] - origin[1])
        return abs(point[0] - origin[0])
    index = _AXIS_INDEX[axis]
    return point[index] - origin[index]


_PLANAR_3D_TYPES = {"plane", "unknown"}
_CURVED_1D_TYPES = (
    "circle",
    "ellipse",
    "parabola",
    "hyperbola",
    "bspline",
    "bezier",
)
#: OCC pads every ``getBoundingBox`` result by roughly 1e-7 model units.  The
#: planarity check must allow for that pad or a genuine plane at the target
#: coordinate would be rejected by its own kernel tolerance.
_OCC_BBOX_PAD = 2.0e-7


def _center_of_mass(
    context: PredicateContext, dim: int, tag: int
) -> tuple[float, float, float] | None:
    try:
        values = context.model.occ.getCenterOfMass(int(dim), int(tag))
    except Exception:  # pragma: no cover - defensive for exotic kernels
        return None
    if values is None or len(values) < 3:
        return None
    return (float(values[0]), float(values[1]), float(values[2]))


def _bbox_axis_extent(
    context: PredicateContext,
    dim: int,
    tag: int,
    axis: str,
    origin: Sequence[float],
) -> tuple[float, float]:
    """Extent of the raw OCC bounding box along a plane's normal coordinate."""
    bbox = context.occ_bbox(dim, tag)
    if axis != "r":
        index = _AXIS_INDEX[axis]
        return bbox[index], bbox[index + 3]
    # axis "r": use the radial distance of the eight padded box corners.
    radii = [
        math.hypot(point[0] - origin[0], point[1] - origin[1])
        for point in _bbox_corners(bbox)
    ]
    return min(radii), max(radii)


def _plane_matches_entity(
    context: PredicateContext,
    dim: int,
    tag: int,
    axis: str,
    origin: Sequence[float],
    target: float,
    tolerance: float,
) -> bool:
    """Conservative planarity test for one candidate entity.

    Corner points alone are not enough: a cylindrical wall's seam vertices can
    all lie on ``x = r`` although the wall spans ``-r .. r``, and a 2D circular
    arc can have both endpoints on ``y = 0`` while bulging far away from it.

    The entity's real bounding extent (from ``gmsh.model.getBoundingBox``) must
    be thin around the target, its centre of mass must lie on the plane, and
    known curved OCC types are rejected outright.  When the kernel reports no
    type, the bbox/centre-of-mass evidence has to carry the decision; a missing
    centre of mass is only tolerated for an explicit OCC ``Plane``.
    """
    points = context.boundary_points(dim, tag)
    if not points:
        return False
    if not all(
        abs(_axis_coordinate(point, axis, origin) - target) <= tolerance
        for point in points
    ):
        return False
    if dim == 0:
        return True

    axis_min, axis_max = _bbox_axis_extent(context, dim, tag, axis, origin)
    bbox_tolerance = max(tolerance, _OCC_BBOX_PAD)
    if abs(axis_min - target) > bbox_tolerance:
        return False
    if abs(axis_max - target) > bbox_tolerance:
        return False
    if axis_max - axis_min > 2.0 * bbox_tolerance:
        return False

    entity_type = context.entity_type(dim, tag).strip().lower()
    if dim == 2:
        # 3D faces: only an OCC plane (or a kernel without type information)
        # can be a boundary plane.
        if entity_type and entity_type not in _PLANAR_3D_TYPES:
            return False
    elif dim == 1:
        # 2D curves: arcs/ellipses/BSplines can share both endpoints on a
        # plane while the curve itself leaves it.
        if any(kind in entity_type for kind in _CURVED_1D_TYPES):
            return False
        if entity_type and entity_type not in {"line", "trimmedcurve", "unknown"}:
            return False

    center = _center_of_mass(context, dim, tag)
    if center is None:
        # Without a centre of mass, planarity is unproven unless OCC explicitly
        # told us this is a Plane.
        return entity_type == "plane"
    center_coordinate = _axis_coordinate(center, axis, origin)
    return abs(center_coordinate - target) <= tolerance


def _match_plane(
    context: PredicateContext, predicate: Mapping[str, Any], *, target_dim: int
) -> list[int]:
    axis = str(predicate.get("axis", "x")).strip().lower()
    if axis not in {*_AXIS_INDEX, "r"}:
        raise MeshBindingError(f"plane predicate axis must be x/y/z/r, got {axis!r}")
    default_tol = context.default_tolerance()
    tolerance = _as_tolerance(predicate, default_tol, context="plane predicate")
    origin = _as_point(predicate.get("origin", (0.0, 0.0, 0.0)), context="plane predicate")
    candidates = _candidate_tags(context, target_dim)
    bodies = predicate.get("bodies")
    allowed = (
        _resolve_declared_bodies(context, bodies, context_label="plane predicate")
        if bodies
        else None
    )

    raw_position = predicate.get("position", predicate.get("value"))
    if raw_position is None:
        raise MeshBindingError("plane predicate needs 'position' ('min', 'max' or a number)")

    def qualifies(tag: int) -> bool:
        if allowed is not None and target_dim == context.facet_dimension:
            if not set(context.adjacency.get(tag, ())) & allowed:
                return False
        return True

    if isinstance(raw_position, str):
        mode = raw_position.strip().lower()
        if mode not in {"min", "max"}:
            raise MeshBindingError(
                f"plane position must be 'min', 'max' or a number, got {raw_position!r}"
            )
        coordinates = [
            _axis_coordinate(point, axis, origin)
            for tag in candidates
            if qualifies(tag)
            for point in context.boundary_points(target_dim, tag)
        ]
        if not coordinates:
            return []
        target = min(coordinates) if mode == "min" else max(coordinates)
        effective_tol = max(tolerance, default_tol)
    else:
        target = _as_finite_float(raw_position, context="plane predicate position")
        effective_tol = tolerance

    matched: list[int] = []
    for tag in candidates:
        if not qualifies(tag):
            continue
        if _plane_matches_entity(
            context, target_dim, tag, axis, origin, target, effective_tol
        ):
            matched.append(tag)
    return matched


def _bbox_bounds(
    raw: Any, *, context: str
) -> tuple[float, float, float]:
    if isinstance(raw, (str, bytes)) or not isinstance(raw, Sequence):
        raise MeshBindingError(
            f"{context}: expected a coordinate list, got {raw!r}"
        )
    if not 1 <= len(raw) <= 3:
        raise MeshBindingError(
            f"{context}: expected 1 to 3 coordinates, got {raw!r}"
        )
    values = [_as_finite_float(item, context=context) for item in raw]
    return (values[0], values[1] if len(values) > 1 else 0.0, values[2] if len(values) > 2 else 0.0)


def _match_bbox(
    context: PredicateContext, predicate: Mapping[str, Any], *, target_dim: int
) -> list[int]:
    raw_min = predicate.get("min")
    raw_max = predicate.get("max")
    if raw_min is None or raw_max is None:
        raise MeshBindingError("bbox predicate needs 'min' and 'max'")
    lower = _bbox_bounds(raw_min, context="bbox predicate min")
    upper = _bbox_bounds(raw_max, context="bbox predicate max")
    supplied_axes = len(raw_min)  # 1, 2 or 3 supplied coordinates
    if supplied_axes != len(raw_max):
        raise MeshBindingError(
            f"bbox predicate min {raw_min!r} and max {raw_max!r} must have the same length"
        )
    if any(low > high for low, high in zip(lower, upper)):
        raise MeshBindingError(f"bbox predicate min {raw_min!r} exceeds max {raw_max!r}")
    tolerance = _as_tolerance(
        predicate, context.default_tolerance(), context="bbox predicate"
    )
    # Only constrain the axes the caller actually supplied, so a 2D box does
    # not accidentally require z == 0 on a 3D model.
    axes = range(supplied_axes)
    matched: list[int] = []
    for tag in _candidate_tags(context, target_dim):
        points = context.boundary_points(target_dim, tag)
        if not points:
            continue
        inside = all(
            lower[axis] - tolerance <= point[axis] <= upper[axis] + tolerance
            for point in points
            for axis in axes
        )
        if inside:
            matched.append(tag)
    return matched


def _match_interface(
    context: PredicateContext, predicate: Mapping[str, Any]
) -> list[int]:
    between = predicate.get("between", predicate.get("domains"))
    if between is None or isinstance(between, (str, bytes)):
        raise MeshBindingError("interface predicate needs 'between': [plus_domain, minus_domain]")
    pair = [str(item) for item in between]
    if len(pair) != 2:
        raise MeshBindingError(f"interface 'between' needs exactly two domain names, got {between!r}")
    keys = {_name_key(pair[0]), _name_key(pair[1])}
    if len(keys) < 2:
        return []
    matched: list[int] = []
    for tag in context.facet_tags:
        adjacent = context.adjacency.get(tag, ())
        if len(adjacent) != 2:
            continue
        names = {_name_key(context.entity_names.get(entity, "")) for entity in adjacent}
        names.discard("")
        if names == keys:
            matched.append(tag)
    return matched


def _match_cylinder(
    context: PredicateContext, predicate: Mapping[str, Any], *, target_dim: int
) -> list[int]:
    axis = str(predicate.get("axis", "z")).strip().lower()
    if axis not in {*_AXIS_INDEX, "r"}:
        raise MeshBindingError(f"cylinder predicate axis must be x/y/z/r, got {axis!r}")
    raw_radius = predicate.get("radius", predicate.get("r"))
    if raw_radius is None:
        raise MeshBindingError("cylinder predicate needs 'radius'")
    radius = _as_finite_float(raw_radius, context="cylinder predicate radius")
    if radius <= 0.0:
        raise MeshBindingError(f"cylinder radius must be positive, got {raw_radius!r}")
    default_tol = max(context.default_tolerance(), 1e-9 * radius)
    tolerance = _as_tolerance(predicate, default_tol, context="cylinder predicate")
    origin = _as_point(
        predicate.get("origin", predicate.get("center", (0.0, 0.0, 0.0))),
        context="cylinder predicate",
    )
    axial_axis = "z" if axis == "r" else axis
    axial_min = predicate.get("z_min", predicate.get("axial_min"))
    axial_max = predicate.get("z_max", predicate.get("axial_max"))

    matched: list[int] = []
    for tag in _candidate_tags(context, target_dim):
        entity_type = context.entity_type(target_dim, tag).lower()
        if entity_type and "cylinder" not in entity_type:
            continue
        points = context.boundary_points(target_dim, tag)
        if not points:
            continue
        radial = [
            math.hypot(point[_AXIS_INDEX["x"]] - origin[0], point[_AXIS_INDEX["y"]] - origin[1])
            if axis in {"z", "r"}
            else math.hypot(
                point[_AXIS_INDEX["y"]] - origin[1], point[_AXIS_INDEX["z"]] - origin[2]
            )
            if axis == "x"
            else math.hypot(
                point[_AXIS_INDEX["x"]] - origin[0], point[_AXIS_INDEX["z"]] - origin[2]
            )
            for point in points
        ]
        if not all(abs(value - radius) <= tolerance for value in radial):
            continue
        axial = [point[_AXIS_INDEX[axial_axis]] - origin[_AXIS_INDEX[axial_axis]] for point in points]
        if axial_min is not None and min(axial) < _as_finite_float(
            axial_min, context="cylinder predicate z_min"
        ) - tolerance:
            continue
        if axial_max is not None and max(axial) > _as_finite_float(
            axial_max, context="cylinder predicate z_max"
        ) + tolerance:
            continue
        if not entity_type and max(axial) - min(axial) <= tolerance:
            # Without OCC type information a planar cap is indistinguishable from
            # a cylindrical patch; require a genuine axial extent.
            continue
        matched.append(tag)
    return matched


def _match_sphere(
    context: PredicateContext, predicate: Mapping[str, Any], *, target_dim: int
) -> list[int]:
    raw_radius = predicate.get("radius", predicate.get("r"))
    if raw_radius is None:
        raise MeshBindingError("sphere predicate needs 'radius'")
    radius = _as_finite_float(raw_radius, context="sphere predicate radius")
    if radius <= 0.0:
        raise MeshBindingError(f"sphere radius must be positive, got {raw_radius!r}")
    center = _as_point(
        predicate.get("center", predicate.get("origin", (0.0, 0.0, 0.0))),
        context="sphere predicate",
    )
    default_tol = max(context.default_tolerance(), 1e-9 * radius)
    tolerance = _as_tolerance(predicate, default_tol, context="sphere predicate")

    matched: list[int] = []
    for tag in _candidate_tags(context, target_dim):
        entity_type = context.entity_type(target_dim, tag).lower()
        if entity_type and "sphere" not in entity_type:
            continue
        points = context.boundary_points(target_dim, tag)
        if points:
            if not all(abs(math.dist(point, center) - radius) <= tolerance for point in points):
                continue
        else:  # pragma: no cover - closed periodic surfaces always expose a seam
            xmin, ymin, zmin, xmax, ymax, zmax = context.bbox(target_dim, tag)
            half_extents = ((xmax - xmin) / 2.0, (ymax - ymin) / 2.0, (zmax - zmin) / 2.0)
            if not all(abs(value - radius) <= tolerance for value in half_extents):
                continue
        matched.append(tag)
    return matched


def match_predicate(
    context: PredicateContext,
    predicate: Mapping[str, Any] | None,
    *,
    target_dim: int | None = None,
    default_name: str | None = None,
) -> list[int]:
    """Return the entity tags selected by one declarative predicate."""
    if predicate is None:
        predicate = {}
    if not isinstance(predicate, Mapping):
        raise MeshBindingError(
            f"predicate must be a mapping, got {type(predicate).__name__}"
        )
    kind = _infer_kind(predicate)
    if not kind:
        if default_name:
            kind = "volume_by_name"
        else:
            raise MeshBindingError(
                "unsupported predicate: empty predicate without a declared name; "
                "supply {'type': 'volume_by_name', 'name': ...} or a geometric predicate"
            )
    if target_dim is None:
        target_dim = (
            context.dimension if kind == "volume_by_name" else context.facet_dimension
        )
    target_dim = int(target_dim)

    if kind == "volume_by_name":
        return _match_volume_by_name(
            context, predicate, target_dim=target_dim, default_name=default_name
        )
    if kind == "plane":
        return _match_plane(context, predicate, target_dim=target_dim)
    if kind == "bbox":
        return _match_bbox(context, predicate, target_dim=target_dim)
    if kind == "interface":
        return _match_interface(context, predicate)
    if kind == "cylinder":
        return _match_cylinder(context, predicate, target_dim=target_dim)
    if kind == "sphere":
        return _match_sphere(context, predicate, target_dim=target_dim)
    raise MeshBindingError(
        f"unsupported predicate type {kind!r}; expected one of "
        "volume_by_name, plane, bbox, interface, cylinder, sphere"
    )


# ---------------------------------------------------------------------------
# Strict resolution
# ---------------------------------------------------------------------------
@dataclass
class TagResolutionReport:
    """Every tag decision made for one project, plus SI measure checksums."""

    dimension: int
    subdomains: dict[str, MatchRecord] = field(default_factory=dict)
    boundaries: dict[str, MatchRecord] = field(default_factory=dict)
    interfaces: dict[str, MatchRecord] = field(default_factory=dict)
    interface_sides: dict[str, dict[str, Any]] = field(default_factory=dict)
    exterior_facets: tuple[int, ...] = ()
    covered_exterior_facets: tuple[int, ...] = ()
    uncovered_exterior_facets: tuple[int, ...] = ()
    zero_flux_facets: tuple[int, ...] = ()
    exterior_coverage_fraction: float = 0.0
    entity_names: dict[int, str] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)
    context: PredicateContext | None = field(default=None, repr=False)

    @property
    def exterior_coverage_percent(self) -> float:
        return 100.0 * self.exterior_coverage_fraction

    def measure_of(self, name: str) -> float:
        for record in (self.subdomains, self.boundaries, self.interfaces):
            if name in record:
                return record[name].measure
        return 0.0

    def as_dict(self) -> dict[str, Any]:
        return {
            "dimension": self.dimension,
            "available_bodies": sorted(set(self.entity_names.values())),
            "subdomains": {
                name: record.as_dict() for name, record in self.subdomains.items()
            },
            "boundaries": {
                name: record.as_dict() for name, record in self.boundaries.items()
            },
            "interfaces": {
                name: record.as_dict() for name, record in self.interfaces.items()
            },
            "interface_sides": {
                name: dict(sides) for name, sides in self.interface_sides.items()
            },
            "exterior_coverage": {
                "fraction": float(self.exterior_coverage_fraction),
                "exterior_facet_count": len(self.exterior_facets),
                "covered_facet_count": len(self.covered_exterior_facets),
                "uncovered_facet_count": len(self.uncovered_exterior_facets),
                "uncovered_facets": list(self.uncovered_exterior_facets),
            },
            "zero_flux": {
                "facet_count": len(self.zero_flux_facets),
                "facets": list(self.zero_flux_facets),
            },
            "warnings": list(self.warnings),
        }


def _measure(context: PredicateContext, dim: int, tags: Sequence[int]) -> MatchRecord:
    """Exact SI measure of every entity in a group.

    0D entities (point boundaries/interfaces of 1D meshes) have no length, area
    or volume; they are counted instead of asking OCC for a zero mass.  For
    dimensions >= 1 a failed or degenerate measurement means the geometry is
    broken, so it is surfaced instead of silently shrinking the checksum.
    """
    sorted_tags = tuple(sorted(int(tag) for tag in tags))
    if dim == 0:
        return MatchRecord(
            tags=sorted_tags,
            measure=float(len(sorted_tags)),
            measure_kind="point_count",
        )
    total = 0.0
    for tag in sorted_tags:
        try:
            value = float(context.model.occ.getMass(dim, int(tag)))
        except Exception as exc:
            raise MeshBindingError(
                f"could not measure {dim}D entity {tag} for the {_MEASURE_KIND.get(dim, '')} "
                f"checksum: {exc}"
            ) from exc
        if not math.isfinite(value) or value <= 0.0:
            raise MeshBindingError(
                f"{dim}D entity {tag} has an invalid {_MEASURE_KIND.get(dim, '')} "
                f"measure {value!r}; the geometry is degenerate"
            )
        total += value
    return MatchRecord(
        tags=sorted_tags,
        measure=total,
        measure_kind=_MEASURE_KIND.get(dim, ""),
    )


def resolve_tags(
    model: Any,
    dim: int,
    spec: Any,
    body_name_map: Mapping[str, Iterable[int]] | None = None,
    *,
    entity_names: Mapping[int, str] | None = None,
) -> TagResolutionReport:
    """Bind every declared region/BC/interface to Gmsh entities, strictly.

    Raises :class:`MeshBindingError` when any declaration matches no entity,
    when declared groups overlap, when an interface is not shared by exactly
    its plus/minus domains, or when exterior facets are left uncovered while
    ``spec.default_zero_flux`` is false.
    """
    context = build_predicate_context(
        model, dim, body_name_map, entity_names=entity_names
    )
    warnings: list[str] = []
    available = sorted(set(context.entity_names.values()))

    subdomains: dict[str, MatchRecord] = {}
    claimed_by: dict[int, str] = {}
    for subdomain in getattr(spec, "subdomains", ()) or ():
        if subdomain.name in subdomains:
            raise MeshBindingError(
                f"duplicate subdomain declaration {subdomain.name!r}; "
                "each region must be declared exactly once"
            )
        predicate = dict(subdomain.predicate or {})
        tags = match_predicate(
            context, predicate, target_dim=dim, default_name=subdomain.name
        )
        if not tags:
            raise MeshBindingError(
                f"subdomain {subdomain.name!r} matched 0 {dim}D entities; "
                f"available bodies are {available}"
            )
        for tag in tags:
            if tag in claimed_by:
                raise MeshBindingError(
                    f"subdomain overlap: {subdomain.name!r} and {claimed_by[tag]!r} "
                    f"both match {dim}D entity {tag}"
                )
            claimed_by[tag] = subdomain.name
        subdomains[subdomain.name] = _measure(context, dim, tags)

    facet_dim = context.facet_dimension
    boundaries: dict[str, MatchRecord] = {}
    boundary_owner: dict[int, str] = {}
    boundary_facets: set[int] = set()
    for boundary in getattr(spec, "boundaries", ()) or ():
        if boundary.name in boundaries:
            raise MeshBindingError(
                f"duplicate boundary declaration {boundary.name!r}; "
                "each BC group must be declared exactly once"
            )
        predicate = dict(boundary.predicate or {})
        if not predicate:
            raise MeshBindingError(
                f"boundary {boundary.name!r} matched 0 entities: its predicate is empty; "
                "supply a plane/bbox/cylinder/sphere predicate"
            )
        tags = match_predicate(context, predicate, target_dim=facet_dim)
        if not tags:
            raise MeshBindingError(
                f"boundary {boundary.name!r} matched 0 {_DIMENSION_NAMES.get(facet_dim, 'facet')} "
                f"entities; available bodies are {available}"
            )
        for tag in tags:
            if tag in boundary_owner:
                raise MeshBindingError(
                    f"boundary overlap: {boundary.name!r} and {boundary_owner[tag]!r} "
                    f"both match {facet_dim}D entity {tag}"
                )
            boundary_owner[tag] = boundary.name
        boundary_facets.update(tags)
        boundaries[boundary.name] = _measure(context, facet_dim, tags)

    interfaces: dict[str, MatchRecord] = {}
    interface_sides: dict[str, dict[str, Any]] = {}
    interface_facets: set[int] = set()
    interface_owner: dict[int, str] = {}
    for interface in getattr(spec, "interfaces", ()) or ():
        if interface.name in interfaces:
            raise MeshBindingError(
                f"duplicate interface declaration {interface.name!r}; "
                "each interface group must be declared exactly once"
            )
        declared_pair = (interface.plus_domain, interface.minus_domain)
        declared_keys = {_name_key(declared_pair[0]), _name_key(declared_pair[1])}
        predicate = dict(interface.predicate or {})
        explicit_between = predicate.get("between", predicate.get("domains"))
        if explicit_between is not None:
            if (
                not isinstance(explicit_between, (list, tuple))
                or len(explicit_between) != 2
            ):
                raise MeshBindingError(
                    f"interface {interface.name!r}: predicate['between'] must be a list or "
                    f"tuple of two domain names, got {explicit_between!r}"
                )
            explicit_pair = [str(item) for item in explicit_between]
            explicit_keys = {_name_key(explicit_pair[0]), _name_key(explicit_pair[1])}
            if explicit_keys != declared_keys:
                # A reversed pair is the same interface; anything else would let
                # the predicate certify a different pair than interface_sides,
                # plus_tag and minus_tag publish.
                raise MeshBindingError(
                    f"interface {interface.name!r}: predicate['between'] {explicit_pair!r} "
                    f"conflicts with (plus_domain, minus_domain) = "
                    f"({declared_pair[0]!r}, {declared_pair[1]!r}); only a reversal of the "
                    "declared pair is allowed"
                )
        if not predicate:
            predicate = {"type": "interface", "between": list(declared_pair)}
        elif (
            str(predicate.get("type", "interface")).lower() == "interface"
            and explicit_between is None
        ):
            predicate["between"] = list(declared_pair)
        tags = match_predicate(context, predicate, target_dim=facet_dim)
        if not tags:
            raise MeshBindingError(
                f"interface {interface.name!r} matched 0 interior facets between "
                f"{list(declared_pair)!r}; the declared plus/minus bodies may be detached"
            )
        expected = declared_keys
        for tag in tags:
            if tag in interface_owner:
                raise MeshBindingError(
                    f"interface overlap: {interface.name!r} and {interface_owner[tag]!r} "
                    f"both match facet {tag}"
                )
            interface_owner[tag] = interface.name
            adjacent = context.adjacency.get(tag, ())
            actual = {
                _name_key(context.entity_names.get(entity, "")) for entity in adjacent
            }
            actual.discard("")
            if len(adjacent) != 2 or actual != expected:
                raise MeshBindingError(
                    f"interface {interface.name!r} adjacency mismatch on facet {tag}: "
                    f"declared (plus_domain, minus_domain) = {list(declared_pair)!r} but "
                    "the facet is shared by "
                    f"{[context.entity_names.get(entity, f'Body{entity}') for entity in adjacent]!r}"
                )
        interface_facets.update(tags)
        interfaces[interface.name] = _measure(context, facet_dim, tags)
        interface_sides[interface.name] = {
            "plus_domain": interface.plus_domain,
            "minus_domain": interface.minus_domain,
            "species_sides": dict(getattr(interface, "species_sides", {}) or {}),
            "coupling": str(getattr(interface, "coupling", "") or ""),
            "dimension": facet_dim,
            "entities": list(tags),
        }

    overlap = boundary_facets & interface_facets
    if overlap:
        raise MeshBindingError(
            f"facet overlap: {len(overlap)} facet(s) are declared as both a boundary "
            f"and an interface; overlapping facets are {sorted(overlap)}"
        )

    exterior = tuple(
        sorted(tag for tag in context.facet_tags if len(context.adjacency.get(tag, ())) == 1)
    )
    exterior_set = set(exterior)
    covered = tuple(sorted(boundary_facets & exterior_set))
    uncovered = tuple(tag for tag in exterior if tag not in set(covered))
    fraction = (len(covered) / len(exterior)) if exterior else 1.0
    zero_flux: tuple[int, ...] = ()
    if uncovered:
        if bool(getattr(spec, "default_zero_flux", False)):
            zero_flux = uncovered
            warnings.append(
                f"{len(uncovered)} exterior facet(s) are not covered by a declared "
                "boundary; default_zero_flux applies a zero-flux condition to them"
            )
        else:
            raise MeshBindingError(
                f"{len(uncovered)} exterior facet(s) are uncovered by any declared "
                "boundary/BC while default_zero_flux is False; add a boundary predicate "
                "or set default_zero_flux=True. Uncovered facets: "
                f"{list(uncovered)}"
            )
    internal_boundary = boundary_facets - exterior_set
    if internal_boundary:
        warnings.append(
            f"{len(internal_boundary)} declared boundary facet(s) are internal to the "
            "model; they are tagged but excluded from exterior coverage"
        )

    return TagResolutionReport(
        dimension=dim,
        subdomains=subdomains,
        boundaries=boundaries,
        interfaces=interfaces,
        interface_sides=interface_sides,
        exterior_facets=exterior,
        covered_exterior_facets=covered,
        uncovered_exterior_facets=uncovered,
        zero_flux_facets=zero_flux,
        exterior_coverage_fraction=float(fraction),
        entity_names=dict(context.entity_names),
        warnings=warnings,
        context=context,
    )
