import subprocess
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
from physim_mcp.config import get_config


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
    assert "0.55" in res.stdout or "solidcraft" in res.stdout.lower()
