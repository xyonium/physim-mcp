/**
 * Stage ``plotly.js-dist-min`` for the viewer build.
 *
 * The viewer ships two chart engines:
 *
 * * the hand-written interactive SVG engine inside ``src/charts.ts`` (always
 *   present, tiny, used by sub-megabyte offline exports);
 * * the real Plotly.js engine, loaded from ``/assets/plotly.min.js`` in the
 *   live viewer and embedded (gzipped) in generous offline exports.
 *
 * Vite copies everything under ``public/`` verbatim into the build outDir
 * (``src/physim_mcp/viz/static``), so this script only has to put the vendored
 * UMD bundle at ``public/assets/plotly.min.js``.  ``public/`` itself is
 * generated and git-ignored; the committed artefact is
 * ``static/assets/plotly.min.js``.
 */

import { copyFileSync, mkdirSync, statSync } from "node:fs";
import { dirname, resolve } from "node:path";
import { fileURLToPath } from "node:url";

const frontendDir = resolve(dirname(fileURLToPath(import.meta.url)), "..");
const source = resolve(frontendDir, "node_modules", "plotly.js-dist-min", "plotly.min.js");
const target = resolve(frontendDir, "public", "assets", "plotly.min.js");

let size = 0;
try {
  size = statSync(source).size;
} catch {
  console.error(
    `[physim] plotly.js-dist-min is not installed at ${source};\n` +
      "         run `pnpm install` in src/physim_mcp/viz/frontend first.",
  );
  process.exit(1);
}

mkdirSync(dirname(target), { recursive: true });
copyFileSync(source, target);
console.log(
  `[physim] plotly.min.js ${(size / 1024 / 1024).toFixed(2)} MB -> ${target.slice(
    frontendDir.length + 1,
  )}`,
);
