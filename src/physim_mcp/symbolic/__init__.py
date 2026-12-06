"""Symbolic validation and nondimensional analysis for PhySim projects.

The public surface is intentionally small:

* :func:`physim_mcp.symbolic.pint_checker.validate_spec` performs structural and
  Pint dimensional checks and returns canonical SI parameters.
* :func:`physim_mcp.symbolic.analyzer.analyze_symbolic` lowers the model to
  SymPy, evaluates timescales/dimensionless numbers, and emits Gate-A
  simplification hints.

Importing this package pulls in Pint and SymPy only; it never imports a solver
runtime (DOLFINx, petsc4py, ...) so it stays cheap for the MCP server.
"""

from __future__ import annotations

from physim_mcp.symbolic.analyzer import analyze_symbolic, expr_to_sympy
from physim_mcp.symbolic.pint_checker import PINT, PintChecker, validate_spec

__all__ = ["PINT", "PintChecker", "analyze_symbolic", "expr_to_sympy", "validate_spec"]
