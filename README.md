# PhySim-MCP

**Conversational multiphysics FEM simulation over MCP.** PhySim-MCP turns a
plain-language sensor question ("how thick should the sensing film be, and what
does that do to the response time?") into a reproducible, gated finite-element
study: a structured physics interview, symbolic PDE and unit analysis, CAD or
native geometry, conformal multi-region meshing with declarative BC binding, a
DOLFINx mixed-domain solve (bulk fields + surface coverage), detached parameter
sweeps, and an interactive Three.js viewer with an offline HTML export.

v1 ships the **sensor modeling** flagship: coupled reaction–diffusion +
thermal PDEs with subdomain-restricted bulk species, surface-bound species on
codim-1 interfaces (and a 0D point variable in 1D), and nonlinear
Butler–Volmer / Langmuir / Michaelis–Menten kinetics. The `SolverAdapter`
protocol, container execution hook and solver-agnostic visualization bundle are
already in place for the planned mechanical (Phase 2) and electromagnetics
(Phase 3) backends.

---

## Architecture

```text
┌──────────────────────────────────────────────────────────────────────────┐
│  Agent host (DSH / Claude Code / Cursor) — ephemeral stdio MCP sessions  │
│  ├── Skill: skills/physim-modeling (SKILL.md + sensor reference)         │
│  └── MCP client (stdio) ──▶ physim-mcp (stateless facade over disk state) │
└───────────────────────────────────┬──────────────────────────────────────┘
                                    │ reads/writes, spawns/attaches
┌───────────────────────────────────▼──────────────────────────────────────┐
│  Workspace root (default ~/physim_projects, $PHYSIM_WORKSPACE_ROOT)      │
│  ├── .runtime/                                                          │
│  │   ├── viewer.json          detached viewer daemon PID/port/token     │
│  │   └── jobs/<job_id>.json   detached worker PID, heartbeat, progress  │
│  └── <project_id>/                                                      │
│      ├── project.json         spec, stage, hashes, gate approvals, runs  │
│      ├── symbolic/            equations.json, weak_form.py, report.md    │
│      ├── geometry/            model.sc, model.step, source_meta.json, PNGs│
│      ├── mesh/                domain.msh, submeshes.json, bc_preview.png │
│      │                        interface_callout.png                     │
│      ├── runs/<run_id>/       plan.json, fields/, metrics.json, manifest│
│      └── viz/                 viz_bundle.json, *.bin, snapshot_*.png,   │
│                               report.html                               │
└──────────────────┬─────────────────────────────────┬────────────────────┘
                   │ detached subprocesses           │ detached daemon
┌──────────────────▼─────────────────┐  ┌────────────▼─────────────────────┐
│  Detached solver workers           │  │  Detached Three.js viewer daemon │
│  (setsid, survive MCP restarts)    │  │  127.0.0.1:<port>                │
│  - FenicsxMixedDomainSensorAdapter │  │  - multi-mesh 3D/2D + θ overlay  │
│  - SweepRunner (grid / LHS/Pareto) │  │  - clip planes, click-to-probe   │
│  - RunManifest + metrics.json      │  │  - timeline animation            │
│                                    │  │  - interactive sweep/Pareto      │
│                                    │  │  - KaTeX equations, PNG snapshots│
└────────────────────────────────────┴──┴────────────────────────────────┘
```

| Layer | Module | Responsibility |
| --- | --- | --- |
| MCP facade | `src/physim_mcp/server/app.py` | 20 tools, uniform `ok`/`stage`/`hashes`/`gates` envelope, lazy heavy imports |
| Gates | `src/physim_mcp/server/gates.py` | Gate A (spec + weak-form hashes), Gate B (geometry + mesh hashes), sweep envelopes, elicitation |
| Schemas | `src/physim_mcp/schemas/` | `Expr` AST, `ProjectSpec`, every artifact (`SymbolicArtifact`, `GeometryArtifact`, `MeshArtifact`, `RunManifest`, `VizBundle`) |
| Store | `src/physim_mcp/store/workspace.py` | Project workspace, atomic JSON writes, revision-checked CAS, downstream invalidation |
| Symbolic | `src/physim_mcp/symbolic/` | Pint dimensional checking, SymPy non-dimensionalization/reductions, deterministic UFL codegen, `custom_ufl` override validation |
| Geometry | `src/physim_mcp/geometry/` | SolidCraft headless CLI bridge (`.sc`/`.step` + PNGs), native 1D/2D/axisymmetric Gmsh, `geometry_import` |
| Mesh | `src/physim_mcp/mesh/` | Conformal Gmsh meshing, declarative predicates, tag/measure checks, colour-coded previews |
| Solver | `src/physim_mcp/solver/` | `FenicsxMixedDomainSensorAdapter` (codim-0/codim-1 submeshes, entity maps, SNES), `SweepRunner`, MPI-safe metrics |
| Runtime | `src/physim_mcp/runtime/` | Detached worker/supervisor with PID-reuse protection, group cancel, job records |
| Visualization | `src/physim_mcp/viz/` | Multi-mesh bundle builder, FastAPI viewer daemon, PyVista/Matplotlib snapshots, standalone HTML export |

---

## The nine-stage, hash-gated workflow

```text
[1. DRAFT] ──spec_validate──▶ [2. SPEC_READY] ──symbolic_analyze──▶ [3. EQUATION_REVIEW]
                                                                         │
                                          optional: weak_form_override ──┤ (re-validates)
                                                                         │
                                              Gate A: symbolic_confirm ──▼
                                     (records spec_hash + weak_form_hash)
                                                                 [4. EQUATION_CONFIRMED]
                                                                         │
                                          geometry_build OR geometry_import
                                          (iterate CAD previews freely)
                                                                         ▼
                                                                 [5. GEOMETRY_READY]
                                                                         │
                                                                   mesh_generate
                                                                         ▼
                                                                 [6. MESH_BC_REVIEW]
                                                                         │
                                              Gate B: geometry_confirm ──▼
                                     (records geometry_hash + mesh_hash)
                                                                 [7. READY_TO_SOLVE]
                                                                         │
                                                               sim_run / sim_sweep
                                                                         ▼
                                                                   [8. SOLVED]
                                                                         │
                                                                  viz_publish
                                                                         ▼
                                                                 [9. VISUALIZED]
```

**Why hashes matter.** Gate A stores `(spec_hash, weak_form_hash, note)` and
Gate B stores `(geometry_hash, mesh_hash, note)`. Any `spec_update`,
`weak_form_override`, `geometry_build`, `geometry_import` or `mesh_generate`
that changes an underlying hash automatically clears the downstream approval,
so a stale confirmation can never authorize a different model. The
`physim-modeling` skill requires the agent to obtain explicit user confirmation
at both gates; the hashes make that verifiable.

**Reduction flow at Gate A.** Physics toggles (`isothermal`, `steady_state`)
are applied by `symbolic_confirm(..., accepted_reductions=[...])`, which
regenerates `symbolic/weak_form.py` and locks the new hash in one CAS write.
Dimensional reductions (3D → 2D axisymmetric, 3D → 1D layered) come back from
`symbolic_analyze` as a structured `suggested_spec_patch`; the agent applies it
with `spec_update`, re-runs `symbolic_analyze` (< 1 s) and then confirms.

---

## The 20 MCP tools

| Stage | Tool | Purpose |
| --- | --- | --- |
| **Project & spec** | `project_create` | Create a workspace (`name`, `domain="sensor_rd"`, `dimension`, `coordinate_system`). |
| | `project_get` | Current stage, revisions, hashes, gates, active jobs, artifact paths. |
| | `project_list` | List projects under the workspace root (cross-session resume). |
| | `spec_update` | Deep-merge a structured physics-spec patch; invalidates stale gates. |
| | `spec_validate` | Structural completeness + Pint unit balance; advances to `SPEC_READY`. |
| **Symbolic & UFL** | `symbolic_analyze` | SymPy non-dimensionalization, characteristic times, Da/Pe/Fo/Bi/Thiele, reduction hints, deterministic `weak_form.py`. |
| | `weak_form_override` | Install a custom parameterized `build_forms(ctx)` UFL module (AST + dry-run compiled); resets Gate A. |
| | `symbolic_confirm` | **Gate A**: lock equations and accepted physics reductions with a user note. |
| **CAD & geometry** | `geometry_build` | Headless SolidCraft (`solidcraft_commands`, saves `.sc` + `.step` + PNGs) or native Gmsh (`gmsh_native`, 1D/2D/axisymmetric). |
| | `geometry_import` | Import a desktop-edited `.sc` (parametric) or `.step` (frozen) file; reports sweep eligibility. |
| | `geometry_inspect` | Bodies, volumes, bounding boxes, discovered parameters, scale cross-check. |
| **Mesh & BC** | `mesh_generate` | Conformal multi-region mesh, declarative boundary/interface binding, codim-0/1 submesh metadata, colour-coded previews. |
| | `geometry_confirm` | **Gate B**: lock geometry + mesh + BC/interface map with a user note (optionally a sweep envelope). |
| **Simulation** | `sim_run` | Launch a detached `steady`/`transient` solve (optional 2-level mesh refinement check). |
| | `sim_sweep` | Launch a detached 1D/2D grid or Latin-hypercube sweep (material/operating, and geometry when parametric). |
| | `sim_status` | Progress, residual, completed points, PID liveness — works across MCP restarts. |
| | `sim_cancel` | Terminate a detached job by process group (graceful SIGTERM, then SIGKILL). |
| | `sim_results` | KPIs ($S_\infty$, $t_{90}$, recovery, $\bar\theta$, $\Delta T_{\max}$, sensitivities, Pareto) + convergence/conservation/bounds diagnostics. |
| **Visualization** | `viz_publish` | Build the multi-mesh bundle, render `snapshot_field.png`/`snapshot_curves.png`, ensure the detached viewer daemon, return the live URL. |
| | `viz_export_html` | Self-contained offline `viz/report.html` (embedded bundle, auto-downsampled to the size budget, default 20 MB). |

Every tool returns one structured envelope: `ok`, `project_id`, `revision`,
`stage`/`stage_label`/`stage_value`, `hashes`, `gates`, plus tool-specific data;
failures add a stable `code`, an actionable `error` and `issues`.

---

## Install

### 1. Toolchain bootstrap (one command)

Everything the server needs is provisioned into the git-ignored `.toolchain/`
directory by a single idempotent script — `micromamba`, the conda-forge
`physim` env (DOLFINx ≥ 0.10, Gmsh, PyVista, SymPy, Pint, FastAPI, FastMCP,
mpi4py), the checksum-verified `solidcraft-cli` 0.55.0 binary, and the
headless-rendering / cache shims:

```bash
cd /home/eli/chat/physim-mcp
bash scripts/bootstrap_toolchain.sh
```

Verify:

```bash
.toolchain/envs/physim/bin/python -c "import dolfinx, gmsh, pyvista; print(dolfinx.__version__)"
.toolchain/bin/solidcraft-cli --version
```

### 2. Install the server into the toolchain env

```bash
.toolchain/envs/physim/bin/pip install --no-build-isolation --no-deps -e .
```

This installs the `physim-mcp` console script at
`/home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp`.

### 3. Run the test suite

```bash
.toolchain/envs/physim/bin/pytest tests/ -v
```

The suite includes unit, integration, MPI (2-rank) and end-to-end benchmark
tests (`tests/e2e/test_benchmarks.py`) that drive the real MCP tools, detached
workers, the viewer daemon, and a real SolidCraft `.sc` → `.step` round trip.

---

## Register the MCP server

The server speaks standard **stdio** MCP, so it works with DSH, Claude Code,
Cursor and any other stdio client. Use the absolute console-script path:

```text
/home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
```

> Working directory / environment: the server resolves its workspace root from
> `PHYSIM_WORKSPACE_ROOT` (default `~/physim_projects`). It finds the toolchain
> Python and `solidcraft-cli` relative to the repository, so no activation is
> needed; set `PHYSIM_WORKSPACE_ROOT` to keep projects somewhere else.

### DSH

Add a managed server entry to the profile's `cordis.yml` (or
`cordis.patch.yml`) under the `mcp` manager entry, then restart the host or
let Settings reconcile it:

```yaml
- id: mcp
  name: '@deepseek-ai/dsh-mcp-manager'
  config:
    servers:
      physim:
        transport: stdio
        command: /home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
        args: []
        env:
          PHYSIM_WORKSPACE_ROOT: /home/eli/physim_projects
```

The same entry is available from **Settings → MCP servers**; adding it there
uses the equivalent `servers.physim` JSON shape:

```json
{
  "physim": {
    "transport": "stdio",
    "command": "/home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp",
    "args": [],
    "env": { "PHYSIM_WORKSPACE_ROOT": "/home/eli/physim_projects" }
  }
}
```

### Claude Code

Project-scoped `.mcp.json` (commit it next to the repo you model from):

```json
{
  "mcpServers": {
    "physim": {
      "type": "stdio",
      "command": "/home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp",
      "args": [],
      "env": { "PHYSIM_WORKSPACE_ROOT": "/home/eli/physim_projects" }
    }
  }
}
```

or register it from the CLI:

```bash
claude mcp add --transport stdio physim \
  --env PHYSIM_WORKSPACE_ROOT=/home/eli/physim_projects \
  -- /home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
```

Check with `/mcp` in Claude Code: the `physim` server should show 20 tools.
A quick stdio probe without a client:

```bash
printf '%s\n' \
  '{"jsonrpc":"2.0","id":1,"method":"initialize","params":{"protocolVersion":"2025-06-18","capabilities":{},"clientInfo":{"name":"probe","version":"1"}}}' \
  '{"jsonrpc":"2.0","id":2,"method":"tools/list"}' \
  | /home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp
```

### Cursor

Project-scoped `.cursor/mcp.json` (identical shape to Claude Code, minus the
`type` field):

```json
{
  "mcpServers": {
    "physim": {
      "command": "/home/eli/chat/physim-mcp/.toolchain/envs/physim/bin/physim-mcp",
      "args": [],
      "env": { "PHYSIM_WORKSPACE_ROOT": "/home/eli/physim_projects" }
    }
  }
}
```

Confirm the connection under **Settings → MCP** (20 tools), and load the skill
through a rule file (`.cursor/rules/physim-modeling.mdc`) that points at
`skills/physim-modeling/SKILL.md`.

> **中文完整部署与使用指南**：[`docs/USER_GUIDE_CN.md`](docs/USER_GUIDE_CN.md)
> — Windows 11 + WSL 3.0 / Ubuntu 22.04 从零部署、DSH / Claude Code / Cursor
> 注册与 skill 加载、九阶段对话式流程（Gate A / Gate B）、查看器与离线 HTML
> 导出、环境变量与排障。

---

## Use it with the skill

Install / point the agent at `skills/physim-modeling/` so it follows the
interview → Gate A → geometry → Gate B → solve → visualize discipline, labels
literature defaults as assumptions, and never confirms a gate on the user's
behalf:

- `skills/physim-modeling/SKILL.md` — the five behavioral rules, workflow,
  tool reference and error playbook.
- `skills/physim-modeling/references/sensor-reaction-diffusion.md` — governing
  PDEs, kinetics (Butler–Volmer, Arrhenius, Langmuir, Michaelis–Menten),
  dimensionless-number tables and optimization levers for amperometric,
  chemiresistive MOX/polymer, enzyme and catalytic surface-coverage sensors.

Example first conversation:

> **User:** I have an amperometric glucose sensor: 50 µm enzyme layer,
> 2 mm² electrode, response takes about 20 s. Can you make it faster?
>
> **Agent (1–3 questions):** What glucose concentration range should I cover?
> What is the enzyme loading ($V_{\max}$) or the supplier's activity? Is the
> 20 s time from a step change in concentration?
>
> … then: `project_create` → `spec_update` (with `Assumption (literature
> default, needs your confirmation): D = 4.5e-10 m²/s in the hydrogel`) →
> `spec_validate` → `symbolic_analyze` ("Thiele modulus φ = 2.1 → the layer is
> diffusion-limited; a 5 µm layer would use the enzyme ~4× better, at a lower
> signal") → user confirms → `symbolic_confirm` (Gate A) → `geometry_build` →
> `mesh_generate` (show `bc_preview.png`) → `geometry_confirm` (Gate B) →
> `sim_run` (poll `sim_status`, report convergence + conservation) →
> `sim_sweep` over film thickness → `viz_publish` (live Three.js URL +
> `snapshot_curves.png`) → `viz_export_html`.

---

## Live demo

`scripts/generate_demo.py` drives the installed MCP server end to end and
rebuilds **two** shipped demos.

**1. The wired-enzyme CGM (`cgm_p4vp_os_sensor`, primary)** — a 2D planar
carbon-electrode / GOx + Os redox-polymer / poly(4-vinylpyridine) stack for
continuous glucose monitoring. `c_G` and `c_O2` live on the
`EnzymeOsLayer` + `P4VPMembrane` union (the diffusivity drops to
`D_G_p4vp` at the P4VP interphase so the membrane, not the enzyme, owns the
glucose resistance), the reduced mediator `c_Os_red` is restricted to a
codim-0 `EnzymeOsLayer` submesh, and the electrode coverage `theta_Os` sits on
the codim-1 `EnzymeElectrodeInterface` with surface kinetics and surface
diffusion. The competing electron acceptors are explicit: at **+40 mV** only
the osmium route is electroactive, so the `f_O2 · R_GOx` branch is lost as
H₂O₂. It runs a 3 × 4 `D_G_p4vp` × `c_G_isf` sweep, a 3-point `l_p4vp`
geometry sweep and the 17-frame transient **last**, so the viewer opens on the
timeline animation and the `Run` dropdown switches between all three runs.

**2. The MOX gas sensor (`mox_gas_sensor_demo`)** — a 2D axisymmetric
three-region catalytic gas sensor (Heater + Substrate + SensingFilm) with a
whole-domain thermal field, a `SensingFilm`-restricted analyte, an internal
Langmuir coverage species with surface diffusion, one 17-frame transient, a
film-thickness geometry sweep and a 3 × 4 `D_A` × `T_amb` sweep with
sensitivity rankings and a Pareto frontier.

```bash
.toolchain/envs/physim/bin/python scripts/generate_demo.py
# live viewer  -> http://127.0.0.1:18420  (workspace: demo_workspace/)
# offline reports -> ./demo_cgm_sensor_report.html, ./demo_gas_sensor_report.html
```

The generated `demo_workspace/` is git-ignored; the two standalone reports and
the four static previews of the CGM demo (`docs/demo_assets/`) are committed:

| Preview | What it shows |
| --- | --- |
| [`bc_preview.png`](docs/demo_assets/bc_preview.png) | colour-coded subdomains + BC/interface binding of the CGM stack |
| [`interface_callout.png`](docs/demo_assets/interface_callout.png) | zoom on the `EnzymeElectrodeInterface` (the `theta_Os` surface species) |
| [`snapshot_field.png`](docs/demo_assets/snapshot_field.png) | final-frame `c_G`: 10 mM in the ISF, 4.6 mM across the P4VP, 1.5 mM at the enzyme |
| [`snapshot_curves.png`](docs/demo_assets/snapshot_curves.png) | the `I_electrode_40mV` response curve (t₉₀ ≈ 100 s), KPIs, per-frame maxima, conservation |

---

## Runtime configuration

| Variable | Default | Meaning |
| --- | --- | --- |
| `PHYSIM_WORKSPACE_ROOT` | `~/physim_projects` | Where project workspaces and `.runtime/` live. |
| `PHYSIM_SOLIDCRAFT_CLI` | `.toolchain/bin/solidcraft-cli` | SolidCraft CLI binary for headless CAD. |
| `PHYSIM_VIEWER_PORT` | `18420` | Preferred viewer port (falls back to an ephemeral port). |
| `PHYSIM_PYTHON` | `.toolchain/envs/physim/bin/python` | Interpreter for detached workers and the viewer daemon. |

Detached workers and the viewer daemon are ordinary OS processes recorded with
PID + start-time in `.runtime/`; `sim_status` reconciles them after an MCP
restart, and `sim_cancel` / a subsequent `viz_publish` reuse or replace them
cleanly.

---

## Repository layout

```text
physim-mcp/
├── pyproject.toml              # console script: physim-mcp = physim_mcp.server.app:main
├── scripts/bootstrap_toolchain.sh
├── src/physim_mcp/
│   ├── config.py
│   ├── server/                 # 20-tool FastMCP facade + hash-gated state machine
│   ├── schemas/  store/        # Expr AST, ProjectSpec, artifacts; CAS workspace
│   ├── symbolic/               # Pint + SymPy + UFL codegen + custom_ufl override
│   ├── geometry/               # SolidCraft bridge, native Gmsh, import
│   ├── mesh/                   # predicates, conformal mesher, previews
│   ├── solver/                 # DOLFINx mixed-domain adapter, submeshes, sweeps
│   ├── runtime/                # detached workers, PID supervisor
│   └── viz/                    # bundle builder, FastAPI daemon, frontend, HTML export
├── skills/physim-modeling/     # SKILL.md + references/
└── tests/                      # unit + integration + MPI + tests/e2e benchmarks
```

## License

Internal research prototype; see the repository owner for terms.
