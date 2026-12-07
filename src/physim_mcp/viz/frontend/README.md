# PhySim viewer frontend

Vite + TypeScript single-page app served by `physim_mcp.viz.daemon` and embedded
into the offline `report.html` produced by `viz_export_html`.

## Build

The compiled assets are **committed** under `../static/` so the MCP server, the
viewer daemon and the offline exporter never require Node.js at runtime.

```bash
cd src/physim_mcp/viz/frontend
pnpm install --frozen-lockfile --store-dir /path/to/repo/.toolchain/pnpm-store
pnpm run build   # copy-plotly.mjs -> public/, tsc --noEmit, vite build -> ../static
```

`scripts/copy-plotly.mjs` stages `node_modules/plotly.js-dist-min/plotly.min.js`
as `public/assets/plotly.min.js`; Vite copies `public/` verbatim, so the built
`../static/assets/plotly.min.js` (≈4.8 MB) is committed next to the SPA chunk.
`public/` itself is generated and git-ignored.

Keep the pnpm store/cache inside the repository (`.toolchain/pnpm-store`) when
the workspace sandbox forbids writes outside it. `pnpm-workspace.yaml` allows the
`esbuild` install script; `node_modules/` is git-ignored.

## Layout

| File | Responsibility |
| --- | --- |
| `src/main.ts` | shell, live/offline boot modes, project/run pickers, controls, export button |
| `src/scene.ts` | Three.js multi-mesh scene: layer selector, surface overlay + casing, Viridis/Plasma/Inferno/Coolwarm vertex colors, clipping planes, wireframe/BC tags, raycast probe, timeline playback |
| `src/charts.ts` | interactive SVG charts (always) + optional Plotly.js twin (observables, sweep heatmap/scatter, Pareto) sharing one click-to-inspect card; KaTeX equations, diagnostics, downloads |
| `src/loader.ts` | live `fetch` and offline base64 buffer loaders (incl. uint16 dequantization) |
| `src/types.ts` | wire types mirroring `VizBundle`/`viz.export_html` payloads |

`main.ts` boots from `window.PHYSIM_EMBEDDED_BUNDLE` when present (offline export:
no network requests at all) and otherwise from
`/api/projects/<id>/bundle` + `/api/projects/<id>/files/<path>` (daemon).

## Why SVG charts *as well as* Plotly

The offline export must honour budgets as small as 0.5 MB, and a full
`plotly.js-dist-min` bundle (~4.8 MB raw, ~1.4 MB gzipped) would consume that
entire budget on its own. So the charts are built in two additive layers:

1. a small interactive SVG/Canvas implementation (axes, grids, legends, hover
   tooltips, wheel zoom, drag pan, heatmap/scatter/Pareto, click-to-pin inspect
   card) — always present, always interactive;
2. a real Plotly.js chart rendered **in addition** whenever `window.Plotly`
   exists (live viewer via `/assets/plotly.min.js`, or a generous offline export
   that embeds the engine as a gzip payload). It adds the full modebar (box zoom,
   pan, zoom in/out, autoscale, reset, PNG download), hover spike lines and a
   dark responsive theme, and its `plotly_click` feeds the very same inspect card
   and SVG highlight.

The offline exporter's size ladder decides whether the Plotly payload is
embedded (generous budgets) or dropped (lean exports, which keep working through
the SVG engine). Three.js (tree-shaken) and KaTeX provide the 3D scene and
equation rendering; their fonts are shipped with the static assets and are
base64-inlined by the exporter when the budget allows.

## Offline payload contract

`window.PHYSIM_EMBEDDED_BUNDLE` = `{schema_version, project_id, run_id, bundle,
resources, field_frames, meta}` where `resources[relative_path]` carries a
base64 buffer (`encoding` = `f4` | `u4` | `u16`, plus `value_range` for `u16`).
`field_frames["<mesh_id>:<field>"]` lists the kept keyframes and their times, so
a downsampled export still scrubs the correct timestamps.
