"""MCP server surface: the hash-gated state machine and the 20-tool facade.

``physim_mcp.server.gates`` owns every workflow invariant (Gate A / Gate B,
stale-hash checks, sweep-envelope approvals) and ``physim_mcp.server.app`` is
the thin FastMCP stdio server that exposes them as MCP tools.
"""

from __future__ import annotations

from physim_mcp.server.app import EXPECTED_TOOL_NAMES, create_mcp_server, main
from physim_mcp.server.gates import (
    GateError,
    confirm_gate_a,
    confirm_gate_b,
    require_gate_a,
    require_gate_b,
)

__all__ = [
    "EXPECTED_TOOL_NAMES",
    "GateError",
    "confirm_gate_a",
    "confirm_gate_b",
    "create_mcp_server",
    "main",
    "require_gate_a",
    "require_gate_b",
]
