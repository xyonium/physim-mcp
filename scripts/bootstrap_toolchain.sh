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
import dolfinx.io.gmsh  # noqa: F401  (DOLFINx >= 0.10 Gmsh reader)
from packaging.version import Version

assert Version(dolfinx.__version__) >= Version("0.10.0"), dolfinx.__version__
assert hasattr(dolfinx.fem.petsc, "NonlinearProblem")
assert hasattr(dolfinx.io.gmsh, "read_from_msh")
assert hasattr(dolfinx.mesh, "create_submesh")
print(f"dolfinx {dolfinx.__version__} OK")
PY
  then
    die "DOLFINx check failed. If MPI aborted with a shared-memory error, /dev/shm must be writable (containers: --shm-size=1g)."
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
  ensure_solidcraft_cli
  ensure_headless_activation
  verify_toolchain
  log "done. Put the env on PATH with: export PATH=\"${ENV_DIR}/bin:\$PATH\""
}

main "$@"
