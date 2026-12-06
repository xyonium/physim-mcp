import { fileURLToPath, URL } from "node:url";

import { defineConfig } from "vite";

/**
 * The viewer SPA is built into ``physim_mcp/viz/static`` and is committed so the
 * daemon and the offline HTML exporter never need Node.js at runtime.
 *
 * A single self-contained ES chunk is emitted (no dynamic imports, no chunks)
 * because the offline export executes exactly one blob module.
 */
export default defineConfig({
  base: "/",
  build: {
    outDir: fileURLToPath(new URL("../static", import.meta.url)),
    emptyOutDir: true,
    target: "es2022",
    minify: "esbuild",
    cssCodeSplit: false,
    assetsInlineLimit: 0,
    sourcemap: false,
    reportCompressedSize: false,
    // The offline export embeds this single chunk, so bundle size is deliberate.
    chunkSizeWarningLimit: 1200,
    rollupOptions: {
      output: {
        inlineDynamicImports: true,
        entryFileNames: "assets/physim-viewer-[hash].js",
        chunkFileNames: "assets/physim-viewer-[hash].js",
        assetFileNames: "assets/[name]-[hash][extname]",
      },
    },
  },
  server: {
    port: 5173,
    strictPort: true,
  },
});
