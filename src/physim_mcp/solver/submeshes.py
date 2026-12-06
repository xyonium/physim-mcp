"""Mixed-domain DOLFINx topology: submeshes, entity maps, ordered interfaces.

The flagship sensor model lives on several integration domains at once:

* bulk species restricted to a *subset* of the volumetric subdomains,
* a whole-domain thermal field,
* surface species on codim-1 interfaces or exterior boundaries,
* interior-facet coupling between a ``plus`` and a ``minus`` subdomain.

DOLFINx (>= 0.10) can assemble such terms only when every non-matching mesh is
described by an :class:`dolfinx.mesh.EntityMap`, and UFL's interior-facet
restriction ``v("+")`` only means what the physics says when the *first* cell of
each quadrature entity is the ``plus_domain`` cell.  Gmsh gives no such
guarantee: physical tags and cell ordering are an implementation detail of the
OCC fragmentation.

This module therefore performs the whole geometric bookkeeping once:

* reads ``domain.msh`` with ``GhostMode.shared_facet`` (so a facet's two cells –
  including the remote neighbour of a ghost cell – always have a known subdomain
  tag on the rank that owns the facet),
* builds one codim-0 submesh per distinct subdomain union (a field spanning every
  subdomain keeps using the parent mesh),
* builds one codim-1 facet submesh per surface-species region (2D/3D only),
* rewrites every interior interface's integration entities into the canonical
  ``(plus_cell, plus_local_facet, minus_cell, minus_local_facet)`` order and
  tags the measure with that array.

The result is a :class:`MixedDomainTopology` that the adapter turns into a
:class:`~physim_mcp.solver.protocol.FormContext`; nothing here imports PETSc.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Sequence

import numpy as np
import ufl

import dolfinx
import dolfinx.fem
import dolfinx.io.gmsh
import dolfinx.mesh
from mpi4py import MPI

from physim_mcp.schemas.artifacts import MeshArtifact
from physim_mcp.schemas.spec import InterfaceSideSpec, ProjectSpec

__all__ = [
    "ALL_SUBDOMAINS_KEY",
    "build_topology_from_mesh",
    "InterfaceTopology",
    "MixedDomainTopology",
    "RegionSubmesh",
    "SurfaceSubmesh",
    "build_mixed_domain_topology",
    "canonical_region_key",
    "load_mesh",
]

#: Region key used when a field lives on the parent mesh (all subdomains).
ALL_SUBDOMAINS_KEY = "*"


def canonical_region_key(domains: Iterable[str] | None) -> str:
    """Deterministic key for a subdomain union (``"A+B"``, or ``"*"`` if empty)."""
    if isinstance(domains, str):  # a single subdomain name, not a character soup
        domains = (domains,)
    names = sorted({str(name) for name in (domains or ()) if str(name).strip()})
    return "+".join(names) if names else ALL_SUBDOMAINS_KEY


def _cell_partitioner() -> Any:
    """``GhostMode.shared_facet`` partitioner across DOLFINx 0.10/0.11 spellings."""
    factory = dolfinx.mesh.create_cell_partitioner
    try:  # DOLFINx >= 0.11 requires the facet-link bound explicitly.
        return factory(dolfinx.mesh.GhostMode.shared_facet, 2)
    except TypeError:  # pragma: no cover - DOLFINx 0.10 spelling
        return factory(dolfinx.mesh.GhostMode.shared_facet)


def load_mesh(
    msh_path: str | Path,
    dimension: int,
    comm: MPI.Comm = MPI.COMM_WORLD,
) -> Any:
    """Read a gmsh ``.msh`` with shared-facet ghosts into a ``MeshData``.

    ``GhostMode.shared_facet`` is what makes one-sided interface bookkeeping
    rank-safe: every owned facet has both incident cells present locally (one of
    them may be a ghost), so :func:`build_mixed_domain_topology` can look up the
    subdomain tag of both sides without any extra communication.
    """
    path = Path(msh_path)
    if not path.is_file():
        raise FileNotFoundError(f"mesh file does not exist: {path}")
    return dolfinx.io.gmsh.read_from_msh(
        str(path), comm, gdim=int(dimension), partitioner=_cell_partitioner()
    )


@dataclass
class RegionSubmesh:
    """A codim-0 submesh spanning one distinct subdomain union."""

    key: str
    domains: tuple[str, ...]
    mesh: Any
    cell_map: Any
    parent_cells: np.ndarray
    #: ``parent facet -> submesh facet`` for the region's exterior facets.
    boundary_facets: dict[int, int] = field(default_factory=dict)

    @property
    def is_parent(self) -> bool:
        """True when the field actually lives on the parent mesh."""
        return self.cell_map is None


@dataclass
class SurfaceSubmesh:
    """A codim-1 facet submesh for one interface or exterior boundary."""

    region: str
    kind: str  # "interface" | "boundary"
    mesh: Any
    cell_map: Any
    parent_facets: np.ndarray
    dx: Any


@dataclass
class InterfaceTopology:
    """One internal interface with physics-correct facet orientation."""

    name: str
    plus_domain: str
    minus_domain: str
    plus_tag: int
    minus_tag: int
    facet_tag: int
    facets: np.ndarray
    #: Canonical ``(plus_cell, plus_facet, minus_cell, minus_facet)`` quadruples.
    entities: np.ndarray
    measure: Any
    swapped: int

    @property
    def plus_cells(self) -> np.ndarray:
        """Local parent-cell index of the ``"+"`` side of every owned facet."""
        return self.entities[:, 0]

    @property
    def plus_first(self) -> np.ndarray:
        """Alias of :attr:`plus_cells` (cell indices, *not* subdomain tags)."""
        return self.plus_cells


@dataclass
class MixedDomainTopology:
    """Everything the adapter needs to build a mixed-domain ``FormContext``."""

    mesh: Any
    dimension: int
    cell_tags: Any
    facet_tags: Any
    cell_tag_values: np.ndarray
    facet_tag_values: np.ndarray
    cell_tag_ids: dict[str, int]
    facet_tag_ids: dict[str, int]
    dx_parent: Any
    ds_parent: Any
    region_submeshes: dict[str, RegionSubmesh] = field(default_factory=dict)
    surfaces: dict[str, SurfaceSubmesh] = field(default_factory=dict)
    interfaces: dict[str, InterfaceTopology] = field(default_factory=dict)
    submeshes: dict[str, Any] = field(default_factory=dict)
    dx_surfaces: dict[str, Any] = field(default_factory=dict)
    dS_interfaces: dict[str, Any] = field(default_factory=dict)
    entity_maps: list[Any] = field(default_factory=list)
    subdomain_names: tuple[str, ...] = ()
    warnings: list[str] = field(default_factory=list)

    @property
    def tdim(self) -> int:
        return int(self.mesh.topology.dim)

    def region(self, domains: Sequence[str] | None) -> RegionSubmesh:
        """Submesh owning ``domains`` (``None``/empty means the parent mesh)."""
        key = canonical_region_key(domains)
        try:
            return self.region_submeshes[key]
        except KeyError:
            known = ", ".join(sorted(self.region_submeshes)) or "<none>"
            raise KeyError(
                f"no submesh was built for subdomain union {key!r} (known: {known})"
            ) from None

    def mesh_for(self, domains: Sequence[str] | None) -> Any:
        return self.region(domains).mesh

    def entity_map_for(self, submesh: Any) -> Any | None:
        """Entity map from the parent mesh to ``submesh`` (``None`` for the parent)."""
        for entry in self.region_submeshes.values():
            if entry.mesh is submesh:
                return entry.cell_map
        for entry in self.surfaces.values():
            if entry.mesh is submesh:
                return entry.cell_map
        return None


def _tag_values(tags: Any, size_local: int, num_ghosts: int) -> np.ndarray:
    """Dense ``entity index -> tag`` lookup covering owned *and* ghost entities."""
    values = np.zeros(int(size_local) + int(num_ghosts), dtype=np.int32)
    if tags is None:
        return values
    indices = np.asarray(tags.indices, dtype=np.int64)
    if indices.size and int(indices.max()) >= values.size:
        raise ValueError(
            "mesh tags reference entity indices outside the local index map; the mesh "
            "was probably read without a ghost-sharing partitioner"
        )
    values[indices] = np.asarray(tags.values, dtype=np.int32)
    return values


def _facet_vertices(mesh: Any, fdim: int) -> Any:
    mesh.topology.create_connectivity(fdim, 0)
    return mesh.topology.connectivity(fdim, 0)


def _submesh_boundary_facets(
    parent_mesh: Any,
    submesh: Any,
    vertex_map: Any,
    tagged_parent_facets: np.ndarray,
) -> dict[int, int]:
    """Map ``parent facet -> submesh facet`` for a codim-0 submesh's boundary."""
    tdim = int(submesh.topology.dim)
    fdim = tdim - 1
    parent_facets = _facet_vertices(parent_mesh, fdim)
    submesh.topology.create_connectivity(fdim, tdim)
    sub_facets = _facet_vertices(submesh, fdim)

    key_to_parent: dict[tuple[int, ...], int] = {}
    for facet in np.asarray(tagged_parent_facets, dtype=np.int32):
        key_to_parent[tuple(sorted(int(v) for v in parent_facets.links(int(facet))))] = int(facet)

    n_vertices = int(
        submesh.topology.index_map(0).size_local + submesh.topology.index_map(0).num_ghosts
    )
    parent_vertices = np.asarray(
        vertex_map.sub_topology_to_topology(np.arange(n_vertices, dtype=np.int32), False)
    )
    mapping: dict[int, int] = {}
    for facet in dolfinx.mesh.exterior_facet_indices(submesh.topology):
        key = tuple(sorted(int(parent_vertices[v]) for v in sub_facets.links(int(facet))))
        parent = key_to_parent.get(key)
        if parent is not None:
            mapping[parent] = int(facet)
    return mapping


def _missing_cells(comm: MPI.Comm, cell_tag_values: np.ndarray, size_local: int, tags: set[int]) -> int:
    """Number of owned cells whose tag is *not* in ``tags`` (rank-consistent)."""
    owned = cell_tag_values[: int(size_local)]
    if owned.size == 0:  # pragma: no cover - empty local mesh
        local = 0
    else:
        local = int(np.count_nonzero(~np.isin(owned, np.fromiter(tags, dtype=np.int64, count=len(tags)))))
    return int(comm.allreduce(local, op=MPI.SUM))


def _resolve_interface_sides(spec: ProjectSpec) -> dict[str, InterfaceSideSpec]:
    return {interface.name: interface for interface in spec.interfaces}


def build_mixed_domain_topology(
    msh_path: str | Path,
    mesh_artifact: MeshArtifact,
    spec: ProjectSpec,
    comm: MPI.Comm | None = None,
) -> MixedDomainTopology:
    """Read ``msh_path`` and build every mixed-domain integration structure."""
    comm = MPI.COMM_WORLD if comm is None else comm
    mesh_data = load_mesh(msh_path, int(spec.dimension), comm)
    return build_topology_from_mesh(
        mesh_data.mesh,
        mesh_data.cell_tags,
        mesh_data.facet_tags,
        mesh_artifact,
        spec,
        comm,
    )


def build_topology_from_mesh(
    mesh: Any,
    cell_tags: Any,
    facet_tags: Any,
    mesh_artifact: MeshArtifact,
    spec: ProjectSpec,
    comm: MPI.Comm | None = None,
) -> MixedDomainTopology:
    """Build the mixed-domain structures from an in-memory tagged mesh.

    Also used by the adapter's optional refinement check, which refines the
    parent mesh, transfers the tags and re-solves without touching disk.
    """
    comm = MPI.COMM_WORLD if comm is None else comm
    dimension = int(spec.dimension)
    tdim = int(mesh.topology.dim)
    if tdim != dimension:
        raise ValueError(
            f"mesh topology dimension {tdim} does not match spec.dimension {dimension}"
        )
    mesh.topology.create_connectivity(tdim, tdim - 1)
    mesh.topology.create_connectivity(tdim - 1, tdim)

    cell_index_map = mesh.topology.index_map(tdim)
    facet_index_map = mesh.topology.index_map(tdim - 1)
    cell_tag_values = _tag_values(cell_tags, cell_index_map.size_local, cell_index_map.num_ghosts)
    facet_tag_values = _tag_values(facet_tags, facet_index_map.size_local, facet_index_map.num_ghosts)

    cell_tag_ids = {
        str(name): int(tag) for name, tag in (mesh_artifact.subdomain_tags or {}).items()
    }
    facet_tag_ids: dict[str, int] = {}
    for name, tag in (mesh_artifact.boundary_tags or {}).items():
        facet_tag_ids[str(name)] = int(tag)
    for name, tag in (mesh_artifact.interface_tags or {}).items():
        if str(name) in facet_tag_ids and facet_tag_ids[str(name)] != int(tag):
            raise ValueError(
                f"mesh artifact binds {name!r} as both a boundary and an interface with "
                "different physical tags"
            )
        facet_tag_ids[str(name)] = int(tag)

    if not cell_tag_ids:
        raise ValueError(
            "mesh artifact carries no subdomain physical tags; the mesher must record "
            "subdomain_tags before a sensor solve can be assembled"
        )

    topology = MixedDomainTopology(
        mesh=mesh,
        dimension=dimension,
        cell_tags=cell_tags,
        facet_tags=facet_tags,
        cell_tag_values=cell_tag_values,
        facet_tag_values=facet_tag_values,
        cell_tag_ids=cell_tag_ids,
        facet_tag_ids=facet_tag_ids,
        dx_parent=ufl.Measure("dx", domain=mesh, subdomain_data=cell_tags),
        ds_parent=ufl.Measure("ds", domain=mesh, subdomain_data=facet_tags),
        subdomain_names=tuple(cell_tag_ids),
    )
    tagged_parent_facets = np.flatnonzero(facet_tag_values != 0).astype(np.int32)

    # -- codim-0 submeshes for every distinct subdomain union ---------------
    unions: dict[str, tuple[str, ...]] = {}
    for field_spec in spec.bulk_fields:
        key = canonical_region_key(field_spec.domains)
        unions[key] = tuple(sorted({str(name) for name in field_spec.domains}))
    if spec.thermal.enabled:
        key = canonical_region_key(spec.thermal.domains)
        unions[key] = tuple(sorted({str(name) for name in spec.thermal.domains}))

    all_tags = {int(tag) for tag in cell_tag_ids.values()}
    for key, domains in unions.items():
        if not domains:
            tags = set(all_tags)
        else:
            missing = [name for name in domains if name not in cell_tag_ids]
            if missing:
                raise ValueError(
                    f"subdomain {missing[0]!r} referenced by a field is not bound to a "
                    f"physical tag (mesh binds: {sorted(cell_tag_ids)})"
                )
            tags = {int(cell_tag_ids[name]) for name in domains}
        if _missing_cells(comm, cell_tag_values, cell_index_map.size_local, tags) == 0:
            topology.region_submeshes[key] = RegionSubmesh(
                key=key,
                domains=tuple(domains),
                mesh=mesh,
                cell_map=None,
                parent_cells=np.empty(0, dtype=np.int32),
            )
            continue
        parent_cells = np.flatnonzero(
            np.isin(cell_tag_values, np.fromiter(tags, dtype=np.int64, count=len(tags)))
        ).astype(np.int32)
        if int(comm.allreduce(int(parent_cells.size), op=MPI.SUM)) == 0:
            raise ValueError(
                f"subdomain union {key!r} contains no cells in the mesh; check the "
                "subdomain predicates and the physical tags"
            )
        submesh, cell_map, vertex_map, _geom_map = dolfinx.mesh.create_submesh(
            mesh, tdim, parent_cells
        )
        topology.region_submeshes[key] = RegionSubmesh(
            key=key,
            domains=tuple(domains),
            mesh=submesh,
            cell_map=cell_map,
            parent_cells=parent_cells,
            boundary_facets=_submesh_boundary_facets(
                mesh, submesh, vertex_map, tagged_parent_facets
            ),
        )

    # -- codim-1 facet submeshes (2D/3D surface species) --------------------
    if dimension >= 2:
        interface_names = _resolve_interface_sides(spec)
        requested: list[tuple[str, str]] = []
        for field_spec in spec.surface_fields:
            region = str(field_spec.interface)
            kind = "interface" if region in interface_names else "boundary"
            if region not in facet_tag_ids:
                raise ValueError(
                    f"surface field {field_spec.name!r} references {region!r}, which has "
                    f"no facet physical tag (mesh binds: {sorted(facet_tag_ids)})"
                )
            requested.append((region, kind))
        for region, kind in dict.fromkeys(requested):
            tag = int(facet_tag_ids[region])
            # Only *owned* facets go to ``create_submesh``: DOLFINx adds the ghost
            # entities it needs, whereas passing ghost facets as well makes it
            # create extra cells whose local numbering no longer matches
            # ``cell_map`` (the surface submesh then had 20 cells where the rank
            # owned 9, with vertices that disagreed with the parent geometry).
            facets = np.flatnonzero(
                facet_tag_values[: facet_index_map.size_local] == tag
            ).astype(np.int32)
            if int(comm.allreduce(int(facets.size), op=MPI.SUM)) == 0:
                raise ValueError(
                    f"facet tag {tag} for {region!r} matched no facets; the mesh and the "
                    "artifact are inconsistent"
                )
            submesh, cell_map, _vertex_map, _geom_map = dolfinx.mesh.create_submesh(
                mesh, tdim - 1, facets
            )
            surface = SurfaceSubmesh(
                region=region,
                kind=kind,
                mesh=submesh,
                cell_map=cell_map,
                parent_facets=facets,
                dx=ufl.Measure("dx", domain=submesh),
            )
            topology.surfaces[region] = surface
            topology.submeshes[region] = submesh
            topology.dx_surfaces[region] = surface.dx
            topology.entity_maps.append(cell_map)

        # -- ordered interior interfaces ----------------------------------
        for interface in spec.interfaces:
            name = interface.name
            if name not in facet_tag_ids:
                raise ValueError(
                    f"interface {name!r} has no facet physical tag (mesh binds: "
                    f"{sorted(facet_tag_ids)})"
                )
            plus_tag = cell_tag_ids.get(interface.plus_domain)
            minus_tag = cell_tag_ids.get(interface.minus_domain)
            if plus_tag is None or minus_tag is None:
                raise ValueError(
                    f"interface {name!r} references subdomain "
                    f"{interface.plus_domain!r}/{interface.minus_domain!r} without a "
                    "physical tag"
                )
            tag = int(facet_tag_ids[name])
            facets = np.flatnonzero(facet_tag_values == tag).astype(np.int32)
            quadruples = np.asarray(
                dolfinx.fem.compute_integration_domains(
                    dolfinx.fem.IntegralType.interior_facet, mesh.topology, facets
                ),
                dtype=np.int32,
            ).reshape(-1, 4)
            ordered = quadruples.copy()
            if ordered.size:
                first_tags = cell_tag_values[ordered[:, 0]]
                second_tags = cell_tag_values[ordered[:, 2]]
                mismatched = [
                    facet
                    for facet, first_tag, second_tag in zip(ordered[:, 0], first_tags, second_tags)
                    if {int(first_tag), int(second_tag)} != {int(plus_tag), int(minus_tag)}
                ]
                if mismatched:
                    raise ValueError(
                        f"interface {name!r} has {len(mismatched)} facet(s) whose two cells "
                        f"are not the declared {interface.plus_domain!r}/"
                        f"{interface.minus_domain!r} pair (first offending facet "
                        f"{int(mismatched[0])}); the declared interface sides do not match "
                        "the mesh"
                    )
                # Put the plus_domain cell first: UFL's ``v("+")`` restriction then
                # always selects the declared plus side, whatever gmsh did.
                swap = first_tags == int(minus_tag)
                ordered[swap] = ordered[swap][:, [2, 3, 0, 1]]
                swapped = int(np.count_nonzero(swap))
                residual_tags = cell_tag_values[ordered[:, 0]]
                if bool(np.any(residual_tags != int(plus_tag))):  # pragma: no cover
                    raise RuntimeError(
                        f"internal error: interface {name!r} ordering left non-plus cells first"
                    )
            else:  # pragma: no cover - every rank sees ghost interface facets
                swapped = 0
            entities = np.ascontiguousarray(ordered.reshape(-1), dtype=np.int32)
            # ``subdomain_id`` matters: generated forms use the measure *without*
            # an argument (``... * ctx.dS_interfaces["gamma"]``), so the tagged
            # entity list must be the measure's default integration domain.
            measure = ufl.Measure(
                "dS", domain=mesh, subdomain_id=tag, subdomain_data=[(tag, entities)]
            )
            topology.interfaces[name] = InterfaceTopology(
                name=name,
                plus_domain=interface.plus_domain,
                minus_domain=interface.minus_domain,
                plus_tag=int(plus_tag),
                minus_tag=int(minus_tag),
                facet_tag=tag,
                facets=facets,
                entities=ordered,
                measure=measure,
                swapped=swapped,
            )
            topology.dS_interfaces[name] = measure

    # -- entity maps: parent -> every other mesh ---------------------------
    for entry in topology.region_submeshes.values():
        if entry.cell_map is not None:
            topology.entity_maps.append(entry.cell_map)
    topology.entity_maps = _unique_entity_maps(topology.entity_maps)
    return topology


def _unique_entity_maps(maps: Iterable[Any]) -> list[Any]:
    """De-duplicate entity maps while keeping deterministic order."""
    unique: list[Any] = []
    seen: set[int] = set()
    for entry in maps:
        if entry is None or id(entry) in seen:
            continue
        seen.add(id(entry))
        unique.append(entry)
    return unique
