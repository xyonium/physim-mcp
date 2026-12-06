"""Task 11 — end-to-end verification benchmarks driven through the MCP server.

Each benchmark exercises the *installed* 20-tool surface exactly as an MCP
client would (``mcp.call_tool``) and covers one full physics + workflow story:

1. ``test_e2e_benchmark_1_cottrell_1d_analytical_and_point_surface``
   1D transient reaction–diffusion against the exact finite-slab series (which
   reduces to the Cottrell flux in the semi-infinite limit) plus a 1D 0D-point
   Langmuir coverage species with a combined bulk + surface inventory balance.
2. ``test_e2e_benchmark_2_multiregion_thermal_and_internal_langmuir_surface``
   2D axisymmetric three-region sensor (Heater + Substrate + SensingFilm):
   whole-domain ``T``, a ``c_A`` codim-0 submesh on ``SensingFilm`` and ``theta``
   on the internal ``SensingFilm|Substrate`` codim-1 interface, with the
   two-level mesh-independence check, then a live Three.js viewer and PNGs.
3. ``test_e2e_benchmark_3_3d_solidcraft_step_roundtrip_sweep_and_html_export``
   3D SolidCraft parametric micro-electrode sensor -> ``.sc`` + ``.step`` ->
   ``.step`` re-import into a second project (geometric sweep refused, material
   sweep accepted) -> 2-point geometric sweep on the ``.sc`` project ->
   ``viz_publish`` -> standalone HTML export.

Every test tears its detached worker/viewer down in ``finally`` so the suite
leaves no background process behind.
"""

from __future__ import annotations

import asyncio
import base64
import gzip
import json
import math
import re
import time
import unicodedata
import urllib.request
from pathlib import Path
from typing import Any

import numpy
import pytest

from physim_mcp.server.app import create_mcp_server
from physim_mcp.viz.daemon import stop_viewer_daemon

REPO_ROOT = Path(__file__).resolve().parents[2]
PHYSIM_SERVER_SCRIPT = REPO_ROOT / ".toolchain/envs/physim/bin/physim-mcp"
EXPECTED_TOOLS = {
    "project_create",
    "project_get",
    "project_list",
    "spec_update",
    "spec_validate",
    "symbolic_analyze",
    "weak_form_override",
    "symbolic_confirm",
    "geometry_build",
    "geometry_import",
    "geometry_inspect",
    "mesh_generate",
    "geometry_confirm",
    "sim_run",
    "sim_sweep",
    "sim_status",
    "sim_cancel",
    "sim_results",
    "viz_publish",
    "viz_export_html",
}

JOB_TIMEOUT_S = 300.0
TERMINAL_STATUSES = {"COMPLETED", "FAILED", "PARTIAL", "CANCELLED"}


# ---------------------------------------------------------------------------
# MCP call helpers
# ---------------------------------------------------------------------------


async def _call(mcp, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Invoke one MCP tool and return its structured payload."""
    result = await mcp.call_tool(name, arguments or {})
    assert not result.is_error, result.content
    payload = result.structured_content
    assert isinstance(payload, dict), payload
    return payload


async def _ok(mcp, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = await _call(mcp, name, arguments)
    assert payload["ok"], payload
    return payload


async def _wait_for_terminal(mcp, job_id: str, *, timeout: float = JOB_TIMEOUT_S) -> dict[str, Any]:
    """Poll ``sim_status`` until the detached job reaches a terminal status."""
    deadline = time.monotonic() + timeout
    polled: dict[str, Any] = {}
    while time.monotonic() < deadline:
        polled = await _ok(mcp, "sim_status", {"job_id": job_id})
        if str(polled["job"]["status"]) in TERMINAL_STATUSES:
            return polled
        await asyncio.sleep(0.25)
    raise AssertionError(
        f"job {job_id!r} did not finish within {timeout:.0f}s: "
        + json.dumps(polled.get("job"), indent=2)
    )


async def _run_to_completion(
    mcp,
    project_id: str,
    *,
    solver_options: dict[str, Any] | None = None,
    launched_jobs: list[str] | None = None,
) -> dict[str, Any]:
    """``sim_run`` -> poll ``sim_status`` -> ``sim_results`` for one project.

    ``launched_jobs`` receives the job id *immediately* after the launch returns
    and before any polling, so a failure anywhere in the pipeline still lets the
    caller cancel the detached worker in ``finally``.
    """
    arguments: dict[str, Any] = {"project_id": project_id}
    if solver_options is not None:
        arguments["solver_options"] = solver_options
    launched = await _ok(mcp, "sim_run", arguments)
    job = launched["job"]
    if launched_jobs is not None:
        launched_jobs.append(job["job_id"])
    assert job["status"] in {"RUNNING", "PENDING", "COMPLETED"}, job
    polled = await _wait_for_terminal(mcp, job["job_id"])
    assert polled["job"]["status"] == "COMPLETED", polled["job"]
    results = await _ok(mcp, "sim_results", {"project_id": project_id})
    assert results["status"] == "COMPLETED", results
    return results


async def _run_sweep_to_completion(
    mcp,
    project_id: str,
    sweep_envelope: dict[str, Any],
    *,
    launched_jobs: list[str] | None = None,
) -> dict[str, Any]:
    """``sim_sweep`` -> poll ``sim_status`` -> ``sim_results`` (job registered first)."""
    launched = await _ok(
        mcp, "sim_sweep", {"project_id": project_id, "sweep_envelope": sweep_envelope}
    )
    job = launched["job"]
    if launched_jobs is not None:
        launched_jobs.append(job["job_id"])
    polled = await _wait_for_terminal(mcp, job["job_id"])
    assert polled["job"]["status"] == "COMPLETED", polled["job"]
    results = await _ok(mcp, "sim_results", {"project_id": project_id})
    assert results["status"] == "COMPLETED", results
    return results


async def _project_at_gate_a(
    mcp,
    *,
    name: str,
    dimension: int,
    coordinate_system: str,
    spec: dict[str, Any],
) -> str:
    """Drive ``project_create`` -> ``spec_update`` -> validate/analyze -> Gate A."""
    created = await _ok(
        mcp,
        "project_create",
        {"name": name, "dimension": dimension, "coordinate_system": coordinate_system},
    )
    project_id = created["project_id"]
    await _ok(mcp, "spec_update", {"project_id": project_id, "patch": spec})
    validated = await _ok(mcp, "spec_validate", {"project_id": project_id})
    assert validated["valid"] is True, validated.get("issues")
    analyzed = await _ok(mcp, "symbolic_analyze", {"project_id": project_id})
    assert analyzed["stage"] == "EQUATION_REVIEW", analyzed
    symbolic = analyzed.get("symbolic") or {}
    assert symbolic.get("equations"), symbolic
    confirmed = await _ok(
        mcp,
        "symbolic_confirm",
        {
            "project_id": project_id,
            "note": "Benchmark: the user reviewed the equations and reductions.",
        },
    )
    assert confirmed["stage"] == "EQUATION_CONFIRMED", confirmed
    assert confirmed["gates"]["a"]["approved"] is True
    return project_id


async def _project_at_gate_b(
    mcp,
    project_id: str,
    *,
    mesh_size: float,
    geometry_payload: dict[str, Any] | None = None,
    geometry_mode: str = "gmsh_native",
    sweep_envelope: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """``geometry_build`` -> ``mesh_generate`` -> Gate B for one project.

    Returns the geometry summary, the mesh summary and the Gate B payload so a
    benchmark can inspect everything without a second ``project_get``.
    """
    built = await _ok(
        mcp,
        "geometry_build",
        {"project_id": project_id, "mode": geometry_mode, "payload": geometry_payload},
    )
    assert built["geometry"]["geometry_hash"], built
    meshed = await _ok(mcp, "mesh_generate", {"project_id": project_id, "mesh_size": mesh_size})
    assert meshed["stage"] == "MESH_BC_REVIEW", meshed
    arguments: dict[str, Any] = {
        "project_id": project_id,
        "note": "Benchmark: the user reviewed the CAD and the colour-coded BC map.",
    }
    if sweep_envelope is not None:
        arguments["sweep_envelope"] = sweep_envelope
    confirmed = await _ok(mcp, "geometry_confirm", arguments)
    assert confirmed["stage"] == "READY_TO_SOLVE", confirmed
    assert confirmed["gates"]["b"]["approved"] is True
    return {
        "confirmed": confirmed,
        "geometry": built["geometry"],
        "mesh": meshed["mesh"],
    }


def _project_dir(workspace_root: Path, project_id: str) -> Path:
    return workspace_root / project_id


def _viewer_json(url: str, path: str = "") -> Any:
    """GET one viewer-daemon URL and decode its JSON body."""
    with urllib.request.urlopen(f"{url.rstrip('/')}{path}", timeout=60.0) as response:
        assert response.status == 200, response.status
        return json.loads(response.read().decode("utf-8"))


# ---------------------------------------------------------------------------
# Benchmark 1 — 1D analytical reaction–diffusion + 0D-point Langmuir coverage
# ---------------------------------------------------------------------------

#: 1D reaction–diffusion slab: c(0)=c_bulk, c(L)=0, first-order sink -k*c_A.
B1_L = 2.5e-5
B1_AREA = 1.0e-6
B1_D = 1.0e-9
B1_K = 1.6  # L*sqrt(k/D) == 1.0
B1_C = 1.0
B1_TAU = B1_L * B1_L / B1_D  # diffusion time
B1_T_END = 5.0 * B1_TAU
B1_DT = B1_T_END / 100.0
B1_LAMBDA = B1_L * math.sqrt(B1_K / B1_D)

#: Genuinely closed 1D slab (zero-flux at *both* ends) with a 0D point Langmuir
#: coverage species at x = L.  The run is long enough (5 x diffusion time) for the
#: bulk to redistribute, so the final state is the true closed-box equilibrium:
#: uniform c_inf = c_bulk - (Gamma_max / L) * theta_inf.
B1B_L = 1.0e-3
B1B_AREA = 1.0e-6
B1B_D = 1.0e-9
B1B_GAMMA = 1.0e-6
B1B_K_ADS = 1.0e-2
B1B_K_DES = 1.0e-2
B1B_C = 1.0
B1B_TAU_DIFF = B1B_L * B1B_L / B1B_D
B1B_T_END = 5.0 * B1B_TAU_DIFF
B1B_DT = B1B_T_END / 100.0


def _b1_flux_spec() -> dict[str, Any]:
    return {
        "name": "cottrell-1d",
        "domain": "sensor_rd",
        "dimension": 1,
        "coordinate_system": "cartesian",
        "characteristic_scales": {
            "L_x": B1_L,
            "area": B1_AREA,
            "time_end": B1_T_END,
            "units": "m",
        },
        "parameters": [
            {"name": "D_A", "value": B1_D, "unit": "m^2/s", "role": "material"},
            {"name": "k_rxn", "value": B1_K, "unit": "1/s", "role": "kinetic"},
            {"name": "c_bulk", "value": B1_C, "unit": "mol/m^3", "role": "operating"},
        ],
        "subdomains": [{"name": "Slab"}],
        "boundaries": [
            {
                "name": "Left",
                "predicate": {"type": "plane", "axis": "x", "position": "min", "tol": 1e-12},
            },
            {
                "name": "Right",
                "predicate": {
                    "type": "plane",
                    "axis": "x",
                    "position": "max",
                    "tol": 1e-12,
                    "point": B1_L,
                },
            },
        ],
        "bulk_fields": [
            {
                "name": "c_A",
                "domains": ["Slab"],
                "unit": "mol/m^3",
                "diffusivity": "D_A",
                "initial_value": "0",
            }
        ],
        "rate_laws": [
            {
                "kind": "bulk_source",
                "target_field": "c_A",
                "domain_or_interface": "Slab",
                "expr": "-k_rxn * c_A",
                "name": "first_order_consumption",
                "unit": "mol/(m^3*s)",
            }
        ],
        "bcs": [
            {"field": "c_A", "boundary": "Left", "kind": "dirichlet", "expr": "c_bulk"},
            {"field": "c_A", "boundary": "Right", "kind": "dirichlet", "expr": "0.0"},
        ],
        "observables": [
            {
                "name": "flux_electrode",
                "kind": "boundary_flux",
                "field": "c_A",
                "region": "Left",
                "unit": "mol/s",
            },
            {
                "name": "c_mean",
                "kind": "volume_average",
                "field": "c_A",
                "region": "Slab",
                "unit": "mol/m^3",
            },
        ],
        "t_end": B1_T_END,
        "dt": B1_DT,
    }


def _b1_flux_geometry() -> dict[str, Any]:
    return {
        "dimension": 1,
        "coordinate_system": "cartesian",
        "cross_section_area_m2": B1_AREA,
        "regions": [{"name": "Slab", "x0": 0.0, "x1": B1_L}],
    }


def _b1_point_spec() -> dict[str, Any]:
    return {
        "name": "langmuir-point-1d",
        "domain": "sensor_rd",
        "dimension": 1,
        "coordinate_system": "cartesian",
        "characteristic_scales": {
            "L_x": B1B_L,
            "area": B1B_AREA,
            "time_end": B1B_T_END,
            "units": "m",
        },
        "parameters": [
            {"name": "D_A", "value": B1B_D, "unit": "m^2/s", "role": "material"},
            {"name": "k_ads", "value": B1B_K_ADS, "unit": "m^3/(mol*s)", "role": "kinetic"},
            {"name": "k_des", "value": B1B_K_DES, "unit": "1/s", "role": "kinetic"},
            {"name": "Gamma_max", "value": B1B_GAMMA, "unit": "mol/m^2", "role": "material"},
            {"name": "c_bulk", "value": B1B_C, "unit": "mol/m^3", "role": "operating"},
        ],
        "subdomains": [{"name": "Slab"}],
        "boundaries": [
            {
                "name": "Left",
                "predicate": {"type": "plane", "axis": "x", "position": "min", "tol": 1e-12},
            },
            {
                "name": "Right",
                "predicate": {
                    "type": "plane",
                    "axis": "x",
                    "position": "max",
                    "tol": 1e-12,
                    "point": B1B_L,
                },
            },
        ],
        "bulk_fields": [
            {
                "name": "c_A",
                "domains": ["Slab"],
                "unit": "mol/m^3",
                "diffusivity": "D_A",
                "initial_value": "c_bulk",
            }
        ],
        "surface_fields": [
            {
                "name": "theta",
                "interface": "Right",
                "representation": "coverage",
                "gamma_max": {"name": "Gamma_max", "value": B1B_GAMMA, "unit": "mol/m^2"},
                "surface_diffusivity": 0.0,
                "initial_value": 0.0,
                "element_degree": 1,
                "unit": "1",
            }
        ],
        "rate_laws": [
            {
                "kind": "boundary_flux",
                "target_field": "c_A",
                "domain_or_interface": "Right",
                "side": "plus",
                "expr": "Gamma_max * (k_ads * c_A * (1 - theta) - k_des * theta)",
                "name": "langmuir_uptake",
                "unit": "mol/(m^2*s)",
            }
        ],
        # A genuine no-flux closure: explicitly zero Neumann flux at x = 0 (the
        # coupling at x = L is the only exchange with the surface species), with
        # a uniform initial concentration and theta(0) = 0.
        "bcs": [
            {"field": "c_A", "boundary": "Left", "kind": "neumann", "expr": 0.0},
        ],
        "observables": [
            {
                "name": "c_bar",
                "kind": "volume_average",
                "field": "c_A",
                "region": "Slab",
                "unit": "mol/m^3",
            }
        ],
        "t_end": B1B_T_END,
        "dt": B1B_DT,
    }


def _b1_point_geometry() -> dict[str, Any]:
    return {
        "dimension": 1,
        "coordinate_system": "cartesian",
        "cross_section_area_m2": B1B_AREA,
        "regions": [{"name": "Slab", "x0": 0.0, "x1": B1B_L}],
    }


def _cottrell_flux(time_s: float) -> float:
    """Semi-infinite diffusion-limited electrode flux magnitude (mol/s)."""
    return B1_AREA * B1_C * math.sqrt(B1_D / (math.pi * time_s))


_B1_EIGEN_CACHE: list[tuple[float, float]] = []


def _b1_eigen_coefficients(*, terms: int = 300) -> list[tuple[float, float]]:
    """Dimensionless sine coefficients ``b_n`` of ``-c_ss(x) / c_bulk`` (cached).

    ``b_n = -(2 / (L c_bulk)) * int_0^L c_ss(x) sin(n pi x / L) dx``.  Keeping
    ``b_n`` dimensionless makes the exact flux strictly linear in the imposed
    concentration: the ``c_bulk`` factor appears once, in the flux prefactor.
    """
    global _B1_EIGEN_CACHE
    if len(_B1_EIGEN_CACHE) < terms:
        nodes, weights = numpy.polynomial.legendre.leggauss(1024)
        xi = 0.5 * (nodes + 1.0)
        quad = 0.5 * weights
        # c_ss(x) / c_bulk, negated (the sine coefficients of -c_ss / c_bulk).
        value = -numpy.sinh(B1_LAMBDA * (1.0 - xi)) / math.sinh(B1_LAMBDA)
        coefficients: list[tuple[float, float]] = []
        for n in range(1, terms + 1):
            sine = numpy.sin(n * math.pi * xi)
            coefficients.append(
                (n * math.pi, 2.0 * float(numpy.sum(quad * value * sine)))
            )
        _B1_EIGEN_CACHE = coefficients
    return _B1_EIGEN_CACHE


def _finite_slab_electrode_flux(
    time_s: float, *, terms: int = 300, c_inf: float = B1_C
) -> float:
    """Exact electrode flux for the finite reacting slab (magnitude, mol/s).

    ``c(0,t)=c_inf``, ``c(L,t)=0``, ``c(x,0)=0`` and a first-order sink
    ``-k c``.  With ``c = c_ss + c_inf * sum_n b_n sin(n pi x/L)
    exp(-(n^2 pi^2 + lam^2) t/tau)`` and dimensionless ``b_n``, the flux at the
    electrode is ``A (D/L) c_inf [lam coth(lam) - sum_n b_n n pi exp(...)]``.
    """
    flux = B1_LAMBDA / math.tanh(B1_LAMBDA)
    for mode, coefficient in _b1_eigen_coefficients(terms=terms):
        flux -= coefficient * mode * math.exp(
            -((mode * mode) + B1_LAMBDA**2) * time_s / B1_TAU
        )
    return B1_AREA * B1_D * c_inf / B1_L * flux


def _steady_electrode_flux(*, c_inf: float = B1_C) -> float:
    return B1_AREA * B1_D * c_inf / B1_L * B1_LAMBDA / math.tanh(B1_LAMBDA)


@pytest.mark.asyncio
async def test_e2e_benchmark_1_cottrell_1d_analytical_and_point_surface(tmp_path):
    """1D transient reaction–diffusion + 0D-point Langmuir coverage via MCP."""
    # --- (a) the analytical formula really is the Cottrell formula -----------
    # Far inside the diffusion layer the finite-slab series must reproduce the
    # semi-infinite Cottrell flux; this pins the formula the solver is compared
    # against (the numerical scheme itself cannot resolve t << tau).
    short = 1.0e-4 * B1_TAU
    assert _finite_slab_electrode_flux(short) == pytest.approx(
        _cottrell_flux(short), rel=0.02
    )
    # The exact flux is strictly linear in the imposed concentration: b_n is
    # dimensionless, so no c_bulk^2 term can hide in the transient sum.
    for time_s in (short, B1_TAU, B1_T_END):
        assert _finite_slab_electrode_flux(
            time_s, c_inf=2.5 * B1_C
        ) == pytest.approx(2.5 * _finite_slab_electrode_flux(time_s), rel=1e-12)
        assert _steady_electrode_flux(c_inf=2.5 * B1_C) == pytest.approx(
            2.5 * _steady_electrode_flux(), rel=1e-12
        )

    mcp = create_mcp_server(workspace_root=tmp_path)
    job_ids: list[str] = []
    try:
        # --- (b) full MCP pipeline for the analytical flux run ---------------
        flux_project = await _project_at_gate_a(
            mcp,
            name="cottrell-1d",
            dimension=1,
            coordinate_system="cartesian",
            spec=_b1_flux_spec(),
        )
        await _project_at_gate_b(
            mcp,
            flux_project,
            geometry_payload=_b1_flux_geometry(),
            mesh_size=B1_L / 200.0,
        )
        launched = await _ok(mcp, "sim_run", {"project_id": flux_project})
        job_ids.append(launched["job"]["job_id"])
        polled = await _wait_for_terminal(mcp, launched["job"]["job_id"])
        assert polled["job"]["status"] == "COMPLETED", polled["job"]
        assert polled["stage"] == "SOLVED", polled
        results = await _ok(mcp, "sim_results", {"project_id": flux_project})
        assert results["status"] == "COMPLETED" and results["converged"] is True
        assert results["hashes"]["mesh_hash"] and results["hashes"]["spec_hash"]

        times = [float(value) for value in results["diagnostics"]["observable_times"]]
        history = results["diagnostics"]["observables"]
        assert len(times) == len(history) > 10
        fluxes = [abs(float(record["flux_electrode"])) for record in history]

        # Steady limit: exact closed form, < 2 % error.
        steady = _steady_electrode_flux()
        assert fluxes[-1] == pytest.approx(steady, rel=0.02)
        # Transient: exact eigen-series at every recorded time >= tau/2 (the
        # implicit-Euler initial layer at t << tau is deliberately not claimed).
        late = [index for index, value in enumerate(times) if value >= 0.5 * B1_TAU]
        assert late, times
        for index in late:
            exact = _finite_slab_electrode_flux(times[index])
            assert fluxes[index] == pytest.approx(exact, rel=0.02), (
                f"flux at t={times[index]:.4g}s differs from the exact series: "
                f"{fluxes[index]!r} vs {exact!r}"
            )
        # The flux history is a real transient: the electrode starts from the
        # zero initial condition, overshoots (Cottrell excess) and decays to the
        # steady plateau instead of jumping to it.
        assert fluxes[0] < 0.1 * fluxes[-1]
        assert fluxes[1] > 1.5 * fluxes[-1]
        # KPIs are exposed for the sensor signal; the electrode flux is signed
        # (negative = into the domain at the Dirichlet boundary).
        assert float(results["kpis"]["flux_electrode_final"]) < 0.0
        assert abs(float(results["kpis"]["flux_electrode_final"])) == pytest.approx(
            fluxes[-1], rel=1e-9
        )

        # --- (c) 0D-point Langmuir coverage on the second project ------------
        theta_project = await _project_at_gate_a(
            mcp,
            name="langmuir-point-1d",
            dimension=1,
            coordinate_system="cartesian",
            spec=_b1_point_spec(),
        )
        await _project_at_gate_b(
            mcp,
            theta_project,
            geometry_payload=_b1_point_geometry(),
            mesh_size=B1B_L / 20.0,
        )
        theta_results = await _run_to_completion(
            mcp, theta_project, launched_jobs=job_ids
        )
        blocks = theta_results["diagnostics"]["scalar_blocks"]
        assert blocks["theta"]["representation"] == "coverage"
        assert float(blocks["theta"]["point_coord"]) == pytest.approx(B1B_L)
        theta_initial = float(blocks["theta"]["initial"])
        theta_final = float(blocks["theta"]["final"])
        assert theta_initial == pytest.approx(0.0, abs=1e-12)
        assert 0.0 < theta_final < 1.0
        assert theta_results["kpis"]["theta_bar_theta"] == pytest.approx(theta_final, rel=1e-9)

        # --- closed-box inventory conservation ------------------------------
        # M(t) = A L c_bar(t) + A Gamma_max theta(t) is constant.  Check both the
        # solver's normalised diagnostics and an *independent* initial-vs-final
        # inventory computed from the returned observable KPIs.
        c_bar_final = float(theta_results["kpis"]["c_bar_final"])
        m_initial = B1B_AREA * B1B_L * B1B_C
        m_final = (
            B1B_AREA * B1B_L * c_bar_final
            + B1B_AREA * B1B_GAMMA * theta_final
        )
        assert abs(m_final - m_initial) / m_initial < 1.0e-5, (
            f"closed-box inventory drifted: M0={m_initial!r} M={m_final!r}"
        )
        # The surface term is large enough that dropping it would fail the bound.
        assert B1B_AREA * B1B_GAMMA * theta_final / m_initial > 1.0e-5
        conservation = theta_results["conservation_errors"]
        assert abs(float(conservation["total_inventory_balance"])) < 1.0e-5
        assert abs(float(conservation["bulk:c_A"])) < 1.0e-5
        assert abs(float(conservation["surface:theta"])) < 1.0e-5

        # --- closed-box Langmuir equilibrium --------------------------------
        # Uniform c_inf = c_bulk - (Gamma_max / L) theta_inf and
        # theta_inf = k_ads c_inf / (k_ads c_inf + k_des), which is also the root
        # of Gamma k theta^2 - (L (k c_bulk + k_des) + Gamma k) theta + L k c_bulk = 0.
        c_inf = B1B_C - (B1B_GAMMA / B1B_L) * theta_final
        assert c_bar_final == pytest.approx(c_inf, rel=1.0e-6)
        theta_langmuir = B1B_K_ADS * c_bar_final / (
            B1B_K_ADS * c_bar_final + B1B_K_DES
        )
        assert theta_final == pytest.approx(theta_langmuir, abs=1.0e-4)
        quad_a = B1B_GAMMA * B1B_K_ADS
        quad_b = B1B_L * (B1B_K_ADS * B1B_C + B1B_K_DES) + B1B_GAMMA * B1B_K_ADS
        quad_c = B1B_L * B1B_K_ADS * B1B_C
        discriminant = quad_b * quad_b - 4.0 * quad_a * quad_c
        assert discriminant > 0.0
        # Numerically stable small root (avoids catastrophic cancellation).
        theta_root = 2.0 * quad_c / (quad_b + math.sqrt(discriminant))
        assert theta_final == pytest.approx(theta_root, abs=1.0e-4)
        assert 0.0 < theta_root < 1.0

        # --- theta(t) rises from zero towards equilibrium -------------------
        analytical_t90 = math.log(10.0) / (B1B_K_ADS * B1B_C + B1B_K_DES)
        assert (
            analytical_t90 / 2.0
            < float(theta_results["kpis"]["scalar_theta_t90"])
            < 3.0 * analytical_t90
        )
        assert theta_results["bounds_violations"]["theta"]["violated"] is False
        assert theta_results["bounds_violations"]["c_A"]["violated"] is False
    finally:
        for job_id in job_ids:
            try:
                await _call(mcp, "sim_cancel", {"job_id": job_id})
            except Exception:  # noqa: BLE001 - best-effort teardown only
                pass
        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Benchmark 2 — 2D axisymmetric 3-region thermal + internal Langmuir surface
# ---------------------------------------------------------------------------

B2_R_HEATER = 2.0e-4
B2_R_MAX = 1.0e-3
B2_Z_SUB = 2.0e-4
B2_Z_TOP = 3.0e-4
B2_MESH_SIZE = 4.0e-5
B2_T_END = 0.02
B2_DT = 0.002


def _b2_geometry() -> dict[str, Any]:
    """Axisymmetric r-z cross-section: heater core, substrate ring, top film."""
    return {
        "dimension": 2,
        "coordinate_system": "axisymmetric",
        "regions": [
            {"name": "Heater", "x0": 0.0, "x1": B2_R_HEATER, "y0": 0.0, "y1": B2_Z_SUB},
            {"name": "Substrate", "x0": B2_R_HEATER, "x1": B2_R_MAX, "y0": 0.0, "y1": B2_Z_SUB},
            {"name": "SensingFilm", "x0": 0.0, "x1": B2_R_MAX, "y0": B2_Z_SUB, "y1": B2_Z_TOP},
        ],
    }


def _b2_plane(name: str, axis: str, position: Any) -> dict[str, Any]:
    return {
        "name": name,
        "predicate": {"type": "plane", "axis": axis, "position": position, "tol": 1e-9},
    }


def _b2_spec() -> dict[str, Any]:
    return {
        "name": "axisymmetric-3region",
        "domain": "sensor_rd",
        "dimension": 2,
        "coordinate_system": "axisymmetric",
        "characteristic_scales": {
            "L_x": B2_R_MAX,
            "L_y": B2_Z_TOP,
            "radius": B2_R_MAX,
            "area": math.pi * B2_R_MAX**2,
            "time_end": B2_T_END,
            "units": "m",
        },
        "parameters": [
            {"name": "D_A", "value": 1e-9, "unit": "m^2/s", "role": "material"},
            {"name": "k_ads", "value": 1e3, "unit": "m^3/(mol*s)", "role": "kinetic"},
            {"name": "k_des", "value": 1e3, "unit": "1/s", "role": "kinetic"},
            {"name": "Gamma_max", "value": 1e-8, "unit": "mol/m^2", "role": "material"},
            {"name": "T_amb", "value": 300.0, "unit": "K", "role": "operating"},
            {"name": "q_heat", "value": 5.0e7, "unit": "W/m^3", "role": "operating"},
            {"name": "k_solid", "value": 1.0, "unit": "W/(m*K)", "role": "material"},
            {"name": "rho_solid", "value": 2000.0, "unit": "kg/m^3", "role": "material"},
            {"name": "cp_solid", "value": 800.0, "unit": "J/(kg*K)", "role": "material"},
        ],
        "subdomains": [
            {"name": "Heater", "predicate": {"type": "volume_by_name", "name": "Heater"}},
            {"name": "Substrate", "predicate": {"name": "Substrate"}},
            {"name": "SensingFilm", "predicate": {"name": "SensingFilm"}},
        ],
        "boundaries": [
            _b2_plane("Bottom", "y", "min"),
            _b2_plane("Top", "y", "max"),
            _b2_plane("Axis", "x", "min"),
            _b2_plane("Outer", "x", "max"),
        ],
        "interfaces": [
            {
                "name": "CatalyticInterface",
                "plus_domain": "SensingFilm",
                "minus_domain": "Substrate",
                "species_sides": {"c_A": "plus"},
                "coupling": "one_sided_exchange",
            }
        ],
        "bulk_fields": [
            {
                "name": "c_A",
                "domains": ["SensingFilm"],
                "unit": "mol/m^3",
                "diffusivity": "D_A",
                "initial_value": 1.0,
            }
        ],
        "thermal": {
            "enabled": True,
            "domains": [],
            "rho": "rho_solid",
            "cp": "cp_solid",
            "k": "k_solid",
            "q_ext": 0.0,
            "initial_value": "T_amb",
        },
        "surface_fields": [
            {
                "name": "theta",
                "interface": "CatalyticInterface",
                "representation": "coverage",
                "gamma_max": {"name": "Gamma_max", "value": 1e-8, "unit": "mol/m^2"},
                "surface_diffusivity": 0.0,
                "initial_value": 0.0,
                "element_degree": 1,
                "unit": "1",
            }
        ],
        "rate_laws": [
            {
                "kind": "bulk_source",
                "target_field": "T",
                "domain_or_interface": "Heater",
                "expr": "q_heat",
                "name": "joule_heating",
                "unit": "W/m^3",
            },
            {
                "kind": "boundary_flux",
                "target_field": "c_A",
                "domain_or_interface": "CatalyticInterface",
                "side": "plus",
                "expr": "Gamma_max * (k_ads * c_A * (1 - theta) - k_des * theta)",
                "name": "langmuir_uptake",
                "unit": "mol/(m^2*s)",
            },
        ],
        "bcs": [
            {"field": "T", "boundary": "Bottom", "kind": "dirichlet", "expr": "T_amb"},
            {"field": "c_A", "boundary": "Top", "kind": "dirichlet", "expr": 1.0},
        ],
        "observables": [
            {
                "name": "theta_bar",
                "kind": "surface_average",
                "field": "theta",
                "region": "CatalyticInterface",
                "unit": "1",
            },
            {
                "name": "c_A_avg",
                "kind": "volume_average",
                "field": "c_A",
                "region": "SensingFilm",
                "unit": "mol/m^3",
            },
            {
                "name": "T_heater",
                "kind": "volume_average",
                "field": "T",
                "region": "Heater",
                "unit": "K",
            },
        ],
        "t_end": B2_T_END,
        "dt": B2_DT,
    }


@pytest.mark.asyncio
async def test_e2e_benchmark_2_multiregion_thermal_and_internal_langmuir_surface(tmp_path):
    """2D axisymmetric 3-region thermal + internal Langmuir interface, then viz."""
    mcp = create_mcp_server(workspace_root=tmp_path)
    job_ids: list[str] = []
    try:
        project_id = await _project_at_gate_a(
            mcp,
            name="axisymmetric-3region",
            dimension=2,
            coordinate_system="axisymmetric",
            spec=_b2_spec(),
        )
        gated = await _project_at_gate_b(
            mcp,
            project_id,
            geometry_payload=_b2_geometry(),
            mesh_size=B2_MESH_SIZE,
        )
        mesh = gated["mesh"]
        assert set(mesh["subdomain_tags"]) == {"Heater", "Substrate", "SensingFilm"}
        assert "CatalyticInterface" in mesh["interface_tags"]
        assert mesh["exterior_coverage_fraction"] == pytest.approx(1.0)
        project_dir = _project_dir(tmp_path, project_id)
        assert (project_dir / "mesh/bc_preview.png").is_file()
        assert (project_dir / "mesh/interface_callout.png").is_file()

        # ``solver_options.refinement_check`` is the server's pass-through of
        # the optional two-level mesh-independence solve (the refined mesh is
        # built in memory; the report lands in diagnostics.refinement_check).
        results = await _run_to_completion(
            mcp,
            project_id,
            solver_options={"refinement_check": True},
            launched_jobs=job_ids,
        )
        assert results["converged"] is True
        assert results["stage"] == "SOLVED"
        diagnostics = results["diagnostics"]
        refinement = diagnostics["refinement_check"]
        assert refinement["performed"] is True, refinement
        assert int(refinement["levels"]) == 2
        assert float(refinement["max_relative_change"]) < 0.05, refinement
        assert set(refinement["relative_change"]) >= {"theta_bar", "c_A_avg", "T_heater"}

        kpis = results["kpis"]
        theta_bar = float(kpis["theta_bar_theta"])
        assert 0.0 < theta_bar < 1.0
        assert 0.0 <= float(kpis["c_A_avg_final"]) <= 1.0
        assert float(kpis["peak_delta_T_max"]) > 0.0
        assert float(kpis["T_heater_final"]) > 300.0
        conservation = results["conservation_errors"]
        assert abs(float(conservation["total_inventory_balance"])) < 1.0e-5
        assert results["bounds_violations"]["c_A"]["violated"] is False
        assert results["bounds_violations"]["theta"]["violated"] is False
        assert results["bounds_violations"]["T"]["violated"] is False

        # --- a fresh MCP session must resolve the same job and run ----------
        # The facade is a stateless view over disk state: a new server instance
        # (same workspace root) can resume the project without the session that
        # launched the worker.
        resumed = create_mcp_server(workspace_root=tmp_path)
        resumed_project = await _ok(resumed, "project_get", {"project_id": project_id})
        assert resumed_project["stage"] == "SOLVED"
        assert resumed_project["project"]["last_run_id"] == results["run_id"]
        resumed_status = await _ok(resumed, "sim_status", {"job_id": job_ids[-1]})
        assert resumed_status["job"]["status"] == "COMPLETED"
        resumed_results = await _ok(resumed, "sim_results", {"project_id": project_id})
        assert resumed_results["run_id"] == results["run_id"]
        assert resumed_results["status"] == "COMPLETED"

        # --- live viewer + static snapshots ---------------------------------
        published = await _ok(mcp, "viz_publish", {"project_id": project_id})
        url = str(published["url"])
        assert url.startswith("http://127.0.0.1:"), url
        assert published["stage"] == "VISUALIZED"
        snapshots = [Path(path) for path in published["snapshots"]]
        assert snapshots, published
        names = {path.name for path in snapshots}
        assert {"snapshot_field.png", "snapshot_curves.png"} <= names, names
        assert all(path.is_file() and path.stat().st_size > 0 for path in snapshots)

        served = _viewer_json(url, f"/api/projects/{project_id}/bundle")
        assert served["project_id"] == project_id
        assert served["run_id"] == published["run_id"]
        payload = served["bundle"]
        assert payload["meshes"], payload
        assert payload["fields"], payload
        assert payload["project_id"] == project_id
        assert payload["run_id"] == published["run_id"]
        # The dashboard lists the project too.
        listing = _viewer_json(url, "/api/projects")
        assert project_id in {item["project_id"] for item in listing["projects"]}
    finally:
        for job_id in job_ids:
            try:
                await _call(mcp, "sim_cancel", {"job_id": job_id})
            except Exception:  # noqa: BLE001 - best-effort teardown only
                pass
        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Benchmark 3 — 3D SolidCraft parametric sensor, STEP round-trip, sweeps, HTML
# ---------------------------------------------------------------------------

B3_WIDTH = 0.01
B3_SUB_H = 0.002
B3_FILM_H = 0.001
B3_ELEC_R = 0.0015
B3_ELEC_H = 0.0005
B3_MESH_SIZE = 1.5e-3

B3_SOLIDCRAFT_PAYLOAD: dict[str, Any] = {
    "parameters": {
        "width": "10 mm",
        "sub_h": "2 mm",
        "film_h": "1 mm",
        "elec_r": "1.5 mm",
        "elec_h": "0.5 mm",
    },
    "commands": [
        {
            "command": "solid.box",
            "params": {
                "body_name": "Substrate",
                "corner": [0, 0, 0],
                "length": "width",
                "width": "width",
                "height": "sub_h",
            },
        },
        {
            "command": "solid.box",
            "params": {
                "body_name": "SensingFilm",
                "corner": [0, 0, "sub_h"],
                "length": "width",
                "width": "width",
                "height": "film_h",
            },
        },
        {
            "command": "solid.cylinder",
            "params": {
                "operation": "join",
                "targets": ["SensingFilm"],
                "base": ["width / 2", "width / 2", "sub_h + film_h"],
                "radius": "elec_r",
                "height": "elec_h",
            },
        },
    ],
}


def _b3_plane(name: str, axis: str, position: Any) -> dict[str, Any]:
    return {
        "name": name,
        "predicate": {"type": "plane", "axis": axis, "position": position, "tol": 1e-6},
    }


def _b3_spec() -> dict[str, Any]:
    return {
        "name": "microelectrode-3d",
        "domain": "sensor_rd",
        "dimension": 3,
        "coordinate_system": "cartesian",
        "characteristic_scales": {
            "L_x": B3_WIDTH,
            "L_y": B3_WIDTH,
            "L_z": B3_SUB_H + B3_FILM_H + B3_ELEC_H,
            "units": "m",
        },
        "parameters": [
            {"name": "D_A", "value": 1e-9, "unit": "m^2/s", "role": "material"},
            {"name": "c_left", "value": 1.0, "unit": "mol/m^3", "role": "operating"},
        ],
        # The film top ring and the boss wall are the only moving exterior
        # facets a geometry sweep changes; the film-top ring is left to the
        # explicit zero-flux waiver so every declared predicate survives a
        # ``film_h`` change (the fixed-z plane would not).
        "default_zero_flux": True,
        "subdomains": [
            {"name": "Substrate", "predicate": {"type": "volume_by_name", "name": "Substrate"}},
            {"name": "SensingFilm", "predicate": {"type": "volume_by_name", "name": "SensingFilm"}},
        ],
        "boundaries": [
            _b3_plane("Xmin", "x", "min"),
            _b3_plane("Xmax", "x", "max"),
            _b3_plane("Ymin", "y", "min"),
            _b3_plane("Ymax", "y", "max"),
            _b3_plane("Zmin", "z", "min"),
            _b3_plane("ElecTop", "z", "max"),
            {
                # z-agnostic: the wall follows a ``film_h`` change automatically.
                "name": "ElecWall",
                "predicate": {
                    "type": "cylinder",
                    "axis": "z",
                    "origin": [B3_WIDTH / 2.0, B3_WIDTH / 2.0, 0.0],
                    "radius": B3_ELEC_R,
                    "tol": 1e-6,
                },
            },
        ],
        "interfaces": [
            {
                "name": "FilmSubInterface",
                "plus_domain": "SensingFilm",
                "minus_domain": "Substrate",
                "species_sides": {"c_A": "both"},
            }
        ],
        "bulk_fields": [
            {
                "name": "c_A",
                "domains": ["Substrate", "SensingFilm"],
                "unit": "mol/m^3",
                "diffusivity": "D_A",
                "initial_value": "c_left",
            }
        ],
        "bcs": [
            {"field": "c_A", "boundary": "Zmin", "kind": "dirichlet", "expr": "c_left"},
            {"field": "c_A", "boundary": "ElecTop", "kind": "dirichlet", "expr": 0.0},
        ],
        "observables": [
            {
                "name": "c_sub",
                "kind": "volume_average",
                "field": "c_A",
                "region": "Substrate",
                "unit": "mol/m^3",
            },
            {
                "name": "c_film",
                "kind": "volume_average",
                "field": "c_A",
                "region": "SensingFilm",
                "unit": "mol/m^3",
            },
        ],
        "is_steady": True,
    }


@pytest.mark.asyncio
async def test_e2e_benchmark_3_3d_solidcraft_step_roundtrip_sweep_and_html_export(tmp_path):
    """3D SolidCraft -> .sc/.step -> STEP re-import -> sweeps -> viewer + HTML."""
    mcp = create_mcp_server(workspace_root=tmp_path)
    job_ids: list[str] = []
    try:
        # --- original .sc project -------------------------------------------
        sc_project = await _project_at_gate_a(
            mcp,
            name="microelectrode-sc",
            dimension=3,
            coordinate_system="cartesian",
            spec=_b3_spec(),
        )
        sc_gated = await _project_at_gate_b(
            mcp,
            sc_project,
            geometry_mode="solidcraft_commands",
            geometry_payload=B3_SOLIDCRAFT_PAYLOAD,
            mesh_size=B3_MESH_SIZE,
        )
        sc_geometry = sc_gated["geometry"]
        sc_dir = _project_dir(tmp_path, sc_project)
        model_sc = Path(sc_geometry["model_sc"])
        model_step = Path(sc_geometry["model_step"])
        assert model_sc.is_file() and model_sc.suffix == ".sc"
        assert model_step.is_file() and model_step.suffix == ".step"
        assert set(sc_geometry["body_names"]) == {"Substrate", "SensingFilm"}
        assert sc_geometry["sweep_eligibility"]["geometry_parametric"] is True
        assert sc_geometry["parameters"]["film_h"] == "1 mm"
        previews = [Path(path) for path in sc_geometry["preview_pngs"]]
        assert previews and all(path.is_file() and path.stat().st_size > 0 for path in previews)
        assert sc_gated["mesh"]["interface_tags"]["FilmSubInterface"] > 0

        # --- import the frozen .step into a second project -------------------
        step_project = await _project_at_gate_a(
            mcp,
            name="microelectrode-step",
            dimension=3,
            coordinate_system="cartesian",
            spec=_b3_spec(),
        )
        imported = await _ok(
            mcp,
            "geometry_import",
            {"project_id": step_project, "source_path": str(model_step)},
        )
        assert imported["geometry"]["source_kind"] == "step"
        assert imported["geometry"]["sweep_eligibility"]["geometry_parametric"] is False
        inspected = await _ok(mcp, "geometry_inspect", {"project_id": step_project})
        assert inspected["matches_record"] is True
        meshed = await _ok(
            mcp, "mesh_generate", {"project_id": step_project, "mesh_size": B3_MESH_SIZE}
        )
        assert "FilmSubInterface" in meshed["mesh"]["interface_tags"]
        await _ok(
            mcp,
            "geometry_confirm",
            {
                "project_id": step_project,
                "note": "Benchmark: the imported STEP and its BC map were reviewed.",
            },
        )

        # A geometric sweep on a frozen B-rep is refused with an actionable error.
        step_runs_dir = _project_dir(tmp_path, step_project) / "runs"
        rejected = await _call(
            mcp,
            "sim_sweep",
            {
                "project_id": step_project,
                "sweep_envelope": {
                    "mode": "grid_1d",
                    "parameters": {"film_h": [1.0, 2.0]},
                    "geometry_parametric": True,
                    "max_points": 4,
                },
            },
        )
        assert rejected["ok"] is False, rejected
        assert rejected["code"] == "geometry_sweep_ineligible", rejected
        message = str(rejected["error"]).lower()
        assert "step" in message and "parametric" in message
        assert "material/operating" in message
        assert not step_runs_dir.exists()  # refused before anything detached ran

        # A 2-point material sweep is eligible and completes.
        step_results = await _run_sweep_to_completion(
            mcp,
            step_project,
            {
                "mode": "grid_1d",
                "parameters": {"D_A": [1e-9, 2e-9]},
                "max_points": 4,
                "kpis": ["c_film"],
            },
            launched_jobs=job_ids,
        )
        table = step_results["sweep"]["table"]
        assert len(table) == 2, table
        assert all(row["status"] == "COMPLETED" for row in table), table
        assert {round(float(row["values"]["D_A"]), 12) for row in table} == {1e-9, 2e-9}

        # --- 2-point geometric sweep on the parametric .sc project ----------
        sc_results = await _run_sweep_to_completion(
            mcp,
            sc_project,
            {
                "mode": "grid_1d",
                "parameters": {"film_h": [1.0, 2.0]},
                "geometry_parametric": True,
                "max_points": 4,
                "kpis": ["c_film"],
            },
            launched_jobs=job_ids,
        )
        sweep_run_id = sc_results["run_id"]
        sc_table = sc_results["sweep"]["table"]
        assert len(sc_table) == 2, sc_table
        assert all(row["status"] == "COMPLETED" for row in sc_table), sc_table
        assert {round(float(row["values"]["film_h"]), 6) for row in sc_table} == {1.0, 2.0}
        # The geometry really changed: the two sweep points are distinct builds.
        point_dirs = sorted((sc_dir / "runs").glob("*/points/point_*"))
        assert len(point_dirs) >= 2
        steps = [path / "geometry" / "model.step" for path in point_dirs]
        assert all(path.is_file() for path in steps), steps
        assert steps[0].read_bytes() != steps[1].read_bytes()

        # --- a brand-new MCP session resumes the sweep and publishes it -----
        # The facade is a stateless view over disk state: a fresh server
        # instance (same workspace root) must resolve the project, the detached
        # job record and the completed run without the launching session.
        resumed = create_mcp_server(workspace_root=tmp_path)
        resumed_project = await _ok(resumed, "project_get", {"project_id": sc_project})
        assert resumed_project["stage"] == "SOLVED"
        assert resumed_project["project"]["last_run_id"] == sweep_run_id
        resumed_status = await _ok(resumed, "sim_status", {"job_id": job_ids[-1]})
        assert resumed_status["job"]["status"] == "COMPLETED"
        resumed_results = await _ok(resumed, "sim_results", {"project_id": sc_project})
        assert resumed_results["run_id"] == sweep_run_id
        assert resumed_results["status"] == "COMPLETED"

        # --- viewer + standalone HTML export (from the resumed session) -----
        published = await _ok(resumed, "viz_publish", {"project_id": sc_project})
        assert str(published["url"]).startswith("http://127.0.0.1:")
        assert published["run_id"] == sweep_run_id
        served = _viewer_json(str(published["url"]), f"/api/projects/{sc_project}/bundle")
        assert served["run_id"] == sweep_run_id
        assert served["bundle"]["project_id"] == sc_project
        assert served["bundle"]["tables"], served["bundle"]

        exported = await _ok(resumed, "viz_export_html", {"project_id": sc_project})
        report = Path(exported["export"]["html_path"])
        assert report == sc_dir / "viz" / "report.html"
        assert report.is_file()
        size = report.stat().st_size
        assert 0 < size < 20 * 1024 * 1024, size
        assert exported["export"]["size_bytes"] == size
        document = report.read_text(encoding="utf-8", errors="replace")
        assert "PHYSIM_EMBEDDED_BUNDLE" in document

        # The report embeds a gzip+base64 JSON document (the browser inflates it
        # into ``window.PHYSIM_EMBEDDED_BUNDLE``): extract, decompress and verify
        # the identity, meshes, fields, sweep table and binary buffers.
        payload_match = re.search(
            r'<script id="physim-bundle-payload" type="application/gzip-base64">(.*?)</script>',
            document,
            re.DOTALL,
        )
        assert payload_match is not None, "report.html has no embedded bundle payload"
        embedded = json.loads(
            gzip.decompress(
                base64.b64decode(payload_match.group(1).strip())
            ).decode("utf-8")
        )
        assert embedded["project_id"] == sc_project
        assert embedded["run_id"] == sweep_run_id
        embedded_bundle = embedded["bundle"]
        assert embedded_bundle["project_id"] == sc_project
        assert embedded_bundle["run_id"] == sweep_run_id
        assert "whole_domain" in embedded_bundle["meshes"]
        assert len(embedded_bundle["fields"]) >= 1
        embedded_table = next(
            table
            for table in embedded_bundle["tables"]
            if table["name"] == "sweep_table"
        )
        assert len(embedded_table["rows"]) == 2, embedded_table
        assert "film_h" in embedded_table["columns"], embedded_table["columns"]

        resources = embedded["resources"]
        assert resources, embedded.get("meta")
        for mesh_id, mesh in embedded_bundle["meshes"].items():
            for key in ("vertices", "indices"):
                reference = mesh.get(key)
                if not reference:
                    continue
                entry = resources.get(reference)
                assert entry is not None, (mesh_id, key, reference)
                decoded = base64.b64decode(entry["base64"])
                assert decoded, (mesh_id, key)
                assert entry["encoding"] in {"f4", "u4"}
            if mesh.get("cell_tags"):
                assert resources[mesh["cell_tags"]]["base64"]
        for field in embedded_bundle["fields"]:
            reference = field.get("data")
            assert reference, field
            entry = resources.get(reference)
            assert entry is not None, reference
            decoded = base64.b64decode(entry["base64"])
            assert decoded, reference
            assert embedded["field_frames"][f"{field['mesh_id']}:{field['name']}"]
    finally:
        for job_id in job_ids:
            try:
                await _call(mcp, "sim_cancel", {"job_id": job_id})
            except Exception:  # noqa: BLE001 - best-effort teardown only
                pass
        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Skill / reference / README contract
# ---------------------------------------------------------------------------


def _normalised(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    for dash in ("\u2013", "\u2014", "\u2212"):
        text = text.replace(dash, "-")
    # Strip diacritics so "Damköhler"/"Péclet" match their ASCII spellings.
    decomposed = unicodedata.normalize("NFKD", text)
    folded = "".join(char for char in decomposed if not unicodedata.combining(char))
    return folded.lower()


def test_skill_reference_and_readme_document_the_contract():
    """The skill, its sensor reference and the README ship every mandated section."""
    skill_path = REPO_ROOT / "skills/physim-modeling/SKILL.md"
    reference_path = REPO_ROOT / "skills/physim-modeling/references/sensor-reaction-diffusion.md"
    readme_path = REPO_ROOT / "README.md"
    for path in (skill_path, reference_path, readme_path):
        assert path.is_file(), path
        assert path.stat().st_size > 2000, path

    # --- SKILL.md frontmatter ------------------------------------------------
    skill_raw = skill_path.read_text(encoding="utf-8")
    assert skill_raw.startswith("---\n")
    frontmatter = skill_raw.split("---", 2)[1]
    assert "name: physim-modeling" in frontmatter
    assert "description:" in frontmatter
    assert len(frontmatter.split("description:", 1)[1].strip()) > 40

    skill = _normalised(skill_path)
    # Rule 1: 1-3 targeted interview questions per turn + labelled assumptions.
    assert "1-3 targeted questions per turn" in skill
    assert "assumption" in skill and "needs your confirmation" in skill
    # Rule 2: mandatory symbolic analysis before meshing, dimensionless numbers,
    # reductions, and Gate A re-confirmation for custom UFL.
    assert "spec_validate" in skill and "symbolic_analyze" in skill
    assert "before building geometry or meshing" in skill
    for token in ("$da$", "$pe$", "$fo$", "$bi_t$", "$bi_m$", "thiele"):
        assert token in skill, token
    for token in ("isothermal", "steady_state", "suggested_spec_patch", "weak_form_override"):
        assert token in skill, token
    assert "never call `symbolic_confirm`" in skill
    assert "gate a" in skill and "re-confirm gate a" in skill
    # Rule 3: .sc/.step at any time through geometry_import + sweep eligibility.
    assert "geometry_import" in skill
    assert ".sc" in skill and ".step" in skill
    assert "parametric timeline" in skill and "frozen b-rep" in skill
    # Rule 4: geometry + BC/interface PNGs inline and Gate B confirmation.
    assert "bc_preview.png" in skill and "interface_callout.png" in skill
    assert "never call `geometry_confirm`" in skill
    assert "gate b" in skill
    # Rule 5: honest diagnostics before interpretation + snapshots + viewer + HTML.
    for token in ("convergence", "conservation_errors", "bounds_violations", "mesh-sensitivity"):
        assert token in skill, token
    assert "snapshot_field.png" in skill and "snapshot_curves.png" in skill
    assert "viz_publish" in skill and "viz_export_html" in skill
    assert "three.js" in skill
    # The five numbered behavioral rules and the workflow stages are spelled out.
    for heading in (
        "interview in small turns",
        "symbolic analysis before any mesh",
        "desktop cad round-trip",
        "show the pictures",
        "report diagnostics honestly",
    ):
        assert heading in skill, heading
    for stage in (
        "draft",
        "spec_ready",
        "equation_review",
        "equation_confirmed",
        "geometry_ready",
        "mesh_bc_review",
        "ready_to_solve",
        "solved",
        "visualized",
    ):
        assert stage in skill, stage

    # --- sensor reference ----------------------------------------------------
    reference = _normalised(reference_path)
    for token in (
        "amperometric",
        "butler-volmer",
        "cottrell",
        "chemiresistive",
        "mox",
        "arrhenius",
        "langmuir",
        "enzyme",
        "michaelis-menten",
        "thiele",
        "effectiveness factor",
        "langmuir-hinshelwood",
        "competitive adsorption",
        "theta_1",
        "theta_2",
        "surface diffusion",
        "damkohler",
        "peclet",
        "fourier",
        "biot",
        "optimization levers",
    ):
        assert token in reference, token

    # --- README --------------------------------------------------------------
    readme = _normalised(readme_path)
    assert "bash scripts/bootstrap_toolchain.sh" in readme
    assert "/home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp" in readme
    # The documented registration target is the console script the toolchain
    # actually installed (this repository's `.toolchain` env).
    assert PHYSIM_SERVER_SCRIPT.is_file(), PHYSIM_SERVER_SCRIPT
    assert "claude code" in readme and "dsh" in readme
    assert "mcpservers" in readme and "cordis" in readme
    assert "hash-gated" in readme and "nine-stage" in readme
    assert "three.js" in readme
    for tool in sorted(EXPECTED_TOOLS):
        assert tool in readme, tool
