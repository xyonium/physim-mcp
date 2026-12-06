/**
 * Charts & analysis panel: Plotly-free interactive SVG charts.
 *
 * The design brief allows either ``plotly.js-dist-min`` or "a clean lightweight
 * SVG/Canvas interactive chart".  The SVG implementation keeps the committed
 * static bundle (and therefore an offline ``report.html``) small enough to honour
 * a sub-megabyte export budget, while still providing a genuinely interactive
 * experience:
 *
 * * observables: axes, grids, legend, hover crosshair + tooltip;
 * * sweep: 2-D heatmap or 1-D scatter with hover highlight, rich tooltip,
 *   click-to-pin inspection card, wheel zoom, drag pan and double-click/reset;
 * * Pareto frontier: same interactions with muted design points and an
 *   emphasised frontier.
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
