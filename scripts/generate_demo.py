#!/usr/bin/env python
"""Generate the live PhySim-MCP demo project and its standalone HTML report.

The script is a *client*: it drives the installed 20-tool MCP server exactly the
way an agent host (DSH / Claude Code / Cursor) would, through the nine-stage
hash-gated workflow.  It builds a realistic 2-D axisymmetric micro-hotplate MOX
gas-sensor model:

``Heater`` (bottom disc, Joule heating) + ``Substrate`` (annular support) +
``SensingFilm`` (top slab), with

* a whole-domain thermal field ``T`` (Joule heat source in the heater),
* a subdomain-restricted analyte ``c_A`` living only in ``SensingFilm``,
* a Langmuir surface coverage ``theta`` on the internal catalytic
  ``SensingFilm|Substrate`` interface, with surface diffusion ``D_s > 0`` and a
  catalytic surface sink, driven by a molar ``boundary_flux`` (Arrhenius
  ``k_ads(T)``/``k_des(T)`` on the *solved* temperature field).

It then runs, in order:

1. one transient solve (17 frames -> the viewer's timeline animation),
2. a 1-D geometry sweep over the sensing-film thickness ``t_film``,
3. a 2-D ``D_A`` x ``T_amb`` sweep (12 points) with sensitivity rankings and a
   Pareto frontier; this is the newest run, so it is what the viewer and the
   exported report open on.

Finally it publishes the detached viewer daemon on
``http://127.0.0.1:18420`` for ``demo_workspace`` and exports the self-contained
``viz/report.html`` (``max_size_mb=20``), copying it to
``demo_gas_sensor_report.html`` plus the four static PNG previews into
``docs/demo_assets/``.

Usage (from the repository root)::

    .toolchain/envs/physim/bin/python scripts/generate_demo.py
"""

from __future__ import annotations

import asyncio
import json
import math
import shutil
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
WORKSPACE_ROOT = REPO_ROOT / "demo_workspace"
PROJECT_ID = "mox_gas_sensor_demo"
PROJECT_NAME = "MOX 3-Region Catalytic Gas Sensor"
REPORT_DEST = REPO_ROOT / "demo_gas_sensor_report.html"
ASSET_DIR = REPO_ROOT / "docs" / "demo_assets"
VIEWER_PORT = 18420

# --- geometry (SI metres) ---------------------------------------------------
R_HEATER = 2.0e-4
R_MAX = 1.0e-3
Z_SUB = 2.0e-4
T_FILM = 1.0e-4
MESH_SIZE = 4.0e-5

# --- transient --------------------------------------------------------------
T_END = 2.0e-2
DT = 1.25e-3  # -> 17 stored frames, enough for a real timeline animation

GEOMETRY: dict[str, Any] = {
    "dimension": 2,
    "coordinate_system": "axisymmetric",
    "dimensions": {
        "r_heater": R_HEATER,
        "r_max": R_MAX,
        "z_sub": Z_SUB,
        "t_film": T_FILM,
        "z_top": "z_sub + t_film",
    },
    "regions": [
        {"name": "Heater", "x0": 0.0, "x1": "r_heater", "y0": 0.0, "y1": "z_sub"},
        {"name": "Substrate", "x0": "r_heater", "x1": "r_max", "y0": 0.0, "y1": "z_sub"},
        {"name": "SensingFilm", "x0": 0.0, "x1": "r_max", "y0": "z_sub", "y1": "z_top"},
    ],
}


def _plane(name: str, axis: str, position: Any) -> dict[str, Any]:
    return {
        "name": name,
        "predicate": {"type": "plane", "axis": axis, "position": position, "tol": 1e-9},
    }


def spec_patch() -> dict[str, Any]:
    """The declarative physics spec (all SI, all units explicit)."""
    return {
        "name": PROJECT_NAME,
        "domain": "sensor_rd",
        "dimension": 2,
        "coordinate_system": "axisymmetric",
        "characteristic_scales": {
            "L_x": R_MAX,
            "L_y": Z_SUB + T_FILM,
            "radius": R_MAX,
            "thickness": T_FILM,
            "area": math.pi * R_MAX**2,
            "time_end": T_END,
            "units": "m",
        },
        "parameters": [
            {"name": "D_A", "value": 1.0e-9, "unit": "m^2/s", "role": "material"},
            {"name": "D_s", "value": 1.0e-10, "unit": "m^2/s", "role": "material"},
            {"name": "k_ads0", "value": 3.0e6, "unit": "m^3/(mol*s)", "role": "kinetic"},
            {"name": "E_ads", "value": 20.0e3, "unit": "J/mol", "role": "kinetic"},
            {"name": "k_des0", "value": 2.6e13, "unit": "1/s", "role": "kinetic"},
            {"name": "E_des", "value": 60.0e3, "unit": "J/mol", "role": "kinetic"},
            {"name": "k_cat", "value": 120.0, "unit": "1/s", "role": "kinetic"},
            {"name": "R_gas", "value": 8.314462618, "unit": "J/(mol*K)", "role": "constant"},
            {"name": "Gamma_max", "value": 1.0e-8, "unit": "mol/m^2", "role": "material"},
            {"name": "T_amb", "value": 300.0, "unit": "K", "role": "operating"},
            {"name": "c_bulk", "value": 1.0, "unit": "mol/m^3", "role": "operating"},
            {"name": "q_heat", "value": 1.0e9, "unit": "W/m^3", "role": "operating"},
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
            _plane("Bottom", "y", "min"),
            _plane("Top", "y", "max"),
            _plane("Axis", "x", "min"),
            _plane("Outer", "x", "max"),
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
                "initial_value": "c_bulk",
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
                "gamma_max": {"name": "Gamma_max", "value": 1.0e-8, "unit": "mol/m^2"},
                "surface_diffusivity": "D_s",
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
                "expr": (
                    "Gamma_max * ("
                    "k_ads0 * exp(-E_ads / (R_gas * T)) * c_A * (1 - theta)"
                    " - k_des0 * exp(-E_des / (R_gas * T)) * theta)"
                ),
                "name": "langmuir_uptake",
                "unit": "mol/(m^2*s)",
            },
            {
                "kind": "surface_source",
                "target_field": "theta",
                "domain_or_interface": "CatalyticInterface",
                "expr": "-k_cat * theta",
                "name": "catalytic_consumption",
                "unit": "1/s",
            },
        ],
        "bcs": [
            {"field": "T", "boundary": "Bottom", "kind": "dirichlet", "expr": "T_amb"},
            {"field": "c_A", "boundary": "Top", "kind": "dirichlet", "expr": "c_bulk"},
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
            {
                "name": "T_film",
                "kind": "volume_average",
                "field": "T",
                "region": "SensingFilm",
                "unit": "K",
            },
        ],
        "t_end": T_END,
        "dt": DT,
    }


# ---------------------------------------------------------------------------
# MCP client helpers
# ---------------------------------------------------------------------------
async def _call(mcp, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    result = await mcp.call_tool(name, arguments or {})
    if result.is_error:
        raise RuntimeError(f"{name} failed: {result.content}")
    payload = result.structured_content
    if not isinstance(payload, dict):
        raise RuntimeError(f"{name} returned no structured payload")
    return payload


async def _ok(mcp, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = await _call(mcp, name, arguments)
    if not payload.get("ok"):
        raise RuntimeError(f"{name} -> {payload.get('code')}: {payload.get('error')}\n{payload}")
    return payload


def _log(message: str) -> None:
    print(f"[demo] {message}", flush=True)


async def _wait_for_terminal(mcp, job_id: str, *, timeout: float = 900.0) -> dict[str, Any]:
    deadline = time.monotonic() + timeout
    last: dict[str, Any] = {}
    while time.monotonic() < deadline:
        last = await _ok(mcp, "sim_status", {"job_id": job_id})
        status = str(last["job"]["status"])
        if status in {"COMPLETED", "FAILED", "PARTIAL", "CANCELLED"}:
            return last
        await asyncio.sleep(0.4)
    raise RuntimeError(f"job {job_id} did not finish in {timeout:.0f}s: {last}")


async def _run_job(
    mcp, launch_tool: str, arguments: dict[str, Any], *, label: str
) -> dict[str, Any]:
    launched = await _ok(mcp, launch_tool, arguments)
    job_id = str(launched["job"]["job_id"])
    _log(f"{label}: launched job {job_id}")
    polled = await _wait_for_terminal(mcp, job_id)
    status = str(polled["job"]["status"])
    if status != "COMPLETED":
        raise RuntimeError(f"{label}: job {job_id} ended {status}: {polled['job'].get('error')}")
    results = await _ok(mcp, "sim_results", {"project_id": PROJECT_ID})
    if results.get("status") != "COMPLETED":
        raise RuntimeError(f"{label}: run {results.get('run_id')} is {results.get('status')}")
    _log(f"{label}: run {results['run_id']} COMPLETED (converged={results.get('converged')})")
    return results


def _sweep_objectives(kpis: dict[str, Any]) -> list[str]:
    """Pick two objectives this run actually produced, so Pareto is never empty."""
    objectives = ["max:theta_bar_theta"] if "theta_bar_theta" in kpis else []
    for candidate in ("min:t_90", "min:c_A_avg_t90", "min:T_heater_t90"):
        direction, name = candidate.split(":")
        if name in kpis:
            objectives.append(candidate)
            break
    if len(objectives) < 2:
        objectives = ["max:theta_bar_theta", "min:c_A_avg_final"]
    return objectives


async def main() -> int:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from physim_mcp.server.app import create_mcp_server

    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)
    project_dir = WORKSPACE_ROOT / PROJECT_ID
    if project_dir.exists():
        _log(f"removing the previous demo project at {project_dir}")
        shutil.rmtree(project_dir)

    mcp = create_mcp_server(workspace_root=WORKSPACE_ROOT)
    summary: dict[str, Any] = {}

    # -- stage 1/2: project + spec + symbolic (Gate A) ----------------------
    created = await _ok(
        mcp,
        "project_create",
        {
            "name": PROJECT_NAME,
            "domain": "sensor_rd",
            "dimension": 2,
            "coordinate_system": "axisymmetric",
            "project_id": PROJECT_ID,
        },
    )
    _log(f"project {created['project_id']} created ({created['stage']})")

    await _ok(mcp, "spec_update", {"project_id": PROJECT_ID, "patch": spec_patch()})
    validated = await _ok(mcp, "spec_validate", {"project_id": PROJECT_ID})
    _log(f"spec_validate: valid={validated['valid']} stage={validated['stage']}")
    for issue in validated.get("issues") or []:
        _log(f"  issue[{issue.get('severity')}] {issue.get('code')}: {issue.get('message')}")

    analyzed = await _ok(mcp, "symbolic_analyze", {"project_id": PROJECT_ID})
    symbolic = analyzed.get("symbolic") or {}
    _log(
        "symbolic_analyze: "
        f"{len(symbolic.get('equations') or {})} equations, "
        f"dimensionless={sorted((symbolic.get('dimensionless_numbers') or {}).keys())}"
    )
    reductions = [
        reduction.get("id") for reduction in (symbolic.get("physics_reductions") or [])
    ]
    _log(f"reduction candidates: {reductions}")
    await _ok(
        mcp,
        "symbolic_confirm",
        {
            "project_id": PROJECT_ID,
            "note": (
                "Gate A: the user approved the 2-D axisymmetric r-z formulation, the "
                "whole-domain thermal field T, the SensingFilm-restricted analyte c_A, "
                "the internal Langmuir interface theta with surface diffusion D_s, the "
                "Arrhenius k_ads(T)/k_des(T) kinetics and the catalytic surface sink."
            ),
        },
    )
    _log("Gate A confirmed")

    # -- stage 3/4: geometry + mesh (Gate B) --------------------------------
    built = await _ok(
        mcp,
        "geometry_build",
        {"project_id": PROJECT_ID, "mode": "gmsh_native", "payload": GEOMETRY},
    )
    geometry = built["geometry"]
    _log(
        f"geometry_build: bodies={sorted(geometry.get('body_names') or [])} "
        f"V={geometry.get('total_volume_m3')} m^3 "
        f"sweepable={list((geometry.get('sweep_eligibility') or {}).get('parameters') or [])}"
    )
    inspected = await _ok(mcp, "geometry_inspect", {"project_id": PROJECT_ID})
    _log(f"geometry_inspect: matches_record={inspected.get('matches_record')}")

    meshed = await _ok(
        mcp, "mesh_generate", {"project_id": PROJECT_ID, "mesh_size": MESH_SIZE}
    )
    mesh = meshed["mesh"]
    quality = mesh.get("quality") or {}
    _log(
        f"mesh_generate: quality={quality}, "
        f"coverage={mesh['exterior_coverage_fraction']:.4f}, "
        f"subdomains={sorted(mesh['subdomain_tags'])}, "
        f"boundaries={sorted(mesh['boundary_tags'])}, "
        f"interfaces={sorted(mesh['interface_tags'])}"
    )
    await _ok(
        mcp,
        "geometry_confirm",
        {
            "project_id": PROJECT_ID,
            "note": (
                "Gate B: the user approved the axisymmetric r-z cross-section "
                "(Heater/Substrate/SensingFilm), the 4.0e-5 m mesh and the colour-coded "
                "BC/interface map (Bottom=ambient, Top=analyte, Axis, Outer)."
            ),
        },
    )
    _log("Gate B confirmed")

    # -- stage 5: transient single run (12+ frames) -------------------------
    transient = await _run_job(
        mcp,
        "sim_run",
        {
            "project_id": PROJECT_ID,
            "solver_options": {"refinement_check": True},
        },
        label="transient",
    )
    diagnostics = transient.get("diagnostics") or {}
    frames = len(diagnostics.get("observable_times") or [])
    kpis = transient.get("kpis") or {}
    refinement = (transient.get("diagnostics") or {}).get("refinement_check") or {}
    _log(
        f"transient: {frames} frames, "
        f"theta_bar={kpis.get('theta_bar_theta')}, "
        f"S_inf={kpis.get('S_inf')}, t_90={kpis.get('t_90')}, "
        f"peak_dT={kpis.get('peak_delta_T_max')}"
    )
    _log(
        "transient diagnostics: "
        f"refinement performed={refinement.get('performed')} "
        f"max_relative_change={refinement.get('max_relative_change')}, "
        f"conservation={transient.get('conservation_errors')}"
    )
    if frames < 12:
        raise RuntimeError(f"transient produced only {frames} frames; need >= 12 for the demo")
    summary["transient"] = {
        "run_id": transient["run_id"],
        "frames": frames,
        "kpis": kpis,
        "converged": transient.get("converged"),
        "conservation_errors": transient.get("conservation_errors"),
        "bounds_violations": transient.get("bounds_violations"),
        "refinement_check": refinement,
    }

    # -- stage 6a: geometry sweep over the film thickness -------------------
    thickness_envelope = {
        "mode": "grid_1d",
        "parameters": {"t_film": [8.0e-5, 1.0e-4, 1.25e-4]},
        "geometry_parametric": True,
        "max_points": 8,
        "kpis": ["theta_bar_theta", "t_90", "S_inf", "peak_delta_T_max"],
    }
    tfilm = await _run_job(
        mcp,
        "sim_sweep",
        {"project_id": PROJECT_ID, "sweep_envelope": thickness_envelope},
        label="t_film sweep",
    )
    tfilm_rows = (tfilm.get("sweep") or {}).get("table") or []
    _log(f"t_film sweep: {len(tfilm_rows)} points")
    if len(tfilm_rows) != 3:
        raise RuntimeError(f"t_film sweep returned {len(tfilm_rows)} points, expected 3")
    summary["sweep_t_film"] = {
        "run_id": tfilm["run_id"],
        "table": tfilm_rows,
        "sensitivities": (tfilm.get("sweep") or {}).get("sensitivities"),
        "ranking": (tfilm.get("sweep") or {}).get("sensitivity_ranking"),
    }

    # -- stage 6b: 2-D diffusivity x operating-temperature sweep ------------
    objectives = _sweep_objectives(kpis)
    grid_envelope = {
        "mode": "grid_2d",
        "parameters": {
            "D_A": [5.0e-10, 1.0e-9, 2.0e-9],
            "T_amb": [295.0, 305.0, 315.0, 325.0],
        },
        "max_points": 12,
        "kpis": [
            "theta_bar_theta",
            "t_90",
            "S_inf",
            "c_A_avg_final",
            "peak_delta_T_max",
            "T_heater_final",
        ],
        "pareto_objectives": objectives,
    }
    _log(f"2-D sweep objectives: {objectives}")
    grid = await _run_job(
        mcp,
        "sim_sweep",
        {"project_id": PROJECT_ID, "sweep_envelope": grid_envelope},
        label="D_A x T_amb sweep",
    )
    grid_rows = (grid.get("sweep") or {}).get("table") or []
    frontier = (grid.get("sweep") or {}).get("pareto_frontier") or []
    ranking = (grid.get("sweep") or {}).get("sensitivity_ranking") or {}
    sensitivities = (grid.get("sweep") or {}).get("sensitivities") or {}
    _log(f"2-D sweep: {len(grid_rows)} points, pareto={len(frontier)} points")
    for kpi, entries in ranking.items():
        entries = list(entries or [])
        if not entries:
            _log(f"  ranking[{kpi}]: (no finite samples)")
            continue
        detail = ", ".join(
            f"{entry.get('parameter')}={entry.get('derivative'):+.3e}"
            for entry in entries[:2]
        )
        _log(f"  ranking[{kpi}]: {detail}")
    if len(grid_rows) != 12:
        raise RuntimeError(f"2-D sweep returned {len(grid_rows)} points, expected 12")
    summary["sweep_grid"] = {
        "run_id": grid["run_id"],
        "objectives": objectives,
        "points": len(grid_rows),
        "table": grid_rows,
        "sensitivities": sensitivities,
        "ranking": ranking,
        "pareto_frontier": frontier,
    }

    # -- stage 7/8: viewer + offline report ---------------------------------
    published = await _ok(
        mcp, "viz_publish", {"project_id": PROJECT_ID, "port": VIEWER_PORT}
    )
    url = str(published["url"])
    _log(f"viz_publish: {url} (pid={published['viewer'].get('pid')})")
    base = url.rstrip("/")
    with urllib.request.urlopen(f"{base}/health", timeout=30) as response:
        health = json.loads(response.read().decode("utf-8"))
    with urllib.request.urlopen(f"{base}/api/projects", timeout=30) as response:
        listing = json.loads(response.read().decode("utf-8"))
    if PROJECT_ID not in {item["project_id"] for item in listing.get("projects") or []}:
        raise RuntimeError(f"the viewer does not list {PROJECT_ID}: {listing}")
    _log(
        f"viewer health: {health.get('status')} revision={health.get('revision')}, "
        f"projects={[item['project_id'] for item in listing.get('projects') or []]}"
    )

    exported = await _ok(
        mcp, "viz_export_html", {"project_id": PROJECT_ID, "max_size_mb": 20.0}
    )
    export = exported["export"]
    report = Path(export["html_path"])
    _log(
        f"viz_export_html: {report} "
        f"({export['size_bytes'] / 1024 / 1024:.2f} MB, "
        f"frames={export['downsampled_frames']}/{export['original_frames']}, "
        f"plotly={export.get('plotly_included')}, fonts={export['font_mode']})"
    )
    if not bool(export.get("plotly_included")):
        raise RuntimeError("the 20 MB report did not embed the Plotly.js engine")
    if not bool(export.get("budget_satisfied")):
        raise RuntimeError("the exported report exceeded its size budget")
    REPORT_DEST.write_bytes(report.read_bytes())
    _log(f"copied report -> {REPORT_DEST} ({REPORT_DEST.stat().st_size} bytes)")

    ASSET_DIR.mkdir(parents=True, exist_ok=True)
    copied: list[str] = []
    for source in (
        project_dir / "mesh" / "bc_preview.png",
        project_dir / "mesh" / "interface_callout.png",
        project_dir / "viz" / "snapshot_field.png",
        project_dir / "viz" / "snapshot_curves.png",
    ):
        if not source.is_file():
            raise RuntimeError(f"expected preview {source} was not produced")
        destination = ASSET_DIR / source.name
        shutil.copy2(source, destination)
        copied.append(str(destination))
        _log(f"copied preview -> {destination}")
    summary["published"] = {
        "url": url,
        "pid": published["viewer"].get("pid"),
        "port": published["viewer"].get("port"),
        "run_id": published["run_id"],
        "snapshots": published.get("snapshots"),
        "tables": (published.get("bundle") or {}).get("tables"),
    }
    summary["export"] = export
    summary["report_dest"] = str(REPORT_DEST)
    summary["previews"] = copied
    summary["workspace_root"] = str(WORKSPACE_ROOT)
    summary_path = WORKSPACE_ROOT / "demo_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    _log(f"summary -> {summary_path}")
    _log(f"OPEN THE LIVE VIEWER: {published.get('project_url') or url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
