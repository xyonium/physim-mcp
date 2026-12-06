"""Conformal multi-region meshing and declarative BC/interface binding.

``mesh.predicates`` turns semantic region declarations into Gmsh entity tags
with strict validation; ``mesh.mesher`` builds the conformal, fragmented mesh,
writes ``mesh/domain.msh`` + ``mesh/submeshes.json``, and renders verification
previews.
"""

from physim_mcp.mesh.mesher import (
    BC_PREVIEW_FILENAME,
    INTERFACE_CALLOUT_FILENAME,
    MESH_DIRNAME,
    MSH_FILENAME,
    SUBMESHES_FILENAME,
    MeshBindingError,
    generate_mesh,
)
from physim_mcp.mesh.predicates import (
    MatchRecord,
    PredicateContext,
    TagResolutionReport,
    build_predicate_context,
    match_predicate,
    normalise_entity_name,
    resolve_tags,
)

__all__ = [
    "BC_PREVIEW_FILENAME",
    "INTERFACE_CALLOUT_FILENAME",
    "MESH_DIRNAME",
    "MSH_FILENAME",
    "SUBMESHES_FILENAME",
    "MatchRecord",
    "MeshBindingError",
    "PredicateContext",
    "TagResolutionReport",
    "build_predicate_context",
    "generate_mesh",
    "match_predicate",
    "normalise_entity_name",
    "resolve_tags",
]
