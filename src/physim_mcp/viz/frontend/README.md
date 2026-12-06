# PhySim viewer frontend

Vite + TypeScript single-page app served by `physim_mcp.viz.daemon` and embedded
into the offline `report.html` produced by `viz_export_html`.

## Build

The compiled assets are **committed** under `../static/` so the MCP server, the
viewer daemon and the offline exporter never require Node.js at runtime.

```bash
cd src/physim_mcp/viz/frontend
PNPM_STORE_DIR=/path/to/repo/.toolchain/pnpm-store pnpm install --frozen-lockfile
pnpm run build          # tsc --noEmit && vite build -> ../static
```

Keep the pnpm store/cache inside the repository (`.toolchain/pnpm-store`) when
the workspace sandbox forbids writes outside it. `pnpm-workspace.yaml` allows the
`esbuild` install script; `node_modules/` is git-ignored.

## Layout

| File | Responsibility |
| --- | --- |
| `src/main.ts` | shell, live/offline boot modes, project/run pickers, controls, export button |
| `src/scene.ts` | Three.js multi-mesh scene: layer selector, surface overlay + casing, Viridis/Plasma/Inferno/Coolwarm vertex colors, clipping planes, wireframe/BC tags, raycast probe, timeline playback |
| `src/charts.ts` | interactive SVG charts (observables, sweep heatmap/scatter, Pareto), KaTeX equations, diagnostics, downloads |
| `src/loader.ts` | live `fetch` and offline base64 buffer loaders (incl. uint16 dequantization) |
| `src/types.ts` | wire types mirroring `VizBundle`/`viz.export_html` payloads |

`main.ts` boots from `window.PHYSIM_EMBEDDED_BUNDLE` when present (offline export:
no network requests at all) and otherwise from
`/api/projects/<id>/bundle` + `/api/projects/<id>/files/<path>` (daemon).

## Why SVG charts instead of Plotly

The offline export must honour budgets as small as 0.5 MB. A full
`plotly.js-dist-min` bundle would consume that entire budget on its own, so the
charts are a small interactive SVG/Canvas implementation (axes, grids, legends,
hover tooltips, heatmap/scatter/Pareto) as explicitly allowed by the design
brief. Three.js (tree-shaken) and KaTeX provide the 3D scene and equation
rendering; their fonts are shipped with the static assets and are base64-inlined
by the exporter when the budget allows.

## Offline payload contract

`window.PHYSIM_EMBEDDED_BUNDLE` = `{schema_version, project_id, run_id, bundle,
resources, field_frames, meta}` where `resources[relative_path]` carries a
base64 buffer (`encoding` = `f4` | `u4` | `u16`, plus `value_range` for `u16`).
`field_frames["<mesh_id>:<field>"]` lists the kept keyframes and their times, so
a downsampled export still scrubs the correct timestamps.
