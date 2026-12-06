#!/usr/bin/env python3
"""Install the PhySim-MCP runtime shim into a site-packages directory.

The shim is installed as a plain module (``_physim_runtime_shim.py``) plus a
``.pth`` startup hook, so an existing ``sitecustomize.py`` is never modified.
A legacy PhySim-generated ``sitecustomize.py`` from earlier versions is removed.

Usage: install_runtime_shim.py --site-packages <path>
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path

# Any startup customization containing this marker was written by PhySim-MCP
# and may be safely replaced (it is no longer how the shim is installed).
SHIM_MARKER = "PhySim-MCP runtime"

SHIM_PTH = "import _physim_runtime_shim\n"

SHIM_MODULE = '''\
"""PhySim-MCP runtime shim (installed by scripts/install_runtime_shim.py).

Imported at interpreter startup from ``physim_runtime_shim.pth``. It:

* redirects POSIX shared memory to /tmp (via LD_PRELOAD) when /dev/shm is not
  writable, and
* points Mesa/Matplotlib/Python caches at writable directories.

Every step is best effort: a failure here must never prevent interpreter startup.
"""

from __future__ import annotations

import os
import sys
import tempfile
from pathlib import Path

_LIB = Path(sys.prefix) / "lib" / "libphysim_shm.so"
_REEXEC_FLAG = "PHYSIM_SHM_REEXEC"
_FORCE_ENV = "PHYSIM_FORCE_SHM_SHIM"


def _shared_memory_writable() -> bool:
    try:
        fd, path = tempfile.mkstemp(prefix=".physim_probe-", dir="/dev/shm")
    except OSError:
        return False
    os.close(fd)
    try:
        os.unlink(path)
    except OSError:
        pass
    return True


def _preload_active() -> bool:
    entries = os.environ.get("LD_PRELOAD", "").replace(":", " ").split()
    return str(_LIB) in entries


def _proc_cmdline() -> list[str]:
    raw = Path("/proc/self/cmdline").read_bytes()
    return [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\\0") if part]


def _activate_shm_shim(force: bool | None = None) -> None:
    if force is None:
        force = os.environ.get(_FORCE_ENV) == "1"
    if not _LIB.is_file() or _preload_active():
        return
    if not force and _shared_memory_writable():
        return
    os.environ["LD_PRELOAD"] = f"{_LIB} {os.environ.get('LD_PRELOAD', '')}".strip()
    if os.environ.get(_REEXEC_FLAG) == "1":
        return
    try:
        argv = _proc_cmdline()
    except OSError:
        return
    if not argv:
        return
    env = dict(os.environ)
    env[_REEXEC_FLAG] = "1"
    try:
        os.execve(sys.executable, argv, env)
    except OSError:
        pass


def _writable_dir(path: Path) -> bool:
    try:
        path.mkdir(parents=True, exist_ok=True)
        with tempfile.NamedTemporaryFile(dir=path, prefix=".physim_probe-"):
            pass
        return True
    except OSError:
        return False


def _configure_runtime_dirs() -> None:
    try:
        uid = os.getuid()
    except AttributeError:
        uid = 0
    root = Path(tempfile.gettempdir()) / f"physim_runtime_{uid}"
    root.mkdir(parents=True, exist_ok=True)
    try:
        os.chmod(root, 0o700)
    except OSError:
        pass

    def ensure(variable: str, default: Path | None, subdir: str) -> None:
        current = os.environ.get(variable)
        if current and _writable_dir(Path(current)):
            return
        if not current and default is not None and _writable_dir(default):
            os.environ[variable] = str(default)
            return
        fallback = root / subdir
        fallback.mkdir(parents=True, exist_ok=True)
        os.environ[variable] = str(fallback)

    home = Path(os.path.expanduser("~"))
    ensure("XDG_RUNTIME_DIR", Path("/run/user") / str(uid), "runtime")
    ensure("XDG_CACHE_HOME", home / ".cache", "cache")
    cache_home = Path(os.environ["XDG_CACHE_HOME"])
    ensure("MESA_SHADER_CACHE_DIR", cache_home / "mesa_shader_cache", "mesa")
    config_home = Path(os.environ.get("XDG_CONFIG_HOME", home / ".config"))
    ensure("MPLCONFIGDIR", config_home / "matplotlib", "matplotlib")


try:
    _configure_runtime_dirs()
    os.environ.setdefault("PYVISTA_OFF_SCREEN", "true")
    os.environ.setdefault("MPLBACKEND", "Agg")
    _activate_shm_shim()
except Exception:  # pragma: no cover - startup hooks must never break Python
    pass
'''


def _write_if_changed(path: Path, content: str) -> bool:
    if path.is_file():
        try:
            if path.read_text(encoding="utf-8") == content:
                return False
        except OSError:
            pass
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    tmp.write_text(content, encoding="utf-8")
    os.replace(tmp, path)
    return True


def install(site_packages: Path) -> list[str]:
    """Install (or refresh) the shim in *site_packages*; return performed actions."""
    actions: list[str] = []
    module_path = site_packages / "_physim_runtime_shim.py"
    pth_path = site_packages / "physim_runtime_shim.pth"
    if _write_if_changed(module_path, SHIM_MODULE):
        actions.append(f"wrote {module_path}")
    if _write_if_changed(pth_path, SHIM_PTH):
        actions.append(f"wrote {pth_path}")

    # Remove only a sitecustomize.py written by an older PhySim-MCP bootstrap.
    # Any other startup customization is left untouched.
    legacy = site_packages / "sitecustomize.py"
    if legacy.is_file():
        try:
            text = legacy.read_text(encoding="utf-8", errors="replace")
        except OSError:
            text = ""
        if SHIM_MARKER in text:
            legacy.unlink()
            actions.append(f"removed legacy {legacy}")
    return actions


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--site-packages", required=True, type=Path)
    args = parser.parse_args(argv)
    actions = install(args.site_packages)
    if actions:
        for action in actions:
            print(f"runtime shim: {action}")
    else:
        print(f"runtime shim: already installed in {args.site_packages}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
