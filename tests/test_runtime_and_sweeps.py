"""Task 8 acceptance tests: detached job runtime, PID supervisor and sweeps.

The suite exercises the *real* process boundary the MCP server will use:

* a detached worker process is spawned with ``start_new_session=True`` and its
  liveness is decided from ``/proc/<pid>/stat`` (state + ``start_ticks``) and
  ``/proc/<pid>/cmdline``, so a recycled PID can never be mistaken for the
  original worker;
* a ``SIGKILL``ed worker is reconciled to ``FAILED`` with the run-log tail;
* ``cancel_job`` terminates the process group and records ``CANCELLED``;
* a 4-point material/operating LHS sweep runs through the detached worker,
  updates the project stage to ``SOLVED`` only because it completed, publishes
  sensitivity rankings plus the Pareto frontier, and proves that the worker
  never imported ``fastmcp`` or ``physim_mcp.server``;
* a parametric geometry sweep aborts loudly with a ``PARTIAL`` manifest when a
  regenerated mesh loses its interior interface, and a frozen ``.step`` import
  is rejected before any work starts.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

from physim_mcp.geometry.gmsh_native import build_native_geometry
from physim_mcp.geometry.service import geometry_build
from physim_mcp.mesh.mesher import generate_mesh
from physim_mcp.runtime.supervisor import (
    ProcessRecord,
    is_process_alive,
    read_process_stat,
    spawn_detached,
)
from physim_mcp.runtime.worker import (
    _record_project_outcome,
    cancel_job,
    get_job_status,
    submit_sim_job,
)
from physim_mcp.schemas.artifacts import (
    GeometryArtifact,
    MeshArtifact,
    RunManifest,
    RunPlan,
    RunStatus,
    SimulationResult,
    WorkflowStage,
)
from physim_mcp.schemas.spec import (
    BCSpec,
    BoundarySpec,
    BulkFieldSpec,
    CharacteristicScales,
    InterfaceSideSpec,
    ParameterDecl,
    ProjectSpec,
    RateLawSpec,
    SubdomainSpec,
    SurfaceFieldSpec,
    SweepEnvelopeSpec,
    ThermalSpec,
)
from physim_mcp.solver.fenicsx_sensor import FenicsxMixedDomainSensorAdapter
from physim_mcp.solver.sweep import (
    SweepAbortedError,
    SweepEligibilityError,
    SweepRunner,
)
from physim_mcp.store.workspace import WorkspaceStore, write_json_atomic

TERMINAL = {"COMPLETED", "PARTIAL", "FAILED", "CANCELLED"}
L_X = 1.0e-3
MESH_SIZE = 5.0e-5


# ---------------------------------------------------------------------------
# Helpers / fixtures
# ---------------------------------------------------------------------------
def _wait_for(predicate, *, timeout: float = 180.0, interval: float = 0.1):
    """Poll ``predicate`` until it is truthy (returns the value) or time out."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        value = predicate()
        if value:
            return value
        time.sleep(interval)
    raise AssertionError(f"condition not met within {timeout:.0f}s")


def _wait_for_job(workspace_root: Path, job_id: str, *, timeout: float = 180.0) -> dict:
    def terminal() -> dict | None:
        status = get_job_status(workspace_root, job_id)
        return status if status["status"] in TERMINAL else None

    return _wait_for(terminal, timeout=timeout)


def _plane(name: str, axis: str, position: str) -> BoundarySpec:
    return BoundarySpec(
        name=name,
        predicate={"type": "plane", "axis": axis, "position": position, "tol": 1e-12},
    )


def _sensor_spec() -> ProjectSpec:
    """1D sensor slab with a 0D-point Langmuir coverage species at x = L.

    No bulk observable is declared on purpose: the scalar coverage trace then
    supplies the canonical ``S_inf`` / ``t_90`` sensor KPIs the sweep needs.
    """
    return ProjectSpec(
        name="sensor-sweep",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="k_ads", value=1.0e-4, unit="m^3/(mol*s)"),
            ParameterDecl(name="k_des", value=1.0e-3, unit="1/s"),
            ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
            ParameterDecl(name="c_bulk", value=1.0, unit="mol/m^3"),
        ],
        subdomains=[SubdomainSpec(name="Slab", physical_tag=1)],
        boundaries=[_plane("Left", "x", "min"), _plane("Right", "x", "max")],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value="c_bulk",
                element_degree=1,
            )
        ],
        surface_fields=[
            SurfaceFieldSpec(
                name="theta",
                interface="Right",
                representation="coverage",
                gamma_max=ParameterDecl(name="Gamma_max", value=1.0e-9, unit="mol/m^2"),
                surface_diffusivity=0.0,
                initial_value=0.0,
                element_degree=1,
            )
        ],
        rate_laws=[
            RateLawSpec(
                kind="boundary_flux",
                target_field="c_A",
                domain_or_interface="Right",
                side="plus",
                expr="k_ads * c_A * (1 - theta) - k_des * theta",
                unit="mol/(m^2*s)",
            )
        ],
        t_end=1.0e-2,
        dt=1.0e-3,
    )


def _sensor_geometry() -> dict:
    return {
        "dimension": 1,
        "coordinate_system": "cartesian",
        "cross_section_area_m2": 1.0e-6,
        "regions": [{"name": "Slab", "x0": 0.0, "x1": L_X}],
    }


def _material_envelope() -> SweepEnvelopeSpec:
    """4-point Latin Hypercube over two physics parameters (approved values)."""
    return SweepEnvelopeSpec(
        bounds={
            "k_ads": (5.0e-5, 5.0e-4),
            "D_A": (5.0e-10, 2.0e-9),
        },
        mode="lhs",
        samples=4,
        seed=11,
        max_points=8,
        kpis=["S_inf", "t_90"],
        pareto_objectives=["max:S_inf", "min:t_90"],
    )


@pytest.fixture(scope="module")
def sensor_workspace(tmp_path_factory):
    """A real project workspace with a meshed 1D sensor and a persisted project."""
    root = tmp_path_factory.mktemp("task8-sensor")
    project_dir = root / "project"
    spec = _sensor_spec()
    geom = build_native_geometry(_sensor_geometry(), project_dir / "geometry")
    mesh = generate_mesh(project_dir, spec, geom, mesh_size=MESH_SIZE)
    workspace_root = root / "workspace"
    store = WorkspaceStore(workspace_root)
    record = store.create_project("sensor sweep", project_id="sensor-sweep", spec=spec)
    # A run is only launched after Gate A + Gate B, so record both approvals: a
    # completed job never advances an unapproved project to SOLVED.
    from physim_mcp.schemas.artifacts import GateApproval

    record.geometry_hash = geom.geometry_hash
    record.mesh_hash = mesh.mesh_hash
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
    return SimpleNamespace(
        root=root,
        project_dir=project_dir,
        workspace_root=workspace_root,
        spec=spec,
        geom=geom,
        mesh=mesh,
        store=store,
    )


# ---------------------------------------------------------------------------
# 1. Supervisor: PID-reuse guard, SIGKILL reconciliation, cancellation
# ---------------------------------------------------------------------------
def test_detached_worker_sigkill_pid_reuse_and_cancel(sensor_workspace, tmp_path):
    project_dir = sensor_workspace.project_dir
    workspace_root = sensor_workspace.workspace_root

    # -- 1. PID reuse guard: our own live PID, wrong start_ticks / cmdline ----
    fake = ProcessRecord(
        pid=os.getpid(),
        pgid=os.getpgrp(),
        start_ticks=1,
        cmdline=["not-this-process"],
    )
    assert is_process_alive(fake) is False

    # The same PID with the recorded start_ticks and cmdline *is* alive.
    assert is_process_alive(ProcessRecord.from_pid(os.getpid())) is True

    # Fail-closed identity: the real start_ticks but a mismatched cmdline, a
    # missing start_ticks, and an empty cmdline are all NOT our process.
    stat = read_process_stat(os.getpid())
    assert stat is not None
    real_start_ticks = stat[1]
    assert (
        is_process_alive(
            ProcessRecord(
                pid=os.getpid(),
                pgid=os.getpgrp(),
                start_ticks=real_start_ticks,
                cmdline=["definitely-not-this-process"],
            )
        )
        is False
    )
    assert (
        is_process_alive(
            ProcessRecord(
                pid=os.getpid(),
                pgid=os.getpgrp(),
                start_ticks=0,
                cmdline=["python"],
            )
        )
        is False
    )
    assert (
        is_process_alive(
            ProcessRecord(
                pid=os.getpid(),
                pgid=os.getpgrp(),
                start_ticks=real_start_ticks,
                cmdline=[],
            )
        )
        is False
    )

    # -- 2. SIGKILLed detached process reconciles to FAILED with log tail ----
    log_path = project_dir / "runs" / "crashed-run" / "log.txt"
    log_path.parent.mkdir(parents=True, exist_ok=True)
    log_path.write_text("worker boot\nworker-crash-marker\n", encoding="utf-8")
    rec = spawn_detached(["sleep", "30"], log_path, project_dir)
    try:
        assert is_process_alive(rec) is True
        os.kill(rec.pid, signal.SIGKILL)
        _wait_for(lambda: not is_process_alive(rec), timeout=10.0)

        job_id = "crashed-job"
        run_id = "crashed-run"
        job_path = workspace_root / ".runtime" / "jobs" / f"{job_id}.json"
        write_json_atomic(
            job_path,
            {
                "schema_version": 1,
                "job_id": job_id,
                "project_id": "sensor-sweep",
                "run_id": run_id,
                "kind": "sweep",
                "status": RunStatus.RUNNING.value,
                "created_at": "2026-12-06T00:00:00+00:00",
                "updated_at": "2026-12-06T00:00:00+00:00",
                "workspace_root": str(workspace_root),
                "project_dir": str(project_dir),
                "run_dir": str(project_dir / "runs" / run_id),
                "log_path": str(log_path),
                "process": rec.as_dict(),
                "progress": 0.1,
                "completed_points": 1,
                "total_points": 4,
            },
        )

        reconciled = get_job_status(workspace_root, job_id)
        assert reconciled["status"] == RunStatus.FAILED.value
        assert "worker-crash-marker" in (reconciled["log_tail"] or "")
        assert "exited" in (reconciled["error"] or "").lower()
        # The on-disk record is persisted, not just returned.
        on_disk = json.loads(job_path.read_text(encoding="utf-8"))
        assert on_disk["status"] == RunStatus.FAILED.value
        # A FAILED job never advances the project stage.
        assert WorkspaceStore(workspace_root).get_project("sensor-sweep").stage != WorkflowStage.SOLVED
    finally:
        if is_process_alive(rec):
            os.kill(rec.pid, signal.SIGKILL)
            _wait_for(lambda: not is_process_alive(rec), timeout=10.0)

    # -- 3. cancel_job terminates the process group, state becomes CANCELLED --
    job = submit_sim_job(
        "sensor-sweep",
        spec=sensor_workspace.spec,
        mesh=sensor_workspace.mesh,
        sweep=_material_envelope(),
        workspace_root=workspace_root,
    )
    try:
        assert job["status"] == RunStatus.RUNNING.value
        cancelled = cancel_job(workspace_root, job["job_id"])
        assert cancelled["status"] == RunStatus.CANCELLED.value
        worker_rec = ProcessRecord.from_dict(cancelled["process"])
        assert worker_rec.pid > 0
        assert is_process_alive(worker_rec) is False
        assert get_job_status(workspace_root, job["job_id"])["status"] == RunStatus.CANCELLED.value

        run_dir = Path(job["run_dir"])
        manifest_path = run_dir / "manifest.json"
        assert manifest_path.is_file(), "cancellation must always persist a manifest"
        manifest = RunManifest.model_validate_json(
            manifest_path.read_text(encoding="utf-8")
        )
        assert manifest.status == RunStatus.CANCELLED
    finally:
        if is_process_alive(ProcessRecord.from_dict(job["process"])):
            os.killpg(job["process"]["pgid"], signal.SIGKILL)


# ---------------------------------------------------------------------------
# 2. Material LHS sweep through the detached worker
# ---------------------------------------------------------------------------
def test_material_sweep_pareto_and_worker_does_not_import_server(sensor_workspace):
    workspace_root = sensor_workspace.workspace_root
    spec = sensor_workspace.spec
    mesh = sensor_workspace.mesh
    envelope = _material_envelope()

    job = submit_sim_job(
        "sensor-sweep",
        spec=spec,
        mesh=mesh,
        sweep=envelope,
        workspace_root=workspace_root,
    )
    try:
        status = _wait_for_job(workspace_root, job["job_id"], timeout=240.0)
        assert status["status"] == RunStatus.COMPLETED.value, status.get("error")
        assert status["completed_points"] == 4
        assert status["total_points"] == 4

        run_dir = Path(status["run_dir"])
        manifest = RunManifest.model_validate_json(
            (run_dir / "manifest.json").read_text(encoding="utf-8")
        )
        assert manifest.status == RunStatus.COMPLETED
        assert manifest.completed_points == 4
        assert manifest.total_points == 4
        assert manifest.progress == pytest.approx(1.0)

        metrics = json.loads((run_dir / "metrics.json").read_text(encoding="utf-8"))
        assert metrics["status"] == RunStatus.COMPLETED.value
        assert len(metrics["sweep_table"]) == 4
        assert all(row["status"] == RunStatus.COMPLETED.value for row in metrics["sweep_table"])

        # Material sweep reuses ONE compiled form bundle across all 4 points and
        # applies each point through live fem.Constant updates.
        sweep_diagnostics = metrics["diagnostics"]["sweep"]
        assert sweep_diagnostics["compiled_form_session"] is True
        assert sweep_diagnostics["form_build_count"] == 1
        assert sweep_diagnostics["reused_compiled_forms"] is True
        # Constant updates really changed the physics at each reused point.
        assert len(
            {round(row["kpis"]["S_inf"], 9) for row in metrics["sweep_table"]}
        ) > 1

        # Every reused point still wrote its own metrics/manifest/fields there.
        point_dirs = sorted((run_dir / "points").glob("point_*"))
        assert len(point_dirs) == 4
        for point_dir in point_dirs:
            assert (point_dir / "manifest.json").is_file()
            assert (point_dir / "metrics.json").is_file()
            assert (point_dir / "fields").is_dir()

        # Sensitivity rankings: finite-difference / regression structure, ranked.
        assert set(metrics["sensitivities"]) >= {"S_inf", "t_90"}
        for kpi, per_parameter in metrics["sensitivities"].items():
            assert set(per_parameter) == {"D_A", "k_ads"}
            for entry in per_parameter.values():
                assert "derivative" in entry
                assert entry["method"] in {
                    "finite_difference",
                    "linear_regression",
                    "univariate_linear_regression",
                }
        ranking = metrics["sensitivity_ranking"]["S_inf"]
        assert ranking[0]["parameter"] == "k_ads"
        assert [item["rank"] for item in ranking] == [1, 2]
        # k_ads is the adsorption affinity, so S_inf rises with it.
        assert metrics["sensitivities"]["S_inf"]["k_ads"]["derivative"] > 0.0

        frontier = metrics["pareto_frontier"]
        assert frontier, "a completed sweep must publish a Pareto frontier"
        assert frontier[0]["index"] == max(
            metrics["sweep_table"], key=lambda row: row["kpis"]["S_inf"]
        )["index"]
        assert frontier[0]["kpis"]["S_inf"] == pytest.approx(
            max(row["kpis"]["S_inf"] for row in metrics["sweep_table"])
        )

        # A fresh store instance sees the completed run through project.json.
        fresh_store = WorkspaceStore(workspace_root)
        project = fresh_store.get_project("sensor-sweep")
        assert project.stage == WorkflowStage.SOLVED
        assert project.last_run_id == status["run_id"]
        assert status["run_id"] in project.run_ids
        assert job["job_id"] not in project.active_jobs

        # Worker import isolation: the *worker process* reports its own modules.
        audit = status["module_audit"]
        assert audit["fastmcp"] is False
        assert audit["physim_mcp.server"] is False
        assert manifest.diagnostics["module_audit"] == audit

        # -- single-run path through the same worker ------------------------
        # The spec carries an approved sweep envelope on purpose: an explicit
        # RunPlan must still submit a single "run", never a sweep.
        envelope_spec = spec.model_copy(update={"sweep_envelope": envelope})
        adapter = FenicsxMixedDomainSensorAdapter()
        single_run_dir = sensor_workspace.project_dir / "runs" / "single-run"
        plan = adapter.prepare_run(envelope_spec, mesh, None, single_run_dir)
        with pytest.raises(ValueError, match="both 'plan' and 'sweep'"):
            submit_sim_job(
                "sensor-sweep",
                spec=envelope_spec,
                plan=plan,
                sweep=envelope,
                workspace_root=workspace_root,
            )
        single_job = submit_sim_job(
            "sensor-sweep",
            spec=envelope_spec,
            plan=plan,
            workspace_root=workspace_root,
        )
        assert single_job["kind"] == "run"
        assert single_job["sweep"] is None
        single = _wait_for_job(workspace_root, single_job["job_id"], timeout=180.0)
        assert single["status"] == RunStatus.COMPLETED.value, single.get("error")
        assert single["completed_points"] == 1
        single_manifest = RunManifest.model_validate_json(
            (Path(single["run_dir"]) / "manifest.json").read_text(encoding="utf-8")
        )
        assert single_manifest.status == RunStatus.COMPLETED
        assert single_manifest.mode == plan.mode != "sweep"
        assert "S_inf" in single_manifest.kpis
    finally:
        for record in (job["process"],):
            rec = ProcessRecord.from_dict(record)
            if is_process_alive(rec):
                os.killpg(rec.pgid, signal.SIGKILL)


# ---------------------------------------------------------------------------
# 3. Parametric geometry sweep: abort on topology break / .step ineligibility
# ---------------------------------------------------------------------------
def _breakable_geometry() -> dict:
    """Two 1D regions separated by a ``gap`` dimension (0 keeps them bonded)."""
    return {
        "dimension": 1,
        "coordinate_system": "cartesian",
        "cross_section_area_m2": 1.0e-6,
        "dimensions": {"L": L_X, "gap": 0.0, "h": 5.0e-5},
        "regions": [
            {"name": "Slab", "x0": 0.0, "x1": "L"},
            {"name": "Film", "x0": "L + gap", "x1": "L + gap + h"},
        ],
    }


def _breakable_spec() -> ProjectSpec:
    return ProjectSpec(
        name="breakable-geometry",
        domain="sensor_rd",
        dimension=1,
        coordinate_system="planar",
        characteristic_scales=CharacteristicScales(area=1.0e-6),
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_left", value=2.0, unit="mol/m^3"),
        ],
        subdomains=[
            SubdomainSpec(name="Slab", physical_tag=1),
            SubdomainSpec(name="Film", physical_tag=2),
        ],
        boundaries=[_plane("Left", "x", "min"), _plane("Right", "x", "max")],
        interfaces=[
            InterfaceSideSpec(
                name="BondedInterface",
                plus_domain="Film",
                minus_domain="Slab",
            )
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Slab"],
                diffusivity="D_A",
                initial_value=0.0,
                element_degree=1,
            )
        ],
        bcs=[BCSpec(field="c_A", boundary="Left", kind="dirichlet", expr="c_left")],
        is_steady=True,
        default_zero_flux=True,
    )


def test_geometric_sweep_aborts_on_topology_break(tmp_path):
    spec = _breakable_spec()
    geom = build_native_geometry(_breakable_geometry(), tmp_path / "project" / "geometry")
    baseline = generate_mesh(tmp_path / "project", spec, geom, mesh_size=MESH_SIZE)
    assert set(baseline.interface_tags) == {"BondedInterface"}

    envelope = SweepEnvelopeSpec(
        parameters={"gap": [0.0, 3.0e-4], "h": [5.0e-5, 6.0e-5]},
        mode="grid_2d",
        geometry_parametric=True,
        max_points=8,
        kpis=["S_inf"],
        pareto_objectives=["max:S_inf"],
    )
    spec_with_envelope = spec.model_copy(update={"sweep_envelope": envelope})
    runner = SweepRunner(
        spec=spec_with_envelope,
        geometry=geom,
        mesh=baseline,
        envelope=envelope,
        project_dir=tmp_path / "project",
        run_id="geo-abort",
    )

    with pytest.raises(SweepAbortedError) as excinfo:
        runner.run()
    error = excinfo.value
    assert error.status in {RunStatus.PARTIAL, RunStatus.FAILED}
    assert error.status != RunStatus.COMPLETED

    manifest = RunManifest.model_validate_json(
        (tmp_path / "project" / "runs" / "geo-abort" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert manifest.status in {RunStatus.PARTIAL, RunStatus.FAILED}
    assert manifest.completed_points == 2
    assert manifest.total_points == 4
    assert manifest.diagnostics["sweep"]["abort_reason"] == "topology_or_predicate_error"
    message = (manifest.error or "").lower()
    assert "interface" in message
    assert "detached" in message or "0 interior facets" in message

    # The failed point is recorded, and nothing is published as COMPLETED.
    points = manifest.diagnostics["points"]
    failed = [point for point in points if point["status"] == RunStatus.FAILED.value]
    assert [point["index"] for point in failed] == [2]
    metrics = json.loads(
        (tmp_path / "project" / "runs" / "geo-abort" / "metrics.json").read_text(
            encoding="utf-8"
        )
    )
    assert metrics["status"] == RunStatus.PARTIAL.value
    assert len(metrics["sweep_table"]) == 3  # two completed + the failed point

    # A genuine frozen STEP import has no editable parameter set at all; the
    # capability check must still produce the actionable parametric-timeline
    # guidance instead of an "unknown parameter" error.
    step_geometry = GeometryArtifact(
        geometry_hash="frozen-step",
        mode="external_import",
        source_kind="step",
        body_names=["SensingFilm", "Substrate"],
        sweep_eligibility={
            "geometry_parametric": False,
            "material_operating": True,
            "reason": (
                "STEP import has no parametric timeline: the file is a frozen "
                "boundary representation"
            ),
            "parameters": [],  # discovered_parameters is empty
            "supported_sweeps": ["material", "operating"],
        },
        parameters={},
    )
    step_envelope = SweepEnvelopeSpec(
        parameters={"Film.x1": [1.0e-3, 1.2e-3]},
        mode="grid_1d",
        geometry_parametric=True,
    )
    with pytest.raises(SweepEligibilityError) as step_error:
        SweepRunner(
            spec=spec.model_copy(update={"sweep_envelope": step_envelope}),
            geometry=step_geometry,
            mesh=baseline,
            envelope=step_envelope,
            project_dir=tmp_path / "project",
        )
    text = str(step_error.value).lower()
    assert ".step" in text
    assert "parametric timeline" in text
    assert "material" in text  # actionable: material/operating sweeps are eligible


# ---------------------------------------------------------------------------
# 4. SolidCraft .sc geometry sweep: parametric timeline rebuild + remesh
# ---------------------------------------------------------------------------
_SOLIDCRAFT_PAYLOAD = {
    "parameters": {"film_h": "1 mm", "width": "10 mm"},
    "commands": [
        {
            "command": "solid.box",
            "params": {
                "body_name": "Substrate",
                "corner": [0, 0, 0],
                "length": "width",
                "width": "width",
                "height": "2 mm",
            },
        },
        {
            "command": "solid.box",
            "params": {
                "body_name": "SensingFilm",
                "corner": [0, 0, "2 mm"],
                "length": "width",
                "width": "width",
                "height": "film_h",
            },
        },
    ],
}


def _solidcraft_spec() -> ProjectSpec:
    def plane(name: str, axis: str, position: str) -> BoundarySpec:
        return BoundarySpec(
            name=name,
            predicate={"type": "plane", "axis": axis, "position": position, "tol": 1e-6},
        )

    return ProjectSpec(
        name="solidcraft-sweep",
        domain="sensor_rd",
        dimension=3,
        coordinate_system="cartesian",
        parameters=[
            ParameterDecl(name="D_A", value=1.0e-9, unit="m^2/s"),
            ParameterDecl(name="c_left", value=2.0, unit="mol/m^3"),
        ],
        subdomains=[
            SubdomainSpec(
                name="Substrate", predicate={"type": "volume_by_name", "name": "Substrate"}
            ),
            SubdomainSpec(
                name="SensingFilm",
                predicate={"type": "volume_by_name", "name": "SensingFilm"},
            ),
        ],
        boundaries=[
            plane("Xmin", "x", "min"),
            plane("Xmax", "x", "max"),
            plane("Ymin", "y", "min"),
            plane("Ymax", "y", "max"),
            plane("Zmin", "z", "min"),
            plane("Zmax", "z", "max"),
        ],
        interfaces=[
            InterfaceSideSpec(
                name="Bond", plus_domain="SensingFilm", minus_domain="Substrate"
            )
        ],
        bulk_fields=[
            BulkFieldSpec(
                name="c_A",
                domains=["Substrate"],
                diffusivity="D_A",
                initial_value=0.0,
                element_degree=1,
            )
        ],
        bcs=[BCSpec(field="c_A", boundary="Xmin", kind="dirichlet", expr="c_left")],
        is_steady=True,
    )


def test_solidcraft_geometry_sweep_rebuilds_parametric_timeline(tmp_path):
    project_dir = tmp_path / "project"
    geometry = asyncio.run(
        geometry_build(project_dir, "solidcraft_commands", _SOLIDCRAFT_PAYLOAD, spec=None)
    )
    assert geometry.sweep_eligibility["geometry_parametric"] is True
    assert geometry.parameters["film_h"] == "1 mm"

    spec = _solidcraft_spec()
    baseline = generate_mesh(project_dir, spec, geometry, mesh_size=3e-3)
    assert set(baseline.interface_tags) == {"Bond"}

    # Envelope values for a .sc sweep are in the design's CAD unit (millimetres);
    # update_parameters_and_export re-opens the editable timeline for each point.
    envelope = SweepEnvelopeSpec(
        parameters={"film_h": [1.0, 2.0]},
        mode="grid_1d",
        geometry_parametric=True,
        max_points=4,
        kpis=["S_inf"],
    )
    runner_spec = spec.model_copy(update={"sweep_envelope": envelope})
    runner = SweepRunner(
        spec=runner_spec,
        geometry=geometry,
        mesh=baseline,
        envelope=envelope,
        project_dir=project_dir,
        run_id="sc-sweep",
    )
    result = runner.run()
    assert result.status == RunStatus.COMPLETED, result.error
    assert result.completed_points == 2

    manifest = RunManifest.model_validate_json(
        (project_dir / "runs" / "sc-sweep" / "manifest.json").read_text(encoding="utf-8")
    )
    assert manifest.status == RunStatus.COMPLETED
    # The top-level sweep record carries the *approved baseline* identity, not
    # the rebuilt point_000 geometry/mesh: that is what the visualization hash
    # gate compares with project.json.
    from physim_mcp.schemas.expr import hash_canonical

    assert manifest.spec_hash == hash_canonical(runner_spec)
    assert manifest.mesh_hash == baseline.mesh_hash
    assert manifest.geometry_hash == geometry.geometry_hash
    assert result.spec_hash == hash_canonical(runner_spec)
    checks = manifest.diagnostics["sweep"]["topology_checks"]
    assert [check["ok"] for check in checks] == [True, True]
    assert all(check["interface_tags"] == ["Bond"] for check in checks)

    point_manifests = [
        RunManifest.model_validate_json(
            (
                project_dir
                / "runs"
                / "sc-sweep"
                / "points"
                / f"point_{index:03d}"
                / "manifest.json"
            ).read_text(encoding="utf-8")
        )
        for index in (0, 1)
    ]
    assert all(point.status == RunStatus.COMPLETED for point in point_manifests)
    # Different film thickness => different STEP export => different mesh hash.
    assert point_manifests[0].mesh_hash != point_manifests[1].mesh_hash
    assert (
        project_dir / "runs" / "sc-sweep" / "points" / "point_001" / "geometry" / "model.step"
    ).is_file()


# ---------------------------------------------------------------------------
# 5. Adapter-returned point failures are classified, never silently completed
# ---------------------------------------------------------------------------
class _ScriptedAdapter:
    """Minimal adapter that returns scripted statuses without raising."""

    name = "scripted_adapter"
    reuse_compiled_forms = False

    def __init__(self, statuses):
        self.statuses = list(statuses)
        self.plan_calls = 0
        self.execute_calls = 0

    def prepare_run(self, spec, mesh, symbolic, run_dir):
        run_dir = Path(run_dir).expanduser().resolve()
        run_dir.mkdir(parents=True, exist_ok=True)
        self.plan_calls += 1
        return RunPlan(
            run_id=f"scripted-{self.plan_calls:03d}",
            project_id=spec.name,
            mesh_path=mesh.msh_path,
            run_dir=run_dir,
            fields_dir=run_dir / "fields",
            parameters={parameter.name: float(parameter.value) for parameter in spec.parameters},
            mesh_hash=mesh.mesh_hash,
            metadata={
                "spec": spec.model_dump(mode="json"),
                "mesh_artifact": mesh.model_dump(mode="json"),
            },
        )

    def execute(self, plan, progress_cb):
        status = self.statuses[self.execute_calls]
        self.execute_calls += 1
        completed = status == RunStatus.COMPLETED
        return SimulationResult(
            run_id=plan.run_id,
            project_id=plan.project_id,
            status=status,
            converged=completed,
            kpis={"S_inf": 1.0, "t_90": 1.0} if completed else {},
            diagnostics={"converged": completed, "message": "synthetic solver failure"},
            error=None if completed else "synthetic solver failure",
        )


def _scripted_envelope() -> SweepEnvelopeSpec:
    return SweepEnvelopeSpec(
        parameters={"k_ads": [1.0e-4, 2.0e-4]},
        mode="grid_1d",
        max_points=4,
        kpis=["S_inf", "t_90"],
    )


def test_sweep_classifies_adapter_returned_failures(sensor_workspace, tmp_path):
    spec = sensor_workspace.spec
    mesh = sensor_workspace.mesh
    envelope = _scripted_envelope()

    # -- mixed outcome: FAILED (no exception) + COMPLETED => PARTIAL ----------
    mixed_adapter = _ScriptedAdapter([RunStatus.FAILED, RunStatus.COMPLETED])
    mixed = SweepRunner(
        spec=spec.model_copy(update={"sweep_envelope": envelope}),
        mesh=mesh,
        envelope=envelope,
        project_dir=tmp_path / "mixed",
        adapter=mixed_adapter,
        run_id="mixed-outcome",
    ).run()
    assert mixed.status == RunStatus.PARTIAL
    assert mixed.completed_points == 1
    assert mixed.total_points == 2
    rows = {row["index"]: row for row in mixed.sweep_table}
    assert rows[0]["status"] == RunStatus.FAILED.value
    assert "adapter returned status FAILED" in (rows[0]["error"] or "")
    assert "synthetic solver failure" in (rows[0]["error"] or "")
    assert rows[1]["status"] == RunStatus.COMPLETED.value
    mixed_manifest = RunManifest.model_validate_json(
        (tmp_path / "mixed" / "runs" / "mixed-outcome" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert mixed_manifest.status == RunStatus.PARTIAL
    assert mixed_manifest.completed_points == 1

    # -- all points failed => FAILED (never PARTIAL) --------------------------
    failed_adapter = _ScriptedAdapter([RunStatus.FAILED, RunStatus.FAILED])
    failed = SweepRunner(
        spec=spec.model_copy(update={"sweep_envelope": envelope}),
        mesh=mesh,
        envelope=envelope,
        project_dir=tmp_path / "failed",
        adapter=failed_adapter,
        run_id="all-failed",
    ).run()
    assert failed.status == RunStatus.FAILED
    assert failed.completed_points == 0
    assert failed.total_points == 2
    assert all(
        row["status"] == RunStatus.FAILED.value for row in failed.sweep_table
    )
    failed_manifest = RunManifest.model_validate_json(
        (tmp_path / "failed" / "runs" / "all-failed" / "manifest.json").read_text(
            encoding="utf-8"
        )
    )
    assert failed_manifest.status == RunStatus.FAILED
    assert failed_manifest.completed_points == 0
    assert failed_manifest.error and "synthetic solver failure" in failed_manifest.error

    # grid_1d/grid_2d arity is strict; 'cartesian' is the N-D escape hatch.
    with pytest.raises(ValueError, match="grid_2d"):
        SweepRunner(
            spec=spec,
            mesh=mesh,
            envelope=SweepEnvelopeSpec(
                parameters={"k_ads": [1.0, 2.0], "c_bulk": [1.0, 2.0], "D_A": [1.0, 2.0]},
                mode="grid_2d",
            ),
            project_dir=tmp_path / "arity",
            adapter=_ScriptedAdapter([]),
        )
    cartesian = SweepRunner(
        spec=spec,
        mesh=mesh,
        envelope=SweepEnvelopeSpec(
            parameters={"k_ads": [1.0, 2.0], "c_bulk": [1.0, 2.0], "D_A": [1.0, 2.0]},
            mode="cartesian",
            max_points=8,
        ),
        project_dir=tmp_path / "cartesian",
        adapter=_ScriptedAdapter([]),
    )
    assert len(cartesian.points) == 8

    # A FAILED sweep never advances the project to SOLVED.
    store = WorkspaceStore(tmp_path / "ws")
    store.create_project("failed sweep", project_id="failed-sweep", spec=spec)
    _record_project_outcome(
        tmp_path / "ws",
        "failed-sweep",
        "job-failed",
        "run-failed",
        failed.status,
        error=failed.error,
    )
    assert store.get_project("failed-sweep").stage != WorkflowStage.SOLVED


def test_submit_registers_active_job_before_spawn(sensor_workspace, tmp_path, monkeypatch):
    """A fast worker must find its own job id in active_jobs when it starts."""
    import physim_mcp.runtime.worker as worker_module

    workspace_root = tmp_path / "workspace"
    spec = sensor_workspace.spec
    WorkspaceStore(workspace_root).create_project(
        "active order", project_id="active-order", spec=spec
    )
    observed = {}

    def fake_spawn(cmd, log_path, cwd, env=None):
        issued_job_id = Path(cmd[-1]).stem
        project = WorkspaceStore(workspace_root).get_project("active-order")
        observed["active_at_spawn"] = issued_job_id in project.active_jobs
        stat = read_process_stat(os.getpid())
        assert stat is not None
        return ProcessRecord(
            pid=os.getpid(),
            pgid=os.getpgrp(),
            start_ticks=stat[1],
            cmdline=[str(part) for part in cmd],
            log_path=str(log_path),
        )

    monkeypatch.setattr(worker_module, "spawn_detached", fake_spawn)
    job = submit_sim_job(
        "active-order",
        spec=spec,
        mesh=sensor_workspace.mesh,
        sweep=_material_envelope(),
        workspace_root=workspace_root,
    )
    assert observed["active_at_spawn"] is True
    # The fake spawn never started a worker, so the record remains RUNNING.
    assert job["status"] == RunStatus.RUNNING.value
