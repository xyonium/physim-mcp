import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
from packaging.version import Version
import dolfinx
import dolfinx.fem.petsc
import dolfinx.io.gmsh
import gmsh
import sympy
import pint
import pyvista as pv
import mcp
import fastapi
import _physim_runtime_shim as runtime_shim
from physim_mcp.config import REPO_ROOT, get_config


def _load_runtime_shim_installer():
    path = REPO_ROOT / "scripts" / "install_runtime_shim.py"
    spec = importlib.util.spec_from_file_location("physim_install_runtime_shim", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


installer = _load_runtime_shim_installer()

_CHILD_PROBE = (
    "import json, os, sys\n"
    "print(json.dumps({\n"
    "    'argv': sys.argv[1:],\n"
    "    'preload': os.environ.get('LD_PRELOAD', ''),\n"
    "    'reexec': os.environ.get('PHYSIM_SHM_REEXEC', ''),\n"
    "    'custom': os.environ.get('CUSTOM_ENV_VAR', ''),\n"
    "    'shim_loaded': '_physim_runtime_shim' in sys.modules,\n"
    "    'lib_mapped': any('libphysim_shm' in line for line in open('/proc/self/maps')),\n"
    "}))"
)


def _run_child(env_overrides):
    """Start a real interpreter through the installed .pth startup hook."""
    cfg = get_config()
    child_env = os.environ.copy()
    for variable in (
        "LD_PRELOAD",
        "PHYSIM_SHM_REEXEC",
        "PHYSIM_FORCE_SHM_SHIM",
        "PHYSIM_SHM_PROBE_DIR",
        "CUSTOM_ENV_VAR",
    ):
        child_env.pop(variable, None)
    child_env.update(env_overrides)
    completed = subprocess.run(
        [str(cfg.python_executable), "-c", _CHILD_PROBE, "--flag", "arg with spaces"],
        env=child_env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert completed.stderr == ""
    return json.loads(completed.stdout)


def test_dolfinx_version_and_core_packages():
    assert Version(dolfinx.__version__) >= Version("0.10.0")
    assert hasattr(dolfinx.fem.petsc, "NonlinearProblem")
    assert hasattr(dolfinx.io.gmsh, "read_from_msh")
    assert hasattr(dolfinx.mesh, "create_submesh")


def test_pyvista_offscreen_render(tmp_path):
    pv.OFF_SCREEN = True
    plotter = pv.Plotter(off_screen=True, window_size=(320, 240))
    plotter.add_mesh(pv.Sphere())
    out = tmp_path / "sphere.png"
    plotter.screenshot(str(out))
    plotter.close()
    assert out.exists() and out.stat().st_size > 500


def test_solidcraft_cli_available():
    cfg = get_config()
    assert cfg.solidcraft_cli.exists()
    res = subprocess.run([str(cfg.solidcraft_cli), "--version"], capture_output=True, text=True, check=True)
    assert "0.55.0" in res.stdout


def test_get_config_defaults_overrides_and_invalid_port(tmp_path, monkeypatch):
    for variable in ("PHYSIM_WORKSPACE_ROOT", "PHYSIM_SOLIDCRAFT_CLI", "PHYSIM_VIEWER_PORT", "PHYSIM_PYTHON"):
        monkeypatch.delenv(variable, raising=False)

    default = get_config()
    assert default.workspace_root == Path.home() / "physim_projects"
    assert default.runtime_dir == default.workspace_root / ".runtime"
    assert default.default_viewer_port == 18420
    assert default.solidcraft_cli.name == "solidcraft-cli"
    assert default.solidcraft_cli.exists()

    monkeypatch.setenv("PHYSIM_WORKSPACE_ROOT", str(tmp_path / "workspace"))
    monkeypatch.setenv("PHYSIM_SOLIDCRAFT_CLI", str(tmp_path / "solidcraft-cli"))
    monkeypatch.setenv("PHYSIM_PYTHON", str(tmp_path / "python"))
    monkeypatch.setenv("PHYSIM_VIEWER_PORT", "19001")
    override = get_config()
    assert override.workspace_root == tmp_path / "workspace"
    assert override.runtime_dir == tmp_path / "workspace" / ".runtime"
    assert override.solidcraft_cli == tmp_path / "solidcraft-cli"
    assert override.python_executable == tmp_path / "python"
    assert override.default_viewer_port == 19001

    monkeypatch.setenv("PHYSIM_VIEWER_PORT", "not-a-port")
    with pytest.raises(ValueError, match="PHYSIM_VIEWER_PORT"):
        get_config()


def test_runtime_shim_install_preserves_existing_sitecustomize(tmp_path):
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    sitecustomize = site_packages / "sitecustomize.py"
    sitecustomize.write_text("SENTINEL = 'user customization'\n", encoding="utf-8")

    actions = installer.install(site_packages)

    assert sitecustomize.read_text(encoding="utf-8") == "SENTINEL = 'user customization'\n"
    assert (site_packages / "_physim_runtime_shim.py").is_file()
    pth = site_packages / "physim_runtime_shim.pth"
    assert pth.read_text(encoding="utf-8").strip() == "import _physim_runtime_shim"
    assert actions
    assert installer.install(site_packages) == []


def test_runtime_shim_removes_exact_legacy_sitecustomize(tmp_path):
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    legacy = site_packages / "sitecustomize.py"
    legacy.write_text(installer.LEGACY_SITECUSTOMIZE_TEMPLATE, encoding="utf-8")

    installer.install(site_packages)

    assert not legacy.exists()


def test_runtime_shim_preserves_user_modified_legacy_sitecustomize(tmp_path):
    site_packages = tmp_path / "site-packages"
    site_packages.mkdir()
    legacy = site_packages / "sitecustomize.py"
    modified = installer.LEGACY_SITECUSTOMIZE_TEMPLATE + "\nUSER_EXTRA = True\n"
    legacy.write_text(modified, encoding="utf-8")

    installer.install(site_packages)

    assert legacy.exists()
    assert legacy.read_text(encoding="utf-8") == modified


@pytest.fixture
def shim_harness(tmp_path, monkeypatch):
    lib = tmp_path / "libphysim_shm.so"
    lib.write_text("", encoding="utf-8")
    calls = []

    def fake_execve(path, argv, env):
        calls.append((path, argv, env))

    monkeypatch.setattr(runtime_shim, "_LIB", lib)
    monkeypatch.setattr(runtime_shim, "_preload_active", lambda: False)
    monkeypatch.setattr(
        runtime_shim,
        "_proc_cmdline",
        lambda: ["/opt/python", "/opt/script.py", "--flag", "value"],
    )
    monkeypatch.setattr(runtime_shim.os, "execve", fake_execve)
    monkeypatch.setenv("LD_PRELOAD", "")
    monkeypatch.delenv("PHYSIM_SHM_REEXEC", raising=False)
    monkeypatch.delenv("PHYSIM_FORCE_SHM_SHIM", raising=False)
    return SimpleNamespace(lib=lib, calls=calls)


def test_runtime_shim_inactive_when_dev_shm_writable(shim_harness, monkeypatch):
    monkeypatch.setattr(runtime_shim, "_shared_memory_writable", lambda: True)
    runtime_shim._activate_shm_shim()
    assert shim_harness.calls == []
    assert os.environ["LD_PRELOAD"] == ""


def test_runtime_shim_inactive_when_already_preloaded(shim_harness, monkeypatch):
    monkeypatch.setattr(runtime_shim, "_shared_memory_writable", lambda: False)
    monkeypatch.setattr(runtime_shim, "_preload_active", lambda: True)
    runtime_shim._activate_shm_shim()
    assert shim_harness.calls == []


def test_runtime_shim_active_when_restricted_and_preserves_argv_env(shim_harness, monkeypatch):
    monkeypatch.setattr(runtime_shim, "_shared_memory_writable", lambda: False)
    runtime_shim._activate_shm_shim()
    assert len(shim_harness.calls) == 1
    executable, argv, env = shim_harness.calls[0]
    assert executable == sys.executable
    assert argv == ["/opt/python", "/opt/script.py", "--flag", "value"]
    assert env["PHYSIM_SHM_REEXEC"] == "1"
    assert str(shim_harness.lib) in env["LD_PRELOAD"]
    assert env["PATH"] == os.environ["PATH"]


def test_runtime_shim_force_flag_overrides_writable_shm(shim_harness, monkeypatch):
    monkeypatch.setenv("PHYSIM_FORCE_SHM_SHIM", "1")
    monkeypatch.setattr(runtime_shim, "_shared_memory_writable", lambda: True)
    runtime_shim._activate_shm_shim()
    assert len(shim_harness.calls) == 1


def test_runtime_shim_reexec_once_guard(shim_harness, monkeypatch):
    monkeypatch.setenv("PHYSIM_SHM_REEXEC", "1")
    monkeypatch.setattr(runtime_shim, "_shared_memory_writable", lambda: False)
    runtime_shim._activate_shm_shim()
    assert shim_harness.calls == []
    assert str(shim_harness.lib) in os.environ["LD_PRELOAD"]


def test_runtime_shim_real_child_writable_probe_dir(tmp_path):
    result = _run_child({"PHYSIM_SHM_PROBE_DIR": str(tmp_path)})

    assert result["argv"] == ["--flag", "arg with spaces"]
    assert result["preload"] == ""
    assert result["reexec"] == ""
    assert result["shim_loaded"] is True
    assert result["lib_mapped"] is False


def test_runtime_shim_real_child_reexecutes_once():
    cfg = get_config()
    shim_lib = Path(cfg.python_executable).resolve().parent.parent / "lib" / "libphysim_shm.so"
    if not shim_lib.is_file():
        pytest.skip("libphysim_shm.so is not built on this host (writable /dev/shm)")

    result = _run_child({"PHYSIM_FORCE_SHM_SHIM": "1", "CUSTOM_ENV_VAR": "keep_me"})

    assert result["argv"] == ["--flag", "arg with spaces"]
    assert result["reexec"] == "1"
    assert result["custom"] == "keep_me"
    assert result["shim_loaded"] is True
    assert result["lib_mapped"] is True
    assert str(shim_lib) in result["preload"]
