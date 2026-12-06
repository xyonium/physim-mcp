/**
 * Charts & analysis panel: Plotly-free interactive SVG charts.
 *
 * The brief allows either ``plotly.js-dist-min`` or "a clean lightweight
 * SVG/Canvas interactive chart".  The SVG implementation keeps the committed
 * static bundle (and therefore an offline ``report.html``) small enough to honour
 * a sub-megabyte export budget, while still providing axes, grids, legends,
 * hover tooltips, a sweep heatmap/scatter and a Pareto frontier.
 *
 * KaTeX renders the symbolic equations and the dimensionless-number table.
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

interface PlotFrame {
  svg: SVGSVGElement;
  plot: SVGGElement;
  width: number;
  height: number;
  x: (value: number) => number;
  y: (value: number) => number;
  xDomain: [number, number];
  yDomain: [number, number];
  left: number;
  top: number;
  innerWidth: number;
  innerHeight: number;
}

function createPlot(
  host: HTMLElement,
  options: {
    xDomain: [number, number];
    yDomain: [number, number];
    xLabel: string;
    yLabel: string;
    height?: number;
    title?: string;
  },
): PlotFrame {
  const width = 660;
  const height = options.height ?? 280;
  const margin = { top: options.title ? 34 : 18, right: 18, bottom: 46, left: 62 };
  const innerWidth = width - margin.left - margin.right;
  const innerHeight = height - margin.top - margin.bottom;
  const svg = svgElement("svg", {
    viewBox: `0 0 ${width} ${height}`,
    class: "chart-svg",
    role: "img",
    "aria-label": `${options.title ?? options.yLabel} chart`,
  });
  svg.style.width = "100%";
  svg.style.height = "auto";
  if (options.title) {
    const title = svgElement("text", {
      x: 16,
      y: 21,
      class: "chart-title",
    });
    title.textContent = options.title;
    svg.appendChild(title);
  }
  const plot = svgElement("g", {
    transform: `translate(${margin.left} ${margin.top})`,
  });
  svg.appendChild(plot);
  const x = (value: number): number =>
    ((value - options.xDomain[0]) / (options.xDomain[1] - options.xDomain[0] || 1)) * innerWidth;
  const y = (value: number): number =>
    innerHeight -
    ((value - options.yDomain[0]) / (options.yDomain[1] - options.yDomain[0] || 1)) * innerHeight;

  // grid + y ticks
  for (const value of ticks(options.yDomain, 5)) {
    const yPosition = y(value);
    plot.appendChild(
      svgElement("line", {
        x1: 0,
        x2: innerWidth,
        y1: yPosition,
        y2: yPosition,
        class: "chart-grid",
      }),
    );
    const label = svgElement("text", {
      x: -10,
      y: yPosition + 4,
      class: "chart-tick",
      "text-anchor": "end",
    });
    label.textContent = formatNumber(value);
    plot.appendChild(label);
  }
  for (const value of ticks(options.xDomain, 6)) {
    const xPosition = x(value);
    plot.appendChild(
      svgElement("line", {
        x1: xPosition,
        x2: xPosition,
        y1: 0,
        y2: innerHeight,
        class: "chart-grid",
      }),
    );
    const label = svgElement("text", {
      x: xPosition,
      y: innerHeight + 18,
      class: "chart-tick",
      "text-anchor": "middle",
    });
    label.textContent = formatNumber(value);
    plot.appendChild(label);
  }
  const xLabel = svgElement("text", {
    x: innerWidth / 2,
    y: innerHeight + 38,
    class: "chart-axis-label",
    "text-anchor": "middle",
  });
  xLabel.textContent = options.xLabel;
  plot.appendChild(xLabel);
  const yLabel = svgElement("text", {
    x: -42,
    y: innerHeight / 2,
    class: "chart-axis-label",
    "text-anchor": "middle",
    transform: `rotate(-90 -42 ${innerHeight / 2})`,
  });
  yLabel.textContent = options.yLabel;
  plot.appendChild(yLabel);
  host.replaceChildren(svg);
  return {
    svg,
    plot,
    width,
    height,
    x,
    y,
    xDomain: options.xDomain,
    yDomain: options.yDomain,
    left: margin.left,
    top: margin.top,
    innerWidth,
    innerHeight,
  };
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

/** Interactive multi-series line chart (observable time series). */
export function renderLineChart(host: HTMLElement, allSeries: SeriesRecord[]): void {
  const scalar = allSeries.filter(
    (item) => !item.name.includes(" vs ") && !item.name.includes("along sweep"),
  );
  const series = (scalar.length ? scalar : allSeries).slice(0, 5);
  host.replaceChildren();
  if (!series.length) {
    host.appendChild(placeholder("No scalar observables were recorded for this run."));
    return;
  }
  const xLabel = series[0].x_label || "sample";
  const yLabel = series[0].units || series[0].y_label || "value";
  const frame = createPlot(host, {
    xDomain: withDomain(series.flatMap((item) => item.x)),
    yDomain: withDomain(series.flatMap((item) => item.y)),
    xLabel,
    yLabel,
    height: 300,
    title: "Time-series observables",
  });
  seriesLines(frame, series);

  const crosshair = svgElement("line", {
    y1: 0,
    y2: frame.innerHeight,
    class: "chart-crosshair",
  });
  crosshair.style.display = "none";
  frame.plot.appendChild(crosshair);
  const tooltip = document.createElement("div");
  tooltip.className = "chart-tooltip";
  tooltip.style.display = "none";
  host.appendChild(tooltip);
  const surface = svgElement("rect", {
    x: 0,
    y: 0,
    width: frame.innerWidth,
    height: frame.innerHeight,
    fill: "transparent",
  });
  frame.plot.appendChild(surface);
  surface.addEventListener("pointermove", (event) => {
    const rect = frame.svg.getBoundingClientRect();
    const svgX = ((event.clientX - rect.left) / rect.width) * frame.width - frame.left;
    const ratio = Math.min(Math.max(svgX / frame.innerWidth, 0), 1);
    const targetX = frame.xDomain[0] + ratio * (frame.xDomain[1] - frame.xDomain[0]);
    const primary = series[0];
    const index = nearestIndex(primary.x, targetX);
    const xValue = primary.x[index];
    crosshair.setAttribute("x1", String(frame.x(xValue)));
    crosshair.setAttribute("x2", String(frame.x(xValue)));
    crosshair.style.display = "";
    const rows = series
      .map((item) => {
        const itemIndex = nearestIndex(item.x, xValue);
        return `${item.name}: <b>${formatNumber(item.y[itemIndex])}</b>`;
      })
      .join("<br/>");
    tooltip.innerHTML = `<span class="tooltip-x">${formatNumber(xValue)}</span><br/>${rows}`;
    tooltip.style.display = "block";
    tooltip.style.left = `${event.clientX - rect.left + 14}px`;
    tooltip.style.top = `${event.clientY - rect.top + 12}px`;
  });
  surface.addEventListener("pointerleave", () => {
    crosshair.style.display = "none";
    tooltip.style.display = "none";
  });
  addLegend(host, series.map((item) => item.name));
}

function placeholder(message: string): HTMLElement {
  const element = document.createElement("p");
  element.className = "chart-empty";
  element.textContent = message;
  return element;
}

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

/** Sweep scatter/heatmap of the first KPI against the first swept parameter. */
export function renderSweepPanel(host: HTMLElement, bundle: BundlePayload): boolean {
  host.replaceChildren();
  const table = sweepTable(bundle);
  if (!table) {
    return false;
  }
  const rows = tableRows(table);
  const sweep = bundle.diagnostics.sweep ?? {};
  const parameters = sweep.parameter_names?.length
    ? sweep.parameter_names
    : table.columns.filter((column) => !RESERVED_COLUMNS.has(column) && !/^S_|^t_/.test(column));
  const kpis = sweep.kpi_names?.length
    ? sweep.kpi_names
    : table.columns.filter(
        (column) => !RESERVED_COLUMNS.has(column) && !parameters.includes(column),
      );
  if (!parameters.length || !kpis.length) {
    host.appendChild(placeholder("Sweep table has no parameter/KPI columns."));
    return true;
  }
  const parameter = parameters[0];
  const kpi = kpis[0];
  const uniqueFirst = [...new Set(rows.map((row) => Number(row[parameter])))].sort((a, b) => a - b);
  const second = parameters[1];
  const uniqueSecond = second
    ? [...new Set(rows.map((row) => Number(row[second])))].sort((a, b) => a - b)
    : [];
  const isGrid =
    Boolean(second) &&
    uniqueFirst.length * uniqueSecond.length === rows.length &&
    uniqueFirst.length <= 12 &&
    uniqueSecond.length <= 12;

  const frontier = new Set<number>(
    (sweep.pareto_frontier ?? [])
      .map((row) => Number((row as Row).index))
      .filter((value) => Number.isFinite(value)),
  );

  if (isGrid && second) {
    const frame = createPlot(host, {
      xDomain: [uniqueFirst[0], uniqueFirst[uniqueFirst.length - 1]],
      yDomain: [uniqueSecond[0], uniqueSecond[uniqueSecond.length - 1]],
      xLabel: parameter,
      yLabel: second,
      height: 300,
      title: `Sweep heatmap · ${kpi}`,
    });
    const lookup = new Map<string, number>();
    for (const row of rows) {
      lookup.set(`${Number(row[parameter])}|${Number(row[second])}`, Number(row[kpi]));
    }
    const values = rows.map((row) => Number(row[kpi])).filter(Number.isFinite);
    const low = Math.min(...values);
    const high = Math.max(...values);
    const cellWidth = frame.innerWidth / Math.max(uniqueFirst.length - 1, 1);
    const cellHeight = frame.innerHeight / Math.max(uniqueSecond.length - 1, 1);
    uniqueSecond.forEach((yValue) => {
      uniqueFirst.forEach((xValue) => {
        const value = lookup.get(`${xValue}|${yValue}`);
        if (value === undefined) return;
        const ratio = (value - low) / (high - low || 1);
        const red = Math.round(68 + ratio * (253 - 68));
        const green = Math.round(1 + ratio * (231 - 1));
        const blue = Math.round(84 + ratio * (37 - 84));
        frame.plot.appendChild(
          svgElement("rect", {
            x: frame.x(xValue) - cellWidth / 2,
            y: frame.y(yValue) - cellHeight / 2,
            width: cellWidth,
            height: cellHeight,
            fill: `rgb(${red} ${green} ${blue})`,
            class: "chart-cell",
          }),
        );
      });
    });
    addLegend(host, [`${kpi}: ${formatNumber(low)} → ${formatNumber(high)}`]);
    return true;
  }

  const frame = createPlot(host, {
    xDomain: withDomain(rows.map((row) => Number(row[parameter]))),
    yDomain: withDomain(rows.map((row) => Number(row[kpi]))),
    xLabel: parameter,
    yLabel: kpi,
    height: 300,
    title: `Sweep · ${kpi} vs ${parameter}`,
  });
  for (const row of rows) {
    const index = Number(row.index);
    const isFrontier = frontier.has(index);
    frame.plot.appendChild(
      svgElement("circle", {
        cx: frame.x(Number(row[parameter])),
        cy: frame.y(Number(row[kpi])),
        r: isFrontier ? 5.4 : 4,
        fill: isFrontier ? "#f472b6" : PALETTE[0],
        stroke: "#0b1220",
        "stroke-width": 1.2,
        class: "chart-point",
      }),
    );
  }
  addLegend(host, [`samples (${rows.length})`, "Pareto-optimal"]);
  return true;
}

/** Pareto frontier scatter for the configured objectives. */
export function renderParetoPanel(host: HTMLElement, bundle: BundlePayload): boolean {
  host.replaceChildren();
  const objectives = (bundle.diagnostics.sweep?.pareto_objectives ?? []).map((item) =>
    String(item).split(":").pop() ?? String(item),
  );
  const frontierTable = bundle.tables.find((table) => table.name === "pareto_frontier");
  const frontierRows = frontierTable ? tableRows(frontierTable) : [];
  if (objectives.length < 2) {
    return false;
  }
  const sweep = sweepTable(bundle);
  const allRows = sweep ? tableRows(sweep) : [];
  if (!frontierRows.length && !allRows.length) {
    return false;
  }
  const xKey = objectives[0];
  const yKey = objectives[1];
  const frame = createPlot(host, {
    xDomain: withDomain([...frontierRows, ...allRows].map((row) => Number(row[xKey]))),
    yDomain: withDomain([...frontierRows, ...allRows].map((row) => Number(row[yKey]))),
    xLabel: xKey,
    yLabel: yKey,
    height: 280,
    title: "Pareto frontier",
  });
  for (const row of allRows) {
    frame.plot.appendChild(
      svgElement("circle", {
        cx: frame.x(Number(row[xKey])),
        cy: frame.y(Number(row[yKey])),
        r: 3.2,
        class: "chart-point chart-point-muted",
      }),
    );
  }
  const points = frontierRows
    .map((row) => ({
      x: Number(row[xKey]),
      y: Number(row[yKey]),
    }))
    .filter((point) => Number.isFinite(point.x) && Number.isFinite(point.y))
    .sort((a, b) => a.x - b.x);
  if (points.length > 1) {
    frame.plot.appendChild(
      svgElement("polyline", {
        points: points
          .map((point) => `${frame.x(point.x).toFixed(2)},${frame.y(point.y).toFixed(2)}`)
          .join(" "),
        class: "chart-series chart-series-pareto",
        stroke: "#f472b6",
      }),
    );
  }
  for (const point of points) {
    frame.plot.appendChild(
      svgElement("circle", {
        cx: frame.x(point.x),
        cy: frame.y(point.y),
        r: 5,
        fill: "#f472b6",
        stroke: "#0b1220",
        "stroke-width": 1.2,
        class: "chart-point",
      }),
    );
  }
  addLegend(host, [`design points (${allRows.length})`, `Pareto front (${points.length})`]);
  return true;
}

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
  const entries = Object.entries(numbers);
  const scaleEntries = Object.entries(timescales);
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
    valueCell.textContent = formatNumber(value);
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
    if (!Number.isFinite(Number(value))) continue;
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
    ([, value]) => Number.isFinite(Number(value)),
  );
  if (conservation.length) {
    const list = document.createElement("div");
    list.className = "conservation-list";
    for (const [name, value] of conservation) {
      const item = document.createElement("span");
      item.className = "conservation-item";
      item.innerHTML = `${name} <b>${Math.abs(Number(value)).toExponential(2)}</b>`;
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
