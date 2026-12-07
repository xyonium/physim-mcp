/**
 * Charts & analysis panel: two interchangeable engines over one data model.
 *
 * **SVG engine (always available).**  The design brief allows either
 * ``plotly.js-dist-min`` or "a clean lightweight SVG/Canvas interactive chart".
 * The hand-written SVG implementation keeps the committed static bundle — and
 * therefore an offline ``report.html`` — small enough to honour a
 * sub-megabyte export budget, while still providing a genuinely interactive
 * experience:
 *
 * * observables: axes, grids, legend, hover crosshair + tooltip;
 * * sweep: 2-D heatmap or 1-D scatter with hover highlight, rich tooltip,
 *   click-to-pin inspection card, wheel zoom, drag pan and double-click/reset;
 * * Pareto frontier: same interactions with muted design points and an
 *   emphasised frontier.
 *
 * **Plotly.js engine (optional, additive).**  When ``window.Plotly`` exists —
 * the live viewer loads ``/assets/plotly.min.js`` and a generous offline export
 * embeds the same file — every panel *also* renders a real Plotly chart with a
 * dark responsive layout, hover spike lines and the full modebar (box zoom,
 * pan, reset, PNG download).  ``plotly_click`` is wired to the very same
 * ``renderInspectCard`` so clicking any point/cell pins the inspection card and
 * highlights the matching SVG mark.  Lean (<2 MB) exports drop the Plotly
 * payload in the size-budget ladder and silently keep the SVG engine, which is
 * why Plotly must never be the *only* renderer.
 *
 * All tooltip/inspection content is built with ``document.createElement`` and
 * ``textContent`` — never ``innerHTML`` — so solver-supplied names cannot inject
 * markup.  KaTeX renders the symbolic equations.
 */

import katex from "katex";

import type { BundlePayload, ResourceSet, SeriesRecord, TableRecord } from "./types";

const SVG_NS = "http://www.w3.org/2000/svg";
const PALETTE = ["#38bdf8", "#a78bfa", "#f472b6", "#facc15", "#34d399", "#fb7185", "#60a5fa"];

const RESERVED_COLUMNS = new Set(["index", "status", "ok", "error"]);

type Row = Record<string, unknown>;

function svgElement<K extends keyof SVGElementTagNameMap>(
  tag: K,
  attributes: Record<string, string | number> = {},
): SVGElementTagNameMap[K] {
  const element = document.createElementNS(SVG_NS, tag);
  for (const [name, value] of Object.entries(attributes)) {
    element.setAttribute(name, String(value));
  }
  return element;
}

function formatNumber(value: number): string {
  if (!Number.isFinite(value)) return "—";
  const magnitude = Math.abs(value);
  if (magnitude === 0) return "0";
  if (magnitude < 1e-3 || magnitude >= 1e5) return value.toExponential(2);
  if (magnitude < 1) return value.toPrecision(3);
  return value.toPrecision(4);
}

function nearestIndex(values: number[], target: number): number {
  if (!values.length) return 0;
  let best = 0;
  let bestDistance = Number.POSITIVE_INFINITY;
  for (let index = 0; index < values.length; index += 1) {
    const distance = Math.abs(values[index] - target);
    if (distance < bestDistance) {
      bestDistance = distance;
      best = index;
    }
  }
  return best;
}

function ticks(domain: [number, number], count = 5): number[] {
  const [low, high] = domain;
  if (!Number.isFinite(low) || !Number.isFinite(high) || low === high) {
    return [low];
  }
  const rawStep = (high - low) / Math.max(count - 1, 1);
  const magnitude = 10 ** Math.floor(Math.log10(Math.abs(rawStep) || 1));
  const residual = rawStep / magnitude;
  const step = (residual >= 7.5 ? 10 : residual >= 3.5 ? 5 : residual >= 1.5 ? 2 : 1) * magnitude;
  const start = Math.ceil(low / step) * step;
  const values: number[] = [];
  for (let value = start; value <= high + step * 1e-6; value += step) {
    values.push(Number(value.toPrecision(12)));
  }
  return values.length ? values : [low, high];
}

function withDomain(values: number[]): [number, number] {
  const finite = values.filter((value) => Number.isFinite(value));
  if (!finite.length) return [0, 1];
  let low = Math.min(...finite);
  let high = Math.max(...finite);
  if (low === high) {
    const pad = Math.abs(low) * 0.1 || 1;
    low -= pad;
    high += pad;
  } else {
    const pad = (high - low) * 0.06;
    low -= pad;
    high += pad;
  }
  return [low, high];
}

// ---------------------------------------------------------------------------
// Canvas + axes
// ---------------------------------------------------------------------------
interface PlotCanvas {
  svg: SVGSVGElement;
  plot: SVGGElement;
  width: number;
  height: number;
  left: number;
  top: number;
  innerWidth: number;
  innerHeight: number;
}

interface Axes {
  x: (value: number) => number;
  y: (value: number) => number;
}

interface PlotFrame extends PlotCanvas, Axes {
  xDomain: [number, number];
  yDomain: [number, number];
}

function createCanvas(host: HTMLElement, title: string | undefined, height: number): PlotCanvas {
  const width = 660;
  const margin = { top: title ? 34 : 18, right: 18, bottom: 46, left: 62 };
  const innerWidth = width - margin.left - margin.right;
  const innerHeight = height - margin.top - margin.bottom;
  const svg = svgElement("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "chart-svg",
    role: "img",
    "aria-label": `${title ?? "analysis"} chart`,
  });
  svg.style.width = "100%";
  svg.style.height = "auto";
  if (title) {
    const titleElement = svgElement("text", { x: 16, y: 21, class: "chart-title" });
    titleElement.textContent = title;
    svg.appendChild(titleElement);
  }
  const plot = svgElement("g", {
    transform: `translate(${margin.left} ${margin.top})`,
  });
  svg.appendChild(plot);
  host.appendChild(svg);
  return {
    svg,
    plot,
    width,
    height,
    left: margin.left,
    top: margin.top,
    innerWidth,
    innerHeight,
  };
}

/** Draw grid, ticks and axis labels into an already-cleared plot group. */
function drawAxes(
  canvas: PlotCanvas,
  xDomain: [number, number],
  yDomain: [number, number],
  xLabel: string,
  yLabel: string,
): Axes {
  const x = (value: number): number =>
    ((value - xDomain[0]) / (xDomain[1] - xDomain[0] || 1)) * canvas.innerWidth;
  const y = (value: number): number =>
    canvas.innerHeight -
    ((value - yDomain[0]) / (yDomain[1] - yDomain[0] || 1)) * canvas.innerHeight;
  for (const value of ticks(yDomain, 5)) {
    const position = y(value);
    canvas.plot.appendChild(
      svgElement("line", {
        x1: 0,
        x2: canvas.innerWidth,
        y1: position,
        y2: position,
        class: "chart-grid",
      }),
    );
    const label = svgElement("text", {
      x: -10,
      y: position + 4,
      class: "chart-tick",
      "text-anchor": "end",
    });
    label.textContent = formatNumber(value);
    canvas.plot.appendChild(label);
  }
  for (const value of ticks(xDomain, 6)) {
    const position = x(value);
    canvas.plot.appendChild(
      svgElement("line", {
        x1: position,
        x2: position,
        y1: 0,
        y2: canvas.innerHeight,
        class: "chart-grid",
      }),
    );
    const label = svgElement("text", {
      x: position,
      y: canvas.innerHeight + 18,
      class: "chart-tick",
      "text-anchor": "middle",
    });
    label.textContent = formatNumber(value);
    canvas.plot.appendChild(label);
  }
  const xTitle = svgElement("text", {
    x: canvas.innerWidth / 2,
    y: canvas.innerHeight + 38,
    class: "chart-axis-label",
    "text-anchor": "middle",
  });
  xTitle.textContent = xLabel;
  canvas.plot.appendChild(xTitle);
  const yTitle = svgElement("text", {
    x: -42,
    y: canvas.innerHeight / 2,
    class: "chart-axis-label",
    "text-anchor": "middle",
    transform: `rotate(-90 -42 ${canvas.innerHeight / 2})`,
  });
  yTitle.textContent = yLabel;
  canvas.plot.appendChild(yTitle);
  return { x, y };
}

function seriesLines(frame: PlotFrame, series: SeriesRecord[]): void {
  series.forEach((item, index) => {
    if (item.x.length < 2) return;
    const points = item.x
      .map((value, point) => `${frame.x(value).toFixed(2)},${frame.y(item.y[point]).toFixed(2)}`)
      .join(" ");
    frame.plot.appendChild(
      svgElement("polyline", {
        points,
        class: "chart-series",
        stroke: PALETTE[index % PALETTE.length],
        "stroke-dasharray": item.name.includes("along sweep") ? "5 4" : "",
      }),
    );
    if (item.x.length <= 14) {
      item.x.forEach((value, point) => {
        frame.plot.appendChild(
          svgElement("circle", {
            cx: frame.x(value),
            cy: frame.y(item.y[point]),
            r: 2.6,
            fill: PALETTE[index % PALETTE.length],
            class: "chart-point",
          }),
        );
      });
    }
  });
}

function addLegend(host: HTMLElement, names: string[]): void {
  const legend = document.createElement("div");
  legend.className = "chart-legend";
  names.forEach((name, index) => {
    const chip = document.createElement("span");
    chip.className = "legend-chip";
    const dot = document.createElement("i");
    dot.style.background = PALETTE[index % PALETTE.length];
    chip.appendChild(dot);
    chip.appendChild(document.createTextNode(name));
    legend.appendChild(chip);
  });
  host.appendChild(legend);
}

function placeholder(message: string): HTMLElement {
  const element = document.createElement("p");
  element.className = "chart-empty";
  element.textContent = message;
  return element;
}

function createChartToolbar(host: HTMLElement, onReset: () => void): void {
  const toolbar = document.createElement("div");
  toolbar.className = "chart-toolbar";
  const hint = document.createElement("span");
  hint.className = "chart-hint";
  hint.textContent = "Wheel zooms · drag pans · click inspects · double-click resets";
  const resetButton = document.createElement("button");
  resetButton.type = "button";
  resetButton.className = "chart-reset";
  resetButton.textContent = "Reset view";
  resetButton.addEventListener("click", onReset);
  toolbar.append(hint, resetButton);
  host.appendChild(toolbar);
}

interface InspectCardOptions {
  title: string;
  badge: string;
  accent?: boolean;
  details: Array<[string, string]>;
  onClear: () => void;
}

function renderInspectCard(container: HTMLElement, options: InspectCardOptions | null): void {
  container.replaceChildren();
  if (!options) {
    container.hidden = true;
    return;
  }
  const head = document.createElement("div");
  head.className = "chart-inspect-head";
  const title = document.createElement("span");
  title.className = "chart-inspect-title";
  title.textContent = options.title;
  const badge = document.createElement("span");
  badge.className = `chart-inspect-badge${options.accent ? " accent" : ""}`;
  badge.textContent = options.badge;
  const clear = document.createElement("button");
  clear.type = "button";
  clear.className = "chart-inspect-clear";
  clear.textContent = "Clear";
  clear.addEventListener("click", options.onClear);
  head.append(title, badge, clear);
  const grid = document.createElement("div");
  grid.className = "chart-inspect-grid";
  for (const [label, value] of options.details) {
    const keyElement = document.createElement("span");
    keyElement.className = "inspect-key";
    keyElement.textContent = label;
    const valueElement = document.createElement("span");
    valueElement.className = "inspect-value";
    valueElement.textContent = value;
    grid.append(keyElement, valueElement);
  }
  container.append(head, grid);
  container.hidden = false;
}

function appendTooltipRow(container: HTMLElement, label: string, value: string): void {
  const row = document.createElement("div");
  row.className = "tooltip-row";
  const name = document.createElement("span");
  name.textContent = label;
  const content = document.createElement("b");
  content.textContent = value;
  row.append(name, content);
  container.appendChild(row);
}

// ---------------------------------------------------------------------------
// Optional Plotly.js engine
//
// ``plotly.js-dist-min`` is ~4.7 MB on disk / ~1.4 MB gzipped.  Shipping it is
// optional by design: the live viewer references ``/assets/plotly.min.js`` and
// a generous offline export embeds it, while a lean export drops it and every
// panel keeps working through the SVG engine.  Plotly is therefore strictly
// additive — it never replaces the SVG chart, the toolbar or the inspect card.
// ---------------------------------------------------------------------------
declare global {
  interface Window {
    /** Plotly.js global installed by ``/assets/plotly.min.js`` (or the offline payload). */
    Plotly?: any;
  }
}

const PLOTLY_FONT = '"Inter", "Segoe UI", system-ui, sans-serif';
const PLOTLY_GRID = "rgba(148, 163, 184, 0.16)";
const PLOTLY_AXIS_LINE = "rgba(148, 163, 184, 0.35)";

interface PlotlyPanel {
  library: any;
  wrapper: HTMLElement;
  container: HTMLElement;
}

interface PlotlyEventPoint {
  customdata?: unknown;
  x?: unknown;
  y?: unknown;
  pointIndex?: number;
  pointNumber?: number;
  curveNumber?: number;
}

function plotlyLibrary(): any | null {
  if (typeof window === "undefined") return null;
  const library = window.Plotly;
  return library && typeof library.newPlot === "function" ? library : null;
}

function plotlyAxis(title: string): Record<string, unknown> {
  return {
    title: { text: title, font: { size: 11, color: "#94a3b8" } },
    gridcolor: PLOTLY_GRID,
    zerolinecolor: "rgba(148, 163, 184, 0.28)",
    linecolor: PLOTLY_AXIS_LINE,
    tickcolor: PLOTLY_AXIS_LINE,
    ticks: "outside",
    tickfont: { size: 10, color: "#94a3b8", family: PLOTLY_FONT },
    showline: true,
    showspikes: true,
    spikemode: "across",
    spikesnap: "cursor",
    spikethickness: 1,
    spikedash: "dot",
    spikecolor: "#38bdf8",
    automargin: true,
  };
}

/** Dark, responsive Plotly layout shared by every panel. */
function plotlyLayout(
  title: string,
  xLabel: string,
  yLabel: string,
  hovermode: "closest" | "x unified" = "closest",
): Record<string, unknown> {
  return {
    autosize: true,
    margin: { l: 62, r: 20, t: 38, b: 48 },
    paper_bgcolor: "rgba(0, 0, 0, 0)",
    plot_bgcolor: "rgba(11, 18, 32, 0.55)",
    font: { family: PLOTLY_FONT, size: 11, color: "#cbd5e1" },
    title: {
      text: title,
      x: 0,
      xanchor: "left",
      font: { size: 12, color: "#e6edf7", family: PLOTLY_FONT },
    },
    hovermode,
    hoverlabel: {
      bgcolor: "#0f172a",
      bordercolor: "#1f2c42",
      font: { color: "#e2e8f0", size: 11, family: PLOTLY_FONT },
    },
    legend: {
      orientation: "h",
      x: 0,
      y: 1.08,
      bgcolor: "rgba(0, 0, 0, 0)",
      font: { size: 10, color: "#94a3b8", family: PLOTLY_FONT },
    },
    xaxis: plotlyAxis(xLabel),
    yaxis: plotlyAxis(yLabel),
  };
}

/** Modebar: box zoom, pan, zoom in/out, autoscale, reset and PNG download. */
function plotlyConfig(filename: string): Record<string, unknown> {
  return {
    responsive: true,
    displaylogo: false,
    displayModeBar: true,
    scrollZoom: true,
    doubleClick: "reset",
    modeBarButtonsToRemove: ["lasso2d", "select2d"],
    toImageButtonOptions: {
      format: "png",
      filename,
      width: 1280,
      height: 820,
      scale: 2,
    },
  };
}

/** Create the Plotly host (with a caption) and append it at the current position. */
function createPlotlyPanel(host: HTMLElement, label: string): PlotlyPanel | null {
  const library = plotlyLibrary();
  if (!library) return null;
  const wrapper = document.createElement("div");
  wrapper.className = "chart-plotly-block";
  const caption = document.createElement("p");
  caption.className = "chart-plotly-caption";
  caption.textContent = "Plotly.js · box zoom / pan / reset / PNG in the modebar";
  const container = document.createElement("div");
  container.className = "chart-plotly";
  container.setAttribute("role", "img");
  container.setAttribute("aria-label", `${label} (Plotly.js interactive chart)`);
  container.dataset.engine = "plotly";
  wrapper.append(caption, container);
  host.appendChild(wrapper);
  return { library, wrapper, container };
}

function renderPlotlyPanel(
  panel: PlotlyPanel,
  figure: { data: unknown[]; layout: Record<string, unknown> },
  height: number,
  filename: string,
  onPoint: ((point: PlotlyEventPoint) => void) | null,
): void {
  const layout = { ...figure.layout, autosize: true, height };
  const attach = (graph: any): void => {
    if (!onPoint || !graph || typeof graph.on !== "function") return;
    graph.on("plotly_click", (event: { points?: PlotlyEventPoint[] }) => {
      const point = event?.points?.[0];
      if (point) onPoint(point);
    });
  };
  let pending: any;
  try {
    pending = panel.library.newPlot(
      panel.container,
      figure.data,
      layout,
      plotlyConfig(filename),
    );
  } catch {
    panel.wrapper.remove();
    return;
  }
  if (pending && typeof pending.then === "function") {
    pending
      .then(attach)
      .catch(() => {
        panel.wrapper.remove();
      });
  } else {
    attach(pending);
  }
}

/** Plotly traces for the observable time series (one line per scalar series). */
function plotlySeriesFigure(
  series: SeriesRecord[],
  xLabel: string,
  yLabel: string,
): { data: unknown[]; layout: Record<string, unknown> } {
  const data = series.map((item, index) => ({
    type: "scatter",
    mode: item.x.length <= 80 ? "lines+markers" : "lines",
    name: item.name,
    x: item.x,
    y: item.y,
    line: {
      width: 2,
      color: PALETTE[index % PALETTE.length],
      dash: item.name.includes("along sweep") ? "dash" : "solid",
    },
    marker: { size: 4, color: PALETTE[index % PALETTE.length] },
    hovertemplate: "%{y:.4g}<extra>" + item.name.replace(/</g, "&lt;") + "</extra>",
  }));
  return {
    data,
    layout: plotlyLayout("Time-series observables · Plotly.js", xLabel, yLabel, "x unified"),
  };
}

/** Plotly traces for a sweep heatmap or a scatter/Pareto panel. */
function plotlySweepFigure(spec: InteractiveChartSpec): {
  data: unknown[];
  layout: Record<string, unknown>;
  resolve: (point: PlotlyEventPoint) => ChartDatum | null;
} {
  const byKey = new Map<string, ChartDatum>(
    [...(spec.background ?? []), ...spec.primary].map((datum) => [datum.key, datum]),
  );
  const layout = plotlyLayout(spec.title, spec.xLabel, spec.yLabel);
  const cells = spec.heatmap?.cells ?? [];
  if (spec.heatmap && cells.length) {
    const xs = [...new Set(cells.map((cell) => cell.x))].sort((first, second) => first - second);
    const ys = [...new Set(cells.map((cell) => cell.y))].sort((first, second) => first - second);
    const xIndex = new Map<number, number>(xs.map((value, index) => [value, index]));
    const yIndex = new Map<number, number>(ys.map((value, index) => [value, index]));
    const z: Array<Array<number | null>> = ys.map(() => xs.map(() => null));
    const keys: Array<Array<string | null>> = ys.map(() => xs.map(() => null));
    const texts: Array<Array<string | null>> = ys.map(() => xs.map(() => null));
    for (const cell of cells) {
      const column = xIndex.get(cell.x);
      const row = yIndex.get(cell.y);
      if (column === undefined || row === undefined) continue;
      z[row][column] = cell.value;
      keys[row][column] = cell.key;
      texts[row][column] = cell.title;
    }
    const data = [
      {
        type: "heatmap",
        x: xs,
        y: ys,
        z,
        customdata: keys,
        text: texts,
        colorscale: "Viridis",
        zmin: spec.heatmap.low,
        zmax: spec.heatmap.high,
        hoverongaps: false,
        hovertemplate: "%{text}<br>%{z:.4g}<extra></extra>",
        colorbar: {
          thickness: 10,
          len: 0.85,
          tickfont: { size: 9, color: "#94a3b8" },
          outlinewidth: 0,
        },
      },
    ];
    const resolve = (point: PlotlyEventPoint): ChartDatum | null => {
      if (typeof point.customdata === "string") {
        const datum = byKey.get(point.customdata);
        if (datum) return datum;
      }
      const column = xIndex.get(Number(point.x));
      const row = yIndex.get(Number(point.y));
      if (column === undefined || row === undefined) return null;
      const key = keys[row][column];
      return key ? byKey.get(key) ?? null : null;
    };
    return { data, layout, resolve };
  }

  const background = spec.background ?? [];
  const primary = spec.primary;
  const data: unknown[] = [];
  if (background.length) {
    data.push({
      type: "scatter",
      mode: "markers",
      name: spec.legend[0] ?? "design points",
      x: background.map((datum) => datum.x),
      y: background.map((datum) => datum.y),
      text: background.map((datum) => datum.title),
      customdata: background.map((datum) => datum.key),
      marker: { size: 8, color: "rgba(148, 163, 184, 0.55)" },
      hovertemplate: "%{text}<extra></extra>",
    });
  }
  if (spec.connectPrimary && primary.length > 1) {
    const ordered = [...primary].sort((first, second) => first.x - second.x);
    data.push({
      type: "scatter",
      mode: "lines",
      name: "front",
      x: ordered.map((datum) => datum.x),
      y: ordered.map((datum) => datum.y),
      line: { color: "#f472b6", width: 1.6, dash: "dot" },
      hoverinfo: "skip",
      showlegend: false,
    });
  }
  data.push({
    type: "scatter",
    mode: "markers",
    name: spec.legend[spec.legend.length - 1] ?? "samples",
    x: primary.map((datum) => datum.x),
    y: primary.map((datum) => datum.y),
    text: primary.map((datum) => datum.title),
    customdata: primary.map((datum) => datum.key),
    marker: {
      size: primary.map((datum) => (datum.accent ? 12 : 9)),
      color: primary.map((datum) => (datum.accent ? "#f472b6" : PALETTE[0])),
      line: { width: 1, color: "#0b1220" },
    },
    hovertemplate: "%{text}<extra></extra>",
  });
  const resolve = (point: PlotlyEventPoint): ChartDatum | null => {
    const key = typeof point.customdata === "string" ? point.customdata : "";
    return key ? byKey.get(key) ?? null : null;
  };
  return { data, layout, resolve };
}

// ---------------------------------------------------------------------------
// Observable time-series chart
// ---------------------------------------------------------------------------
/** Fully interactive multi-series line chart (observable time series). */
export function renderLineChart(host: HTMLElement, allSeries: SeriesRecord[]): void {
  const scalar = allSeries.filter(
    (item) => !item.name.includes(" vs ") && !item.name.includes("along sweep"),
  );
  const series = (scalar.length ? scalar : allSeries).slice(0, 5);
  host.replaceChildren();
  if (!series.length || !series.some((item) => item.x.length)) {
    host.appendChild(placeholder("No scalar observables were recorded for this run."));
    return;
  }
  const xLabel = series[0].x_label || "sample";
  const yLabel = series[0].units || series[0].y_label || "value";
  const initialX = withDomain(series.flatMap((item) => item.x));
  const initialY = withDomain(series.flatMap((item) => item.y));
  let xDomain: [number, number] = [initialX[0], initialX[1]];
  let yDomain: [number, number] = [initialY[0], initialY[1]];
  let axes: Axes = { x: () => 0, y: () => 0 };

  const canvas = createCanvas(host, "Time-series observables", 320);
  createChartToolbar(host, () => resetView());
  // Optional Plotly twin of the SVG chart, inserted straight below the toolbar
  // so its click-to-inspect card renders under the chart the user just clicked.
  const plotlyPanel = createPlotlyPanel(host, "Time-series observables");
  const tooltip = document.createElement("div");
  tooltip.className = "chart-tooltip";
  tooltip.hidden = true;
  host.appendChild(tooltip);
  const inspect = document.createElement("div");
  inspect.className = "chart-inspect";
  inspect.hidden = true;
  host.appendChild(inspect);

  let crosshair: SVGLineElement | null = null;
  let hoveredDataX: number | null = null;
  let pinned: { xValue: number } | null = null;
  let dragging = false;
  let dragMoved = false;
  let dragStartX = 0;
  let dragStartY = 0;
  let dragDomains: { x: [number, number]; y: [number, number] } | null = null;

  function frame(): PlotFrame {
    return { ...canvas, ...axes, xDomain, yDomain };
  }

  function nearestSample(dataX: number): number {
    const primary = series.find((item) => item.x.length) ?? series[0];
    if (!primary.x.length) return dataX;
    return primary.x[nearestIndex(primary.x, dataX)];
  }

  function renderInspection(): void {
    if (!pinned) {
      renderInspectCard(inspect, null);
      return;
    }
    const details: Array<[string, string]> = [["Sample", formatNumber(pinned.xValue)]];
    for (const item of series) {
      details.push([
        item.name,
        formatNumber(item.y[nearestIndex(item.x, pinned.xValue)]),
      ]);
    }
    renderInspectCard(inspect, {
      title: `Signal sample · ${xLabel} = ${formatNumber(pinned.xValue)}`,
      badge: "signal sample",
      details,
      onClear: () => {
        pinned = null;
        renderInspection();
      },
    });
  }

  function updateCrosshair(): void {
    if (!crosshair) return;
    if (hoveredDataX === null) {
      crosshair.style.display = "none";
      return;
    }
    const position = axes.x(hoveredDataX);
    crosshair.setAttribute("x1", String(position));
    crosshair.setAttribute("x2", String(position));
    crosshair.style.display = "";
  }

  function showTooltip(event: PointerEvent, xValue: number): void {
    tooltip.replaceChildren();
    const heading = document.createElement("div");
    heading.className = "tooltip-heading";
    heading.textContent = `${xLabel} = ${formatNumber(xValue)}`;
    tooltip.appendChild(heading);
    for (const item of series) {
      appendTooltipRow(
        tooltip,
        item.name,
        formatNumber(item.y[nearestIndex(item.x, xValue)]),
      );
    }
    tooltip.hidden = false;
    const hostRect = host.getBoundingClientRect();
    tooltip.style.left = `${Math.max(
      0,
      Math.min(event.clientX - hostRect.left + 14, host.clientWidth - 230),
    )}px`;
    tooltip.style.top = `${Math.max(event.clientY - hostRect.top + 12, 0)}px`;
  }

  interface LocalPoint {
    px: number;
    py: number;
    dataX: number;
    dataY: number;
  }

  function localPointer(event: PointerEvent | WheelEvent): LocalPoint | null {
    const rect = canvas.svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const svgX = ((event.clientX - rect.left) / rect.width) * canvas.width;
    const svgY = ((event.clientY - rect.top) / rect.height) * canvas.height;
    const px = svgX - canvas.left;
    const py = svgY - canvas.top;
    if (
      px < -4 ||
      py < -4 ||
      px > canvas.innerWidth + 4 ||
      py > canvas.innerHeight + 4
    ) {
      return null;
    }
    return {
      px,
      py,
      dataX: xDomain[0] + (px / canvas.innerWidth) * (xDomain[1] - xDomain[0]),
      dataY: yDomain[1] - (py / canvas.innerHeight) * (yDomain[1] - yDomain[0]),
    };
  }

  function onPointerMove(event: PointerEvent): void {
    if (dragging) return;
    const point = localPointer(event);
    if (!point) {
      hoveredDataX = null;
      tooltip.hidden = true;
      updateCrosshair();
      return;
    }
    const xValue = nearestSample(point.dataX);
    hoveredDataX = xValue;
    updateCrosshair();
    showTooltip(event, xValue);
  }

  function onPointerLeave(): void {
    if (dragging) return;
    hoveredDataX = null;
    tooltip.hidden = true;
    updateCrosshair();
  }

  function onWheel(event: WheelEvent): void {
    event.preventDefault();
    const point = localPointer(event);
    if (!point) return;
    const factor = event.deltaY > 0 ? 1.3 : 0.77;
    xDomain = zoomDomain(xDomain, point.dataX, factor);
    yDomain = zoomDomain(yDomain, point.dataY, factor);
    hoveredDataX = null;
    tooltip.hidden = true;
    draw();
  }

  function onPointerDown(event: PointerEvent): void {
    if (event.button !== 0) return;
    dragging = true;
    dragMoved = false;
    dragStartX = event.clientX;
    dragStartY = event.clientY;
    dragDomains = { x: [xDomain[0], xDomain[1]], y: [yDomain[0], yDomain[1]] };
    hoveredDataX = null;
    tooltip.hidden = true;

    const onMove = (moveEvent: PointerEvent): void => {
      if (!dragDomains) return;
      const deltaX = moveEvent.clientX - dragStartX;
      const deltaY = moveEvent.clientY - dragStartY;
      if (!dragMoved && Math.hypot(deltaX, deltaY) < 4) return;
      dragMoved = true;
      const rect = canvas.svg.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const plotHeight = rect.height * (canvas.innerHeight / canvas.height);
      const xSpan = dragDomains.x[1] - dragDomains.x[0];
      const ySpan = dragDomains.y[1] - dragDomains.y[0];
      xDomain = [
        dragDomains.x[0] - (deltaX / rect.width) * xSpan,
        dragDomains.x[1] - (deltaX / rect.width) * xSpan,
      ];
      yDomain = [
        dragDomains.y[0] + (deltaY / (plotHeight || 1)) * ySpan,
        dragDomains.y[1] + (deltaY / (plotHeight || 1)) * ySpan,
      ];
      draw();
    };
    const onUp = (upEvent: PointerEvent): void => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      dragging = false;
      if (!dragMoved) {
        const point = localPointer(upEvent);
        if (point) {
          pinned = { xValue: nearestSample(point.dataX) };
          renderInspection();
        }
      }
      dragDomains = null;
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  }

  function resetView(): void {
    xDomain = [initialX[0], initialX[1]];
    yDomain = [initialY[0], initialY[1]];
    hoveredDataX = null;
    tooltip.hidden = true;
    draw();
  }

  function draw(): void {
    canvas.plot.replaceChildren();
    axes = drawAxes(canvas, xDomain, yDomain, xLabel, yLabel);
    seriesLines(frame(), series);
    crosshair = svgElement("line", {
      y1: 0,
      y2: canvas.innerHeight,
      class: "chart-crosshair",
    });
    crosshair.style.display = "none";
    canvas.plot.appendChild(crosshair);
    const overlay = svgElement("rect", {
      x: 0,
      y: 0,
      width: canvas.innerWidth,
      height: canvas.innerHeight,
      fill: "transparent",
      class: "chart-overlay",
    });
    canvas.plot.appendChild(overlay);
    overlay.addEventListener("pointermove", onPointerMove);
    overlay.addEventListener("pointerleave", onPointerLeave);
    overlay.addEventListener("pointerdown", onPointerDown);
    overlay.addEventListener("wheel", onWheel, { passive: false });
    overlay.addEventListener("dblclick", resetView);
    updateCrosshair();
  }

  draw();
  addLegend(host, series.map((item) => item.name));
  if (plotlyPanel) {
    renderPlotlyPanel(
      plotlyPanel,
      plotlySeriesFigure(series, xLabel, yLabel),
      340,
      "physim-observables",
      (point) => {
        const value = Number(point.x);
        pinned = { xValue: nearestSample(Number.isFinite(value) ? value : series[0].x[0] ?? 0) };
        renderInspection();
      },
    );
  }
}

// ---------------------------------------------------------------------------
// Interactive sweep / Pareto chart engine
// ---------------------------------------------------------------------------
interface ChartDatum {
  key: string;
  x: number;
  y: number;
  title: string;
  details: Array<[string, string]>;
  accent?: boolean;
}

interface HeatCell extends ChartDatum {
  x0: number;
  x1: number;
  y0: number;
  y1: number;
  value: number;
}

interface InteractiveChartSpec {
  host: HTMLElement;
  title: string;
  xLabel: string;
  yLabel: string;
  height?: number;
  primary: ChartDatum[];
  background?: ChartDatum[];
  heatmap?: { cells: HeatCell[]; low: number; high: number };
  legend: string[];
  connectPrimary?: boolean;
}

function heatColor(ratio: number): string {
  const clamped = Math.min(Math.max(ratio, 0), 1);
  const red = Math.round(68 + clamped * (253 - 68));
  const green = Math.round(1 + clamped * (231 - 1));
  const blue = Math.round(84 + clamped * (37 - 84));
  return `rgb(${red} ${green} ${blue})`;
}

const MIN_DOMAIN_SPAN = 1e-30;

function zoomDomain(
  domain: [number, number],
  center: number,
  factor: number,
): [number, number] {
  const next: [number, number] = [
    center - (center - domain[0]) * factor,
    center + (domain[1] - center) * factor,
  ];
  const span = next[1] - next[0];
  if (!Number.isFinite(span) || span <= MIN_DOMAIN_SPAN) return domain;
  return next;
}

function renderInteractiveChart(spec: InteractiveChartSpec): void {
  const host = spec.host;
  host.replaceChildren();
  const canvas = createCanvas(host, spec.title, spec.height ?? 300);
  const cellColorRange = spec.heatmap;

  const allPoints = [...(spec.background ?? []), ...spec.primary];
  const hasCells = Boolean(cellColorRange && cellColorRange.cells.length);
  const initialX: [number, number] = hasCells
    ? [
        Math.min(...cellColorRange!.cells.map((cell) => cell.x0)),
        Math.max(...cellColorRange!.cells.map((cell) => cell.x1)),
      ]
    : withDomain(allPoints.map((datum) => datum.x));
  const initialY: [number, number] = hasCells
    ? [
        Math.min(...cellColorRange!.cells.map((cell) => cell.y0)),
        Math.max(...cellColorRange!.cells.map((cell) => cell.y1)),
      ]
    : withDomain(allPoints.map((datum) => datum.y));

  let xDomain: [number, number] = [initialX[0], initialX[1]];
  let yDomain: [number, number] = [initialY[0], initialY[1]];
  let hoveredKey: string | null = null;
  let pinnedKey: string | null = null;
  let axes: Axes = { x: () => 0, y: () => 0 };
  const elements = new Map<string, SVGElement>();
  const isHeatmap = Boolean(cellColorRange && hasCells);
  let dragging = false;
  let dragMoved = false;
  let dragStartX = 0;
  let dragStartY = 0;
  let dragDomains: { x: [number, number]; y: [number, number] } | null = null;

  createChartToolbar(host, () => resetView());
  const plotlyPanel = createPlotlyPanel(host, spec.title);

  const tooltip = document.createElement("div");
  tooltip.className = "chart-tooltip";
  tooltip.hidden = true;
  host.appendChild(tooltip);

  const inspect = document.createElement("div");
  inspect.className = "chart-inspect";
  inspect.hidden = true;
  host.appendChild(inspect);

  function applyHighlight(): void {
    for (const element of elements.values()) {
      element.classList.remove("chart-point-active", "chart-cell-active");
    }
    const key = hoveredKey ?? pinnedKey;
    if (!key) return;
    const element = elements.get(key);
    if (!element) return;
    element.classList.add(isHeatmap ? "chart-cell-active" : "chart-point-active");
  }

  function renderInspect(datum: ChartDatum | null): void {
    renderInspectCard(
      inspect,
      datum
        ? {
            title: datum.title,
            badge: datum.accent ? "Pareto-optimal" : "design point",
            accent: datum.accent,
            details: datum.details,
            onClear: () => {
              pinnedKey = null;
              renderInspect(null);
              applyHighlight();
            },
          }
        : null,
    );
  }

  function showTooltip(datum: ChartDatum, event: PointerEvent): void {
    tooltip.replaceChildren();
    const title = document.createElement("div");
    title.className = "chart-tooltip-title";
    title.textContent = datum.title;
    tooltip.appendChild(title);
    if (datum.accent) {
      const badge = document.createElement("span");
      badge.className = "chart-tooltip-badge";
      badge.textContent = "Pareto-optimal";
      tooltip.appendChild(badge);
    }
    for (const [label, value] of datum.details) {
      appendTooltipRow(tooltip, label, value);
    }
    tooltip.hidden = false;
    const hostRect = host.getBoundingClientRect();
    tooltip.style.left = `${Math.max(
      0,
      Math.min(event.clientX - hostRect.left + 14, host.clientWidth - 230),
    )}px`;
    tooltip.style.top = `${Math.max(event.clientY - hostRect.top + 12, 0)}px`;
  }

  interface LocalPoint {
    px: number;
    py: number;
    dataX: number;
    dataY: number;
  }

  function localPointer(event: PointerEvent | WheelEvent): LocalPoint | null {
    const rect = canvas.svg.getBoundingClientRect();
    if (!rect.width || !rect.height) return null;
    const svgX = ((event.clientX - rect.left) / rect.width) * canvas.width;
    const svgY = ((event.clientY - rect.top) / rect.height) * canvas.height;
    const px = svgX - canvas.left;
    const py = svgY - canvas.top;
    if (
      px < -4 ||
      py < -4 ||
      px > canvas.innerWidth + 4 ||
      py > canvas.innerHeight + 4
    ) {
      return null;
    }
    return {
      px,
      py,
      dataX: xDomain[0] + (px / canvas.innerWidth) * (xDomain[1] - xDomain[0]),
      dataY: yDomain[1] - (py / canvas.innerHeight) * (yDomain[1] - yDomain[0]),
    };
  }

  function hitTest(point: LocalPoint): ChartDatum | null {
    if (isHeatmap && cellColorRange) {
      const cell = cellColorRange.cells.find(
        (candidate) =>
          point.dataX >= Math.min(candidate.x0, candidate.x1) &&
          point.dataX <= Math.max(candidate.x0, candidate.x1) &&
          point.dataY >= Math.min(candidate.y0, candidate.y1) &&
          point.dataY <= Math.max(candidate.y0, candidate.y1),
      );
      return cell ?? null;
    }
    let best: ChartDatum | null = null;
    let bestDistance = 16;
    for (const datum of allPoints) {
      const distance = Math.hypot(axes.x(datum.x) - point.px, axes.y(datum.y) - point.py);
      if (distance <= bestDistance) {
        best = datum;
        bestDistance = distance;
      }
    }
    return best;
  }

  function draw(): void {
    canvas.plot.replaceChildren();
    elements.clear();
    axes = drawAxes(canvas, xDomain, yDomain, spec.xLabel, spec.yLabel);

    if (isHeatmap && cellColorRange) {
      const span = cellColorRange.high - cellColorRange.low || 1;
      for (const cell of cellColorRange.cells) {
        const left = axes.x(Math.max(Math.min(cell.x0, cell.x1), xDomain[0]));
        const right = axes.x(Math.min(Math.max(cell.x0, cell.x1), xDomain[1]));
        const top = axes.y(Math.min(Math.max(cell.y0, cell.y1), yDomain[1]));
        const bottom = axes.y(Math.max(Math.min(cell.y0, cell.y1), yDomain[0]));
        if (right <= 0 || left >= canvas.innerWidth || bottom <= 0 || top >= canvas.innerHeight) {
          continue;
        }
        const ratio = (cell.value - cellColorRange.low) / span;
        const rectangle = svgElement("rect", {
          x: left,
          y: top,
          width: Math.max(right - left, 1),
          height: Math.max(bottom - top, 1),
          fill: heatColor(ratio),
          class: "chart-cell",
        });
        canvas.plot.appendChild(rectangle);
        elements.set(cell.key, rectangle);
      }
    } else {
      for (const datum of spec.background ?? []) {
        const mark = svgElement("circle", {
          cx: axes.x(datum.x),
          cy: axes.y(datum.y),
          r: 3.4,
          class: "chart-point chart-point-muted",
        });
        canvas.plot.appendChild(mark);
        elements.set(datum.key, mark);
      }
      if (spec.connectPrimary && spec.primary.length > 1) {
        const ordered = [...spec.primary].sort((first, second) => first.x - second.x);
        canvas.plot.appendChild(
          svgElement("polyline", {
            points: ordered
              .map(
                (datum) =>
                  `${axes.x(datum.x).toFixed(2)},${axes.y(datum.y).toFixed(2)}`,
              )
              .join(" "),
            class: "chart-series chart-series-pareto",
            stroke: "#f472b6",
          }),
        );
      }
      for (const datum of spec.primary) {
        const mark = svgElement("circle", {
          cx: axes.x(datum.x),
          cy: axes.y(datum.y),
          r: datum.accent ? 5.4 : 4.2,
          fill: datum.accent ? "#f472b6" : PALETTE[0],
          stroke: "#0b1220",
          "stroke-width": 1.2,
          class: "chart-point",
        });
        canvas.plot.appendChild(mark);
        elements.set(datum.key, mark);
      }
    }

    const overlay = svgElement("rect", {
      x: 0,
      y: 0,
      width: canvas.innerWidth,
      height: canvas.innerHeight,
      fill: "transparent",
      class: "chart-overlay",
    });
    canvas.plot.appendChild(overlay);
    overlay.addEventListener("pointermove", onPointerMove);
    overlay.addEventListener("pointerleave", onPointerLeave);
    overlay.addEventListener("pointerdown", onPointerDown);
    overlay.addEventListener("wheel", onWheel, { passive: false });
    overlay.addEventListener("dblclick", resetView);
    applyHighlight();
  }

  function onPointerMove(event: PointerEvent): void {
    if (dragging) return;
    const point = localPointer(event);
    if (!point) {
      hoveredKey = null;
      tooltip.hidden = true;
      applyHighlight();
      return;
    }
    const datum = hitTest(point);
    hoveredKey = datum?.key ?? null;
    applyHighlight();
    if (datum) {
      showTooltip(datum, event);
    } else {
      tooltip.hidden = true;
    }
  }

  function onPointerLeave(): void {
    if (dragging) return;
    hoveredKey = null;
    tooltip.hidden = true;
    applyHighlight();
  }

  function onWheel(event: WheelEvent): void {
    event.preventDefault();
    const point = localPointer(event);
    if (!point) return;
    const factor = event.deltaY > 0 ? 1.3 : 0.77;
    xDomain = zoomDomain(xDomain, point.dataX, factor);
    yDomain = zoomDomain(yDomain, point.dataY, factor);
    draw();
    hoveredKey = null;
    tooltip.hidden = true;
    applyHighlight();
  }

  function onPointerDown(event: PointerEvent): void {
    if (event.button !== 0) return;
    dragging = true;
    dragMoved = false;
    dragStartX = event.clientX;
    dragStartY = event.clientY;
    dragDomains = { x: [xDomain[0], xDomain[1]], y: [yDomain[0], yDomain[1]] };
    tooltip.hidden = true;

    const onMove = (moveEvent: PointerEvent): void => {
      if (!dragDomains) return;
      const deltaX = moveEvent.clientX - dragStartX;
      const deltaY = moveEvent.clientY - dragStartY;
      if (!dragMoved && Math.hypot(deltaX, deltaY) < 4) return;
      dragMoved = true;
      const rect = canvas.svg.getBoundingClientRect();
      if (!rect.width || !rect.height) return;
      const plotHeight = rect.height * (canvas.innerHeight / canvas.height);
      const xSpan = dragDomains.x[1] - dragDomains.x[0];
      const ySpan = dragDomains.y[1] - dragDomains.y[0];
      const shiftX = (deltaX / rect.width) * xSpan;
      const shiftY = (deltaY / (plotHeight || 1)) * ySpan;
      xDomain = [dragDomains.x[0] - shiftX, dragDomains.x[1] - shiftX];
      yDomain = [dragDomains.y[0] + shiftY, dragDomains.y[1] + shiftY];
      draw();
      applyHighlight();
    };
    const onUp = (upEvent: PointerEvent): void => {
      window.removeEventListener("pointermove", onMove);
      window.removeEventListener("pointerup", onUp);
      dragging = false;
      if (!dragMoved) {
        const point = localPointer(upEvent);
        const datum = point ? hitTest(point) : null;
        if (datum) {
          pinnedKey = datum.key;
          renderInspect(datum);
        }
      }
      dragDomains = null;
      applyHighlight();
    };
    window.addEventListener("pointermove", onMove);
    window.addEventListener("pointerup", onUp);
  }

  function resetView(): void {
    xDomain = [initialX[0], initialX[1]];
    yDomain = [initialY[0], initialY[1]];
    draw();
    hoveredKey = null;
    tooltip.hidden = true;
    applyHighlight();
  }

  draw();
  addLegend(host, spec.legend);
  if (plotlyPanel) {
    const figure = plotlySweepFigure(spec);
    renderPlotlyPanel(
      plotlyPanel,
      figure,
      (spec.height ?? 300) + 20,
      "physim-sweep",
      (point) => {
        const datum = figure.resolve(point);
        if (!datum) return;
        pinnedKey = datum.key;
        renderInspect(datum);
        applyHighlight();
      },
    );
  }
}

// ---------------------------------------------------------------------------
// Sweep + Pareto panels
// ---------------------------------------------------------------------------
function sweepTable(bundle: BundlePayload): TableRecord | null {
  return bundle.tables.find((table) => table.name === "sweep_table") ?? null;
}

function tableRows(table: TableRecord): Row[] {
  return table.rows.map((row) => {
    const record: Row = {};
    table.columns.forEach((column, index) => {
      record[column] = row[index];
    });
    return record;
  });
}

function numericValue(value: unknown): number | null {
  if (value === null || value === undefined || value === "") return null;
  const number = Number(value);
  return Number.isFinite(number) ? number : null;
}


function rowDetails(
  row: Row,
  parameters: string[],
  kpis: string[],
  pareto: boolean,
): Array<[string, string]> {
  const details: Array<[string, string]> = [
    ["Point", row.index === undefined ? "—" : String(row.index)],
    ["Status", String(row.status ?? "—")],
  ];
  for (const parameter of parameters) {
    const value = row[parameter];
    if (value === undefined || value === null || value === "") continue;
    details.push([parameter, formatNumber(Number(value))]);
  }
  for (const kpi of kpis) {
    const value = row[kpi];
    if (value === undefined || value === null || value === "") continue;
    details.push([kpi, formatNumber(Number(value))]);
  }
  details.push(["Pareto", pareto ? "optimal" : "dominated"]);
  return details;
}

function sweepDefinitions(
  bundle: BundlePayload,
  columns: string[],
): { parameters: string[]; kpis: string[] } {
  const sweep = bundle.diagnostics.sweep ?? {};
  const parameters = sweep.parameter_names?.length
    ? [...sweep.parameter_names]
    : columns.filter(
        (column) => !RESERVED_COLUMNS.has(column) && !/^S_|^t_/.test(column),
      );
  const kpis = sweep.kpi_names?.length
    ? [...sweep.kpi_names]
    : columns.filter(
        (column) => !RESERVED_COLUMNS.has(column) && !parameters.includes(column),
      );
  return { parameters, kpis };
}

/** Interactive sweep heatmap/scatter of the first KPI against the first parameter. */
export function renderSweepPanel(host: HTMLElement, bundle: BundlePayload): boolean {
  host.replaceChildren();
  const table = sweepTable(bundle);
  if (!table) {
    return false;
  }
  const rows = tableRows(table);
  const { parameters, kpis } = sweepDefinitions(bundle, table.columns);
  if (!parameters.length || !kpis.length) {
    host.appendChild(placeholder("Sweep table has no parameter/KPI columns."));
    return true;
  }
  const parameter = parameters[0];
  const kpi = kpis[0];
  const finiteRows = rows.filter(
    (row) => numericValue(row[parameter]) !== null && numericValue(row[kpi]) !== null,
  );
  if (!finiteRows.length) {
    host.appendChild(placeholder("Sweep table contains no finite KPI samples."));
    return true;
  }
  const frontier = new Set<number>(
    (bundle.diagnostics.sweep?.pareto_frontier ?? [])
      .map((row) => Number((row as Row).index))
      .filter((value) => Number.isFinite(value)),
  );

  const second = parameters[1];
  // A 2-D heatmap is only valid where *both* swept parameters are finite; a
  // null/non-finite second axis must never be coerced to 0 by JS arithmetic.
  const heatmapRows = second
    ? finiteRows.filter((row) => numericValue(row[second]) !== null)
    : finiteRows;
  const uniqueFirst = [
    ...new Set(heatmapRows.map((row) => numericValue(row[parameter]) as number)),
  ].sort((first, secondValue) => first - secondValue);
  const uniqueSecond = second
    ? [...new Set(heatmapRows.map((row) => numericValue(row[second]) as number))].sort(
        (first, secondValue) => first - secondValue,
      )
    : [];
  const isGrid =
    Boolean(second) &&
    uniqueSecond.length > 0 &&
    uniqueFirst.length * uniqueSecond.length === heatmapRows.length &&
    uniqueFirst.length <= 12 &&
    uniqueSecond.length <= 12;

  if (isGrid && second) {
    const values = heatmapRows.map((row) => numericValue(row[kpi]) as number);
    const low = Math.min(...values);
    const high = Math.max(...values);
    const xSpan = uniqueFirst[uniqueFirst.length - 1] - uniqueFirst[0];
    const ySpan = uniqueSecond[uniqueSecond.length - 1] - uniqueSecond[0];
    const halfX = (xSpan / Math.max(uniqueFirst.length - 1, 1)) / 2 || Math.abs(xSpan) / 2 || 0.5;
    const halfY = (ySpan / Math.max(uniqueSecond.length - 1, 1)) / 2 || Math.abs(ySpan) / 2 || 0.5;
    const cells: HeatCell[] = heatmapRows.map((row) => {
      const index = Number(row.index);
      const xValue = numericValue(row[parameter]) as number;
      const yValue = numericValue(row[second]) as number;
      return {
        key: `point-${row.index ?? index}`,
        x: xValue,
        y: yValue,
        title: `Point ${row.index ?? index}`,
        details: rowDetails(row, parameters, kpis, frontier.has(index)),
        accent: frontier.has(index),
        x0: xValue - halfX,
        x1: xValue + halfX,
        y0: yValue - halfY,
        y1: yValue + halfY,
        value: numericValue(row[kpi]) as number,
      };
    });
    renderInteractiveChart({
      host,
      title: `Sweep heatmap · ${kpi}`,
      xLabel: parameter,
      yLabel: second,
      height: 320,
      primary: cells,
      heatmap: { cells, low, high },
      legend: [`${kpi}: ${formatNumber(low)} → ${formatNumber(high)}`, `${cells.length} samples`],
    });
    return true;
  }

  const datums: ChartDatum[] = finiteRows.map((row) => {
    const index = Number(row.index);
    return {
      key: `point-${row.index ?? index}`,
      x: numericValue(row[parameter]) as number,
      y: numericValue(row[kpi]) as number,
      title: `Point ${row.index ?? index}`,
      details: rowDetails(row, parameters, kpis, frontier.has(index)),
      accent: frontier.has(index),
    };
  });
  renderInteractiveChart({
    host,
    title: `Sweep · ${kpi} vs ${parameter}`,
    xLabel: parameter,
    yLabel: kpi,
    height: 320,
    primary: datums,
    connectPrimary:
      datums.length > 1 && new Set(datums.map((datum) => datum.x)).size === datums.length,
    legend: [`samples (${datums.length})`, "Pareto-optimal"],
  });
  return true;
}

/** Interactive Pareto frontier scatter for the configured objectives. */
export function renderParetoPanel(host: HTMLElement, bundle: BundlePayload): boolean {
  host.replaceChildren();
  const objectives = (bundle.diagnostics.sweep?.pareto_objectives ?? []).map((item) =>
    String(item).split(":").pop() ?? String(item),
  );
  if (objectives.length < 2) {
    return false;
  }
  const xKey = objectives[0];
  const yKey = objectives[1];
  const frontierTable = bundle.tables.find((table) => table.name === "pareto_frontier");
  const frontierRows = frontierTable ? tableRows(frontierTable) : [];
  const sweep = sweepTable(bundle);
  const allRows = sweep ? tableRows(sweep) : [];
  if (!frontierRows.length && !allRows.length) {
    return false;
  }
  const { parameters } = sweep ? sweepDefinitions(bundle, sweep.columns) : { parameters: [] };
  const frontierIndices = new Set<number>(
    frontierRows.map((row) => Number(row.index)).filter((value) => Number.isFinite(value)),
  );

  const finiteRows = (rows: Row[]): Row[] =>
    rows.filter(
      (row) => numericValue(row[xKey]) !== null && numericValue(row[yKey]) !== null,
    );
  const background: ChartDatum[] = finiteRows(allRows).map((row, index) => {
    const pointIndex = Number(row.index);
    return {
      key: `point-${row.index ?? index}`,
      x: numericValue(row[xKey]) as number,
      y: numericValue(row[yKey]) as number,
      title: `Design point ${row.index ?? index + 1}`,
      details: rowDetails(
        row,
        parameters,
        [xKey, yKey],
        frontierIndices.has(pointIndex),
      ),
    };
  });
  const primary: ChartDatum[] = finiteRows(frontierRows).map((row, index) => ({
    key: `pareto-${row.index ?? index}`,
    x: numericValue(row[xKey]) as number,
    y: numericValue(row[yKey]) as number,
    title: `Pareto point ${index + 1}`,
    details: rowDetails(row, parameters, [xKey, yKey], true),
    accent: true,
  }));
  if (!background.length && !primary.length) {
    host.appendChild(placeholder("Pareto frontier has no finite objective values."));
    return true;
  }
  renderInteractiveChart({
    host,
    title: "Pareto frontier",
    xLabel: xKey,
    yLabel: yKey,
    height: 300,
    primary,
    background,
    connectPrimary: true,
    legend: [`design points (${background.length})`, `Pareto front (${primary.length})`],
  });
  return true;
}

// ---------------------------------------------------------------------------
// Equations / dimensionless numbers / diagnostics / downloads
// ---------------------------------------------------------------------------
/** KaTeX equations emitted by the symbolic analyzer. */
export function renderEquations(host: HTMLElement, bundle: BundlePayload): void {
  host.replaceChildren();
  const latex = bundle.equations.latex ?? {};
  const entries = Object.entries(latex).filter(([, value]) => Boolean(value));
  if (!entries.length) {
    host.appendChild(placeholder("No symbolic equations were recorded for this project."));
    return;
  }
  for (const [label, expression] of entries) {
    const row = document.createElement("div");
    row.className = "equation-row";
    const heading = document.createElement("span");
    heading.className = "equation-label";
    heading.textContent = label;
    const body = document.createElement("div");
    body.className = "equation-body";
    try {
      katex.render(expression, body, {
        displayMode: true,
        throwOnError: false,
        strict: false,
        output: "html",
      });
    } catch (error) {
      body.textContent = expression;
    }
    row.append(heading, body);
    host.appendChild(row);
  }
}

/** Dimensionless numbers + characteristic timescales table. */
export function renderDimensionless(host: HTMLElement, bundle: BundlePayload): void {
  host.replaceChildren();
  const numbers = bundle.equations.dimensionless_numbers ?? {};
  const timescales = bundle.equations.timescales ?? {};
  const entries = Object.entries(numbers).filter(([, value]) =>
    Number.isFinite(Number(value)),
  );
  const scaleEntries = Object.entries(timescales).filter(([, value]) =>
    Number.isFinite(Number(value)),
  );
  if (!entries.length && !scaleEntries.length) {
    host.appendChild(placeholder("No dimensionless numbers were computed."));
    return;
  }
  if (entries.length) {
    host.appendChild(numberTable("Dimensionless groups", entries));
  }
  if (scaleEntries.length) {
    host.appendChild(numberTable("Characteristic timescales", scaleEntries));
  }
}

function numberTable(title: string, entries: Array<[string, number]>): HTMLElement {
  const wrapper = document.createElement("div");
  wrapper.className = "number-table";
  const heading = document.createElement("h3");
  heading.textContent = title;
  wrapper.appendChild(heading);
  const table = document.createElement("table");
  for (const [name, value] of entries) {
    const row = document.createElement("tr");
    const nameCell = document.createElement("td");
    nameCell.textContent = name;
    const valueCell = document.createElement("td");
    valueCell.textContent = formatNumber(Number(value));
    row.append(nameCell, valueCell);
    table.appendChild(row);
  }
  wrapper.appendChild(table);
  return wrapper;
}

/** Convergence/conservation diagnostics badge. */
export function renderDiagnostics(host: HTMLElement, bundle: BundlePayload): void {
  host.replaceChildren();
  const diagnostics = bundle.diagnostics;
  const status = document.createElement("div");
  status.className = "diagnostics-head";
  const pill = document.createElement("span");
  pill.className = `status-pill ${bundle.status === "COMPLETED" ? "status-ok" : "status-warn"}`;
  pill.textContent = bundle.status;
  status.appendChild(pill);
  const convergence = document.createElement("span");
  convergence.className = "diagnostics-text";
  convergence.textContent =
    diagnostics.converged === false ? "Solver did not converge" : "Converged solution";
  status.appendChild(convergence);
  host.appendChild(status);

  const chips = document.createElement("div");
  chips.className = "kpi-chips";
  for (const [name, value] of Object.entries(diagnostics.kpis ?? {})) {
    if (value === null || !Number.isFinite(Number(value))) continue;
    const chip = document.createElement("span");
    chip.className = "kpi-chip";
    const label = document.createElement("span");
    label.textContent = name;
    const number = document.createElement("b");
    number.textContent = formatNumber(Number(value));
    chip.append(label, number);
    chips.appendChild(chip);
  }
  if (chips.childElementCount) host.appendChild(chips);

  const conservation = Object.entries(diagnostics.conservation_errors ?? {}).filter(
    ([, value]) => value !== null && Number.isFinite(Number(value)),
  );
  if (conservation.length) {
    const list = document.createElement("div");
    list.className = "conservation-list";
    for (const [name, value] of conservation) {
      const item = document.createElement("span");
      item.className = "conservation-item";
      item.append(document.createTextNode(`${name} `));
      const number = document.createElement("b");
      number.textContent = Math.abs(Number(value)).toExponential(2);
      item.appendChild(number);
      list.appendChild(item);
    }
    host.appendChild(list);
  }

  const warnings = [...(diagnostics.hash_warnings ?? []), ...(diagnostics.warnings ?? [])];
  if (warnings.length) {
    const details = document.createElement("details");
    details.className = "warnings";
    const summary = document.createElement("summary");
    summary.textContent = `${warnings.length} warning${warnings.length === 1 ? "" : "s"}`;
    details.appendChild(summary);
    const list = document.createElement("ul");
    for (const warning of warnings) {
      const item = document.createElement("li");
      item.textContent = warning;
      list.appendChild(item);
    }
    details.appendChild(list);
    host.appendChild(details);
  }
  if (diagnostics.sweep?.completed_points !== undefined) {
    const points = document.createElement("p");
    points.className = "diagnostics-meta";
    points.textContent = `Sweep: ${diagnostics.sweep.completed_points ?? 0} / ${
      diagnostics.sweep.total_points ?? 0
    } points completed`;
    host.appendChild(points);
  }
}

/** Download buttons for `.sc`, `.step`, `.csv` artifacts. */
export function renderDownloads(host: HTMLElement, bundle: BundlePayload, resources: ResourceSet): void {
  host.replaceChildren();
  const downloads = bundle.downloads ?? bundle.diagnostics.downloads ?? [];
  if (!downloads.length) {
    host.appendChild(placeholder("No downloadable artifacts for this run."));
    return;
  }
  for (const download of downloads) {
    const href = resources.url(download.path);
    const element = document.createElement(href ? "a" : "span");
    element.className = "download-button";
    if (element instanceof HTMLAnchorElement) {
      element.href = href;
      element.download = download.path.split("/").pop() ?? download.path;
    } else {
      element.classList.add("disabled");
      element.title = "Not embedded in this offline report";
    }
    const badge = document.createElement("span");
    badge.className = "download-kind";
    badge.textContent = download.kind.toUpperCase();
    const label = document.createElement("span");
    label.textContent = download.label;
    element.append(badge, label);
    host.appendChild(element);
  }
}
