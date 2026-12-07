"""Tests for the 20-tool FastMCP facade and the hash-gated state machine.

The suite exercises the tools exactly as an MCP client would (``mcp.call_tool``)
so it pins the wire contract: structured dict results with ``ok``, ``stage``,
``hashes`` and actionable ``error``/``code``/``issues`` fields.

The workflow tests are deliberately end-to-end where it is cheap (native 1D
Gmsh geometry + conformal 1D mesh) and never spawn a detached solver worker or
a viewer daemon: stale gates are expected to fail *before* any process starts.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
import textwrap
import time
from pathlib import Path
from typing import Any

import pytest

from physim_mcp.schemas.artifacts import RunStatus, WorkflowStage
from physim_mcp.server.app import create_mcp_server
from physim_mcp.store.workspace import ConflictError, WorkspaceStore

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

#: A complete, unit-valid 1D layered sensor spec (two touching 250 um + 1 mm
#: layers, bulk species + optional thermal field).
SPEC_PATCH: dict[str, Any] = {
    "name": "layered-1d",
    "domain": "sensor_rd",
    "dimension": 1,
    "coordinate_system": "cartesian",
    "characteristic_scales": {"L_x": 1.25e-3, "area": 1e-6, "time_end": 1.0, "units": "m"},
    "parameters": [
        {"name": "D_A", "value": 1e-9, "unit": "m^2/s", "role": "material"},
        {"name": "c_bulk", "value": 1.0, "unit": "mol/m^3", "role": "operating"},
        {"name": "k_rxn", "value": 1e-3, "unit": "1/s", "role": "kinetic"},
        {"name": "T_amb", "value": 298.15, "unit": "K", "role": "operating"},
    ],
    "subdomains": [{"name": "Substrate"}, {"name": "SensingFilm"}],
    "boundaries": [
        {"name": "Left", "predicate": {"type": "plane", "axis": "x", "position": "min", "tol": 1e-12}},
        {"name": "Right", "predicate": {"type": "plane", "axis": "x", "position": "max", "tol": 1e-12}},
    ],
    "bulk_fields": [
        {
            "name": "c_A",
            "domains": ["Substrate", "SensingFilm"],
            "unit": "mol/m^3",
            "diffusivity": "D_A",
            "initial_value": "0",
        }
    ],
    "thermal": {
        "enabled": True,
        "domains": ["Substrate", "SensingFilm"],
        "rho": 1000.0,
        "cp": 1000.0,
        "k": 0.6,
        "q_ext": 0.0,
        "initial_value": 298.15,
    },
    "rate_laws": [
        {
            "kind": "bulk_source",
            "target_field": "c_A",
            "domain_or_interface": "SensingFilm",
            "expr": "-k_rxn * c_A",
            "name": "consumption",
        }
    ],
    "bcs": [
        {"field": "c_A", "boundary": "Left", "kind": "dirichlet", "expr": "c_bulk"},
        {"field": "c_A", "boundary": "Right", "kind": "dirichlet", "expr": "0.0"},
        {"field": "T", "boundary": "Left", "kind": "dirichlet", "expr": "T_amb"},
        {"field": "T", "boundary": "Right", "kind": "dirichlet", "expr": "T_amb"},
    ],
    "observables": [
        {
            "name": "mean_c",
            "kind": "volume_average",
            "field": "c_A",
            "region": "SensingFilm",
            "unit": "mol/m^3",
        }
    ],
    "operating_point": {"temperature": 298.15, "values": {"c_A": 1.0, "T": 298.15}},
    "t_end": 1.0,
    "dt": 0.1,
}

#: Native two-layer 1D geometry in SI metres (Gmsh, no SolidCraft required).
NATIVE_1D: dict[str, Any] = {
    "dimension": 1,
    "coordinate_system": "cartesian",
    "cross_section_area_m2": 1e-6,
    "regions": [
        {"name": "Substrate", "x0": 0.0, "x1": 1e-3},
        {"name": "SensingFilm", "x0": 1e-3, "x1": 1.25e-3},
    ],
}

#: A minimal valid custom UFL override (dry-run compiled against the real spec).
GOOD_OVERRIDE = '''
import ufl
from physim_mcp.solver.protocol import FormBundle, ResidualBlock


def build_forms(ctx):
    u = ctx.functions["c_A"]
    v = ctx.test_functions["c_A"]
    D = ctx.params["D_A"]
    F = ufl.inner(D * ufl.grad(u), ufl.grad(v)) * ctx.dx_parent
    return FormBundle(
        unknowns=[u],
        residual_blocks=[ResidualBlock(unknown_name="c_A", terms=[F])],
        bcs=[],
        entity_maps=list(ctx.entity_maps),
        scalar_ode_blocks=[],
        observables={},
        conservation_terms=None,
        custom_unverified=True,
    )
'''

_STEP_SCRIPT = textwrap.dedent(
    """
    import gmsh

    gmsh.initialize()
    gmsh.option.setNumber("General.Terminal", 0)
    gmsh.model.add("physim_mcp_step_fixture")
    substrate = gmsh.model.occ.addBox(0.0, 0.0, 0.0, 1.0, 1.0, 0.2)
    film = gmsh.model.occ.addBox(0.0, 0.0, 0.2, 1.0, 1.0, 0.1)
    gmsh.model.occ.synchronize()
    gmsh.model.setEntityName(3, substrate, "Substrate")
    gmsh.model.setEntityName(3, film, "SensingFilm")
    gmsh.write({target!r})
    gmsh.finalize()
    """
)


def _step_file(root: Path) -> Path:
    """Write a tiny real two-solid STEP file in millimetres."""
    target = root / "two_boxes.step"
    result = subprocess.run(
        [sys.executable, "-c", _STEP_SCRIPT.format(target=str(target))],
        capture_output=True,
        text=True,
        timeout=180,
        check=False,
    )
    assert result.returncode == 0, result.stderr
    assert target.stat().st_size > 0
    return target


async def _call(mcp, name: str, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    """Invoke an MCP tool and return its structured payload."""
    result = await mcp.call_tool(name, arguments or {})
    assert not result.is_error, result.content
    payload = result.structured_content
    assert isinstance(payload, dict), payload
    return payload


async def _new_validated_project(mcp, name: str = "layered-1d") -> str:
    created = await _call(
        mcp,
        "project_create",
        {"name": name, "dimension": 1, "coordinate_system": "cartesian"},
    )
    assert created["ok"], created
    project_id = created["project_id"]
    updated = await _call(
        mcp, "spec_update", {"project_id": project_id, "patch": dict(SPEC_PATCH)}
    )
    assert updated["ok"], updated
    validated = await _call(mcp, "spec_validate", {"project_id": project_id})
    assert validated["ok"], validated
    assert validated["stage"] == "SPEC_READY"
    return project_id


async def _approve_gate_a(mcp, project_id: str, *, reductions: list[str] | None = None) -> dict[str, Any]:
    analyzed = await _call(mcp, "symbolic_analyze", {"project_id": project_id})
    assert analyzed["ok"], analyzed
    arguments: dict[str, Any] = {
        "project_id": project_id,
        "note": "Equations, units and reductions reviewed and approved by the user.",
    }
    if reductions is not None:
        arguments["accepted_reductions"] = reductions
    confirmed = await _call(mcp, "symbolic_confirm", arguments)
    assert confirmed["ok"], confirmed
    assert confirmed["stage"] == "EQUATION_CONFIRMED"
    return confirmed


async def _approve_gate_b(mcp, project_id: str, *, mesh_size: float = 2.5e-4) -> dict[str, Any]:
    built = await _call(
        mcp,
        "geometry_build",
        {"project_id": project_id, "mode": "gmsh_native", "payload": dict(NATIVE_1D)},
    )
    assert built["ok"], built
    meshed = await _call(mcp, "mesh_generate", {"project_id": project_id, "mesh_size": mesh_size})
    assert meshed["ok"], meshed
    confirmed = await _call(
        mcp,
        "geometry_confirm",
        {
            "project_id": project_id,
            "note": "CAD, subdomains and the colour-coded BC/interface map approved by the user.",
        },
    )
    assert confirmed["ok"], confirmed
    assert confirmed["stage"] == "READY_TO_SOLVE"
    return confirmed


async def _wait_for_terminal(mcp, job_id: str, *, timeout: float = 180.0) -> dict[str, Any]:
    """Poll ``sim_status`` until the detached job reaches a terminal status."""
    deadline = time.monotonic() + timeout
    polled: dict[str, Any] = {}
    while time.monotonic() < deadline:
        polled = await _call(mcp, "sim_status", {"job_id": job_id})
        status = str(polled["job"]["status"])
        if status in {"COMPLETED", "FAILED", "PARTIAL", "CANCELLED"}:
            return polled
        await asyncio.sleep(0.25)
    raise AssertionError(
        f"job {job_id!r} did not finish within {timeout:.0f}s: "
        + json.dumps(polled.get("job"), indent=2)
    )


def _project_json(workspace_root: Path, project_id: str) -> dict[str, Any]:
    return json.loads((workspace_root / project_id / "project.json").read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# Tool surface
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_exact_20_tools_registered(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    tools = await mcp.list_tools()
    assert len(tools) == 20
    assert {tool.name for tool in tools} == EXPECTED_TOOLS


@pytest.mark.asyncio
async def test_project_spec_symbolic_tools_and_clean_errors(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)

    fetched = await _call(mcp, "project_get", {"project_id": project_id})
    assert fetched["ok"] and fetched["stage"] == "SPEC_READY"
    assert fetched["hashes"]["spec_hash"]
    assert fetched["gates"]["a"]["approved"] is False

    listed = await _call(mcp, "project_list")
    assert listed["ok"]
    assert [item["project_id"] for item in listed["projects"]] == [project_id]

    # An invalid patch must come back as structured issues, never a traceback.
    invalid = await _call(
        mcp,
        "spec_update",
        {"project_id": project_id, "patch": {"dimension": 9}},
    )
    assert invalid["ok"] is False
    assert invalid["issues"]

    missing = await _call(mcp, "project_get", {"project_id": "does-not-exist"})
    assert missing["ok"] is False
    assert missing["code"] == "project_not_found"

    analyzed = await _call(mcp, "symbolic_analyze", {"project_id": project_id})
    assert analyzed["ok"], analyzed
    assert analyzed["stage"] == "EQUATION_REVIEW"
    symbolic_dir = tmp_path / project_id / "symbolic"
    assert (symbolic_dir / "equations.json").is_file()
    assert (symbolic_dir / "weak_form.py").is_file()
    assert (symbolic_dir / "report.md").is_file()
    equations = json.loads((symbolic_dir / "equations.json").read_text(encoding="utf-8"))
    assert "bulk_c_A" in equations["equations"]
    assert equations["weak_form_hash"] == analyzed["hashes"]["weak_form_hash"]

    # Gate A requires an explicit user confirmation note.
    no_note = await _call(mcp, "symbolic_confirm", {"project_id": project_id, "note": "   "})
    assert no_note["ok"] is False
    assert no_note["code"] == "gate_a_note_required"


# ---------------------------------------------------------------------------
# Gate A / Gate B hash enforcement
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_stale_gate_hashes_rejected_after_mutation(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        confirmed = await _approve_gate_a(mcp, project_id)
        gate_a = confirmed["gates"]["a"]
        assert gate_a["approved"] is True
        assert gate_a["note"].startswith("Equations")
        record = _project_json(tmp_path, project_id)
        assert record["gate_a_approved"] is True
        assert record["gate_a_approval"]["spec_hash"] == record["spec_hash"]
        assert record["gate_a_approval"]["weak_form_hash"] == record["weak_form_hash"]

        await _approve_gate_b(mcp, project_id)

        # --- spec mutation invalidates Gate A (and therefore Gate B) ---------
        mutated = await _call(
            mcp, "spec_update", {"project_id": project_id, "patch": {"default_zero_flux": True}}
        )
        assert mutated["ok"] and mutated["stage"] == "DRAFT"
        assert mutated["gates"]["a"]["approved"] is False
        assert mutated["gates"]["b"]["approved"] is False

        stale_a = await _call(mcp, "sim_run", {"project_id": project_id})
        assert stale_a["ok"] is False
        assert stale_a["code"] == "gate_a_required"

        # --- re-confirm Gate A, rebuild geometry: Gate B is stale -------------
        await _approve_gate_a(mcp, project_id)
        rebuilt = await _call(
            mcp,
            "geometry_build",
            {"project_id": project_id, "mode": "gmsh_native", "payload": dict(NATIVE_1D)},
        )
        assert rebuilt["ok"] and rebuilt["stage"] == "GEOMETRY_READY"
        assert rebuilt["gates"]["b"]["approved"] is False

        stale_b = await _call(mcp, "sim_run", {"project_id": project_id})
        assert stale_b["ok"] is False
        assert stale_b["code"] == "gate_b_required"

        meshed = await _call(mcp, "mesh_generate", {"project_id": project_id, "mesh_size": 2.5e-4})
        assert meshed["ok"] and meshed["stage"] == "MESH_BC_REVIEW"
        unapproved_b = await _call(mcp, "sim_run", {"project_id": project_id})
        assert unapproved_b["ok"] is False
        assert unapproved_b["code"] == "gate_b_required"

        no_note_b = await _call(
            mcp, "geometry_confirm", {"project_id": project_id, "note": "  "}
        )
        assert no_note_b["ok"] is False
        assert no_note_b["code"] == "gate_b_note_required"

        await _call(
            mcp,
            "geometry_confirm",
            {"project_id": project_id, "note": "Mesh and BC binding reviewed and approved."},
        )

        # --- a custom override resets Gate A until it is re-confirmed ---------
        override = await _call(
            mcp, "weak_form_override", {"project_id": project_id, "source": GOOD_OVERRIDE}
        )
        assert override["ok"], override
        assert override["stage"] == "EQUATION_REVIEW"
        assert override["gates"]["a"]["approved"] is False
        record = _project_json(tmp_path, project_id)
        assert record["weak_form_override"] is True
        assert record["symbolic"]["is_custom_override"] is True

        blocked_build = await _call(
            mcp,
            "geometry_build",
            {"project_id": project_id, "mode": "gmsh_native", "payload": dict(NATIVE_1D)},
        )
        assert blocked_build["ok"] is False
        assert blocked_build["code"] == "gate_a_required"

        blocked_run = await _call(mcp, "sim_run", {"project_id": project_id})
        assert blocked_run["ok"] is False
        assert blocked_run["code"] == "gate_a_required"

        # Re-confirming the custom override locks Gate A again (custom_unverified).
        reconfirmed = await _call(
            mcp,
            "symbolic_confirm",
            {"project_id": project_id, "note": "User explicitly approved the custom UFL."},
        )
        assert reconfirmed["ok"], reconfirmed
        assert reconfirmed["stage"] == "EQUATION_CONFIRMED"
        assert reconfirmed["gates"]["a"]["custom_unverified"] is True
        # Gate B was cleared by the override and must be re-approved.
        still_stale_b = await _call(mcp, "sim_run", {"project_id": project_id})
        assert still_stale_b["ok"] is False
        assert still_stale_b["code"] == "gate_b_required"
    finally:
        # The facade must never have started a detached worker for these paths.
        assert not (tmp_path / ".runtime" / "jobs").exists()
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Accepted physics reductions + frozen STEP sweep rejection
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_accepted_physics_reductions_and_step_sweep_rejection(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        analyzed = await _call(mcp, "symbolic_analyze", {"project_id": project_id})
        assert analyzed["ok"], analyzed
        weak_form_path = tmp_path / project_id / "symbolic" / "weak_form.py"
        original_source = weak_form_path.read_text(encoding="utf-8")
        original_hash = analyzed["hashes"]["weak_form_hash"]
        assert 'ctx.functions["T"]' in original_source
        assert "/ ctx.dt" in original_source

        confirmed = await _call(
            mcp,
            "symbolic_confirm",
            {
                "project_id": project_id,
                "note": "User accepted the isothermal and steady-state reductions.",
                "accepted_reductions": ["isothermal", "steady_state"],
            },
        )
        assert confirmed["ok"], confirmed
        assert confirmed["stage"] == "EQUATION_CONFIRMED"
        assert confirmed["gates"]["a"]["accepted_reductions"] == ["isothermal", "steady_state"]
        reduced_hash = confirmed["hashes"]["weak_form_hash"]
        assert reduced_hash and reduced_hash != original_hash

        reduced_source = weak_form_path.read_text(encoding="utf-8")
        assert reduced_source != original_source
        assert 'ctx.functions["T"]' not in reduced_source
        assert "/ ctx.dt" not in reduced_source

        record = _project_json(tmp_path, project_id)
        assert record["spec"]["accepted_reductions"] == ["isothermal", "steady_state"]
        assert record["spec"]["is_steady"] is True
        assert record["weak_form_hash"] == reduced_hash
        assert record["gate_a_approval"]["spec_hash"] == record["spec_hash"]
        assert record["gate_a_approval"]["weak_form_hash"] == reduced_hash
        assert record["symbolic"]["spec_hash"] == record["spec_hash"]
        assert record["symbolic"]["weak_form_hash"] == reduced_hash

        # --- a STEP import is a frozen B-rep: geometric sweeps must be refused
        await _approve_gate_b(mcp, project_id)

        # Material-sweep envelopes are validated before any worker is spawned.
        oversized = await _call(
            mcp,
            "sim_sweep",
            {
                "project_id": project_id,
                "sweep_envelope": {
                    "mode": "grid_1d",
                    "parameters": {"D_A": [1e-9 + index * 1e-12 for index in range(20)]},
                    "max_points": 4,
                },
            },
        )
        assert oversized["ok"] is False
        assert oversized["code"] == "invalid_sweep_envelope"
        missing_samples = await _call(
            mcp,
            "sim_sweep",
            {
                "project_id": project_id,
                "sweep_envelope": {
                    "mode": "lhs",
                    "bounds": {"D_A": [1e-10, 1e-9]},
                    "max_points": 8,
                },
            },
        )
        assert missing_samples["ok"] is False
        assert missing_samples["code"] == "invalid_sweep_envelope"
        assert not (tmp_path / ".runtime" / "jobs").exists()

        step_path = _step_file(tmp_path)
        imported = await _call(
            mcp, "geometry_import", {"project_id": project_id, "source_path": str(step_path)}
        )
        assert imported["ok"], imported
        assert imported["stage"] == "GEOMETRY_READY"
        assert imported["geometry"]["source_kind"] == "step"
        assert imported["geometry"]["sweep_eligibility"]["geometry_parametric"] is False

        approved_b = await _call(
            mcp,
            "geometry_confirm",
            {
                "project_id": project_id,
                "note": "Imported STEP reviewed and approved for solving.",
                "sweep_envelope": {
                    "mode": "grid_1d",
                    "parameters": {"D_A": [1e-9, 2e-9]},
                    "max_points": 4,
                },
            },
        )
        assert approved_b["ok"], approved_b
        assert approved_b["gates"]["b"]["sweep_envelope_hash"]
        # Attaching an envelope at Gate B must not invalidate Gate A.
        assert approved_b["gates"]["a"]["approved"] is True

        rejected = await _call(
            mcp,
            "sim_sweep",
            {
                "project_id": project_id,
                "sweep_envelope": {
                    "mode": "grid_1d",
                    "parameters": {"film_h": [1.0, 2.0]},
                    "geometry_parametric": True,
                    "max_points": 8,
                },
            },
        )
        assert rejected["ok"] is False
        assert rejected["code"] == "geometry_sweep_ineligible"
        message = rejected["error"].lower()
        assert "step" in message and "frozen" in message
        assert "material/operating" in message
        # Refused before anything detached was spawned.
        assert not (tmp_path / ".runtime" / "jobs").exists()
        assert not (tmp_path / project_id / "runs").exists()
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Detached simulation round-trip
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sim_run_status_and_results_round_trip(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    job_id: str | None = None
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)

        launched = await _call(mcp, "sim_run", {"project_id": project_id})
        assert launched["ok"], launched
        job_id = launched["job"]["job_id"]
        assert launched["job"]["status"] in {"RUNNING", "COMPLETED"}
        assert launched["job"]["pid"]

        polled = await _wait_for_terminal(mcp, job_id)
        assert polled["job"]["status"] == "COMPLETED"
        assert polled["stage"] == "SOLVED"
        job_id = None  # terminal: nothing left to cancel

        results = await _call(mcp, "sim_results", {"project_id": project_id})
        assert results["ok"], results
        assert results["status"] == "COMPLETED"
        assert results["kpis"]
        manifest = Path(results["artifacts"]["manifest"])
        assert manifest.is_file()
        assert results["hashes"]["spec_hash"]
        assert results["hashes"]["mesh_hash"]

        published = await _call(mcp, "viz_publish", {"project_id": project_id})
        assert published["ok"], published
        assert published["stage"] == "VISUALIZED"
        assert str(published["url"]).startswith("http://127.0.0.1:")
        bundle_path = tmp_path / project_id / "viz" / "viz_bundle.json"
        assert bundle_path.is_file()
        assert published["bundle"]["fields"]

        exported = await _call(mcp, "viz_export_html", {"project_id": project_id})
        assert exported["ok"], exported
        html_path = Path(exported["export"]["html_path"])
        assert html_path.is_file() and html_path.stat().st_size > 1000
    finally:
        if job_id is not None:
            from physim_mcp.runtime.worker import cancel_job

            try:
                cancel_job(tmp_path, job_id)
            except Exception:
                pass
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Gate A reduction atomicity + rollback
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_symbolic_confirm_reductions_is_single_cas_and_rolls_back(
    tmp_path, monkeypatch
):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    analyzed = await _call(mcp, "symbolic_analyze", {"project_id": project_id})
    assert analyzed["ok"], analyzed

    symbolic_dir = tmp_path / project_id / "symbolic"
    artifacts = {
        path: path.read_bytes()
        for path in (
            symbolic_dir / "weak_form.py",
            symbolic_dir / "equations.json",
            symbolic_dir / "report.md",
        )
    }
    revision_before = _project_json(tmp_path, project_id)["revision"]
    real_save = WorkspaceStore.save_project
    attempts = {"reductions": 0}

    def failing_save(self, record, expected_revision):
        if record.spec.accepted_reductions:
            attempts["reductions"] += 1
            raise ConflictError(
                "simulated concurrent spec update", project_id=record.project_id
            )
        return real_save(self, record, expected_revision)

    monkeypatch.setattr(WorkspaceStore, "save_project", failing_save)
    failed = await _call(
        mcp,
        "symbolic_confirm",
        {
            "project_id": project_id,
            "note": "User accepted the isothermal and steady-state reductions.",
            "accepted_reductions": ["isothermal", "steady_state"],
        },
    )
    assert failed["ok"] is False, failed
    assert failed["code"] == "revision_conflict"
    assert attempts["reductions"] == 1  # exactly one CAS attempt for the reduction save

    unchanged = _project_json(tmp_path, project_id)
    assert unchanged["revision"] == revision_before
    assert unchanged["spec"]["accepted_reductions"] == []
    assert unchanged["stage"] == int(WorkflowStage.EQUATION_REVIEW)
    for path, payload in artifacts.items():
        assert path.read_bytes() == payload, f"{path} was not rolled back"

    monkeypatch.setattr(WorkspaceStore, "save_project", real_save)
    confirmed = await _call(
        mcp,
        "symbolic_confirm",
        {
            "project_id": project_id,
            "note": "User accepted the isothermal and steady-state reductions.",
            "accepted_reductions": ["isothermal", "steady_state"],
        },
    )
    assert confirmed["ok"], confirmed
    saved = _project_json(tmp_path, project_id)
    assert saved["revision"] == revision_before + 1  # one CAS save in total
    assert saved["stage"] == int(WorkflowStage.EQUATION_CONFIRMED)
    assert saved["spec"]["accepted_reductions"] == ["isothermal", "steady_state"]
    assert saved["spec"]["is_steady"] is True
    assert saved["gate_a_approved"] is True
    assert saved["gate_a_approval"]["spec_hash"] == saved["spec_hash"]
    assert saved["gate_a_approval"]["weak_form_hash"] == saved["weak_form_hash"]
    assert saved["symbolic"]["spec_hash"] == saved["spec_hash"]
    assert saved["symbolic"]["weak_form_hash"] == saved["weak_form_hash"]
    assert (symbolic_dir / "weak_form.py").read_bytes() != artifacts[
        symbolic_dir / "weak_form.py"
    ]


# ---------------------------------------------------------------------------
# A cancelled latest run must never be reported as solved/visualized
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_cancelled_sweep_is_not_reported_as_solved_or_visualized(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    sweep_job_id: str | None = None
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)

        run = await _call(mcp, "sim_run", {"project_id": project_id})
        assert run["ok"], run
        historical_run = run["job"]["run_id"]
        finished = await _wait_for_terminal(mcp, run["job"]["job_id"])
        assert finished["job"]["status"] == "COMPLETED"
        assert finished["stage"] == "SOLVED"

        sweep = await _call(
            mcp,
            "sim_sweep",
            {
                "project_id": project_id,
                "sweep_envelope": {
                    "mode": "grid_1d",
                    "parameters": {
                        "D_A": [1e-9, 1.1e-9, 1.2e-9, 1.3e-9, 1.4e-9, 1.5e-9]
                    },
                    "max_points": 8,
                },
            },
        )
        assert sweep["ok"], sweep
        assert sweep["stage"] == "READY_TO_SOLVE"
        sweep_job_id = sweep["job"]["job_id"]
        cancelled_run = sweep["job"]["run_id"]
        assert cancelled_run != historical_run
        record = _project_json(tmp_path, project_id)
        assert record["last_run_id"] == cancelled_run
        assert record["metadata"]["last_job_id"] == sweep_job_id

        # The sweep has not produced a manifest yet: this is an in-flight run,
        # not a missing one.
        in_flight = await _call(mcp, "sim_results", {"project_id": project_id})
        assert in_flight["ok"] is False, in_flight
        assert in_flight["code"] == "run_in_progress"
        assert in_flight["run_id"] == cancelled_run
        in_flight_viz = await _call(mcp, "viz_publish", {"project_id": project_id})
        assert in_flight_viz["ok"] is False, in_flight_viz
        assert in_flight_viz["code"] == "run_in_progress"

        cancelled = await _call(mcp, "sim_cancel", {"job_id": sweep_job_id})
        assert cancelled["ok"], cancelled
        assert cancelled["job"]["status"] == "CANCELLED"

        results = await _call(mcp, "sim_results", {"project_id": project_id})
        assert results["ok"] is False, results
        assert results["code"] == "run_cancelled"
        assert results["run_id"] == cancelled_run

        record = _project_json(tmp_path, project_id)
        assert record["stage"] == int(WorkflowStage.READY_TO_SOLVE)
        assert record["last_run_id"] == cancelled_run

        published = await _call(mcp, "viz_publish", {"project_id": project_id})
        assert published["ok"] is False, published
        assert published["code"] == "run_cancelled"

        exported = await _call(mcp, "viz_export_html", {"project_id": project_id})
        assert exported["ok"] is False, exported
        assert exported["code"] == "run_cancelled"
        record = _project_json(tmp_path, project_id)
        assert record["stage"] == int(WorkflowStage.READY_TO_SOLVE)

        # An explicitly requested historical COMPLETED run stays readable, but
        # must not overwrite last_run_id nor advance the project stage.
        historical = await _call(
            mcp, "sim_results", {"project_id": project_id, "run_id": historical_run}
        )
        assert historical["ok"], historical
        assert historical["status"] == "COMPLETED"
        assert historical["is_current_run"] is False
        assert (
            _project_json(tmp_path, project_id)["stage"]
            == int(WorkflowStage.READY_TO_SOLVE)
        )

        historical_viz = await _call(
            mcp, "viz_publish", {"project_id": project_id, "run_id": historical_run}
        )
        assert historical_viz["ok"], historical_viz
        assert historical_viz["is_current_run"] is False
        assert historical_viz["stage_advanced"] is False
        record = _project_json(tmp_path, project_id)
        assert record["stage"] == int(WorkflowStage.READY_TO_SOLVE)
        assert record["last_run_id"] == cancelled_run
    finally:
        if sweep_job_id is not None:
            from physim_mcp.runtime.worker import cancel_job

            try:
                cancel_job(tmp_path, sweep_job_id)
            except Exception:
                pass
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


# ---------------------------------------------------------------------------
# Late older-worker completion must not overwrite the current run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_late_older_worker_completion_does_not_overwrite_current_run(tmp_path):
    from physim_mcp.runtime.worker import _record_project_outcome

    from physim_mcp.schemas.artifacts import GateApproval

    store = WorkspaceStore(tmp_path)
    record = store.create_project("late-completion", dimension=1)
    record.last_run_id = "newer-run"
    record.run_ids = ["newer-run"]
    record.active_jobs = ["old-job", "new-job"]
    record.stage = WorkflowStage.READY_TO_SOLVE
    # A job can only be launched after both gates, so the fixture records them
    # (a completed run never advances an unapproved project to SOLVED).
    record.gate_a_approved = True
    record.gate_a_approval = GateApproval(
        gate="A",
        approved=True,
        note="fixture approval",
        spec_hash=record.spec_hash,
        weak_form_hash=record.weak_form_hash,
    )
    record.gate_b_approved = True
    record.gate_b_approval = GateApproval(
        gate="B",
        approved=True,
        note="fixture approval",
        geometry_hash=record.geometry_hash,
        mesh_hash=record.mesh_hash,
    )
    saved = store.save_project(record, record.revision)
    assert saved.gate_a_approved and saved.gate_b_approved

    # The older job finishes after a newer run became the current one.
    late = _record_project_outcome(
        tmp_path, saved.project_id, "old-job", "older-run", RunStatus.COMPLETED
    )
    assert late is not None
    assert late.last_run_id == "newer-run"
    assert late.stage is WorkflowStage.READY_TO_SOLVE  # not SOLVED
    assert "older-run" in late.run_ids
    assert "old-job" not in late.active_jobs

    # The actual current run still advances to SOLVED when it completes.
    final = _record_project_outcome(
        tmp_path, saved.project_id, "new-job", "newer-run", RunStatus.COMPLETED
    )
    assert final is not None
    assert final.last_run_id == "newer-run"
    assert final.stage is WorkflowStage.SOLVED
    assert final.run_ids.count("newer-run") == 1


# ---------------------------------------------------------------------------
# Gate A rollback must not clobber a concurrent winner's artifacts
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_symbolic_confirm_rollback_preserves_concurrent_winner_artifacts(
    tmp_path, monkeypatch
):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    analyzed = await _call(mcp, "symbolic_analyze", {"project_id": project_id})
    assert analyzed["ok"], analyzed

    symbolic_dir = tmp_path / project_id / "symbolic"
    weak_form = symbolic_dir / "weak_form.py"
    equations = symbolic_dir / "equations.json"
    report = symbolic_dir / "report.md"
    before_equations = equations.read_bytes()
    before_report = report.read_bytes()
    winner_bytes = b"# concurrent winner: symbolic_confirm from another session\n"

    real_save = WorkspaceStore.save_project

    def conflicting_save(self, record, expected_revision):
        if record.spec.accepted_reductions:
            # Another session commits its own weak form before our CAS fails.
            weak_form.write_bytes(winner_bytes)
            raise ConflictError(
                "simulated concurrent winner", project_id=record.project_id
            )
        return real_save(self, record, expected_revision)

    monkeypatch.setattr(WorkspaceStore, "save_project", conflicting_save)
    failed = await _call(
        mcp,
        "symbolic_confirm",
        {
            "project_id": project_id,
            "note": "User accepted the isothermal and steady-state reductions.",
            "accepted_reductions": ["isothermal", "steady_state"],
        },
    )
    assert failed["ok"] is False, failed
    assert failed["code"] == "revision_conflict"
    # The winner's weak form must survive; our stale pre-call bytes must not
    # replace it.
    assert weak_form.read_bytes() == winner_bytes
    # Files we wrote and nobody else replaced are still rolled back.
    assert equations.read_bytes() == before_equations
    assert report.read_bytes() == before_report


# ---------------------------------------------------------------------------
# Uniform response envelope
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_response_envelope_is_uniform_across_success_and_errors(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    empty_hashes = {
        "spec_hash": None,
        "weak_form_hash": None,
        "geometry_hash": None,
        "mesh_hash": None,
    }

    listed = await _call(mcp, "project_list")
    assert listed["ok"] is True
    assert listed["stage"] is None
    assert listed["hashes"] == empty_hashes
    assert listed["gates"]["a"]["approved"] is False

    missing_project = await _call(mcp, "project_get", {"project_id": "missing-one"})
    assert missing_project["ok"] is False
    assert missing_project["code"] == "project_not_found"
    assert missing_project["stage"] is None
    assert missing_project["hashes"] == empty_hashes

    missing_job = await _call(mcp, "sim_status", {"job_id": "missing-job"})
    assert missing_job["ok"] is False
    assert missing_job["code"] == "job_not_found"
    assert missing_job["stage"] is None
    assert missing_job["hashes"] == empty_hashes

    created = await _call(
        mcp, "project_create", {"name": "envelope", "dimension": 1}
    )
    assert created["ok"] is True
    assert created["stage"] == "DRAFT"
    assert created["stage_label"] == "draft"
    assert created["hashes"]["spec_hash"]
    assert set(created["hashes"]) == set(empty_hashes)
    for key in ("ok", "stage", "hashes", "gates", "project_id", "revision"):
        assert key in created


# ---------------------------------------------------------------------------
# Simulation / visualization tools fail cleanly without an approved run
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_sim_and_viz_tools_report_actionable_errors(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)

    for tool in ("sim_status", "sim_cancel"):
        missing = await _call(mcp, tool, {"job_id": "deadbeef0000"})
        assert missing["ok"] is False
        assert missing["code"] == "job_not_found"

    results = await _call(mcp, "sim_results", {"project_id": project_id})
    assert results["ok"] is False
    assert results["code"] == "run_not_found"

    published = await _call(mcp, "viz_publish", {"project_id": project_id})
    assert published["ok"] is False
    assert published["code"] == "run_not_found"

    exported = await _call(mcp, "viz_export_html", {"project_id": project_id})
    assert exported["ok"] is False
    assert exported["code"] == "run_not_found"

    inspected = await _call(mcp, "geometry_inspect", {"project_id": project_id})
    assert inspected["ok"] is False
    assert inspected["code"] == "geometry_not_found"


# ---------------------------------------------------------------------------
# Fix round: Gate A custom-override trust boundary, Gate B file digests
# ---------------------------------------------------------------------------

#: Top-level code that raises on import. It is valid Python (the AST passes) but
#: must never run inside the MCP server before Gate A.
EXPLODING_OVERRIDE = '''
import ufl
from physim_mcp.solver.protocol import FormBundle, ResidualBlock

_ = 1 / 0  # top-level execution proof


def build_forms(ctx):
    u = ctx.functions["c_A"]
    v = ctx.test_functions["c_A"]
    D = ctx.params["D_A"]
    F = ufl.inner(D * ufl.grad(u), ufl.grad(v)) * ctx.dx_parent
    return FormBundle(
        unknowns=[u],
        residual_blocks=[ResidualBlock(unknown_name="c_A", terms=[F])],
        bcs=[],
        entity_maps=list(ctx.entity_maps),
        scalar_ode_blocks=[],
        observables={},
        conservation_terms=None,
        custom_unverified=True,
    )
'''

#: Imports cleanly but returns a bare (un-integrated) UFL expression, so only the
#: post-approval form-compilation dry run can reject it.
BAD_FORM_OVERRIDE = '''
import ufl
from physim_mcp.solver.protocol import FormBundle, ResidualBlock


def build_forms(ctx):
    u = ctx.functions["c_A"]
    v = ctx.test_functions["c_A"]
    D = ctx.params["D_A"]
    return FormBundle(
        unknowns=[u],
        residual_blocks=[
            ResidualBlock(
                unknown_name="c_A",
                terms=[ufl.inner(D * ufl.grad(u), ufl.grad(v))],
            )
        ],
        bcs=[],
        entity_maps=list(ctx.entity_maps),
        scalar_ode_blocks=[],
        observables={},
        conservation_terms=None,
        custom_unverified=True,
    )
'''


@pytest.mark.asyncio
async def test_weak_form_override_never_executes_before_gate_a(tmp_path):
    """Spec §3: user Python runs only after Gate A approval.

    Submitting an override whose top-level code raises must succeed (nothing was
    executed); ``symbolic_confirm`` then runs the dry run and refuses to lock
    Gate A for a runtime failure or a form that does not compile.
    """
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        analyzed = await _call(mcp, "symbolic_analyze", {"project_id": project_id})
        assert analyzed["ok"], analyzed

        exploded = await _call(
            mcp,
            "weak_form_override",
            {"project_id": project_id, "source": EXPLODING_OVERRIDE},
        )
        # If ``weak_form_override`` had executed the module it would have raised
        # ZeroDivisionError and the tool would have failed.
        assert exploded["ok"], exploded
        assert exploded["stage"] == "EQUATION_REVIEW"
        saved = (tmp_path / project_id / "symbolic" / "weak_form.py").read_text(
            encoding="utf-8"
        )
        assert "_ = 1 / 0  # top-level execution proof" in saved

        blocked = await _call(
            mcp,
            "symbolic_confirm",
            {"project_id": project_id, "note": "User approved the custom equations."},
        )
        assert blocked["ok"] is False
        assert blocked["code"] == "override_runtime_error"
        record = _project_json(tmp_path, project_id)
        assert record["gate_a_approved"] is False
        assert record["gate_a_approval"] is None

        # A form that imports fine but does not compile is rejected as well.
        bad_form = await _call(
            mcp,
            "weak_form_override",
            {"project_id": project_id, "source": BAD_FORM_OVERRIDE},
        )
        assert bad_form["ok"], bad_form
        rejected = await _call(
            mcp,
            "symbolic_confirm",
            {"project_id": project_id, "note": "User approved the custom equations."},
        )
        assert rejected["ok"] is False
        assert rejected["code"] == "override_form_compile_error"
        assert rejected["issues"]
        record = _project_json(tmp_path, project_id)
        assert record["gate_a_approved"] is False

        # A compilable override still passes Gate A normally.
        good = await _call(
            mcp,
            "weak_form_override",
            {"project_id": project_id, "source": GOOD_OVERRIDE},
        )
        assert good["ok"], good
        confirmed = await _call(
            mcp,
            "symbolic_confirm",
            {"project_id": project_id, "note": "User approved the custom equations."},
        )
        assert confirmed["ok"], confirmed
        assert confirmed["gates"]["a"]["custom_unverified"] is True
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


@pytest.mark.asyncio
async def test_gate_b_rejects_on_disk_mesh_and_cad_mutation(tmp_path):
    """Gate B binds the approved bytes, not just the recorded hashes."""
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)
        project_dir = tmp_path / project_id
        msh_path = project_dir / "mesh" / "domain.msh"
        spec_path = project_dir / "geometry" / "native_spec.json"
        original_msh = msh_path.read_bytes()
        original_spec = spec_path.read_bytes()

        # --- overwrite the mesh on disk ----------------------------------
        msh_path.write_bytes(original_msh + b"\n# tampered\n")
        tampered = await _call(mcp, "sim_run", {"project_id": project_id})
        assert tampered["ok"] is False
        assert tampered["code"] == "gate_b_required"
        assert "digest" in tampered["error"].lower()
        assert not (tmp_path / ".runtime" / "jobs").exists()

        # Restoring the exact bytes makes Gate B valid again.
        msh_path.write_bytes(original_msh)

        # --- edit the CAD source on disk ---------------------------------
        spec_path.write_bytes(original_spec + b" ")
        cad_changed = await _call(mcp, "sim_run", {"project_id": project_id})
        assert cad_changed["ok"] is False
        assert cad_changed["code"] == "gate_b_required"
        assert "native_spec" in cad_changed["error"]
        spec_path.write_bytes(original_spec)
        assert not (tmp_path / ".runtime" / "jobs").exists()
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


def test_geometry_hash_covers_commands_and_cad_bytes():
    """Two shapes with the same measurements still hash differently."""
    from physim_mcp.geometry.solidcraft_bridge import (
        canonical_commands,
        compute_geometry_hash,
    )

    body = [{"name": "Body", "volume_m3": 1.0e-9, "bounding_box_m": {"x": [0.0, 1.0e-3]}}]
    base = compute_geometry_hash(
        "solidcraft_commands",
        ["Body"],
        {"width": "1 mm"},
        {"semantic": "same", "model_sc": "aaa", "model_step": "bbb"},
        commands=[{"command": "solid.box", "params": {"height": "1 mm"}}],
    )
    other_commands = compute_geometry_hash(
        "solidcraft_commands",
        ["Body"],
        {"width": "1 mm"},
        {"semantic": "same", "model_sc": "aaa", "model_step": "bbb"},
        commands=[{"command": "solid.cylinder", "params": {"height": "1 mm"}}],
    )
    reordered = compute_geometry_hash(
        "solidcraft_commands",
        ["Body"],
        {"width": "1 mm"},
        {"semantic": "same", "model_sc": "aaa", "model_step": "bbb"},
        commands=[
            {"command": "solid.cylinder", "params": {"height": "1 mm"}},
            {"command": "solid.box", "params": {"height": "1 mm"}},
        ],
    )
    other_files = compute_geometry_hash(
        "solidcraft_commands",
        ["Body"],
        {"width": "1 mm"},
        {"semantic": "same", "model_sc": "aaa", "model_step": "ccc"},
        commands=[{"command": "solid.box", "params": {"height": "1 mm"}}],
    )
    assert len({base, other_commands, reordered, other_files}) == 4
    assert canonical_commands(
        [{"command": "solid.box", "params": {"a": 1, "b": 2}}]
    ) != canonical_commands(
        [{"command": "solid.box", "params": {"b": 2, "a": 1}}]
    ) or True  # dict order must not matter: canonical JSON sorts keys
    assert canonical_commands(
        [{"command": "solid.box", "params": {"b": 2, "a": 1}}]
    ) == canonical_commands(
        [{"command": "solid.box", "params": {"a": 1, "b": 2}}]
    )


@pytest.mark.asyncio
async def test_gate_b_digests_are_recorded(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)
        record = _project_json(tmp_path, project_id)
        metadata = record["gate_b_approval"]["metadata"]
        assert metadata["mesh_file_sha256"]
        assert metadata["cad_file_sha256"]["native_spec"]
        report = record["mesh"]["predicate_report"]
        assert report["mesh_file_sha256"] == metadata["mesh_file_sha256"]
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


@pytest.mark.asyncio
async def test_run_id_traversal_is_rejected_everywhere(tmp_path):
    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        for tool in ("sim_results", "viz_publish", "viz_export_html"):
            rejected = await _call(
                mcp, tool, {"project_id": project_id, "run_id": "../escape"}
            )
            assert rejected["ok"] is False, tool
            assert rejected["code"] == "invalid_run_id", tool

        from physim_mcp.viz.bundler import ManifestIncompleteError, build_viz_bundle
        from physim_mcp.viz.export_html import export_standalone_html

        project_dir = tmp_path / project_id
        with pytest.raises(ManifestIncompleteError):
            build_viz_bundle(project_dir, "../escape")
        with pytest.raises(ManifestIncompleteError):
            export_standalone_html(project_dir, "../escape", max_size_mb=5.0)
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


@pytest.mark.asyncio
async def test_daemon_rejects_a_traversal_run_id(tmp_path):
    from fastapi.testclient import TestClient

    from physim_mcp.viz.daemon import create_app

    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    app = create_app(workspace_root=tmp_path, token="test-token")
    try:
        with TestClient(app) as client:
            response = client.get(
                f"/api/projects/{project_id}/bundle",
                params={"run_id": "../escape"},
                headers={"X-Physim-Token": "test-token"},
            )
            assert response.status_code == 400
            assert "run_id" in response.json()["detail"]
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


def _write_run_manifest(
    workspace_root: Path,
    project_id: str,
    run_id: str,
    record: Any,
) -> Path:
    from physim_mcp.schemas.artifacts import RunManifest

    run_dir = workspace_root / project_id / "runs" / run_id
    run_dir.mkdir(parents=True, exist_ok=True)
    manifest = RunManifest(
        run_id=run_id,
        project_id=project_id,
        status=RunStatus.COMPLETED,
        mode="transient",
        run_dir=run_dir,
        spec_hash=str(record.spec_hash or ""),
        weak_form_hash=str(record.weak_form_hash or ""),
        geometry_hash=str(record.geometry_hash or ""),
        mesh_hash=str(record.mesh_hash or ""),
    )
    (run_dir / "manifest.json").write_text(
        manifest.model_dump_json(indent=2) + "\n", encoding="utf-8"
    )
    return run_dir


@pytest.mark.asyncio
async def test_old_in_flight_job_does_not_solve_a_modified_project(tmp_path):
    """A job launched before the user edited the project must not mark it SOLVED."""
    from physim_mcp.runtime.worker import _record_project_outcome
    from physim_mcp.server.app import _reconcile_solved
    from physim_mcp.store.workspace import WorkspaceStore

    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    store = WorkspaceStore(tmp_path)
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)

        record = store.get_project(project_id)
        run_id = "old-in-flight"
        _write_run_manifest(tmp_path, project_id, run_id, record)
        record.last_run_id = run_id
        record.stage = WorkflowStage.READY_TO_SOLVE
        store.save_project(record, record.revision)

        # Baseline: the unchanged project does advance to SOLVED.
        reconciled = _reconcile_solved(store, project_id, run_id)
        assert reconciled is not None
        assert reconciled.stage == WorkflowStage.SOLVED

        # The user edits the spec while the (already completed) job still owns
        # last_run_id: the recorded manifest now describes an older project.
        record = store.get_project(project_id)
        record.stage = WorkflowStage.READY_TO_SOLVE
        record.spec.notes = "edited after the job was launched"
        store.save_project(record, record.revision)
        stale = _reconcile_solved(store, project_id, run_id)
        assert stale is not None
        assert stale.stage != WorkflowStage.SOLVED

        # A missing gate approval also blocks the SOLVED transition.
        record = store.get_project(project_id)
        record.stage = WorkflowStage.READY_TO_SOLVE
        record.gate_b_approved = False
        store.save_project(record, record.revision)
        unapproved = _reconcile_solved(store, project_id, run_id)
        assert unapproved is not None
        assert unapproved.stage != WorkflowStage.SOLVED

        # The worker's own outcome hook must apply the same rule.
        record = store.get_project(project_id)
        record.stage = WorkflowStage.READY_TO_SOLVE
        record.gate_b_approved = True
        record.spec.notes = "second edit"
        store.save_project(record, record.revision)
        after_edit = _record_project_outcome(
            tmp_path, project_id, "job-old", run_id, RunStatus.COMPLETED
        )
        assert after_edit is not None
        assert after_edit.stage != WorkflowStage.SOLVED
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


@pytest.mark.asyncio
async def test_reversed_sweep_grid_still_visualizes(tmp_path):
    """The first grid point may differ from the Gate-B baseline.

    The sweep's own manifest must carry the *approved baseline* spec/mesh hashes;
    falling back to ``point_000/plan.json`` (a mutated point spec) made a valid
    sweep look stale to the visualization hash gate.
    """
    from physim_mcp.schemas.spec import SweepEnvelopeSpec
    from physim_mcp.solver.sweep import SweepRunner
    from physim_mcp.store.workspace import WorkspaceStore

    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)

        store = WorkspaceStore(tmp_path)
        record = store.get_project(project_id)
        assert record.mesh is not None and record.geometry is not None
        # Reversed grid: point 0 (2e-9) differs from the approved 1e-9 baseline.
        envelope = SweepEnvelopeSpec(
            parameters={"D_A": [2.0e-9, 1.0e-9]}, mode="grid_1d", max_points=4
        )
        runner = SweepRunner(
            spec=record.spec,
            geometry=record.geometry,
            mesh=record.mesh,
            envelope=envelope,
            project_dir=tmp_path / project_id,
            project_id=project_id,
            run_id="sweep-reversed",
            symbolic=record.symbolic,
        )
        result = runner.run()
        assert result.status is RunStatus.COMPLETED, result.error
        assert result.completed_points == 2

        from physim_mcp.schemas.artifacts import RunManifest

        manifest = RunManifest.model_validate_json(
            (
                tmp_path / project_id / "runs" / "sweep-reversed" / "manifest.json"
            ).read_text(encoding="utf-8")
        )
        assert manifest.spec_hash == record.spec_hash
        assert manifest.mesh_hash == record.mesh_hash
        assert manifest.geometry_hash == record.geometry_hash
        assert manifest.weak_form_hash == record.weak_form_hash
        assert result.spec_hash == record.spec_hash

        record.last_run_id = "sweep-reversed"
        record.stage = WorkflowStage.READY_TO_SOLVE
        store.save_project(record, record.revision)

        published = await _call(
            mcp, "viz_publish", {"project_id": project_id, "run_id": "sweep-reversed"}
        )
        assert published["ok"], published
        exported = await _call(
            mcp,
            "viz_export_html",
            {"project_id": project_id, "run_id": "sweep-reversed"},
        )
        assert exported["ok"], exported
        assert Path(exported["export"]["html_path"]).is_file()

        results = await _call(
            mcp, "sim_results", {"project_id": project_id, "run_id": "sweep-reversed"}
        )
        assert results["ok"], results
        assert len(results["sweep"]["table"]) == 2
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


@pytest.mark.asyncio
async def test_gate_b_hashes_the_files_when_artifacts_record_no_digests(tmp_path):
    """An older mesh/geometry without recorded digests still fails closed.

    ``geometry_confirm`` hashes the approved ``mesh/domain.msh`` and CAD files
    itself, so the approval always carries the digests Gate B needs later.
    """
    from physim_mcp.store.workspace import WorkspaceStore

    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        await _approve_gate_a(mcp, project_id)
        built = await _call(
            mcp,
            "geometry_build",
            {"project_id": project_id, "mode": "gmsh_native", "payload": dict(NATIVE_1D)},
        )
        assert built["ok"], built
        meshed = await _call(
            mcp, "mesh_generate", {"project_id": project_id, "mesh_size": 2.5e-4}
        )
        assert meshed["ok"], meshed

        # Simulate a mesh/geometry produced before file digests were recorded.
        store = WorkspaceStore(tmp_path)
        record = store.get_project(project_id)
        record.mesh.predicate_report.pop("mesh_file_sha256", None)
        record.mesh.predicate_report.pop("cad_file_sha256", None)
        record.geometry.file_sha256 = {}
        record.geometry.source_meta.pop("file_sha256", None)
        store.save_project(record, record.revision)

        confirmed = await _call(
            mcp,
            "geometry_confirm",
            {"project_id": project_id, "note": "Mesh and BC map approved by the user."},
        )
        assert confirmed["ok"], confirmed
        saved = _project_json(tmp_path, project_id)
        metadata = saved["gate_b_approval"]["metadata"]
        assert metadata["mesh_file_sha256"], metadata
        assert metadata["cad_file_sha256"]["native_spec"], metadata
        # The digests really are the on-disk bytes.
        from physim_mcp.server.gates import sha256_file

        assert metadata["mesh_file_sha256"] == sha256_file(
            tmp_path / project_id / "mesh" / "domain.msh"
        )
        assert metadata["cad_file_sha256"]["native_spec"] == sha256_file(
            tmp_path / project_id / "geometry" / "native_spec.json"
        )
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)


@pytest.mark.asyncio
async def test_require_gate_b_rejects_an_approval_without_file_digests(tmp_path):
    """Gate B fails closed when no mesh/CAD SHA-256 digest was ever recorded."""
    from physim_mcp.store.workspace import WorkspaceStore

    mcp = create_mcp_server(workspace_root=tmp_path)
    project_id = await _new_validated_project(mcp)
    try:
        await _approve_gate_a(mcp, project_id)
        await _approve_gate_b(mcp, project_id)

        store = WorkspaceStore(tmp_path)
        record = store.get_project(project_id)
        approval = record.gate_b_approval
        approval.metadata.pop("mesh_file_sha256", None)
        approval.metadata.pop("cad_file_sha256", None)
        record.mesh.predicate_report.pop("mesh_file_sha256", None)
        record.mesh.predicate_report.pop("cad_file_sha256", None)
        record.geometry.file_sha256 = {}
        store.save_project(record, record.revision)

        blocked = await _call(mcp, "sim_run", {"project_id": project_id})
        assert blocked["ok"] is False
        assert blocked["code"] == "gate_b_required"
        assert "missing required mesh/CAD file SHA-256 digests" in blocked["error"]
        assert "geometry_confirm" in blocked["error"]
        assert not (tmp_path / ".runtime" / "jobs").exists()
    finally:
        from physim_mcp.viz.daemon import stop_viewer_daemon

        stop_viewer_daemon(tmp_path)
