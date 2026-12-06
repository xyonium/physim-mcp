/**
 * Wire types shared by the loader, the Three.js scene and the chart panel.
 *
 * These mirror ``physim_mcp.schemas.artifacts`` exactly as serialized by
 * ``viz.bundler.bundle_payload``; every path in a bundle is project-relative so
 * the same payload works for the live daemon and for the offline export.
 */

export interface MeshRecord {
  mesh_id: string;
  vertices: string | null;
  indices: string | null;
  cell_tags: string | null;
  n_vertices: number;
  n_cells: number;
  cell_type: string;
  metadata: Record<string, unknown>;
}

export interface FieldRecord {
  name: string;
  mesh_id: string;
  kind: "scalar" | "vector";
  units: string;
  value_range: [number, number] | null;
  frames: number;
  times: number[];
  data: string | null;
  components: number;
  colormap: string;
  description: string;
}

export interface SeriesRecord {
  name: string;
  x: number[];
  y: number[];
  x_label: string;
  y_label: string;
  units: string;
}

export interface TableRecord {
  name: string;
  columns: string[];
  rows: unknown[][];
}

export interface DownloadRecord {
  label: string;
  path: string;
  kind: string;
}

export interface Diagnostics {
  kpis?: Record<string, number | null>;
  metrics?: Record<string, number | null>;
  conservation_errors?: Record<string, number | null>;
  converged?: boolean | null;
  mode?: string;
  mesh_quality?: Record<string, number>;
  warnings?: string[];
  hash_warnings?: string[];
  frames?: number;
  times?: number[];
  downloads?: DownloadRecord[];
  snapshots?: string[];
  geometry?: {
    dimension?: number;
    tags?: {
      subdomain?: Record<string, number>;
      boundary?: Record<string, number>;
      interface?: Record<string, number>;
    };
  };
  sweep?: {
    completed_points?: number;
    total_points?: number;
    parameter_names?: string[];
    kpi_names?: string[];
    pareto_objectives?: string[];
    pareto_frontier?: Array<Record<string, unknown>>;
    sensitivity_ranking?: Record<string, unknown>;
    [key: string]: unknown;
  };
  [key: string]: unknown;
}

export interface Equations {
  latex?: Record<string, string>;
  dimensionless_numbers?: Record<string, number>;
  timescales?: Record<string, number>;
  active_simplifications?: unknown[];
}

export interface BundlePayload {
  project_id: string;
  run_id: string;
  status: string;
  meshes: Record<string, MeshRecord>;
  fields: FieldRecord[];
  series: SeriesRecord[];
  tables: TableRecord[];
  diagnostics: Diagnostics;
  equations: Equations;
  hashes: Record<string, string>;
  downloads?: DownloadRecord[];
}

export interface EmbeddedResource {
  base64: string;
  encoding: "f4" | "u4" | "u16" | "text";
  mime?: string;
  value_range?: [number, number] | null;
}

export interface FieldFrameInfo {
  frame_indices: number[];
  times: number[];
  frames: number;
  encoding?: string;
  value_range?: [number, number] | null;
  data_omitted?: boolean;
}

export interface EmbeddedPayload {
  schema_version: number;
  project_id: string;
  run_id: string;
  bundle: BundlePayload;
  resources: Record<string, EmbeddedResource>;
  field_frames: Record<string, FieldFrameInfo>;
  meta: Record<string, unknown>;
}

export interface ResourceSet {
  kind: "live" | "embedded";
  /** URL usable in ``<a download>`` / ``<img>`` (live) or a data URL (offline). */
  url(path: string): string;
  bytes(path: string): Promise<Uint8Array>;
  float32(path: string): Promise<Float32Array>;
  uint32(path: string): Promise<Uint32Array>;
  fieldFrames(field: FieldRecord): FieldFrameInfo | null;
  /** Optional raw embedded resource descriptor (encoding + quantization range). */
  descriptor(path: string): EmbeddedResource | null;
}

export interface TimelineInfo {
  frames: number;
  times: number[];
}

export interface ProbeInfo {
  meshId: string;
  meshLabel: string;
  fieldName: string;
  units: string;
  value: number | null;
  position: [number, number, number];
  tag: number | null;
}

declare global {
  interface Window {
    PHYSIM_EMBEDDED_BUNDLE?: EmbeddedPayload | null;
    PHYSIM_EMBEDDED_HTML?: boolean;
  }
}
