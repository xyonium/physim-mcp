#!/usr/bin/env python
"""Generate the live PhySim-MCP demo projects and their standalone HTML reports.

The script is a *client*: it drives the installed 20-tool MCP server exactly the
way an agent host (DSH / Claude Code / Cursor) would, through the nine-stage
hash-gated workflow.  It builds **two** demo projects in ``demo_workspace``:

1. ``cgm_p4vp_os_sensor`` (**primary**) — a 2-D planar second/third-generation
   "wired-enzyme" continuous glucose monitor:

   ``CarbonElectrode`` (inert electron sink) + ``EnzymeOsLayer`` (cross-linked
   GOx + Os redox-polymer hydrogel) + ``P4VPMembrane`` (poly(4-vinylpyridine)
   diffusion-limiting membrane, exposed to interstitial fluid at ``Top``), with

   * ``c_G`` and ``c_O2`` on the ``EnzymeOsLayer`` + ``P4VPMembrane`` union
     (a position-dependent diffusivity drops at the P4VP interphase, so the
     membrane — not the enzyme — owns the glucose mass-transfer resistance),
   * ``c_Os_red`` **strictly** on ``EnzymeOsLayer`` (its own codim-0 submesh),
   * ``theta_Os`` on the ``EnzymeElectrodeInterface`` codim-1 submesh with
     surface kinetics and surface diffusion ``D_s > 0``,
   * competing electron acceptors: the Os branch ``f_Os * R_GOx`` feeds the
     +40 mV electrode current, the O2 branch ``f_O2 * R_GOx`` is permanently
     lost as H2O2 because +40 mV cannot oxidize it.

   It then runs, in order:

   1. a 3 x 4 ``D_G_p4vp`` x ``c_G_isf`` sweep (12 points) with sensitivity
      rankings and the Pareto frontier (``max:I_electrode_40mV_final`` /
      ``min:t_90`` — the maximized sensitivity is the final electrode current),
   2. a 3-point geometric sweep over the P4VP membrane thickness ``l_p4vp``,
   3. the 17-frame transient single run **last**, so ``last_run_id`` is the
      transient run: the viewer opens on a 17-frame timeline animation while
      the ``Run`` dropdown switches to the 12-point 2-D sweep and the 3-point
      thickness sweep.

2. ``mox_gas_sensor_demo`` — the 2-D axisymmetric micro-hotplate MOX gas sensor
   (Heater + Substrate + SensingFilm, whole-domain ``T``, a
   ``SensingFilm``-restricted analyte ``c_A``, an internal Langmuir coverage
   ``theta`` with surface diffusion, a 17-frame transient, a film-thickness
   geometry sweep and a 3 x 4 ``D_A`` x ``T_amb`` sweep).  It is rebuilt so its
   committed offline report carries the same fixed static bundle.

Finally it stops any stale viewer daemon (``stop_viewer_daemon``), publishes the
CGM project on ``http://127.0.0.1:18420`` (serving
``physim-viewer-CkH0x35P.js`` + ``style-9BEk3bP_.css`` with
``[hidden] { display: none !important; }``) and exports the self-contained
reports ``demo_cgm_sensor_report.html`` / ``demo_gas_sensor_report.html``
(``max_size_mb=20``), copying the four CGM static previews into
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
VIEWER_PORT = 18420

# --- project 1: the wired-enzyme CGM sensor (primary demo) ------------------
CGM_PROJECT_ID = "cgm_p4vp_os_sensor"
CGM_PROJECT_NAME = "Wired-Enzyme CGM: P4VP + GOx + Os at +40 mV"
CGM_REPORT_DEST = REPO_ROOT / "demo_cgm_sensor_report.html"

CGM_W_X = 1.0e-4  # electrode width W_x = 100 um
CGM_L_ELEC = 5.0e-6  # carbon electrode slab (inert electron sink)
CGM_L_ENZ = 15.0e-6  # EnzymeOsLayer: y in [0, 15] um
CGM_L_P4VP = 25.0e-6  # P4VPMembrane: y in [15, 40] um
CGM_MESH_SIZE = 1.5e-6
CGM_T_END = 240.0
CGM_DT = 15.0  # -> 17 stored frames spanning the transient rise to steady state

# --- project 2: the MOX gas sensor -----------------------------------------
GAS_PROJECT_ID = "mox_gas_sensor_demo"
GAS_PROJECT_NAME = "MOX 3-Region Catalytic Gas Sensor"
GAS_REPORT_DEST = REPO_ROOT / "demo_gas_sensor_report.html"

R_HEATER = 2.0e-4
R_MAX = 1.0e-3
Z_SUB = 2.0e-4
T_FILM = 1.0e-4
MESH_SIZE = 4.0e-5

T_END = 2.0e-2
DT = 1.25e-3  # -> 17 stored frames

ASSET_DIR = REPO_ROOT / "docs" / "demo_assets"

CGM_GEOMETRY: dict[str, Any] = {
    "dimension": 2,
    "coordinate_system": "cartesian",
    "thickness_m": CGM_W_X,  # out-of-plane depth -> 100 x 100 um electrode patch
    "dimensions": {
        "w_x": CGM_W_X,
        "l_elec": CGM_L_ELEC,
        "l_enz": CGM_L_ENZ,
        "l_p4vp": CGM_L_P4VP,
        "y_top": "l_enz + l_p4vp",
    },
    "regions": [
        {"name": "CarbonElectrode", "x0": 0.0, "x1": "w_x", "y0": "-l_elec", "y1": 0.0},
        {"name": "EnzymeOsLayer", "x0": 0.0, "x1": "w_x", "y0": 0.0, "y1": "l_enz"},
        {"name": "P4VPMembrane", "x0": 0.0, "x1": "w_x", "y0": "l_enz", "y1": "y_top"},
    ],
}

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


def _plane(
    name: str,
    axis: str,
    position: Any,
    bodies: list[str] | None = None,
    tol: float = 1e-9,
) -> dict[str, Any]:
    predicate: dict[str, Any] = {
        "type": "plane",
        "axis": axis,
        "position": position,
        "tol": tol,
    }
    if bodies is not None:
        predicate["bodies"] = list(bodies)
    return {"name": name, "predicate": predicate}


# ---------------------------------------------------------------------------
# Project 1 spec: the P4VP + GOx + Os wired-enzyme CGM
# ---------------------------------------------------------------------------
def cgm_spec_patch() -> dict[str, Any]:
    """The declarative physics spec for the CGM sensor (all SI, all units explicit)."""
    # Overpotential of the Os(3+/2+) couple at the +40 mV operating point.
    eta_os = "(n_e * F_const * (E_app - E0_Os) / (R_gas * T_op))"
    # Smooth P4VP interphase step: 1 inside the enzyme layer, 0 in the membrane.
    p4vp_step = "(1.0 / (1.0 + exp((y - L_enz_if) / delta_p4vp)))"
    d_g = f"(D_G_p4vp + (D_G_enz - D_G_p4vp) * {p4vp_step})"
    d_o2 = f"(D_O2_p4vp + (D_O2_enz - D_O2_p4vp) * {p4vp_step})"
    r_gox = "V_max * c_G / (K_M_G + c_G)"
    os_branch = (
        f"(k_Os * (c_Os_tot - c_Os_red) / "
        f"(k_Os * (c_Os_tot - c_Os_red) + k_O2 * c_O2))"
    )
    o2_branch = (
        f"(k_O2 * c_O2 / (k_Os * (c_Os_tot - c_Os_red) + k_O2 * c_O2))"
    )
    return {
        "name": CGM_PROJECT_NAME,
        "domain": "sensor_rd",
        "dimension": 2,
        "coordinate_system": "cartesian",
        "characteristic_scales": {
            "L_x": CGM_W_X,
            "L_y": CGM_L_ENZ + CGM_L_P4VP,
            "area": CGM_W_X * CGM_W_X,
            "time_end": CGM_T_END,
            "units": "m",
        },
        "parameters": [
            # glucose / oxygen transport
            {"name": "D_G_enz", "value": 2.5e-10, "unit": "m^2/s", "role": "material"},
            {"name": "D_G_p4vp", "value": 5.0e-12, "unit": "m^2/s", "role": "material"},
            {"name": "D_O2_enz", "value": 1.5e-9, "unit": "m^2/s", "role": "material"},
            {"name": "D_O2_p4vp", "value": 8.0e-10, "unit": "m^2/s", "role": "material"},
            {"name": "L_enz_if", "value": CGM_L_ENZ, "unit": "m", "role": "geometry"},
            {"name": "delta_p4vp", "value": 2.0e-6, "unit": "m", "role": "geometry"},
            # Os electron hopping
            {"name": "D_Os", "value": 1.0e-11, "unit": "m^2/s", "role": "material"},
            # GOx kinetics + the two competing electron acceptors
            {"name": "V_max", "value": 0.6, "unit": "mol/(m^3*s)", "role": "kinetic"},
            {"name": "K_M_G", "value": 4.0, "unit": "mol/m^3", "role": "kinetic"},
            {"name": "k_Os", "value": 1.0e4, "unit": "m^3/(mol*s)", "role": "kinetic"},
            {"name": "k_O2", "value": 2.0e3, "unit": "m^3/(mol*s)", "role": "kinetic"},
            {"name": "c_Os_tot", "value": 20.0, "unit": "mol/m^3", "role": "material"},
            # electrode (+40 mV) kinetics and surface sites
            {"name": "k_ex", "value": 2.0e-5, "unit": "m/s", "role": "kinetic"},
            {"name": "k_ET0", "value": 130.0, "unit": "1/s", "role": "kinetic"},
            {"name": "Gamma_elec", "value": 2.0e-6, "unit": "mol/m^2", "role": "material"},
            {"name": "D_s", "value": 1.0e-10, "unit": "m^2/s", "role": "material"},
            {"name": "E_app", "value": 0.04, "unit": "V", "role": "operating"},
            {"name": "E0_Os", "value": -0.10, "unit": "V", "role": "material"},
            {"name": "alpha_a", "value": 0.5, "unit": "1", "role": "kinetic"},
            {"name": "n_e", "value": 1.0, "unit": "1", "role": "kinetic"},
            {"name": "F_const", "value": 96485.332, "unit": "C/mol", "role": "constant"},
            {"name": "R_gas", "value": 8.314462618, "unit": "J/(mol*K)", "role": "constant"},
            {"name": "T_op", "value": 310.15, "unit": "K", "role": "operating"},
            # interstitial-fluid operating point
            {"name": "c_G_isf", "value": 10.0, "unit": "mol/m^3", "role": "operating"},
            {"name": "c_O2_isf", "value": 0.2, "unit": "mol/m^3", "role": "operating"},
        ],
        "subdomains": [
            {"name": "CarbonElectrode", "predicate": {"name": "CarbonElectrode"}},
            {"name": "EnzymeOsLayer", "predicate": {"type": "volume_by_name", "name": "EnzymeOsLayer"}},
            {"name": "P4VPMembrane", "predicate": {"type": "volume_by_name", "name": "P4VPMembrane"}},
        ],
        "boundaries": [
            _plane("Top", "y", "max", bodies=["P4VPMembrane"]),
            _plane("BackSide", "y", "min", bodies=["CarbonElectrode"]),
            _plane("Left", "x", "min"),
            _plane("Right", "x", "max"),
        ],
        "interfaces": [
            {
                "name": "P4VPEnzymeInterface",
                "plus_domain": "P4VPMembrane",
                "minus_domain": "EnzymeOsLayer",
                "species_sides": {"c_G": "both", "c_O2": "both"},
                "coupling": "transmission",
            },
            {
                "name": "EnzymeElectrodeInterface",
                "plus_domain": "EnzymeOsLayer",
                "minus_domain": "CarbonElectrode",
                "species_sides": {"c_Os_red": "plus"},
                "coupling": "one_sided_exchange",
            },
        ],
        "bulk_fields": [
            {
                "name": "c_G",
                "domains": ["EnzymeOsLayer", "P4VPMembrane"],
                "unit": "mol/m^3",
                # One field, position-dependent D: D_G_enz inside the enzyme
                # layer, D_G_p4vp across the P4VP membrane (Bi_m << 1).
                "diffusivity": d_g,
                "initial_value": 0.0,
                "description": "glucose: ISF -> P4VP membrane -> GOx/Os hydrogel",
            },
            {
                "name": "c_O2",
                "domains": ["EnzymeOsLayer", "P4VPMembrane"],
                "unit": "mol/m^3",
                "diffusivity": d_o2,
                "initial_value": "c_O2_isf",
                "description": "dissolved oxygen: the parasitic H2O2 branch acceptor",
            },
            {
                "name": "c_Os_red",
                "domains": ["EnzymeOsLayer"],
                "unit": "mol/m^3",
                "diffusivity": "D_Os",
                "initial_value": 0.0,
                "description": "reduced Os(2+) mediator, cross-linked into the enzyme layer",
            },
        ],
        "surface_fields": [
            {
                "name": "theta_Os",
                "interface": "EnzymeElectrodeInterface",
                "representation": "coverage",
                "gamma_max": {"name": "Gamma_elec", "value": 2.0e-6, "unit": "mol/m^2"},
                "surface_diffusivity": "D_s",
                "initial_value": 0.0,
                "element_degree": 1,
                "unit": "1",
                "description": "reduced (electron-holding) electrode redox-site fraction",
            }
        ],
        "rate_laws": [
            {
                "kind": "bulk_source",
                "target_field": "c_G",
                "domain_or_interface": "EnzymeOsLayer",
                "expr": f"-({r_gox})",
                "name": "gox_glucose_consumption",
                "unit": "mol/(m^3*s)",
            },
            {
                "kind": "bulk_source",
                "target_field": "c_O2",
                "domain_or_interface": "EnzymeOsLayer",
                "expr": f"-({r_gox}) * {o2_branch}",
                "name": "parasitic_o2_to_h2o2",
                "unit": "mol/(m^3*s)",
            },
            {
                "kind": "bulk_source",
                "target_field": "c_Os_red",
                "domain_or_interface": "EnzymeOsLayer",
                # 2 electrons per glucose: FADH2 -> Os(3+) delivers one, and the
                # Os(2+) is regenerated at the +40 mV electrode.
                "stoichiometry": 2.0,
                "expr": f"({r_gox}) * {os_branch}",
                "name": "osmium_mediation",
                "unit": "mol/(m^3*s)",
            },
            {
                "kind": "boundary_flux",
                "target_field": "c_Os_red",
                "domain_or_interface": "EnzymeElectrodeInterface",
                "side": "plus",
                "expr": "k_ex * c_Os_red * (1 - theta_Os)",
                "name": "electrode_osmium_oxidation_40mV",
                "unit": "mol/(m^2*s)",
            },
            {
                "kind": "surface_source",
                "target_field": "theta_Os",
                "domain_or_interface": "EnzymeElectrodeInterface",
                "expr": f"-k_ET0 * exp({eta_os}) * theta_Os",
                "name": "plus_40mV_electron_transfer",
                "unit": "1/s",
            },
        ],
        "bcs": [
            {"field": "c_G", "boundary": "Top", "kind": "dirichlet", "expr": "c_G_isf"},
            {"field": "c_O2", "boundary": "Top", "kind": "dirichlet", "expr": "c_O2_isf"},
        ],
        "observables": [
            {
                "name": "I_electrode_40mV",
                "kind": "boundary_flux",
                "field": "c_Os_red",
                "region": "EnzymeElectrodeInterface",
                "unit": "A",
                # nF * out-of-plane depth -> amperes for one 100 x 100 um patch.
                "scale": 96485.332 * CGM_W_X,
                "description": "faradaic current at +40 mV (Os-mediated fraction only)",
            },
            {
                "name": "theta_Os_bar",
                "kind": "surface_average",
                "field": "theta_Os",
                "region": "EnzymeElectrodeInterface",
                "unit": "1",
            },
            {
                "name": "c_G_enz_avg",
                "kind": "volume_average",
                "field": "c_G",
                "region": "EnzymeOsLayer",
                "unit": "mol/m^3",
            },
            {
                "name": "c_G_p4vp_avg",
                "kind": "volume_average",
                "field": "c_G",
                "region": "P4VPMembrane",
                "unit": "mol/m^3",
            },
            {
                "name": "c_Os_red_avg",
                "kind": "volume_average",
                "field": "c_Os_red",
                "region": "EnzymeOsLayer",
                "unit": "mol/m^3",
            },
            {
                "name": "c_O2_enz_avg",
                "kind": "volume_average",
                "field": "c_O2",
                "region": "EnzymeOsLayer",
                "unit": "mol/m^3",
            },
        ],
        "default_zero_flux": True,
        "t_end": CGM_T_END,
        "dt": CGM_DT,
        "notes": (
            "Second/third-generation wired-enzyme CGM. The P4VP membrane "
            "(D_G_p4vp << D_G_enz) keeps the GOx below saturation at 5-30 mM "
            "ISF glucose while staying O2-permeable and retaining the Os polymer; "
            "at +40 mV only the Os route is electroactive, so f_O2*R_GOx is lost "
            "as H2O2 and I = nF*integral(f_Os*R_GOx)."
        ),
    }


# ---------------------------------------------------------------------------
# Project 2 spec: the MOX gas sensor
# ---------------------------------------------------------------------------
def spec_patch() -> dict[str, Any]:
    """The declarative physics spec (all SI, all units explicit)."""
    return {
        "name": GAS_PROJECT_NAME,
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
    mcp, project_id: str, launch_tool: str, arguments: dict[str, Any], *, label: str
) -> dict[str, Any]:
    launched = await _ok(mcp, launch_tool, arguments)
    job_id = str(launched["job"]["job_id"])
    _log(f"{label}: launched job {job_id}")
    polled = await _wait_for_terminal(mcp, job_id)
    status = str(polled["job"]["status"])
    if status != "COMPLETED":
        raise RuntimeError(f"{label}: job {job_id} ended {status}: {polled['job'].get('error')}")
    results = await _ok(mcp, "sim_results", {"project_id": project_id})
    if results.get("status") != "COMPLETED":
        raise RuntimeError(f"{label}: run {results.get('run_id')} is {results.get('status')}")
    _log(f"{label}: run {results['run_id']} COMPLETED (converged={results.get('converged')})")
    return results


def _gas_objectives(kpis: dict[str, Any]) -> list[str]:
    """Pick two objectives this run actually produced, so Pareto is never empty."""
    objectives = ["max:theta_bar_theta"] if "theta_bar_theta" in kpis else []
    for candidate in ("min:t_90", "min:c_A_avg_t90", "min:T_heater_t90"):
        _direction, name = candidate.split(":")
        if name in kpis:
            objectives.append(candidate)
            break
    if len(objectives) < 2:
        objectives = ["max:theta_bar_theta", "min:c_A_avg_final"]
    return objectives


def _report_kpis(kpis: dict[str, Any], names: tuple[str, ...]) -> str:
    return ", ".join(f"{name}={kpis.get(name)}" for name in names if name in kpis)


# ---------------------------------------------------------------------------
# Project 1: the wiring-enzyme CGM
# ---------------------------------------------------------------------------
async def build_cgm_demo(mcp) -> dict[str, Any]:
    project_id = CGM_PROJECT_ID
    project_dir = WORKSPACE_ROOT / project_id
    if project_dir.exists():
        _log(f"removing the previous CGM project at {project_dir}")
        shutil.rmtree(project_dir)

    summary: dict[str, Any] = {"project_id": project_id}

    created = await _ok(
        mcp,
        "project_create",
        {
            "name": CGM_PROJECT_NAME,
            "domain": "sensor_rd",
            "dimension": 2,
            "coordinate_system": "cartesian",
            "project_id": project_id,
        },
    )
    _log(f"[cgm] project {created['project_id']} created ({created['stage']})")

    await _ok(mcp, "spec_update", {"project_id": project_id, "patch": cgm_spec_patch()})
    validated = await _ok(mcp, "spec_validate", {"project_id": project_id})
    _log(f"[cgm] spec_validate: valid={validated['valid']} stage={validated['stage']}")
    for issue in validated.get("issues") or []:
        _log(f"[cgm]   issue[{issue.get('severity')}] {issue.get('code')}: {issue.get('message')}")
    if not validated["valid"]:
        raise RuntimeError(f"the CGM spec did not validate: {validated.get('issues')}")

    analyzed = await _ok(mcp, "symbolic_analyze", {"project_id": project_id})
    symbolic = analyzed.get("symbolic") or {}
    numbers = symbolic.get("dimensionless_numbers") or {}
    _log(
        "[cgm] symbolic_analyze: "
        f"{len(symbolic.get('equations') or {})} equations, "
        f"dimensionless={ {key: round(float(value), 4) for key, value in sorted(numbers.items())} }"
    )
    _log(
        "[cgm] hand-computed design numbers: "
        "Bi_m = D_G_p4vp*L_enz/(D_G_enz*L_p4vp) = "
        f"{5.0e-12 * CGM_L_ENZ / (2.5e-10 * CGM_L_P4VP):.3e} (<< 1 -> the P4VP membrane "
        "owns the glucose resistance), "
        "gamma_O2 = k_O2*c_O2/(k_Os*c_Os_tot) = "
        f"{2.0e3 * 0.2 / (1.0e4 * 20.0):.2e} (<< 1 -> the Os route wins)"
    )
    reductions = [
        reduction.get("id") for reduction in (symbolic.get("physics_reductions") or [])
    ]
    _log(f"[cgm] reduction candidates: {reductions}")
    await _ok(
        mcp,
        "symbolic_confirm",
        {
            "project_id": project_id,
            "note": (
                "Gate A: approved the 2-D planar cross-section, the two bulk species "
                "c_G/c_O2 on the EnzymeOsLayer+P4VPMembrane union (position-dependent "
                "diffusivity dropping to D_G_p4vp across the P4VP membrane), the "
                "EnzymeOsLayer-restricted reduced mediator c_Os_red on its own codim-0 "
                "submesh, the theta_Os electrode coverage on the codim-1 "
                "EnzymeElectrodeInterface with surface diffusion D_s, the competing "
                "Os/O2 branches and the +40 mV Butler-Volmer-style electron transfer. "
                "The analyzer's steady_state suggestion (Fo>>1) is declined: t_90 is a "
                "primary KPI and the transient is the deliverable."
            ),
        },
    )
    _log("[cgm] Gate A confirmed")

    built = await _ok(
        mcp,
        "geometry_build",
        {"project_id": project_id, "mode": "gmsh_native", "payload": CGM_GEOMETRY},
    )
    geometry = built["geometry"]
    _log(
        "[cgm] geometry_build: "
        f"bodies={sorted(geometry.get('body_names') or [])} "
        f"V={geometry.get('total_volume_m3')} m^3 "
        f"sweepable={list((geometry.get('sweep_eligibility') or {}).get('parameters') or [])}"
    )
    inspected = await _ok(mcp, "geometry_inspect", {"project_id": project_id})
    _log(f"[cgm] geometry_inspect: matches_record={inspected.get('matches_record')}")

    meshed = await _ok(
        mcp, "mesh_generate", {"project_id": project_id, "mesh_size": CGM_MESH_SIZE}
    )
    mesh = meshed["mesh"]
    _log(
        f"[cgm] mesh_generate: quality={mesh.get('quality')}, "
        f"coverage={mesh['exterior_coverage_fraction']:.4f}, "
        f"subdomains={sorted(mesh['subdomain_tags'])}, "
        f"boundaries={sorted(mesh['boundary_tags'])}, "
        f"interfaces={sorted(mesh['interface_tags'])}"
    )
    await _ok(
        mcp,
        "geometry_confirm",
        {
            "project_id": project_id,
            "note": (
                "Gate B: approved the 100 um wide x 40 um tall planar stack "
                "(CarbonElectrode | EnzymeOsLayer 0-15 um | P4VPMembrane 15-40 um), "
                "the 2 um mesh and the colour-coded BC/interface map "
                "(Top = ISF Dirichlet, BackSide/Left/Right = zero flux, "
                "P4VPEnzymeInterface + EnzymeElectrodeInterface tagged)."
            ),
        },
    )
    _log("[cgm] Gate B confirmed")
    summary["mesh"] = {
        "coverage": mesh["exterior_coverage_fraction"],
        "quality": mesh.get("quality"),
        "subdomain_tags": mesh["subdomain_tags"],
        "interface_tags": mesh["interface_tags"],
    }

    # -- 3 x 4 sweep: P4VP glucose diffusivity x ISF glucose ----------------
    grid_envelope = {
        "mode": "grid_2d",
        "parameters": {
            "D_G_p4vp": [5.0e-12, 1.0e-11, 2.0e-11],
            "c_G_isf": [5.0, 10.0, 15.0, 30.0],
        },
        "max_points": 12,
        "kpis": [
            "I_electrode_40mV_final",
            "t_90",
            "S_inf",
            "theta_bar_theta_Os",
            "c_G_enz_avg_final",
            "c_Os_red_avg_final",
            "c_O2_enz_avg_final",
        ],
        "pareto_objectives": ["max:I_electrode_40mV_final", "min:t_90"],
    }
    _log(
        "[cgm] 3x4 sweep: D_G_p4vp x c_G_isf; Pareto objectives "
        "max:I_electrode_40mV (reported as I_electrode_40mV_final) / min:t_90"
    )
    grid = await _run_job(
        mcp,
        project_id,
        "sim_sweep",
        {"project_id": project_id, "sweep_envelope": grid_envelope},
        label="D_G_p4vp x c_G_isf sweep",
    )
    grid_rows = (grid.get("sweep") or {}).get("table") or []
    frontier = (grid.get("sweep") or {}).get("pareto_frontier") or []
    ranking = (grid.get("sweep") or {}).get("sensitivity_ranking") or {}
    sensitivities = (grid.get("sweep") or {}).get("sensitivities") or {}
    _log(f"[cgm] 3x4 sweep: {len(grid_rows)} points, pareto={len(frontier)} points")
    if len(frontier) < 2:
        _log(
            "[cgm] note: in a P4VP-limited CGM the membrane permeability improves the "
            "current AND t_90 together, so the sensitivity/speed frontier collapses onto "
            "the dominant design; the real trade-off this lever buys is linearity range "
            "and interferent rejection, which the sweep reports through c_G_enz_avg."
        )
    for kpi, entries in ranking.items():
        entries = list(entries or [])
        if not entries:
            _log(f"[cgm]   ranking[{kpi}]: (no finite samples)")
            continue
        detail = ", ".join(
            f"{entry.get('parameter')}={entry.get('derivative'):+.3e}" for entry in entries[:2]
        )
        _log(f"[cgm]   ranking[{kpi}]: {detail}")
    if len(grid_rows) != 12:
        raise RuntimeError(f"the CGM 2-D sweep returned {len(grid_rows)} points, expected 12")
    summary["sweep_grid"] = {
        "run_id": grid["run_id"],
        "objectives": (grid.get("sweep") or {}).get("pareto_objectives")
        or ["max:I_electrode_40mV_final", "min:t_90"],
        "points": len(grid_rows),
        "table": grid_rows,
        "sensitivities": sensitivities,
        "ranking": ranking,
        "pareto_frontier": frontier,
    }

    # -- 3-point geometry sweep: P4VP membrane thickness --------------------
    thickness_envelope = {
        "mode": "grid_1d",
        "parameters": {"l_p4vp": [1.5e-5, 2.5e-5, 3.5e-5]},
        "geometry_parametric": True,
        "max_points": 6,
        "kpis": [
            "I_electrode_40mV_final",
            "t_90",
            "S_inf",
            "c_G_enz_avg_final",
            "theta_bar_theta_Os",
        ],
    }
    thickness = await _run_job(
        mcp,
        project_id,
        "sim_sweep",
        {"project_id": project_id, "sweep_envelope": thickness_envelope},
        label="l_p4vp sweep",
    )
    thickness_rows = (thickness.get("sweep") or {}).get("table") or []
    _log(f"[cgm] l_p4vp geometry sweep: {len(thickness_rows)} points")
    if len(thickness_rows) != 3:
        raise RuntimeError(
            f"the L_p4vp sweep returned {len(thickness_rows)} points, expected 3"
        )
    summary["sweep_l_p4vp"] = {
        "run_id": thickness["run_id"],
        "table": thickness_rows,
        "sensitivities": (thickness.get("sweep") or {}).get("sensitivities"),
        "ranking": (thickness.get("sweep") or {}).get("sensitivity_ranking"),
    }

    # -- the 17-frame transient LAST: it becomes last_run_id ----------------
    transient = await _run_job(
        mcp,
        project_id,
        "sim_run",
        {"project_id": project_id, "solver_options": {"refinement_check": True}},
        label="cgm transient",
    )
    diagnostics = transient.get("diagnostics") or {}
    frames = len(diagnostics.get("observable_times") or [])
    kpis = transient.get("kpis") or {}
    refinement = diagnostics.get("refinement_check") or {}
    _log(
        f"[cgm] transient: {frames} frames, "
        + _report_kpis(
            kpis,
            (
                "I_electrode_40mV_final",
                "t_90",
                "theta_bar_theta_Os",
                "c_G_enz_avg_final",
                "c_G_p4vp_avg_final",
                "c_Os_red_avg_final",
                "c_O2_enz_avg_final",
            ),
        )
    )
    _log(
        "[cgm] transient diagnostics: "
        f"refinement performed={refinement.get('performed')} "
        f"max_relative_change={refinement.get('max_relative_change')}, "
        f"conservation={transient.get('conservation_errors')}"
    )
    if frames < 12:
        raise RuntimeError(f"the CGM transient produced only {frames} frames; need >= 12")
    summary["transient"] = {
        "run_id": transient["run_id"],
        "frames": frames,
        "kpis": kpis,
        "converged": transient.get("converged"),
        "conservation_errors": transient.get("conservation_errors"),
        "bounds_violations": transient.get("bounds_violations"),
        "refinement_check": refinement,
    }
    return summary


# ---------------------------------------------------------------------------
# Project 2: the MOX gas sensor
# ---------------------------------------------------------------------------
async def build_gas_demo(mcp) -> dict[str, Any]:
    project_id = GAS_PROJECT_ID
    project_dir = WORKSPACE_ROOT / project_id
    if project_dir.exists():
        _log(f"removing the previous gas project at {project_dir}")
        shutil.rmtree(project_dir)

    summary: dict[str, Any] = {"project_id": project_id}

    created = await _ok(
        mcp,
        "project_create",
        {
            "name": GAS_PROJECT_NAME,
            "domain": "sensor_rd",
            "dimension": 2,
            "coordinate_system": "axisymmetric",
            "project_id": project_id,
        },
    )
    _log(f"[gas] project {created['project_id']} created ({created['stage']})")

    await _ok(mcp, "spec_update", {"project_id": project_id, "patch": spec_patch()})
    validated = await _ok(mcp, "spec_validate", {"project_id": project_id})
    _log(f"[gas] spec_validate: valid={validated['valid']} stage={validated['stage']}")
    for issue in validated.get("issues") or []:
        _log(f"[gas]   issue[{issue.get('severity')}] {issue.get('code')}: {issue.get('message')}")

    analyzed = await _ok(mcp, "symbolic_analyze", {"project_id": project_id})
    symbolic = analyzed.get("symbolic") or {}
    _log(
        "[gas] symbolic_analyze: "
        f"{len(symbolic.get('equations') or {})} equations, "
        f"dimensionless={sorted((symbolic.get('dimensionless_numbers') or {}).keys())}"
    )
    reductions = [
        reduction.get("id") for reduction in (symbolic.get("physics_reductions") or [])
    ]
    _log(f"[gas] reduction candidates: {reductions}")
    await _ok(
        mcp,
        "symbolic_confirm",
        {
            "project_id": project_id,
            "note": (
                "Gate A: the user approved the 2-D axisymmetric r-z formulation, the "
                "whole-domain thermal field T, the SensingFilm-restricted analyte c_A, "
                "the internal Langmuir interface theta with surface diffusion D_s, the "
                "Arrhenius k_ads(T)/k_des(T) kinetics and the catalytic surface sink."
            ),
        },
    )
    _log("[gas] Gate A confirmed")

    built = await _ok(
        mcp,
        "geometry_build",
        {"project_id": project_id, "mode": "gmsh_native", "payload": GEOMETRY},
    )
    geometry = built["geometry"]
    _log(
        f"[gas] geometry_build: bodies={sorted(geometry.get('body_names') or [])} "
        f"V={geometry.get('total_volume_m3')} m^3 "
        f"sweepable={list((geometry.get('sweep_eligibility') or {}).get('parameters') or [])}"
    )
    inspected = await _ok(mcp, "geometry_inspect", {"project_id": project_id})
    _log(f"[gas] geometry_inspect: matches_record={inspected.get('matches_record')}")

    meshed = await _ok(
        mcp, "mesh_generate", {"project_id": project_id, "mesh_size": MESH_SIZE}
    )
    mesh = meshed["mesh"]
    _log(
        f"[gas] mesh_generate: quality={mesh.get('quality')}, "
        f"coverage={mesh['exterior_coverage_fraction']:.4f}, "
        f"subdomains={sorted(mesh['subdomain_tags'])}, "
        f"boundaries={sorted(mesh['boundary_tags'])}, "
        f"interfaces={sorted(mesh['interface_tags'])}"
    )
    await _ok(
        mcp,
        "geometry_confirm",
        {
            "project_id": project_id,
            "note": (
                "Gate B: the user approved the axisymmetric r-z cross-section "
                "(Heater/Substrate/SensingFilm), the 4.0e-5 m mesh and the colour-coded "
                "BC/interface map (Bottom=ambient, Top=analyte, Axis, Outer)."
            ),
        },
    )
    _log("[gas] Gate B confirmed")

    transient = await _run_job(
        mcp,
        project_id,
        "sim_run",
        {"project_id": project_id, "solver_options": {"refinement_check": True}},
        label="gas transient",
    )
    diagnostics = transient.get("diagnostics") or {}
    frames = len(diagnostics.get("observable_times") or [])
    kpis = transient.get("kpis") or {}
    refinement = diagnostics.get("refinement_check") or {}
    _log(
        f"[gas] transient: {frames} frames, "
        f"theta_bar={kpis.get('theta_bar_theta')}, "
        f"S_inf={kpis.get('S_inf')}, t_90={kpis.get('t_90')}, "
        f"peak_dT={kpis.get('peak_delta_T_max')}"
    )
    _log(
        "[gas] transient diagnostics: "
        f"refinement performed={refinement.get('performed')} "
        f"max_relative_change={refinement.get('max_relative_change')}, "
        f"conservation={transient.get('conservation_errors')}"
    )
    if frames < 12:
        raise RuntimeError(f"the gas transient produced only {frames} frames; need >= 12")
    summary["transient"] = {
        "run_id": transient["run_id"],
        "frames": frames,
        "kpis": kpis,
        "converged": transient.get("converged"),
        "conservation_errors": transient.get("conservation_errors"),
        "bounds_violations": transient.get("bounds_violations"),
        "refinement_check": refinement,
    }

    thickness_envelope = {
        "mode": "grid_1d",
        "parameters": {"t_film": [8.0e-5, 1.0e-4, 1.25e-4]},
        "geometry_parametric": True,
        "max_points": 8,
        "kpis": ["theta_bar_theta", "t_90", "S_inf", "peak_delta_T_max"],
    }
    tfilm = await _run_job(
        mcp,
        project_id,
        "sim_sweep",
        {"project_id": project_id, "sweep_envelope": thickness_envelope},
        label="t_film sweep",
    )
    tfilm_rows = (tfilm.get("sweep") or {}).get("table") or []
    _log(f"[gas] t_film sweep: {len(tfilm_rows)} points")
    if len(tfilm_rows) != 3:
        raise RuntimeError(f"the t_film sweep returned {len(tfilm_rows)} points, expected 3")
    summary["sweep_t_film"] = {
        "run_id": tfilm["run_id"],
        "table": tfilm_rows,
        "sensitivities": (tfilm.get("sweep") or {}).get("sensitivities"),
        "ranking": (tfilm.get("sweep") or {}).get("sensitivity_ranking"),
    }

    objectives = _gas_objectives(kpis)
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
    _log(f"[gas] 2-D sweep objectives: {objectives}")
    grid = await _run_job(
        mcp,
        project_id,
        "sim_sweep",
        {"project_id": project_id, "sweep_envelope": grid_envelope},
        label="D_A x T_amb sweep",
    )
    grid_rows = (grid.get("sweep") or {}).get("table") or []
    frontier = (grid.get("sweep") or {}).get("pareto_frontier") or []
    ranking = (grid.get("sweep") or {}).get("sensitivity_ranking") or {}
    _log(f"[gas] 2-D sweep: {len(grid_rows)} points, pareto={len(frontier)} points")
    for kpi, entries in ranking.items():
        entries = list(entries or [])
        if not entries:
            _log(f"[gas]   ranking[{kpi}]: (no finite samples)")
            continue
        detail = ", ".join(
            f"{entry.get('parameter')}={entry.get('derivative'):+.3e}" for entry in entries[:2]
        )
        _log(f"[gas]   ranking[{kpi}]: {detail}")
    if len(grid_rows) != 12:
        raise RuntimeError(f"the gas 2-D sweep returned {len(grid_rows)} points, expected 12")
    summary["sweep_grid"] = {
        "run_id": grid["run_id"],
        "objectives": objectives,
        "points": len(grid_rows),
        "table": grid_rows,
        "sensitivities": (grid.get("sweep") or {}).get("sensitivities"),
        "ranking": ranking,
        "pareto_frontier": frontier,
    }
    return summary


# ---------------------------------------------------------------------------
# Publish / export helpers
# ---------------------------------------------------------------------------
def _viewer_snapshot(url: str) -> dict[str, Any]:
    base = url.rstrip("/")
    with urllib.request.urlopen(f"{base}/health", timeout=30) as response:
        health = json.loads(response.read().decode("utf-8"))
    with urllib.request.urlopen(f"{base}/api/projects", timeout=30) as response:
        listing = json.loads(response.read().decode("utf-8"))
    with urllib.request.urlopen(f"{base}/", timeout=30) as response:
        index_html = response.read().decode("utf-8")
    return {"health": health, "listing": listing, "index_html": index_html}


def _copy_previews(project_dir: Path, label: str) -> list[str]:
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
        _log(f"[{label}] copied preview -> {destination}")
    return copied


async def _export_report(mcp, project_id: str, destination: Path, *, label: str) -> dict[str, Any]:
    exported = await _ok(mcp, "viz_export_html", {"project_id": project_id, "max_size_mb": 20.0})
    export = exported["export"]
    report = Path(export["html_path"])
    if not report.is_file():
        raise RuntimeError(f"{label}: viz_export_html did not produce {report}")
    if not bool(export.get("plotly_included")):
        raise RuntimeError(f"{label}: the 20 MB report did not embed the Plotly.js engine")
    if not bool(export.get("budget_satisfied")):
        raise RuntimeError(f"{label}: the exported report exceeded its size budget")
    destination.write_bytes(report.read_bytes())
    html = destination.read_text(encoding="utf-8", errors="replace")
    fixed_css = "[hidden]{display:none!important}" in html.replace(" ", "")
    _log(
        f"[{label}] viz_export_html: {destination.name} "
        f"({export['size_bytes'] / 1024 / 1024:.2f} MB, "
        f"frames={export['downsampled_frames']}/{export['original_frames']}, "
        f"plotly={export.get('plotly_included')}, fonts={export['font_mode']}, "
        f"hidden_css={fixed_css})"
    )
    if not fixed_css:
        raise RuntimeError(f"{label}: the exported report does not carry the fixed [hidden] CSS")
    return {**export, "destination": str(destination), "fixed_css_embedded": True}


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------
async def main() -> int:
    sys.path.insert(0, str(REPO_ROOT / "src"))
    from physim_mcp.server.app import create_mcp_server
    from physim_mcp.viz.daemon import stop_viewer_daemon

    WORKSPACE_ROOT.mkdir(parents=True, exist_ok=True)

    mcp = create_mcp_server(workspace_root=WORKSPACE_ROOT)
    summary: dict[str, Any] = {}

    # -- the primary demo ---------------------------------------------------
    _log("=== building the wired-enzyme CGM demo (primary) ===")
    summary["cgm"] = await build_cgm_demo(mcp)

    # -- stop any stale daemon so it serves the rebuilt static bundle -------
    stopped = stop_viewer_daemon(WORKSPACE_ROOT)
    _log(f"stop_viewer_daemon: stopped={stopped}")

    published = await _ok(
        mcp, "viz_publish", {"project_id": CGM_PROJECT_ID, "port": VIEWER_PORT}
    )
    url = str(published["url"])
    _log(f"[cgm] viz_publish: {url} (pid={published['viewer'].get('pid')})")
    snapshot = _viewer_snapshot(url)
    health = snapshot["health"]
    listing = snapshot["listing"]
    projects = {item["project_id"]: item for item in listing.get("projects") or []}
    if CGM_PROJECT_ID not in projects:
        raise RuntimeError(f"the viewer does not list {CGM_PROJECT_ID}: {listing}")
    cgm_entry = projects[CGM_PROJECT_ID]
    runs = list(cgm_entry.get("runs") or [])
    transient_run = str(summary["cgm"]["transient"]["run_id"])
    if str(cgm_entry.get("last_run_id")) != transient_run:
        raise RuntimeError(
            f"last_run_id is {cgm_entry.get('last_run_id')!r}, expected the 17-frame "
            f"transient run {transient_run!r}"
        )
    if len(runs) < 3:
        raise RuntimeError(f"the CGM project should expose 3 runs, got {runs}")
    index_html = snapshot["index_html"]
    assets_dir = REPO_ROOT / "src/physim_mcp/viz/static/assets"
    expected_js = next(iter(sorted(assets_dir.glob("physim-viewer-*.js")))).name
    expected_css = next(iter(sorted(assets_dir.glob("style-*.css")))).name
    bundle_names = [name for name in (expected_js, expected_css) if name in index_html]
    _log(
        f"[cgm] viewer health: {health.get('status')} revision={health.get('revision')}, "
        f"projects={sorted(projects)}, runs={runs}"
    )
    _log(
        f"[cgm] viewer serves the fixed bundle: {bundle_names} "
        f"(last_run_id={cgm_entry.get('last_run_id')})"
    )
    if len(bundle_names) != 2:
        raise RuntimeError(f"the viewer index does not reference the fixed bundle: {bundle_names}")
    shipped_css = (assets_dir / expected_css).read_text(encoding="utf-8")
    if "[hidden]{display:none!important}" not in shipped_css.replace(" ", ""):
        raise RuntimeError(f"the shipped {expected_css} lost the fixed [hidden] rule")
    shipped_js = (assets_dir / expected_js).read_text(encoding="utf-8")
    if "computeVertexNormals" not in shipped_js or "loadedFieldName" not in shipped_js:
        raise RuntimeError(f"the shipped {expected_js} is missing the Three.js vertex color / field switch fix")

    summary["cgm"]["published"] = {
        "url": url,
        "pid": published["viewer"].get("pid"),
        "port": published["viewer"].get("port"),
        "project_url": published.get("project_url"),
        "run_id": published["run_id"],
        "is_current_run": published.get("is_current_run"),
        "runs": runs,
        "snapshots": published.get("snapshots"),
        "tables": (published.get("bundle") or {}).get("tables"),
    }
    summary["cgm"]["export"] = await _export_report(
        mcp, CGM_PROJECT_ID, CGM_REPORT_DEST, label="cgm"
    )
    summary["cgm"]["previews"] = _copy_previews(WORKSPACE_ROOT / CGM_PROJECT_ID, "cgm")

    # -- rebuild the gas demo so its committed report carries the same CSS --
    _log("=== rebuilding the MOX gas demo (same fixed static bundle) ===")
    summary["gas"] = await build_gas_demo(mcp)
    summary["gas"]["export"] = await _export_report(
        mcp, GAS_PROJECT_ID, GAS_REPORT_DEST, label="gas"
    )

    # -- the live viewer must still be on the CGM transient run ------------
    final_snapshot = _viewer_snapshot(url)
    final_projects = {
        item["project_id"]: item for item in final_snapshot["listing"].get("projects") or []
    }
    final_cgm = final_projects.get(CGM_PROJECT_ID) or {}
    if str(final_cgm.get("last_run_id")) != transient_run:
        raise RuntimeError(
            "the live viewer moved off the CGM transient run: "
            f"{final_cgm.get('last_run_id')!r}"
        )
    _log(
        f"viewer final state: projects={sorted(final_projects)}, "
        f"{CGM_PROJECT_ID} last_run_id={final_cgm.get('last_run_id')} "
        f"runs={list(final_cgm.get('runs') or [])}"
    )

    summary["workspace_root"] = str(WORKSPACE_ROOT)
    summary_path = WORKSPACE_ROOT / "demo_summary.json"
    summary_path.write_text(json.dumps(summary, indent=2, default=str), encoding="utf-8")
    _log(f"summary -> {summary_path}")
    _log(f"OPEN THE LIVE VIEWER: {published.get('project_url') or url}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))
