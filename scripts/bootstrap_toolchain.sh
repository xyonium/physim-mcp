#!/usr/bin/env bash
# Bootstrap the local PhySim-MCP toolchain.
#
# Installs, under <repo>/.toolchain/ (git-ignored):
#   1. micromamba (Linux x86_64)
#   2. conda-forge env `physim` (DOLFINx >= 0.10, Gmsh, PyVista, FastMCP support, ...)
#   3. solidcraft-cli 0.55.0 (checksum-verified GitHub release binary)
#   4. headless rendering activation hooks (OSMesa / off-screen VTK)
#   5. a .pth-based runtime shim (writable cache dirs + optional POSIX-shm shim,
#      built with the env's `c-compiler` only when /dev/shm is not writable)
#
# The script is idempotent: existing binaries, declared package versions, and
# shims that already satisfy the requirements are reused instead of re-downloaded.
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
  # C compiler used to build the optional shared-memory shim (see ensure_shm_shim).
  c-compiler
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

env_requirement_status() {
  # Prints "missing ..." / "unsatisfied ..." reasons for the declared packages and
  # exits 0 when everything is present at a satisfying version, 1 when packages
  # are missing, and 2 when a declared version constraint is not met.
  "${MAMBA_BIN}" list -p "${ENV_DIR}" --json 2>/dev/null | "${ENV_PYTHON}" -c '
import json
import re
import sys


def parse(spec):
    match = re.match(r"^([A-Za-z0-9_.+-]+)\s*(?:(>=|<=|==|!=|>|<|=)\s*(\S+))?$", spec)
    if match is None:
        return spec, None, None
    return match.group(1), match.group(2), match.group(3)


def version_tuple(value):
    parts = re.findall(r"\d+", value)[:3]
    parts += ["0"] * (3 - len(parts))
    return tuple(int(part) for part in parts)


try:
    payload = json.load(sys.stdin)
except json.JSONDecodeError:
    print("could not read the conda package list")
    sys.exit(2)

packages = {pkg["name"]: pkg.get("version", "") for pkg in payload.get("packages", [])}
missing, unsatisfied = [], []
for spec in sys.argv[1:]:
    name, operator, wanted = parse(spec)
    installed = packages.get(name)
    if installed is None:
        missing.append(name)
        continue
    if operator is None:
        continue
    if operator == "=":
        if not re.match(re.escape(wanted) + r"($|[._+-])", installed):
            unsatisfied.append(f"{name}=={installed} (required {wanted})")
    else:
        have, want = version_tuple(installed), version_tuple(wanted)
        ok = {
            ">=": have >= want,
            ">": have > want,
            "<=": have <= want,
            "<": have < want,
            "==": have == want,
            "!=": have != want,
        }[operator]
        if not ok:
            unsatisfied.append(f"{name}=={installed} (required {operator}{wanted})")

for item in missing:
    print(f"missing {item}")
for item in unsatisfied:
    print(f"unsatisfied {item}")
sys.exit(0 if not (missing or unsatisfied) else (1 if not unsatisfied else 2))
' "${CONDA_PACKAGES[@]}"
}

ensure_conda_env() {
  if [[ ! -x "${ENV_PYTHON}" ]]; then
    log "creating conda env at ${ENV_DIR}"
    "${MAMBA_BIN}" create -y -p "${ENV_DIR}" -c conda-forge "${CONDA_PACKAGES[@]}"
    return
  fi
  local status=0 details
  details="$(env_requirement_status)" || status=$?
  if ((status == 0)); then
    log "conda env at ${ENV_DIR} satisfies all declared package versions"
    return
  fi
  if ((status == 1)); then
    log "installing missing packages into ${ENV_DIR}:"
    printf '%s\n' "${details}"
    "${MAMBA_BIN}" install -y --freeze-installed -p "${ENV_DIR}" -c conda-forge "${CONDA_PACKAGES[@]}"
    return
  fi
  log "updating ${ENV_DIR} to satisfy declared package versions:"
  printf '%s\n' "${details}"
  "${MAMBA_BIN}" install -y -p "${ENV_DIR}" -c conda-forge "${CONDA_PACKAGES[@]}"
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

shm_is_writable() {
  local probe
  probe="$(mktemp /dev/shm/.physim_probe.XXXXXX 2>/dev/null)" || return 1
  rm -f "${probe}"
  return 0
}

ensure_shm_shim() {
  # Some sandboxes (and containers with a read-only /dev/shm) deny POSIX shared
  # memory, which aborts MPI startup and Mesa's off-screen rendering. The shim
  # redirects shm_open/shm_unlink to /tmp when /dev/shm is not writable and is a
  # no-op passthrough elsewhere. It is only built when needed; set
  # PHYSIM_FORCE_SHM_SHIM=1 to build/test it on a host with a writable /dev/shm.
  if [[ "${PHYSIM_FORCE_SHM_SHIM:-0}" != "1" ]] && shm_is_writable; then
    log "/dev/shm is writable; shared-memory shim not required"
    return
  fi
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

ensure_runtime_shim() {
  # Installs _physim_runtime_shim.py + physim_runtime_shim.pth into site-packages.
  # The .pth hook is executed at interpreter startup, so an existing
  # sitecustomize.py is never overwritten; a legacy PhySim-generated
  # sitecustomize.py is removed by the installer.
  local site_packages
  site_packages="$("${ENV_PYTHON}" -c 'import sysconfig; print(sysconfig.get_paths()["purelib"])')"
  "${ENV_PYTHON}" "${SCRIPT_DIR}/install_runtime_shim.py" --site-packages "${site_packages}"
}

ensure_solidcraft_cli() {
  local installed_version=""
  if [[ -x "${SOLIDCRAFT_BIN}" ]]; then
    installed_version="$("${SOLIDCRAFT_BIN}" --version 2>/dev/null | head -n 1 || true)"
  fi
  if [[ "${installed_version}" == *"${SOLIDCRAFT_VERSION}"* ]]; then
    log "solidcraft-cli ${SOLIDCRAFT_VERSION} already installed"
    return
  fi
  if [[ -n "${installed_version}" ]]; then
    log "replacing solidcraft-cli '${installed_version}' with ${SOLIDCRAFT_VERSION}"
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
  installed_version="$("${SOLIDCRAFT_BIN}" --version 2>/dev/null | head -n 1 || true)"
  if [[ "${installed_version}" != *"${SOLIDCRAFT_VERSION}"* ]]; then
    die "installed solidcraft-cli does not report ${SOLIDCRAFT_VERSION}: '${installed_version}'"
  fi
  log "installed ${installed_version}"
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

  local solidcraft_version
  solidcraft_version="$("${SOLIDCRAFT_BIN}" --version 2>/dev/null | head -n 1 || true)"
  if [[ "${solidcraft_version}" != *"${SOLIDCRAFT_VERSION}"* ]]; then
    die "solidcraft-cli version mismatch: '${solidcraft_version}' (required ${SOLIDCRAFT_VERSION})"
  fi
  log "solidcraft-cli ${SOLIDCRAFT_VERSION} OK"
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
  ensure_runtime_shim
  ensure_solidcraft_cli
  ensure_headless_activation
  verify_toolchain
  log "done. Put the env on PATH with: export PATH=\"${ENV_DIR}/bin:\$PATH\""
}

main "$@"
