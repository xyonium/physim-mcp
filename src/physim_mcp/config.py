"""Runtime paths and settings for PhySim-MCP.

Values are resolved at call time (not import time) so tests, MCP sessions, and
detached workers can override them through the environment.
"""

from __future__ import annotations

import os
import shutil
import sys
from dataclasses import dataclass
from pathlib import Path

DEFAULT_VIEWER_PORT = 18420

ENV_WORKSPACE_ROOT = "PHYSIM_WORKSPACE_ROOT"
ENV_SOLIDCRAFT_CLI = "PHYSIM_SOLIDCRAFT_CLI"
ENV_VIEWER_PORT = "PHYSIM_VIEWER_PORT"
ENV_PYTHON = "PHYSIM_PYTHON"

REPO_ROOT = Path(__file__).resolve().parents[2]
TOOLCHAIN_DIR = REPO_ROOT / ".toolchain"
_TOOLCHAIN_PYTHON = TOOLCHAIN_DIR / "envs" / "physim" / "bin" / "python"
_TOOLCHAIN_SOLIDCRAFT_CLI = TOOLCHAIN_DIR / "bin" / "solidcraft-cli"


@dataclass(frozen=True, slots=True)
class PhySimConfig:
    """Resolved filesystem locations and settings for one PhySim-MCP session."""

    workspace_root: Path
    runtime_dir: Path
    python_executable: Path
    solidcraft_cli: Path
    default_viewer_port: int = DEFAULT_VIEWER_PORT


def _env_path(name: str) -> Path | None:
    """Return an environment variable as an expanded path, or ``None`` if unset."""
    raw = os.environ.get(name)
    if raw is None or not raw.strip():
        return None
    return Path(raw).expanduser()


def _resolve_workspace_root() -> Path:
    override = _env_path(ENV_WORKSPACE_ROOT)
    if override is not None:
        return override
    return Path.home() / "physim_projects"


def _resolve_python_executable() -> Path:
    override = _env_path(ENV_PYTHON)
    if override is not None:
        return override
    if _TOOLCHAIN_PYTHON.exists():
        return _TOOLCHAIN_PYTHON
    return Path(sys.executable)


def _resolve_solidcraft_cli() -> Path:
    override = _env_path(ENV_SOLIDCRAFT_CLI)
    if override is not None:
        return override
    if _TOOLCHAIN_SOLIDCRAFT_CLI.exists():
        return _TOOLCHAIN_SOLIDCRAFT_CLI
    discovered = shutil.which("solidcraft-cli")
    if discovered is not None:
        return Path(discovered)
    return _TOOLCHAIN_SOLIDCRAFT_CLI


def _resolve_viewer_port() -> int:
    raw = os.environ.get(ENV_VIEWER_PORT)
    if raw is None or not raw.strip():
        return DEFAULT_VIEWER_PORT
    try:
        port = int(raw)
    except ValueError:
        raise ValueError(f"{ENV_VIEWER_PORT} must be an integer, got {raw!r}") from None
    if not 1 <= port <= 65535:
        raise ValueError(f"{ENV_VIEWER_PORT} must be between 1 and 65535, got {port}")
    return port


def get_config() -> PhySimConfig:
    """Resolve the current PhySim-MCP configuration from the environment."""
    workspace_root = _resolve_workspace_root()
    return PhySimConfig(
        workspace_root=workspace_root,
        runtime_dir=workspace_root / ".runtime",
        python_executable=_resolve_python_executable(),
        solidcraft_cli=_resolve_solidcraft_cli(),
        default_viewer_port=_resolve_viewer_port(),
    )
