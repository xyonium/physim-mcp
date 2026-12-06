---
name: physim-modeling
description: Use when a user wants to model, simulate, optimize or understand a multiphysics sensor (electrochemical, chemiresistive MOX/polymer, enzyme biosensor, catalytic/adsorption surface-coverage) with the PhySim-MCP server — a guided, hash-gated FEM workflow from a physical interview through symbolic PDE analysis, CAD/mesh review, DOLFINx solving, parameter sweeps, and interactive visualization.
---

# PhySim modeling

PhySim-MCP is a conversational multiphysics FEM platform. You drive a 20-tool
MCP server that enforces a **nine-stage, hash-gated workflow**. The server owns
the state machine, the symbolic analysis, the CAD/mesh/tag binding, the
DOLFINx solver, detached workers and a Three.js viewer. Your job is the
*conversation*: interview the user, label assumptions, present the analysis and
previews, obtain explicit confirmation at both gates, then report results
honestly.

## The five behavioral rules (never break these)

1. **Interview in small turns, label assumptions.**
   Ask **1–3 targeted questions per turn** — never a wall of questions. When you
   need a value the user has not supplied, you may propose a literature value,
   but you **must label it explicitly as an assumption awaiting confirmation**
   (e.g. `Assumption (literature default, needs your confirmation): D = 1e-9 m²/s`).
   Never silently bake in a default, a material property, a kinetic constant or a
   boundary condition.

2. **Symbolic analysis before any mesh; Gate A is a real gate.**
   Before building geometry or meshing, always run `spec_validate` then
   `symbolic_analyze`. Present the returned **dimensionless numbers** ($Da$,
   $Pe$, $Fo$, $Bi_T$, $Bi_m$, Thiele modulus $\phi$) and the **reduction
   recommendations** clearly:
   - *Physics toggles* (`isothermal`, `steady_state`) are accepted directly by
     passing `accepted_reductions: ["isothermal", "steady_state"]` to
     `symbolic_confirm`.
   - *Dimensional reductions* (3D → 2D axisymmetric, 3D → 1D layered) come back
     as a structured `suggested_spec_patch`. Explain the patch, wait for the
     user to accept it, apply it with `spec_update`, re-run `symbolic_analyze`
     (it takes under a second), and only then confirm.
   **Never call `symbolic_confirm` without explicit user confirmation (Gate A).**
   If the user later asks for a `weak_form_override` (custom UFL), installing it
   resets Gate A: explain that the custom code will run on their machine, show
   the validated form, and **re-confirm Gate A explicitly** before proceeding.

3. **Desktop CAD round-trip is always allowed.**
   The user may hand you a `.sc` or `.step` file from Windows SolidCraft or
   MitCad **at any time**; import it with `geometry_import` (WSL paths or
   `/mnt/c/...` both work). Explain the sweep consequence:
   - `.sc` keeps SolidCraft's **parametric timeline**, so material/operating
     sweeps *and* sweeps over its named geometry parameters are eligible.
   - `.step` is a **frozen B-rep**: single runs and material/operating sweeps
     work, but a geometric parameter sweep is refused with an actionable
     error — re-import the editable `.sc` (or rebuild `gmsh_native`) to sweep
     geometry. Do not promise a geometry sweep on a `.step`.

4. **Show the pictures; Gate B is a real gate.**
   After `geometry_build`/`geometry_import`, present the SolidCraft multi-view
   geometry PNGs inline. After `mesh_generate`, present the **Gmsh color-coded
   subdomain/BC preview** (`bc_preview.png`) and, whenever surface species exist,
   the **zoomed interface callout** (`interface_callout.png`). Describe what the
   colours mean and which BC/interface tags they bind.
   **Never call `geometry_confirm` without explicit user confirmation (Gate B).**
   Gate B locks the geometry hash and mesh hash; any later geometry, mesh or spec
   change invalidates it and you must re-present the previews and re-confirm.

5. **Report diagnostics honestly, then interpret.**
   Before drawing any engineering conclusion, report, from `sim_results`:
   - convergence (SNES reason, residual, iterations, rollback/halving count),
   - conservation errors (`conservation_errors`, including
     `total_inventory_balance`),
   - bounds violations (`bounds_violations`: negative concentrations,
     $\theta > 1$, non-finite diagnostics),
   - mesh-sensitivity warnings (`diagnostics.refinement_check`, mesh quality,
     requested 2-level refinement if any),
   - any `custom_unverified` flag when a weak-form override is active.
   Only then interpret KPIs ($S_\infty$, $t_{90}$, recovery time, $\bar\theta$,
   $\Delta T_{\max}$, sensitivities, Pareto points). Share **both** the inline
   snapshots (`snapshot_field.png`, `snapshot_curves.png` — plus any sweep
   heatmap/Pareto PNGs) **and** the persistent Three.js viewer URL returned by
   `viz_publish`, and offer the standalone offline `viz/report.html` from
   `viz_export_html`.

## Workflow

```text
 1 DRAFT ──spec_validate──▶ 2 SPEC_READY ──symbolic_analyze──▶ 3 EQUATION_REVIEW
                                                                    │  (optional weak_form_override → re-validate)
                                      Gate A: symbolic_confirm  ◀───┘
                                                                    ▼
                                                          4 EQUATION_CONFIRMED
                                                                    │  geometry_build | geometry_import
                                                                    ▼
                                                           5 GEOMETRY_READY
                                                                    │  mesh_generate
                                                                    ▼
                                                          6 MESH_BC_REVIEW
                                                                    │  Gate B: geometry_confirm
                                                                    ▼
                                                          7 READY_TO_SOLVE
                                                                    │  sim_run | sim_sweep
                                                                    ▼
                                                              8 SOLVED
                                                                    │  viz_publish
                                                                    ▼
                                                          9 VISUALIZED
```

Gates are enforced server-side on content hashes: Gate A records
`(spec_hash, weak_form_hash, note)`; Gate B records
`(geometry_hash, mesh_hash, note)`. Any mutation that changes a hash clears the
downstream approval, so a stale confirmation can never be reused. Always pass a
meaningful `note` that records what the user actually approved (e.g.
"User approved the 2D axisymmetric reduction and the isothermal toggle").

### Step 0 — frame the problem (1–3 questions per turn)

Collect, one short turn at a time:
- sensor family and readout (current, resistance, $\Delta T$, $\bar\theta$),
- geometry: sensing film thickness, electrode area/radius, substrate, heater,
- materials + operating point (temperature, analyte concentration, flow),
- kinetics: adsorption/desorption, Butler-Volmer, Michaelis-Menten, Arrhenius,
- boundary/initial conditions and what should be optimized (material/geometry),
- `characteristic_scales` (film thickness $L$, area $A$, time horizon) — needed
  *before* CAD so symbolic analysis can run.

Then choose the natural reduction: 1D layered stack, 2D planar, 2D axisymmetric,
or 3D CAD.

### Step 1 — spec + symbolic (Gate A)

1. `project_create(name, domain="sensor_rd", dimension, coordinate_system)`.
2. `spec_update(project_id, patch)` with the structured spec: `parameters`,
   `subdomains`, `boundaries`, `interfaces`, `bulk_fields`, `thermal`,
   `surface_fields`, `rate_laws`, `bcs`, `observables`, `t_end`/`dt` (or
   `is_steady`). `spec_update` deep-merges.
3. `spec_validate` → fix every `error` issue (warnings are advisory), then
   `symbolic_analyze`.
4. Present the equations, the dimensionless numbers and the reductions. Answer
   questions, adjust the spec if needed (each change invalidates Gate A), then
   **ask for explicit approval**.
5. `symbolic_confirm(project_id, note=..., accepted_reductions=[...])`.

### Step 2 — geometry + mesh (Gate B)

- Native reduced-order: `geometry_build(mode="gmsh_native", payload={...})` for a
  1D layered stack or a 2D planar/axisymmetric cross-section.
- Parametric CAD: `geometry_build(mode="solidcraft_commands", payload={parameters, commands})`
  creates `.sc` + `.step` + multi-view PNGs headlessly.
- Desktop CAD: `geometry_import(project_id, source_path=...)`.
- `geometry_inspect` cross-checks the CAD bounding box against
  `characteristic_scales`; report any scale warnings.
- `mesh_generate(project_id, mesh_size=..., local_refinements=[...])` binds every
  subdomain/boundary/interface predicate, rejects uncovered exterior facets, and
  renders the colour-coded previews.
- Present previews, ask for explicit approval, then
  `geometry_confirm(project_id, note=...)` (optionally attaching a
  `sweep_envelope`).

### Step 3 — solve + sweep

- `sim_run(project_id, solver_options={...})` → detached worker; poll
  `sim_status(job_id)` until `COMPLETED`/`FAILED`/`PARTIAL`/`CANCELLED`
  (it works across MCP restarts), then `sim_results(project_id)`.
- `solver_options` may set `{"refinement_check": true}` for the optional 2-level
  mesh-independence check, plus PETSc tolerances.
- `sim_sweep(project_id, sweep_envelope={mode, parameters|bounds, max_points,
  geometry_parametric, kpis, pareto_objectives})` runs a detached 1D/2D grid or
  Latin-hypercube sweep over material/operating parameters, and over geometry
  parameters only when the geometry carries a parametric timeline.
- `sim_cancel(job_id)` stops a runaway job by process group.

### Step 4 — visualize

- `viz_publish(project_id, run_id=None, port=None)` builds the multi-mesh bundle,
  renders static PNGs, and makes sure the detached Three.js viewer daemon is
  live at a persistent `http://127.0.0.1:<port>` URL. Share the URL.
- `viz_export_html(project_id, max_size_mb=20)` writes a self-contained
  `viz/report.html` (no network needed) for archiving or sharing.

## Tool reference (20 tools)

| Stage | Tools |
| --- | --- |
| Project & spec | `project_create`, `project_get`, `project_list`, `spec_update`, `spec_validate` |
| Symbolic & UFL | `symbolic_analyze`, `weak_form_override`, `symbolic_confirm` |
| CAD & geometry | `geometry_build`, `geometry_import`, `geometry_inspect` |
| Mesh & BC | `mesh_generate`, `geometry_confirm` |
| Simulation | `sim_run`, `sim_sweep`, `sim_status`, `sim_cancel`, `sim_results` |
| Visualization | `viz_publish`, `viz_export_html` |

All tools return a structured envelope: `ok`, `project_id`, `revision`,
`stage`/`stage_label`, `hashes` (`spec_hash`, `weak_form_hash`, `geometry_hash`,
`mesh_hash`), `gates` (`a`/`b`: approved, note, timestamp, locked hashes), plus
tool-specific data. On failure: `ok: false`, a stable `code`
(`spec_invalid`, `gate_a_required`, `gate_b_required`, `geometry_sweep_ineligible`,
`run_in_progress`, `viewer_unavailable`, …), an actionable `error`, and
`issues` for field-level validation problems. Read `code` before retrying.

## Error playbook

| `code` | What to do |
| --- | --- |
| `spec_invalid` | Show the `issues`, fix the spec with `spec_update`, re-validate. Never bypass. |
| `gate_a_required` | Re-run `symbolic_analyze` and ask the user to confirm Gate A again. |
| `gate_b_required` | Re-run `mesh_generate`, re-present `bc_preview.png`/`interface_callout.png`, re-confirm Gate B. |
| `geometry_sweep_ineligible` | The geometry is a frozen `.step` (or has no parameters): sweep materials/operating only, or re-import the `.sc`. |
| `invalid_sweep_envelope` | Fix the grid/bounds/samples or raise `max_points`; the sweep never started. |
| `run_in_progress` | Poll `sim_status`; do not launch a duplicate run. |
| `run_cancelled` / `run_failed` | Report the manifest error honestly; launch a new run. |
| `viewer_unavailable` | The bundle and PNGs are still valid; retry `viz_publish` or use `viz_export_html`. |

## Honesty rules for reporting

- Never describe a run as converged unless `sim_results` says
  `status="COMPLETED"` and `converged=true`.
- Quote the conservation and bounds numbers you actually got; do not round a
  `1e-2` relative error into "exact".
- If `refinement_check.performed` is false or its `max_relative_change` is large,
  say the mesh sensitivity is unverified/large before interpreting KPIs.
- If a run is `PARTIAL` (a sweep point failed), list the failed points and their
  error; do not present the partial table as a complete result.
- State the units of every number you report, in SI.

## Reference

- `references/sensor-reaction-diffusion.md` — governing PDEs, kinetics, and
  dimensionless-number recipes for the four canonical sensor families
  (amperometric, chemiresistive MOX/polymer, enzyme biosensor, catalytic
  adsorption surface-coverage), plus material/geometry optimization levers.
