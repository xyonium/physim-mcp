#!/usr/bin/env bash
# Bootstrap the local PhySim-MCP toolchain.
#
# Installs, under <repo>/.toolchain/ (git-ignored):
#   1. micromamba (Linux x86_64)
#   2. conda-forge env `physim` (DOLFINx >= 0.10, Gmsh, PyVista, FastMCP support, ...)
#   3. solidcraft-cli 0.55.0 (checksum-verified GitHub release binary)
#   4. headless rendering activation hooks (OSMesa / off-screen VTK)
#
# The script is idempotent: existing binaries and environments that still pass
# their checks are reused instead of being re-downloaded.
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
REPO_ROOT="$(cd "${SCRIPT_DIR}/.." && pwd)"
TOOLCHAIN_DIR="${REPO_ROOT}/.toolchain"
BIN_DIR="${TOOLCHAIN_DIR}/bin"
ENV_DIR="${TOOLCHAIN_DIR}/envs/physim"
ENV_PYTHON="${ENV_DIR}/bin/python"
MAMBA_BIN="${BIN_DIR}/micromamba"

# Local shared-memory compatibility shim (see ensure_shm_shim).
SHM_SRC="${TOOLCHAIN_DIR}/lib/physim_shm.c"
SHM_LIB="${ENV_DIR}/lib/libphysim_shm.so"

# Keep micromamba state (package cache, sharded-repodata cache, lock files) local
# to the repo so the bootstrap also works where $HOME is not writable.
export MAMBA_ROOT_PREFIX="${TOOLCHAIN_DIR}/mamba"
export XDG_CACHE_HOME="${TOOLCHAIN_DIR}/cache"

MAMBA_URL="https://micro.mamba.pm/api/micromamba/linux-64/latest"

SOLIDCRAFT_VERSION="0.55.0"
SOLIDCRAFT_URL="https://github.com/tangency-labs/solidcraft/releases/download/v${SOLIDCRAFT_VERSION}/solidcraft-cli-${SOLIDCRAFT_VERSION}-linux-x86_64.tar.gz"
SOLIDCRAFT_SHA256="1747c0438b2ac9f5a5139cc90df50aa1222faf2e951401582a0749e916fd2470"
SOLIDCRAFT_BIN="${BIN_DIR}/solidcraft-cli"

CONDA_PACKAGES=(
  python=3.12
  "fenics-dolfinx>=0.10"
  mpich
  mpi4py
  petsc4py
  gmsh
  python-gmsh
  sympy
  pint
  scipy
  numpy
  meshio
  pyvista
  matplotlib
  "pydantic>=2"
  fastapi
  uvicorn
  pytest
  pytest-asyncio
  httpx
  packaging
  setuptools
  mesalib
  libegl
)

# Headless rendering: never require a display server.
export PYVISTA_OFF_SCREEN=true
export VTK_DEFAULT_RENDER_WINDOW_OFFSCREEN=1
export MPLBACKEND=Agg

log() {
  printf '[bootstrap] %s\n' "$*"
}

die() {
  printf '[bootstrap] ERROR: %s\n' "$*" >&2
  exit 1
}

require_host_commands() {
  local cmd
  for cmd in curl tar bzip2 sha256sum; do
    command -v "${cmd}" >/dev/null 2>&1 || die "required host command '${cmd}' not found"
  done
}

download() {
  # download <url> <destination>
  local url="$1" dest="$2" tmp
  tmp="$(mktemp "${dest}.XXXXXX")"
  log "downloading ${url}"
  if ! curl -fL --retry 3 --retry-delay 2 -o "${tmp}" "${url}"; then
    rm -f "${tmp}"
    die "download failed: ${url}"
  fi
  mv "${tmp}" "${dest}"
}

ensure_writable_home() {
  # micromamba records environments in ${HOME}/.conda/environments.txt and treats
  # an unwritable HOME as fatal. Fall back to a repo-local HOME when needed.
  if mkdir -p "${HOME}/.conda" 2>/dev/null; then
    return
  fi
  export HOME="${TOOLCHAIN_DIR}/home"
  mkdir -p "${HOME}/.conda"
  log "HOME is not writable; using ${HOME} for conda state"
}

ensure_micromamba() {
  if [[ -x "${MAMBA_BIN}" ]] && "${MAMBA_BIN}" --version >/dev/null 2>&1; then
    log "micromamba already installed: $("${MAMBA_BIN}" --version)"
    return
  fi
  local archive
  archive="$(mktemp "${TOOLCHAIN_DIR}/micromamba.XXXXXX.tar.bz2")"
  download "${MAMBA_URL}" "${archive}"
  tar -xjf "${archive}" -C "${TOOLCHAIN_DIR}" bin/micromamba
  rm -f "${archive}"
  chmod +x "${MAMBA_BIN}"
  "${MAMBA_BIN}" --version >/dev/null 2>&1 || die "micromamba binary is not runnable"
  log "installed $("${MAMBA_BIN}" --version)"
}

env_has_all_packages() {
  # env_has_all_packages <package-name>...
  "${MAMBA_BIN}" list -p "${ENV_DIR}" --json 2>/dev/null | "${ENV_PYTHON}" -c '
import json
import sys

present = {package["name"] for package in json.load(sys.stdin).get("packages", [])}
missing = [name for name in sys.argv[1:] if name not in present]
if missing:
    print("missing: " + ", ".join(missing))
    sys.exit(1)
' "$@"
}

ensure_conda_env() {
  local required=() spec
  for spec in "${CONDA_PACKAGES[@]}"; do
    required+=("${spec%%[<>=]*}")
  done
  if [[ -x "${ENV_PYTHON}" ]] && env_has_all_packages "${required[@]}"; then
    log "conda env at ${ENV_DIR} already provides all required packages"
    return
  fi
  if [[ -x "${ENV_PYTHON}" ]]; then
    log "installing missing packages into ${ENV_DIR}"
    "${MAMBA_BIN}" install -y --freeze-installed -p "${ENV_DIR}" -c conda-forge "${CONDA_PACKAGES[@]}"
  else
    log "creating conda env at ${ENV_DIR}"
    "${MAMBA_BIN}" create -y -p "${ENV_DIR}" -c conda-forge "${CONDA_PACKAGES[@]}"
  fi
}

ensure_pip_packages() {
  local missing=()
  "${ENV_PYTHON}" -c 'import mcp' >/dev/null 2>&1 || missing+=(mcp)
  "${ENV_PYTHON}" -c 'import fastmcp' >/dev/null 2>&1 || missing+=(fastmcp)
  if ((${#missing[@]} > 0)); then
    log "installing Python packages via pip: ${missing[*]}"
    "${ENV_PYTHON}" -m pip install --no-cache-dir "${missing[@]}"
  else
    log "Python packages already present: mcp, fastmcp"
  fi
}

ensure_editable_install() {
  if REPO_ROOT="${REPO_ROOT}" "${ENV_PYTHON}" -c '
import os
import pathlib
import sys

import physim_mcp

source = pathlib.Path(physim_mcp.__file__).resolve()
root = pathlib.Path(os.environ["REPO_ROOT"]).resolve()
sys.exit(0 if root in source.parents else 1)
' >/dev/null 2>&1; then
    log "physim-mcp already installed in editable mode"
    return
  fi
  log "installing physim-mcp in editable mode"
  "${ENV_PYTHON}" -m pip install --no-cache-dir --no-build-isolation --no-deps -e "${REPO_ROOT}"
}

ensure_shm_shim() {
  # Some sandboxes (and containers with a read-only /dev/shm) deny POSIX shared
  # memory, which aborts MPI startup and Mesa's off-screen rendering. The shim
  # redirects shm_open/shm_unlink to /tmp when /dev/shm is not writable and is a
  # no-op passthrough elsewhere.
  local cc="${ENV_DIR}/bin/x86_64-conda-linux-gnu-gcc"
  local tmp_src
  mkdir -p "${TOOLCHAIN_DIR}/lib" "${ENV_DIR}/lib"
  tmp_src="$(mktemp "${TOOLCHAIN_DIR}/lib/physim_shm.XXXXXX.c")"
  cat >"${tmp_src}" <<'EOF'
/* Redirect POSIX shared memory to /tmp when /dev/shm is not writable. */
#define _GNU_SOURCE
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <stdlib.h>
#include <string.h>
#include <sys/types.h>
#include <unistd.h>

#define SHM_DIR "/dev/shm"
#define FALLBACK_PREFIX "/tmp/.physim_shm_"

static int fallback = -1;

static int probe_shm(void)
{
    char path[] = SHM_DIR "/.physim_probe_XXXXXX";
    int fd = mkstemp(path);
    if (fd < 0)
        return 1;
    close(fd);
    unlink(path);
    return 0;
}

static int use_fallback(void)
{
    if (fallback < 0)
        fallback = probe_shm();
    return fallback;
}

static void fallback_path(const char *name, char *out, size_t out_len)
{
    const size_t plen = sizeof(FALLBACK_PREFIX) - 1;
    size_t i;
    if (out_len <= plen) {
        if (out_len > 0)
            out[0] = '\0';
        return;
    }
    memcpy(out, FALLBACK_PREFIX, plen);
    i = plen;
    if (name != NULL) {
        while (*name == '/')
            name++;
        for (; *name != '\0' && i + 1 < out_len; ++name) {
            char c = *name;
            out[i++] = (c == '/') ? '_' : c;
        }
    }
    out[i] = '\0';
}

int shm_open(const char *name, int oflag, mode_t mode)
{
    static int (*real_shm_open)(const char *, int, mode_t);
    if (use_fallback()) {
        char path[4096];
        fallback_path(name, path, sizeof path);
        return open(path, oflag | O_CLOEXEC, mode);
    }
    if (real_shm_open == NULL)
        real_shm_open = (int (*)(const char *, int, mode_t))dlsym(RTLD_NEXT, "shm_open");
    if (real_shm_open == NULL) {
        errno = ENOSYS;
        return -1;
    }
    return real_shm_open(name, oflag, mode);
}

int shm_unlink(const char *name)
{
    static int (*real_shm_unlink)(const char *);
    if (use_fallback()) {
        char path[4096];
        fallback_path(name, path, sizeof path);
        return unlink(path);
    }
    if (real_shm_unlink == NULL)
        real_shm_unlink = (int (*)(const char *))dlsym(RTLD_NEXT, "shm_unlink");
    if (real_shm_unlink == NULL) {
        errno = ENOSYS;
        return -1;
    }
    return real_shm_unlink(name);
}
EOF
  if [[ -f "${SHM_LIB}" ]] && cmp -s "${tmp_src}" "${SHM_SRC}"; then
    rm -f "${tmp_src}"
    log "shared-memory shim already built: ${SHM_LIB}"
    return
  fi
  mv "${tmp_src}" "${SHM_SRC}"
  if [[ ! -x "${cc}" ]]; then
    cc="$(command -v gcc || true)"
    [[ -n "${cc}" ]] || die "no C compiler available to build the shared-memory shim"
  fi
  "${cc}" -shared -fPIC -O2 -o "${SHM_LIB}" "${SHM_SRC}" -ldl
  log "built shared-memory shim: ${SHM_LIB}"
}

ensure_sitecustomize() {
  # sitecustomize is imported by every Python process started from this env. It
  # preloads the shim for child processes and re-execs once with LD_PRELOAD when
  # /dev/shm is not writable (ctypes.RTLD_GLOBAL alone cannot interpose libc,
  # which is always earlier in the global symbol scope), and it redirects Mesa /
  # Matplotlib caches to writable directories.
  local site_packages tmp_file
  site_packages="$("${ENV_PYTHON}" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
  tmp_file="$(mktemp "${TOOLCHAIN_DIR}/sitecustomize.XXXXXX.py")"
  cat >"${tmp_file}" <<'EOF'
"""PhySim-MCP runtime compatibility shims (installed by scripts/bootstrap_toolchain.sh).

* Works around POSIX shared memory being unavailable (for example in a
  workspace-restricted sandbox where /dev/shm is not writable): a small
  LD_PRELOAD library redirects shm_open/shm_unlink to /tmp.
* Points Mesa, Matplotlib, and Python caches at writable fallback directories
  under /tmp/physim_runtime_<uid>.
"""

from __future__ import annotations

import os
import re
import sys
import tempfile
from pathlib import Path

_LIB = Path(sys.prefix) / "lib" / "libphysim_shm.so"
_REEXEC_FLAG = "PHYSIM_SHM_REEXEC"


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
    entries = re.split(r"[\s:]+", os.environ.get("LD_PRELOAD", ""))
    return str(_LIB) in entries


def _activate_shm_shim() -> None:
    if not _LIB.is_file() or _shared_memory_writable() or _preload_active():
        return
    os.environ["LD_PRELOAD"] = f"{_LIB} {os.environ.get('LD_PRELOAD', '')}".strip()
    if os.environ.get(_REEXEC_FLAG) == "1":
        return
    try:
        raw = Path("/proc/self/cmdline").read_bytes()
    except OSError:
        return
    argv = [part.decode("utf-8", "surrogateescape") for part in raw.split(b"\0") if part]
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


_configure_runtime_dirs()
os.environ.setdefault("PYVISTA_OFF_SCREEN", "true")
os.environ.setdefault("MPLBACKEND", "Agg")
_activate_shm_shim()
EOF
  if cmp -s "${tmp_file}" "${site_packages}/sitecustomize.py" 2>/dev/null; then
    rm -f "${tmp_file}"
    log "runtime shim already installed: ${site_packages}/sitecustomize.py"
    return
  fi
  mv "${tmp_file}" "${site_packages}/sitecustomize.py"
  log "installed runtime shim: ${site_packages}/sitecustomize.py"
}

ensure_solidcraft_cli() {
  if [[ -x "${SOLIDCRAFT_BIN}" ]] && "${SOLIDCRAFT_BIN}" --version >/dev/null 2>&1; then
    log "solidcraft-cli already installed: $("${SOLIDCRAFT_BIN}" --version | head -n 1)"
    return
  fi
  local archive extract_dir actual found
  archive="$(mktemp "${TOOLCHAIN_DIR}/solidcraft-cli.XXXXXX.tar.gz")"
  download "${SOLIDCRAFT_URL}" "${archive}"
  actual="$(sha256sum "${archive}" | cut -d ' ' -f 1)"
  if [[ "${actual}" != "${SOLIDCRAFT_SHA256}" ]]; then
    rm -f "${archive}"
    die "sha256 mismatch for ${SOLIDCRAFT_URL}: expected ${SOLIDCRAFT_SHA256}, got ${actual}"
  fi
  log "sha256 verified: ${actual}"
  extract_dir="$(mktemp -d "${TOOLCHAIN_DIR}/solidcraft-cli.XXXXXX")"
  tar -xzf "${archive}" -C "${extract_dir}"
  found="$(find "${extract_dir}" -type f -name 'solidcraft-cli' -perm -u+x -print -quit)"
  if [[ -z "${found}" ]]; then
    found="$(find "${extract_dir}" -type f -name 'solidcraft-cli' -print -quit)"
  fi
  if [[ -z "${found}" ]]; then
    rm -rf "${extract_dir}" "${archive}"
    die "archive ${SOLIDCRAFT_URL} does not contain a solidcraft-cli binary"
  fi
  install -m 0755 "${found}" "${SOLIDCRAFT_BIN}"
  rm -rf "${extract_dir}" "${archive}"
  "${SOLIDCRAFT_BIN}" --version >/dev/null 2>&1 || die "solidcraft-cli is not runnable"
  log "installed solidcraft-cli $("${SOLIDCRAFT_BIN}" --version | head -n 1)"
}

ensure_headless_activation() {
  # `micromamba activate physim` sources these, keeping VTK off-screen by default.
  local activate_dir="${ENV_DIR}/etc/conda/activate.d"
  mkdir -p "${activate_dir}"
  cat >"${activate_dir}/physim_headless.sh" <<'EOF'
export PYVISTA_OFF_SCREEN=true
export VTK_DEFAULT_RENDER_WINDOW_OFFSCREEN=1
export MPLBACKEND=Agg
EOF
  log "wrote headless rendering activation script: ${activate_dir}/physim_headless.sh"
}

verify_toolchain() {
  log "verifying toolchain"
  "${MAMBA_BIN}" --version
  "${ENV_PYTHON}" --version

  "${ENV_PYTHON}" - <<'PY'
import fastapi  # noqa: F401
import gmsh  # noqa: F401
import mcp  # noqa: F401
import packaging  # noqa: F401
import pint  # noqa: F401
import pydantic  # noqa: F401
import sympy  # noqa: F401

print("core Python imports OK")
PY

  if ! "${ENV_PYTHON}" - <<'PY'
import dolfinx
import dolfinx.fem.petsc  # noqa: F401  (explicit submodule in DOLFINx >= 0.10)
import dolfinx.io.gmsh  # noqa: F401  (DOLFINx >= 0.10 Gmsh reader)
from packaging.version import Version

assert Version(dolfinx.__version__) >= Version("0.10.0"), dolfinx.__version__
assert hasattr(dolfinx.fem.petsc, "NonlinearProblem")
assert hasattr(dolfinx.io.gmsh, "read_from_msh")
assert hasattr(dolfinx.mesh, "create_submesh")
print(f"dolfinx {dolfinx.__version__} OK")
PY
  then
    die "DOLFINx check failed. If MPI aborted with a shared-memory error, /dev/shm must be writable or the local shm shim must be functional."
  fi

  if ! "${ENV_PYTHON}" - <<'PY'
import pathlib
import tempfile

import pyvista as pv

pv.OFF_SCREEN = True
plotter = pv.Plotter(off_screen=True, window_size=(160, 120))
plotter.add_mesh(pv.Sphere())
png = pathlib.Path(tempfile.mkdtemp()) / "smoke.png"
plotter.screenshot(str(png))
plotter.close()
assert png.stat().st_size > 500, png.stat().st_size
print(f"pyvista {pv.__version__} off-screen render OK ({png.stat().st_size} bytes)")
PY
  then
    die "PyVista off-screen render failed. Ensure /dev/dri is accessible, or provide OSMesa (e.g. apt install libosmesa6) and VTK_DEFAULT_OPENGL_WINDOW=vtkOSOpenGLRenderWindow."
  fi

  "${SOLIDCRAFT_BIN}" --version | head -n 1
  log "toolchain OK"
}

main() {
  require_host_commands
  mkdir -p "${TOOLCHAIN_DIR}" "${BIN_DIR}"
  ensure_writable_home
  ensure_micromamba
  ensure_conda_env
  ensure_pip_packages
  ensure_editable_install
  ensure_shm_shim
  ensure_sitecustomize
  ensure_solidcraft_cli
  ensure_headless_activation
  verify_toolchain
  log "done. Put the env on PATH with: export PATH=\"${ENV_DIR}/bin:\$PATH\""
}

main "$@"
