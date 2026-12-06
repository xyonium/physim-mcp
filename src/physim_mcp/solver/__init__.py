"""Solver adapters and the shared ``FormContext``/``FormBundle`` contract.

Importing this package stays cheap: the concrete DOLFINx/PETSc adapter (and the
mixed-domain topology helpers that import ``dolfinx``) are resolved lazily
through :pep:`562` module attributes, so ``physim_mcp.server`` and
``physim_mcp.symbolic`` never pay for the solver runtime unless they actually
solve something::

    from physim_mcp.solver import FenicsxMixedDomainSensorAdapter  # imports dolfinx
    from physim_mcp.solver import default_registry                # same
"""

from __future__ import annotations

from typing import Any

from physim_mcp.solver.protocol import (
    AdapterRegistry,
    FormBundle,
    FormContext,
    ResidualBlock,
    ScalarODEBlock,
    SolverAdapter,
)

__all__ = [
    "AdapterRegistry",
    "FenicsxMixedDomainSensorAdapter",
    "FormBundle",
    "FormContext",
    "MixedDomainTopology",
    "RegionSubmesh",
    "ResidualBlock",
    "ScalarODEBlock",
    "SolverAdapter",
    "SolverNotConvergedError",
    "SurfaceSubmesh",
    "build_mixed_domain_topology",
    "default_registry",
]

#: Names that live in the heavy adapter/topology modules.
_LAZY: dict[str, str] = {
    "FenicsxMixedDomainSensorAdapter": "physim_mcp.solver.fenicsx_sensor",
    "SolverNotConvergedError": "physim_mcp.solver.fenicsx_sensor",
    "MixedDomainTopology": "physim_mcp.solver.submeshes",
    "RegionSubmesh": "physim_mcp.solver.submeshes",
    "SurfaceSubmesh": "physim_mcp.solver.submeshes",
    "build_mixed_domain_topology": "physim_mcp.solver.submeshes",
}


def __getattr__(name: str) -> Any:
    """Resolve the heavy solver symbols on first use (PEP 562)."""
    module_name = _LAZY.get(name)
    if module_name is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module_name), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(set(globals()) | set(__all__))


def default_registry(**adapter_options: Any) -> AdapterRegistry:
    """A registry with every adapter this installation can run.

    Only the flagship native DOLFINx sensor adapter exists today; keeping this
    factory in ``solver`` means callers (the MCP server, the sweep runner) never
    hard-code adapter names and future adapters are picked up automatically.
    """
    from physim_mcp.solver.fenicsx_sensor import FenicsxMixedDomainSensorAdapter

    return AdapterRegistry([FenicsxMixedDomainSensorAdapter(**adapter_options)])
