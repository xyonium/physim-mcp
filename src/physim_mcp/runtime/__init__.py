"""Detached runtime: process supervision and the session-surviving worker.

``runtime.supervisor`` is import-light and safe for the MCP server; the worker
module only imports the heavy solver stack while it actually executes a job, so
``submit_sim_job`` / ``get_job_status`` / ``cancel_job`` stay cheap.
"""

from __future__ import annotations

from physim_mcp.runtime.supervisor import (
    ProcessRecord,
    is_process_alive,
    spawn_detached,
    terminate_process_group,
)

__all__ = [
    "ProcessRecord",
    "is_process_alive",
    "spawn_detached",
    "terminate_process_group",
]
