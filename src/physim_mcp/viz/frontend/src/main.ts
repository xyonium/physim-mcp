/**
 * PhySim viewer entry point.
 *
 * Two modes share one rendering pipeline:
 *
 * * **Live** — served by the detached FastAPI daemon; project/run pickers fetch
 *   ``/api/projects/<id>/bundle`` and stream buffers from
 *   ``/api/projects/<id>/files/<path>``.
 * * **Offline** — ``window.PHYSIM_EMBEDDED_BUNDLE`` (injected by
 *   ``viz.export_html``) already contains the bundle metadata, the base64
 *   buffers and the per-field keyframe plan, so no request is ever made.
 */

import "katex/dist/katex.min.css";
import "./styles.css";

import {
  renderDiagnostics,
  renderDimensionless,
  renderDownloads,
  renderEquations,
  renderLineChart,
  renderParetoPanel,
  renderSweepPanel,
} from "./charts";
import { embeddedResources, liveResources } from "./loader";
import { COLORMAP_NAMES, ViewerScene, colormapCss, tagColorCss } from "./scene";
import type { BundlePayload, ProbeInfo, ResourceSet } from "./types";

interface ProjectInfo {
  project_id: string;
  name: string;
  stage: string;
  last_run_id: string | null;
  runs: string[];
}

interface BundleResponse {
  project_id: string;
  run_id: string;
  revision: number;
  bundle: BundlePayload;
}

let currentScene: ViewerScene | null = null;
/** Teardown for window-level listeners/timers owned by the active view. */
let activeCleanup: (() => void) | null = null;
/** Bumped on every render so a slow bundle load cannot update a newer view. */
let renderGeneration = 0;
let statusTimer: number | undefined;

// ---------------------------------------------------------------------------
// Boot
// ---------------------------------------------------------------------------
async function boot(): Promise<void> {
  try {
    const embedded = window.PHYSIM_EMBEDDED_BUNDLE;
    if (embedded) {
      renderApp(embedded.bundle, embeddedResources(embedded), {
        offline: true,
        projectId: embedded.bundle.project_id,
        runId: embedded.bundle.run_id,
        projects: [],
        runs: [],
        exportsEnabled: false,
      });
      return;
    }
    if (window.location.protocol === "file:") {
      renderFatal(
        "This HTML file has no embedded bundle. Re-export it with viz_export_html to make it self-contained.",
      );
      return;
    }
    await mountLive();
  } catch (error) {
    renderFatal((error as Error).message || String(error));
  }
}

async function mountLive(): Promise<void> {
  const listing = await api<{ projects: ProjectInfo[] }>("/api/projects");
  if (!listing.projects.length) {
    renderFatal("No PhySim projects were found in this workspace.");
    return;
  }
  const params = new URLSearchParams(window.location.search);
  const requestedProject = params.get("project");
  const project =
    listing.projects.find((item) => item.project_id === requestedProject) ?? listing.projects[0];
  const requestedRun = params.get("run");
  const runId = requestedRun ?? project.last_run_id ?? project.runs[0] ?? "";
  await loadLiveBundle(project.project_id, runId, listing.projects);
}

async function loadLiveBundle(
  projectId: string,
  runId: string,
  projects: ProjectInfo[],
): Promise<void> {
  const query = runId ? `?run_id=${encodeURIComponent(runId)}` : "";
  const response = await api<BundleResponse>(
    `/api/projects/${encodeURIComponent(projectId)}/bundle${query}`,
  );
  const resources = liveResources(projectId);
  const project = projects.find((item) => item.project_id === projectId);
  renderApp(response.bundle, resources, {
    offline: false,
    projectId,
    runId: response.bundle.run_id || runId,
    projects,
    runs: project?.runs ?? [response.bundle.run_id],
    exportsEnabled: true,
  });
}

async function api<T>(url: string, init?: RequestInit): Promise<T> {
  const response = await fetch(url, {
    ...init,
    headers: { Accept: "application/json", "Content-Type": "application/json", ...(init?.headers ?? {}) },
  });
  if (!response.ok) {
    let detail = `HTTP ${response.status}`;
    try {
      const body = await response.json();
      detail = typeof body.detail === "string" ? body.detail : JSON.stringify(body.detail ?? body);
    } catch {
      /* keep the status line */
    }
    throw new Error(detail);
  }
  return (await response.json()) as T;
}

// ---------------------------------------------------------------------------
// Shell
// ---------------------------------------------------------------------------
interface RenderOptions {
  offline: boolean;
  projectId: string;
  runId: string;
  projects: ProjectInfo[];
  runs: string[];
  exportsEnabled: boolean;
}

function shellHtml(options: RenderOptions, bundle: BundlePayload): string {
  const projectOptions = options.projects
    .map(
      (project) =>
        `<option value="${escapeHtml(project.project_id)}"${
          project.project_id === options.projectId ? " selected" : ""
        }>${escapeHtml(project.name || project.project_id)}</option>`,
    )
    .join("");
  const runOptions = options.runs
    .map(
      (run) =>
        `<option value="${escapeHtml(run)}"${run === options.runId ? " selected" : ""}>${escapeHtml(
          run,
        )}</option>`,
    )
    .join("");
  const colormapOptions = COLORMAP_NAMES.map(
    (name) => `<option value="${name}"${name === "viridis" ? " selected" : ""}>${name}</option>`,
  ).join("");
  return `
  <div class="app-shell">
    <header class="topbar">
      <div class="brand">
        <span class="brand-mark" aria-hidden="true"></span>
        <span class="brand-name">PhySim</span>
        <span class="brand-sub">viewer</span>
      </div>
      <div class="run-meta">
        <span class="meta-project">${escapeHtml(bundle.project_id)}</span>
        <span class="meta-sep">/</span>
        <span class="meta-run">${escapeHtml(bundle.run_id)}</span>
        <span class="status-pill ${bundle.status === "COMPLETED" ? "status-ok" : "status-warn"}">${escapeHtml(
          bundle.status,
        )}</span>
        ${options.offline ? '<span class="offline-badge">offline report</span>' : ""}
      </div>
      <div class="topbar-actions">
        ${
          options.projects.length
            ? `<label class="select-field"><span>Project</span><select id="project-select">${projectOptions}</select></label>
               <label class="select-field"><span>Run</span><select id="run-select">${runOptions}</select></label>`
            : `<span class="select-field"><span>Project</span><select disabled><option>${escapeHtml(
                bundle.project_id,
              )}</option></select></span>
               <span class="select-field"><span>Run</span><select disabled><option>${escapeHtml(
                 bundle.run_id,
               )}</option></select></span>`
        }
        <button id="export-button" class="btn btn-primary" ${
          options.exportsEnabled ? "" : "disabled"
        }>${options.exportsEnabled ? "Export HTML" : "Offline copy"}</button>
      </div>
    </header>
    <main class="workspace">
      <section class="viewer-panel" aria-label="Multi-mesh field viewer">
        <div class="viewer-toolbar">
          <label class="select-field grow"><span>Layer</span><select id="layer-select"></select></label>
          <label class="toggle" title="Overlay 1D/2D electrode or catalytic surface species (e.g. θ_Os) on top of the active bulk concentration field"><input type="checkbox" id="overlay-toggle" /><span>Surface overlay</span></label>
          <label class="select-field"><span>Colormap</span><select id="colormap-select">${colormapOptions}</select></label>
          <label class="toggle" title="Show triangle mesh edges"><input type="checkbox" id="wireframe-toggle" /><span>Wireframe</span></label>
          <label class="toggle" title="Overlay colour-coded subdomain/boundary/interface outlines and tag legend without hiding the concentration field"><input type="checkbox" id="bctags-toggle" /><span>BC tags</span></label>
          <button id="reset-view" class="btn btn-ghost" title="Reset camera">Reset view</button>
        </div>
        <div class="viewer-stage">
          <div id="viewer" class="viewer-canvas-host"></div>
          <div class="colorbar" id="colorbar">
            <div class="colorbar-head"><span id="colorbar-name">geometry</span><span id="colorbar-units"></span></div>
            <div class="colorbar-gradient" id="colorbar-gradient"></div>
            <div class="colorbar-labels"><span id="colorbar-min">0</span><span id="colorbar-max">1</span></div>
            <div class="colorbar-frame" id="colorbar-frame"></div>
          </div>
          <div class="probe-readout" id="probe-readout" hidden></div>
          <div class="status-chip" id="status-chip" hidden></div>
          <div id="tag-legend" class="tag-legend" hidden></div>
          <div id="viewer-loading" class="viewer-loading"><span class="spinner"></span>Loading field buffers…</div>
        </div>
        <div class="clip-controls">
          ${(["x", "y", "z"] as const)
            .map(
              (axis) => `
            <label class="clip-control">
              <span>Clip ${axis.toUpperCase()}</span>
              <input type="range" id="clip-${axis}" min="0" max="100" step="1" value="0" />
              <output id="clip-${axis}-value">off</output>
            </label>`,
            )
            .join("")}
        </div>
        <div class="timeline-panel">
          <button id="play-button" class="btn btn-icon" title="Play / pause (space)">▶</button>
          <input type="range" id="timeline-range" min="0" max="0" step="0.02" value="0" aria-label="Timeline" />
          <span id="time-readout" class="time-readout">—</span>
          <label class="select-field compact"><span>Speed</span>
            <select id="speed-select">
              <option value="0.5">0.5×</option>
              <option value="1" selected>1×</option>
              <option value="2">2×</option>
            </select>
          </label>
          <label class="toggle compact"><input type="checkbox" id="loop-toggle" checked /><span>Loop</span></label>
        </div>
      </section>
      <aside class="side-panel" aria-label="Analysis panel">
        <section class="card" id="diagnostics-card">
          <h2>Diagnostics</h2>
          <div id="diagnostics"></div>
        </section>
        <section class="card">
          <h2>Observables</h2>
          <div id="chart-observables" class="chart-host"></div>
        </section>
        <section class="card" id="sweep-card" hidden>
          <h2>Sweep</h2>
          <div id="chart-sweep" class="chart-host"></div>
        </section>
        <section class="card" id="pareto-card" hidden>
          <h2>Pareto frontier</h2>
          <div id="chart-pareto" class="chart-host"></div>
        </section>
        <section class="card">
          <h2>Equations</h2>
          <div id="equations" class="equations"></div>
        </section>
        <section class="card">
          <h2>Dimensionless numbers</h2>
          <div id="dimensionless"></div>
        </section>
        <section class="card" id="snapshots-card" hidden>
          <h2>Snapshots</h2>
          <div id="snapshots" class="snapshot-grid"></div>
        </section>
        <section class="card">
          <h2>Downloads</h2>
          <div id="downloads" class="downloads"></div>
        </section>
      </aside>
    </main>
    <div id="toast" class="toast" hidden></div>
  </div>`;
}

function disposeActiveView(): void {
  if (activeCleanup) {
    activeCleanup();
    activeCleanup = null;
  }
  if (currentScene) {
    currentScene.dispose();
    currentScene = null;
  }
}

function renderApp(bundle: BundlePayload, resources: ResourceSet, options: RenderOptions): void {
  // Every project/run switch must retire the previous interval, keydown
  // listener and WebGL resources before the DOM is replaced.
  disposeActiveView();
  const generation = ++renderGeneration;
  const root = document.getElementById("app");
  if (!root) return;
  root.innerHTML = shellHtml(options, bundle);
  document.title = `PhySim · ${bundle.project_id} · ${bundle.run_id}`;

  // Charts and static panels do not depend on WebGL.
  renderDiagnostics(byId("diagnostics"), bundle);
  renderLineChart(byId("chart-observables"), bundle.series ?? []);
  const sweepCard = byId("sweep-card");
  const paretoCard = byId("pareto-card");
  if (renderSweepPanel(byId("chart-sweep"), bundle)) {
    sweepCard.hidden = false;
  }
  if (renderParetoPanel(byId("chart-pareto"), bundle)) {
    paretoCard.hidden = false;
  }
  renderEquations(byId("equations"), bundle);
  renderDimensionless(byId("dimensionless"), bundle);
  renderDownloads(byId("downloads"), bundle, resources);
  renderSnapshots(bundle, resources, options);

  const layerOptions = layerChoices(bundle);
  const layerSelect = byId<HTMLSelectElement>("layer-select");
  layerSelect.innerHTML = layerOptions
    .map(
      (choice, index) =>
        `<option value="${escapeHtml(choice.value)}"${index === 0 ? " selected" : ""}>${escapeHtml(
          choice.label,
        )}</option>`,
    )
    .join("");
  if (!layerOptions.length) {
    byId("viewer-loading").textContent = "This bundle contains no fields to render.";
    return;
  }

  const host = byId("viewer");
  let scene: ViewerScene;
  try {
    scene = new ViewerScene(host, bundle, resources, {
      onProbe: (probe) => {
        if (generation === renderGeneration) showProbe(probe);
      },
      onTimeline: (timeline) => {
        if (generation !== renderGeneration) return;
        const slider = byId<HTMLInputElement>("timeline-range");
        slider.max = String(Math.max(timeline.frames - 1, 0));
        slider.step = timeline.frames > 1 ? "0.02" : "1";
        slider.disabled = timeline.frames <= 1;
      },
      onColorbar: (info) => {
        if (generation !== renderGeneration) return;
        byId("colorbar-name").textContent = info.name;
        byId("colorbar-units").textContent = info.units ? `[${info.units}]` : "";
        byId<HTMLElement>("colorbar-gradient").style.background = colormapCss(info.colormap);
        byId("colorbar-min").textContent = formatNumber(info.range[0]);
        byId("colorbar-max").textContent = formatNumber(info.range[1]);
        byId("colorbar-frame").textContent = info.frameLabel;
        byId("time-readout").textContent = info.frameLabel;
      },
      onStatus: (message) => {
        if (generation === renderGeneration) showStatus(message);
      },
    });
  } catch (error) {
    byId("viewer-loading").textContent = `WebGL is unavailable: ${(error as Error).message}`;
    return;
  }
  currentScene = scene;
  wireControls(scene, bundle, resources, options, layerOptions);

  void scene
    .load({ meshId: layerOptions[0].meshId, fieldName: layerOptions[0].fieldName })
    .then(() => {
      if (generation !== renderGeneration) return;
      // Belt and braces: the global `[hidden]` rule already wins over the
      // `.viewer-loading { display: flex }` class, but an inline display:none
      // keeps the overlay down even if a future stylesheet regresses.
      const loadingEl = byId("viewer-loading");
      loadingEl.hidden = true;
      loadingEl.style.display = "none";
      const slider = byId<HTMLInputElement>("timeline-range");
      slider.max = String(Math.max(scene.frameCount - 1, 0));
      slider.value = String(scene.currentFrame);
      if (scene.frameCount <= 1) {
        slider.disabled = true;
        byId("play-button").setAttribute("disabled", "true");
      }
      showTagLegend(bundle);
      if (window.PHYSIM_EMBEDDED_BUNDLE?.meta?.data_omitted) {
        showStatus(
          "Field buffers were omitted from this offline report to respect its size budget; geometry only.",
        );
      }
    })
    .catch((error: Error) => {
      if (generation !== renderGeneration) return;
      byId("viewer-loading").textContent = `Viewer failed: ${error.message}`;
    });
}

interface LayerChoice {
  value: string;
  meshId: string;
  fieldName: string;
  label: string;
}

function layerChoices(bundle: BundlePayload): LayerChoice[] {
  const visibleMeshes = new Set(
    Object.values(bundle.meshes)
      .filter((mesh) => mesh.metadata?.hidden !== true)
      .map((mesh) => mesh.mesh_id),
  );
  return bundle.fields
    .filter((field) => visibleMeshes.has(field.mesh_id))
    .map((field) => ({
      value: `${field.mesh_id}::${field.name}`,
      meshId: field.mesh_id,
      fieldName: field.name,
      label: `${prettyMesh(field.mesh_id)} · ${field.name}${field.units ? ` (${field.units})` : ""}`,
    }));
}

function prettyMesh(meshId: string): string {
  if (meshId === "whole_domain") return "Whole domain";
  if (meshId.startsWith("submesh_")) return `Subdomain · ${meshId.slice(8)}`;
  if (meshId.startsWith("surface_")) return `Surface · ${meshId.slice(8)}`;
  return meshId;
}

function wireControls(
  scene: ViewerScene,
  bundle: BundlePayload,
  resources: ResourceSet,
  options: RenderOptions,
  choices: LayerChoice[],
): void {
  const layerSelect = byId<HTMLSelectElement>("layer-select");
  layerSelect.addEventListener("change", () => {
    const choice = choices.find((item) => item.value === layerSelect.value);
    if (!choice) return;
    void scene.setActiveLayer(choice.meshId, choice.fieldName);
  });

  byId<HTMLInputElement>("overlay-toggle").addEventListener("change", (event) => {
    scene.setOverlay((event.target as HTMLInputElement).checked);
  });
  byId<HTMLSelectElement>("colormap-select").addEventListener("change", (event) => {
    scene.setColormap((event.target as HTMLSelectElement).value);
  });
  byId<HTMLInputElement>("wireframe-toggle").addEventListener("change", (event) => {
    scene.setWireframe((event.target as HTMLInputElement).checked);
  });
  byId<HTMLInputElement>("bctags-toggle").addEventListener("change", (event) => {
    scene.setBcTags((event.target as HTMLInputElement).checked);
    const legend = byId("tag-legend");
    legend.hidden = !(event.target as HTMLInputElement).checked || legend.childElementCount === 0;
  });
  byId("reset-view").addEventListener("click", () => scene.resetView());

  for (const axis of ["x", "y", "z"] as const) {
    const slider = byId<HTMLInputElement>(`clip-${axis}`);
    const output = byId(`clip-${axis}-value`);
    slider.addEventListener("input", () => {
      const percent = Number(slider.value);
      scene.setClipAxis(axis, percent / 100);
      output.textContent = percent === 0 ? "off" : `${percent}%`;
    });
    slider.addEventListener("dblclick", () => {
      slider.value = "0";
      scene.setClipAxis(axis, 0);
      output.textContent = "off";
    });
  }

  const playButton = byId<HTMLButtonElement>("play-button");
  const slider = byId<HTMLInputElement>("timeline-range");
  let playing = false;
  const setPlaying = (value: boolean): void => {
    playing = value;
    scene.setPlaying(value);
    slider.value = String(scene.currentFrame);
    playButton.textContent = value ? "⏸" : "▶";
    playButton.classList.toggle("active", value);
  };
  playButton.addEventListener("click", () => setPlaying(!playing));
  slider.addEventListener("input", () => {
    setPlaying(false);
    scene.setFrame(Number(slider.value));
  });
  byId<HTMLSelectElement>("speed-select").addEventListener("change", (event) => {
    scene.setSpeed(Number((event.target as HTMLSelectElement).value));
  });
  byId<HTMLInputElement>("loop-toggle").addEventListener("change", (event) => {
    scene.setLoop((event.target as HTMLInputElement).checked);
  });
  const playbackInterval = window.setInterval(() => {
    if (!currentScene) return;
    if (playing) {
      slider.value = String(currentScene.currentFrame);
      if (!currentScene.isPlaying) {
        playing = false;
        playButton.textContent = "▶";
        playButton.classList.remove("active");
      }
    }
  }, 90);
  const onKeyDown = (event: KeyboardEvent): void => {
    const target = event.target as HTMLElement | null;
    if (target && /^(INPUT|SELECT|TEXTAREA)$/.test(target.tagName)) return;
    if (event.code === "Space") {
      event.preventDefault();
      setPlaying(!playing);
    } else if (event.code === "ArrowRight") {
      setPlaying(false);
      scene.setFrame(scene.currentFrame + 1);
      slider.value = String(scene.currentFrame);
    } else if (event.code === "ArrowLeft") {
      setPlaying(false);
      scene.setFrame(scene.currentFrame - 1);
      slider.value = String(scene.currentFrame);
    }
  };
  window.addEventListener("keydown", onKeyDown);
  activeCleanup = () => {
    window.clearInterval(playbackInterval);
    window.removeEventListener("keydown", onKeyDown);
  };

  const projectSelect = document.getElementById("project-select") as HTMLSelectElement | null;
  const runSelect = document.getElementById("run-select") as HTMLSelectElement | null;
  if (projectSelect) {
    projectSelect.addEventListener("change", () => {
      void switchProject(projectSelect.value, options.projects);
    });
  }
  if (runSelect) {
    runSelect.addEventListener("change", () => {
      void switchRun(options.projectId, runSelect.value, options.projects);
    });
  }

  const exportButton = byId<HTMLButtonElement>("export-button");
  if (options.exportsEnabled) {
    exportButton.addEventListener("click", () => {
      void exportReport(exportButton, bundle, resources, options);
    });
  }
}

async function switchProject(projectId: string, projects: ProjectInfo[]): Promise<void> {
  const project = projects.find((item) => item.project_id === projectId);
  const runId = project?.last_run_id ?? project?.runs[0] ?? "";
  history.replaceState(null, "", `?project=${encodeURIComponent(projectId)}&run=${encodeURIComponent(runId)}`);
  await loadLiveBundle(projectId, runId, projects);
}

async function switchRun(projectId: string, runId: string, projects: ProjectInfo[]): Promise<void> {
  history.replaceState(null, "", `?project=${encodeURIComponent(projectId)}&run=${encodeURIComponent(runId)}`);
  await loadLiveBundle(projectId, runId, projects);
}

async function exportReport(
  button: HTMLButtonElement,
  bundle: BundlePayload,
  resources: ResourceSet,
  options: RenderOptions,
): Promise<void> {
  button.disabled = true;
  const original = button.textContent;
  button.textContent = "Rendering…";
  try {
    const response = await api<{ html_path: string; size_bytes: number }>(
      `/api/projects/${encodeURIComponent(options.projectId)}/export-html`,
      { method: "POST", body: JSON.stringify({ run_id: bundle.run_id }) },
    );
    const size = (response.size_bytes / (1024 * 1024)).toFixed(2);
    const url = resources.url("viz/report.html");
    showToast(
      `Offline report ready · ${size} MB · <a href="${url}" download="report.html">download</a>`,
    );
  } catch (error) {
    showToast(`Export failed: ${escapeHtml((error as Error).message)}`, true);
  } finally {
    button.disabled = false;
    button.textContent = original;
  }
}

function renderSnapshots(
  bundle: BundlePayload,
  resources: ResourceSet,
  options: RenderOptions,
): void {
  const card = byId("snapshots-card");
  const container = byId("snapshots");
  const snapshots = (bundle.diagnostics.snapshots ?? []).filter(Boolean);
  if (options.offline || !snapshots.length) {
    card.hidden = true;
    return;
  }
  container.replaceChildren();
  for (const name of snapshots) {
    const path = `viz/${name}`;
    const figure = document.createElement("figure");
    const image = document.createElement("img");
    image.src = resources.url(path);
    image.alt = name;
    image.loading = "lazy";
    const caption = document.createElement("figcaption");
    caption.textContent = name;
    figure.append(image, caption);
    container.appendChild(figure);
  }
  card.hidden = false;
}

function showTagLegend(bundle: BundlePayload): void {
  const tags = bundle.diagnostics.geometry?.tags ?? {};
  const groups = [
    ["Subdomain", tags.subdomain ?? {}],
    ["Boundary", tags.boundary ?? {}],
    ["Interface", tags.interface ?? {}],
  ] as const;
  const legend = byId("tag-legend");
  legend.replaceChildren();
  for (const [label, entries] of groups) {
    const names = Object.entries(entries);
    if (!names.length) continue;
    const group = document.createElement("div");
    group.className = "tag-group";
    const heading = document.createElement("span");
    heading.className = "tag-group-label";
    heading.textContent = label;
    group.appendChild(heading);
    for (const [name, tag] of names) {
      const item = document.createElement("span");
      item.className = "tag-chip";
      const swatch = document.createElement("span");
      swatch.className = "tag-swatch";
      swatch.style.background = tagColorCss(Number(tag));
      const text = document.createElement("span");
      text.textContent = `${name} · ${tag}`;
      item.append(swatch, text);
      group.appendChild(item);
    }
    legend.appendChild(group);
  }
  const bcToggle = document.getElementById("bctags-toggle") as HTMLInputElement | null;
  legend.hidden = !bcToggle?.checked || legend.childElementCount === 0;
}

function showProbe(probe: ProbeInfo | null): void {
  const readout = byId("probe-readout");
  if (!probe) {
    readout.hidden = true;
    return;
  }
  const value =
    probe.value === null
      ? "no field"
      : `${formatNumber(probe.value)}${probe.units ? ` ${escapeHtml(probe.units)}` : ""}`;
  const position = probe.position.map((value) => formatNumber(value)).join(", ");
  readout.innerHTML = `<b>${escapeHtml(probe.fieldName || probe.meshLabel)}</b> = ${value}<span class="probe-meta">${escapeHtml(
    probe.meshLabel,
  )}${probe.tag !== null ? ` · tag ${probe.tag}` : ""} · (${position})</span>`;
  readout.hidden = false;
}

function showStatus(message: string): void {
  const chip = byId("status-chip");
  chip.textContent = message;
  chip.hidden = false;
  window.clearTimeout(statusTimer);
  statusTimer = window.setTimeout(() => {
    if (document.body.contains(chip)) chip.hidden = true;
  }, 6000);
}

function showToast(html: string, error = false): void {
  const toast = byId("toast");
  toast.innerHTML = html;
  toast.classList.toggle("toast-error", error);
  toast.hidden = false;
  window.setTimeout(() => {
    if (document.body.contains(toast)) toast.hidden = true;
  }, 9000);
}

function renderFatal(message: string): void {
  const root = document.getElementById("app");
  if (!root) return;
  root.innerHTML = `<div class="fatal"><h1>Viewer unavailable</h1><p>${escapeHtml(
    message,
  )}</p><p class="fatal-hint">Start the viewer with <code>viz_publish</code>, or export a self-contained report with <code>viz_export_html</code>.</p></div>`;
}

function formatNumber(value: number): string {
  if (!Number.isFinite(value)) return "—";
  const magnitude = Math.abs(value);
  if (magnitude === 0) return "0";
  if (magnitude < 1e-3 || magnitude >= 1e5) return value.toExponential(2);
  return value.toPrecision(4);
}

function escapeHtml(value: string): string {
  return String(value)
    .replace(/&/g, "&amp;")
    .replace(/</g, "&lt;")
    .replace(/>/g, "&gt;")
    .replace(/"/g, "&quot;");
}

function byId<T extends HTMLElement = HTMLElement>(id: string): T {
  const element = document.getElementById(id);
  if (!element) throw new Error(`viewer element #${id} is missing`);
  return element as T;
}

void boot();
