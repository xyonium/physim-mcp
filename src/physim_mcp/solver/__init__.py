"""Solver adapters and the shared ``FormContext``/``FormBundle`` contract.

Importing this package is cheap: concrete adapters (which pull in DOLFINx,
PETSc and MPI) are imported lazily by their consumers.
"""

from __future__ import annotations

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
    "FormBundle",
    "FormContext",
    "ResidualBlock",
    "ScalarODEBlock",
    "SolverAdapter",
]
