"""Visualization layer: bundler, detached viewer daemon and offline HTML export.

The package is deliberately import-light: :mod:`physim_mcp.viz.bundler` needs
only NumPy/Pydantic, while the optional headless renderers (PyVista/Matplotlib)
and the FastAPI daemon are imported lazily by the code that actually uses them.
"""

from __future__ import annotations

__all__ = ["__version__"]

__version__ = "0.1.0"
