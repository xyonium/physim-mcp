"""Three-mode geometry engine for PhySim-MCP.

Public surface:

* :class:`physim_mcp.geometry.solidcraft_bridge.SolidCraftSession` — headless
  SolidCraft MCP client (``.sc`` timelines, parameters, STEP export, renders).
* :func:`physim_mcp.geometry.gmsh_native.build_native_geometry` — 1D layered and
  2D planar/axisymmetric native geometry plus a labeled schematic.
* :func:`physim_mcp.geometry.service.geometry_build`,
  :func:`~physim_mcp.geometry.service.geometry_import` and
  :func:`~physim_mcp.geometry.service.geometry_inspect` — the MCP-facing stage
  that persists SI metadata under ``<project>/geometry``.
"""

from __future__ import annotations

from physim_mcp.geometry.gmsh_native import (
    NATIVE_SCHEMATIC_FILENAME,
    NATIVE_SPEC_FILENAME,
    build_native_geometry,
    normalise_native_definition,
)
from physim_mcp.geometry.service import (
    GEOMETRY_MODES,
    SOURCE_META_FILENAME,
    geometry_build,
    geometry_import,
    geometry_inspect,
)
from physim_mcp.geometry.solidcraft_bridge import (
    DEFAULT_VIEWS,
    MM3_TO_M3,
    MM_TO_M,
    SolidCraftError,
    SolidCraftSession,
    compute_geometry_hash,
    file_sha256,
    mm3_to_m3,
    mm_to_m,
)

__all__ = [
    "DEFAULT_VIEWS",
    "GEOMETRY_MODES",
    "MM3_TO_M3",
    "MM_TO_M",
    "NATIVE_SCHEMATIC_FILENAME",
    "NATIVE_SPEC_FILENAME",
    "SOURCE_META_FILENAME",
    "SolidCraftError",
    "SolidCraftSession",
    "build_native_geometry",
    "compute_geometry_hash",
    "file_sha256",
    "geometry_build",
    "geometry_import",
    "geometry_inspect",
    "mm3_to_m3",
    "mm_to_m",
    "normalise_native_definition",
]
