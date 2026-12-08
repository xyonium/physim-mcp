/**
 * Three.js multi-mesh scene for the PhySim viewer.
 *
 * The scene consumes the bundler's normalized buffers directly:
 * every mesh is ``Float32Array(3 * n)`` positions + ``Uint32Array`` indices, and
 * every field is ``Float32Array(frames * n)`` of per-vertex scalars.  That means
 * the same code path renders a 1D sensor line, a 2D film and a 3D bulk mesh.
 *
 * Features: layer selector, surface-species overlay with a semi-transparent
 * casing, Viridis/Plasma/Inferno/Coolwarm vertex coloring with a live colorbar,
 * X/Y/Z clipping planes, wireframe and boundary-condition/tag overlays,
 * click-to-probe raycasting and smooth interpolated timeline playback.
 */

import * as THREE from "three";
import { OrbitControls } from "three/examples/jsm/controls/OrbitControls.js";

import type {
  BundlePayload,
  FieldRecord,
  MeshRecord,
  ProbeInfo,
  ResourceSet,
  TimelineInfo,
} from "./types";

export const COLORMAP_NAMES = ["viridis", "plasma", "inferno", "coolwarm"] as const;
export type ColormapName = (typeof COLORMAP_NAMES)[number];

type Stops = Array<[number, number, number]>;

const COLORMAP_STOPS: Record<ColormapName, Stops> = {
  viridis: [
    [68, 1, 84],
    [72, 40, 120],
    [62, 74, 137],
    [49, 104, 142],
    [38, 130, 142],
    [31, 158, 137],
    [53, 183, 121],
    [109, 205, 89],
    [180, 222, 44],
    [253, 231, 37],
  ],
  plasma: [
    [13, 8, 135],
    [70, 3, 159],
    [114, 1, 168],
    [156, 23, 158],
    [189, 55, 134],
    [216, 87, 107],
    [237, 121, 83],
    [251, 159, 58],
    [253, 202, 38],
    [240, 249, 33],
  ],
  inferno: [
    [0, 0, 4],
    [22, 11, 57],
    [66, 10, 104],
    [106, 23, 110],
    [147, 38, 103],
    [188, 55, 84],
    [221, 81, 58],
    [243, 120, 25],
    [252, 165, 10],
    [252, 255, 164],
  ],
  coolwarm: [
    [59, 76, 192],
    [98, 130, 234],
    [141, 176, 254],
    [184, 208, 249],
    [221, 221, 221],
    [245, 196, 173],
    [244, 154, 123],
    [222, 96, 77],
    [180, 4, 38],
    [120, 0, 15],
  ],
};

const LUT_SIZE = 256;
const LUTS = new Map<ColormapName, Float32Array>();

function buildLut(name: ColormapName): Float32Array {
  const cached = LUTS.get(name);
  if (cached) return cached;
  const stops = COLORMAP_STOPS[name] ?? COLORMAP_STOPS.viridis;
  const lut = new Float32Array(LUT_SIZE * 3);
  for (let index = 0; index < LUT_SIZE; index += 1) {
    const position = (index / (LUT_SIZE - 1)) * (stops.length - 1);
    const lower = Math.floor(position);
    const upper = Math.min(lower + 1, stops.length - 1);
    const fraction = position - lower;
    for (let channel = 0; channel < 3; channel += 1) {
      const value =
        stops[lower][channel] + (stops[upper][channel] - stops[lower][channel]) * fraction;
      lut[index * 3 + channel] = value / 255;
    }
  }
  LUTS.set(name, lut);
  return lut;
}

/** CSS ``linear-gradient`` approximation used for the colorbar swatch. */
export function colormapCss(name: string): string {
  const key: ColormapName = (COLORMAP_NAMES as readonly string[]).includes(name)
    ? (name as ColormapName)
    : "viridis";
  const stops = COLORMAP_STOPS[key];
  const gradient = stops
    .map(([red, green, blue], index) => {
      const percentage = (index / (stops.length - 1)) * 100;
      return `rgb(${red} ${green} ${blue}) ${percentage.toFixed(1)}%`;
    })
    .join(", ");
  return `linear-gradient(90deg, ${gradient})`;
}

const TAG_PALETTE: Array<[number, number, number]> = [
  [56, 189, 248],
  [244, 114, 182],
  [250, 204, 21],
  [52, 211, 153],
  [167, 139, 250],
  [251, 146, 60],
  [96, 165, 250],
  [248, 113, 113],
  [45, 212, 191],
  [232, 121, 249],
];

export function tagColorRgb(tag: number): [number, number, number] {
  const index = Math.abs(Math.trunc(tag) - 1) % TAG_PALETTE.length;
  const [red, green, blue] = TAG_PALETTE[index];
  return [red / 255, green / 255, blue / 255];
}

export function tagColorCss(tag: number): string {
  const index = Math.abs(Math.trunc(tag) - 1) % TAG_PALETTE.length;
  const [red, green, blue] = TAG_PALETTE[index];
  return `rgb(${red} ${green} ${blue})`;
}

function isHiddenAlias(mesh: MeshRecord): boolean {
  return mesh.metadata?.hidden === true;
}

function meshLabel(meshId: string): string {
  if (meshId === "whole_domain") return "Whole domain";
  if (meshId.startsWith("submesh_")) return `Subdomain · ${meshId.slice("submesh_".length)}`;
  if (meshId.startsWith("surface_")) return `Surface · ${meshId.slice("surface_".length)}`;
  return meshId;
}

interface Layer {
  meshId: string;
  label: string;
  mesh: MeshRecord;
  field: FieldRecord | null;
  loadedFieldName: string | null;
  loadedDataPath: string | null;
  values: Float32Array | null;
  frameCount: number;
  times: number[];
  vertices: Float32Array;
  indices: Uint32Array | null;
  tags: Uint32Array | null;
  geometry: THREE.BufferGeometry;
  object: THREE.Object3D;
  tagOverlay: THREE.Group | null;
  material: THREE.Material & {
    opacity: number;
    transparent: boolean;
    depthWrite: boolean;
    wireframe?: boolean;
    clippingPlanes?: THREE.Plane[] | null;
  };
  colors: Float32Array;
  range: [number, number];
  kind: "triangle" | "line" | "point";
  tagColored: boolean;
}

export interface SceneOptions {
  onProbe?: (probe: ProbeInfo | null) => void;
  onTimeline?: (timeline: TimelineInfo) => void;
  onColorbar?: (info: {
    name: string;
    units: string;
    range: [number, number];
    colormap: string;
    frameLabel: string;
  }) => void;
  onStatus?: (message: string) => void;
}

export class ViewerScene {
  private readonly container: HTMLElement;
  private readonly bundle: BundlePayload;
  private readonly resources: ResourceSet;
  private readonly options: SceneOptions;
  private readonly renderer: THREE.WebGLRenderer;
  private readonly scene = new THREE.Scene();
  private readonly camera: THREE.PerspectiveCamera;
  private readonly controls: OrbitControls;
  private readonly raycaster = new THREE.Raycaster();
  private readonly clock = new THREE.Clock();
  private readonly layers = new Map<string, Layer>();
  private readonly planes: THREE.Plane[] = [];
  private readonly resizeObserver: ResizeObserver;
  private readonly marker: THREE.Mesh;
  private activeMeshId: string | null = null;
  private colormap: ColormapName = "viridis";
  private overlay = false;
  private bcTags = false;
  private frame = 0;
  private speed = 1;
  private loop = true;
  private playing = false;
  private disposed = false;
  private dirty = true;
  private animationHandle = 0;
  private pointerStart: { x: number; y: number } | null = null;
  private bounds = new THREE.Box3(new THREE.Vector3(-1, -1, -1), new THREE.Vector3(1, 1, 1));
  private radius = 1;
  /** True when the raw geometry is flat in Z (computed *before* axis padding). */
  private isPlanar = false;

  constructor(container: HTMLElement, bundle: BundlePayload, resources: ResourceSet, options: SceneOptions = {}) {
    this.container = container;
    this.bundle = bundle;
    this.resources = resources;
    this.options = options;

    const width = Math.max(container.clientWidth, 320);
    const height = Math.max(container.clientHeight, 240);
    this.renderer = new THREE.WebGLRenderer({ antialias: true, alpha: true, powerPreference: "high-performance" });
    this.renderer.setPixelRatio(Math.min(window.devicePixelRatio || 1, 2));
    this.renderer.setSize(width, height, false);
    this.renderer.localClippingEnabled = true;
    this.renderer.outputColorSpace = THREE.LinearSRGBColorSpace;
    this.renderer.domElement.classList.add("physim-canvas");
    this.renderer.domElement.setAttribute("aria-label", "Interactive multi-mesh simulation view");
    container.replaceChildren(this.renderer.domElement);

    this.camera = new THREE.PerspectiveCamera(38, width / height, 1e-6, 1e6);
    this.camera.position.set(1, 1, 1);

    this.controls = new OrbitControls(this.camera, this.renderer.domElement);
    this.controls.enableDamping = true;
    this.controls.dampingFactor = 0.06;
    this.controls.rotateSpeed = 0.9;
    this.controls.zoomSpeed = 0.9;
    this.controls.addEventListener("change", () => {
      this.dirty = true;
    });

    const hemisphere = new THREE.HemisphereLight(0xbfdbfe, 0x0f172a, 1.15);
    this.scene.add(hemisphere);
    const keyLight = new THREE.DirectionalLight(0xffffff, 1.35);
    keyLight.position.set(2.5, 3.5, 2.0);
    this.scene.add(keyLight);
    const rimLight = new THREE.DirectionalLight(0x38bdf8, 0.7);
    rimLight.position.set(-2.5, -1.5, -2.0);
    this.scene.add(rimLight);

    for (const axis of [new THREE.Vector3(1, 0, 0), new THREE.Vector3(0, 1, 0), new THREE.Vector3(0, 0, 1)]) {
      const plane = new THREE.Plane(axis, 1e9);
      this.planes.push(plane);
    }

    const markerGeometry = new THREE.SphereGeometry(1, 16, 12);
    this.marker = new THREE.Mesh(
      markerGeometry,
      new THREE.MeshBasicMaterial({ color: 0xf472b6, toneMapped: false }),
    );
    this.marker.visible = false;
    this.marker.renderOrder = 10;
    this.scene.add(this.marker);

    this.resizeObserver = new ResizeObserver(() => this.resize());
    this.resizeObserver.observe(container);
    this.renderer.domElement.addEventListener("pointerdown", this.onPointerDown);
    this.renderer.domElement.addEventListener("pointerup", this.onPointerUp);
    this.animationHandle = requestAnimationFrame(this.tick);
  }

  // -- loading ---------------------------------------------------------
  async load(preferred?: { meshId: string; fieldName: string | null }): Promise<void> {
    const entries = Object.entries(this.bundle.meshes).filter(([, mesh]) => !isHiddenAlias(mesh));
    if (!entries.length) {
      this.options.onStatus?.("This bundle contains no renderable meshes.");
      return;
    }
    for (const [meshId, mesh] of entries) {
      if (!mesh.vertices || !mesh.indices) continue;
      try {
        const [vertices, indices] = await Promise.all([
          this.resources.float32(mesh.vertices),
          this.resources.uint32(mesh.indices),
        ]);
        const tags =
          mesh.cell_tags && mesh.n_cells > 0
            ? await this.resources.uint32(mesh.cell_tags).catch(() => null)
            : null;
        const field = this.bundle.fields.find((candidate) => candidate.mesh_id === meshId) ?? null;
        const layer = this.buildLayer(meshId, mesh, vertices, indices, tags, field);
        if (field) {
          await this.ensureFieldData(layer, field);
        }
        this.layers.set(meshId, layer);
        this.scene.add(layer.object);
        if (layer.tagOverlay) {
          this.scene.add(layer.tagOverlay);
        }
      } catch (error) {
        this.options.onStatus?.(
          `Could not load layer ${meshLabel(meshId)}: ${(error as Error).message}`,
        );
      }
    }
    if (!this.layers.size) {
      this.options.onStatus?.("No mesh buffers could be loaded.");
      return;
    }
    this.computeBounds();
    this.addSceneHelpers();
    this.frameAll();
    // The active layer must be the one the layer <select> shows first
    // (``choices[0]``) — not simply the first mesh inserted, which may be an
    // uncoloured ``whole_domain`` host mesh while the data lives on a
    // codim-0 submesh (multi-region runs such as the CGM sensor).
    const first = this.layers.keys().next().value as string;
    const active =
      preferred && this.layers.has(preferred.meshId)
        ? preferred
        : { meshId: first, fieldName: this.layers.get(first)?.field?.name ?? null };
    const activeLayer = this.layers.get(active.meshId);
    const activeField = this.bundle.fields.find(
      (candidate) =>
        candidate.mesh_id === active.meshId && candidate.name === (active.fieldName ?? ""),
    );
    if (activeLayer && activeField) {
      await this.ensureFieldData(activeLayer, activeField);
    }
    // Start transient runs on the final converged frame so the initial canvas
    // immediately displays the spatial field gradient (at t = 0 many fields have
    // a uniform initial condition). Clicking Play rewinds from the end to frame 0.
    this.frame = Math.max(this.frameCount - 1, 0);
    await this.setActiveLayer(active.meshId, active.fieldName);
    this.emitTimeline();
    this.dirty = true;
  }

  private buildLayer(
    meshId: string,
    mesh: MeshRecord,
    vertices: Float32Array,
    indices: Uint32Array,
    tags: Uint32Array | null,
    field: FieldRecord | null,
  ): Layer {
    const geometry = new THREE.BufferGeometry();
    geometry.setAttribute("position", new THREE.BufferAttribute(vertices, 3));
    geometry.setIndex(new THREE.BufferAttribute(indices, 1));
    const colors = new Float32Array((vertices.length / 3) * 3);
    geometry.setAttribute("color", new THREE.BufferAttribute(colors, 3));
    const kind: Layer["kind"] =
      mesh.cell_type === "line" ? "line" : mesh.cell_type === "point" ? "point" : "triangle";
    if (kind === "triangle") {
      geometry.computeVertexNormals();
    }
    geometry.computeBoundingSphere();

    let material: Layer["material"];
    let object: THREE.Object3D;
    if (kind === "line") {
      const lineMaterial = new THREE.LineBasicMaterial({
        vertexColors: true,
        toneMapped: false,
        transparent: true,
        opacity: 1,
        depthTest: false,
        clippingPlanes: this.planes,
      });
      material = lineMaterial as Layer["material"];
      const lineSegments = new THREE.LineSegments(geometry, lineMaterial);
      const surfacePoints = new THREE.Points(
        geometry,
        new THREE.PointsMaterial({
          vertexColors: true,
          toneMapped: false,
          size: 6.5,
          sizeAttenuation: false,
          transparent: true,
          opacity: 1,
          depthTest: false,
          clippingPlanes: this.planes,
        }),
      );
      surfacePoints.renderOrder = 6;
      lineSegments.add(surfacePoints);
      object = lineSegments;
    } else if (kind === "point") {
      const pointMaterial = new THREE.PointsMaterial({
        vertexColors: true,
        toneMapped: false,
        size: 0.02,
        sizeAttenuation: true,
        transparent: true,
        opacity: 1,
        clippingPlanes: this.planes,
      });
      material = pointMaterial as Layer["material"];
      object = new THREE.Points(geometry, pointMaterial);
    } else {
      const meshMaterial = new THREE.MeshBasicMaterial({
        vertexColors: true,
        side: THREE.DoubleSide,
        toneMapped: false,
        transparent: true,
        opacity: 1,
        clippingPlanes: this.planes,
        polygonOffset: true,
        polygonOffsetFactor: 1,
        polygonOffsetUnits: 1,
      });
      material = meshMaterial as Layer["material"];
      object = new THREE.Mesh(geometry, meshMaterial);
    }
    object.visible = false;
    object.renderOrder = kind === "triangle" ? 0 : 5;
    const tagOverlay = this.buildTagOverlay(mesh, vertices, indices, tags, kind);
    const layer: Layer = {
      meshId,
      label: meshLabel(meshId),
      mesh,
      field,
      loadedFieldName: null,
      loadedDataPath: null,
      values: null,
      frameCount: 1,
      times: [],
      vertices,
      indices,
      tags,
      geometry,
      object,
      tagOverlay,
      material,
      colors,
      range: field?.value_range ?? [0, 1],
      kind,
      tagColored: false,
    };
    return layer;
  }

  private buildTagOverlay(
    mesh: MeshRecord,
    vertices: Float32Array,
    indices: Uint32Array,
    tags: Uint32Array | null,
    kind: Layer["kind"],
  ): THREE.Group | null {
    if (!tags || !tags.length || !indices.length) return null;
    const group = new THREE.Group();
    group.visible = false;
    group.renderOrder = 4;

    if (kind === "triangle") {
      const nCells = Math.min(mesh.n_cells, Math.floor(indices.length / 3), tags.length);
      if (nCells <= 0) return null;

      // 1. Subtle 14% subdomain tint (unindexed per-triangle so adjacent domains never bleed)
      const tintPositions = new Float32Array(nCells * 9);
      const tintColors = new Float32Array(nCells * 9);
      // 2. Crisp boundary and internal-interface edges
      const edgeMap = new Map<string, { u: number; v: number; tags: number[] }>();

      for (let cell = 0; cell < nCells; cell += 1) {
        const tag = tags[cell] ?? 0;
        const [r, g, b] = tagColorRgb(tag);
        const i0 = indices[cell * 3];
        const i1 = indices[cell * 3 + 1];
        const i2 = indices[cell * 3 + 2];
        const triVerts = [i0, i1, i2];
        for (let corner = 0; corner < 3; corner += 1) {
          const vIndex = triVerts[corner];
          const base = cell * 9 + corner * 3;
          tintPositions[base] = vertices[vIndex * 3] ?? 0;
          tintPositions[base + 1] = vertices[vIndex * 3 + 1] ?? 0;
          tintPositions[base + 2] = vertices[vIndex * 3 + 2] ?? 0;
          tintColors[base] = r;
          tintColors[base + 1] = g;
          tintColors[base + 2] = b;
        }
        const pairs: Array<[number, number]> = [
          [i0, i1],
          [i1, i2],
          [i2, i0],
        ];
        for (const [u, v] of pairs) {
          const low = Math.min(u, v);
          const high = Math.max(u, v);
          const key = `${low}:${high}`;
          const existing = edgeMap.get(key);
          if (existing) {
            existing.tags.push(tag);
          } else {
            edgeMap.set(key, { u: low, v: high, tags: [tag] });
          }
        }
      }

      const tintGeometry = new THREE.BufferGeometry();
      tintGeometry.setAttribute("position", new THREE.BufferAttribute(tintPositions, 3));
      tintGeometry.setAttribute("color", new THREE.BufferAttribute(tintColors, 3));
      const tintMaterial = new THREE.MeshBasicMaterial({
        vertexColors: true,
        side: THREE.DoubleSide,
        toneMapped: false,
        transparent: true,
        opacity: 0.14,
        depthWrite: false,
        clippingPlanes: this.planes,
      });
      const tintMesh = new THREE.Mesh(tintGeometry, tintMaterial);
      tintMesh.renderOrder = 3;
      group.add(tintMesh);

      const borderEdges: Array<{ u: number; v: number; tag: number }> = [];
      for (const entry of edgeMap.values()) {
        const isExterior = entry.tags.length === 1;
        const isInterface = entry.tags.some((t) => t !== entry.tags[0]);
        if (isExterior || isInterface) {
          borderEdges.push({ u: entry.u, v: entry.v, tag: entry.tags[0] ?? 0 });
        }
      }

      if (borderEdges.length) {
        const linePositions = new Float32Array(borderEdges.length * 6);
        const lineColors = new Float32Array(borderEdges.length * 6);
        for (let idx = 0; idx < borderEdges.length; idx += 1) {
          const { u, v, tag } = borderEdges[idx];
          const [r, g, b] = tagColorRgb(tag);
          const base = idx * 6;
          linePositions[base] = vertices[u * 3] ?? 0;
          linePositions[base + 1] = vertices[u * 3 + 1] ?? 0;
          linePositions[base + 2] = vertices[u * 3 + 2] ?? 0;
          linePositions[base + 3] = vertices[v * 3] ?? 0;
          linePositions[base + 4] = vertices[v * 3 + 1] ?? 0;
          linePositions[base + 5] = vertices[v * 3 + 2] ?? 0;
          lineColors[base] = r;
          lineColors[base + 1] = g;
          lineColors[base + 2] = b;
          lineColors[base + 3] = r;
          lineColors[base + 4] = g;
          lineColors[base + 5] = b;
        }
        const lineGeometry = new THREE.BufferGeometry();
        lineGeometry.setAttribute("position", new THREE.BufferAttribute(linePositions, 3));
        lineGeometry.setAttribute("color", new THREE.BufferAttribute(lineColors, 3));
        const lineMaterial = new THREE.LineBasicMaterial({
          vertexColors: true,
          toneMapped: false,
          transparent: true,
          opacity: 0.95,
          depthTest: false,
          clippingPlanes: this.planes,
        });
        const outline = new THREE.LineSegments(lineGeometry, lineMaterial);
        outline.renderOrder = 4;
        const outlineDots = new THREE.Points(
          lineGeometry,
          new THREE.PointsMaterial({
            vertexColors: true,
            toneMapped: false,
            size: 4.0,
            sizeAttenuation: false,
            transparent: true,
            opacity: 0.9,
            depthTest: false,
            clippingPlanes: this.planes,
          }),
        );
        outlineDots.renderOrder = 4;
        outline.add(outlineDots);
        group.add(outline);
      }
      return group;
    }
    return null;
  }

  private computeBounds(): void {
    const bounds = new THREE.Box3();
    for (const layer of this.layers.values()) {
      layer.geometry.computeBoundingBox();
      const box = layer.geometry.boundingBox;
      if (box) bounds.union(box);
    }
    if (bounds.isEmpty()) bounds.set(new THREE.Vector3(-1, -1, -1), new THREE.Vector3(1, 1, 1));
    const size = new THREE.Vector3();
    bounds.getSize(size);
    // Determine planarity from the *raw* spans: padding a flat axis below would
    // otherwise turn every 2D mesh into an apparently volumetric scene.
    const rawLargest = Math.max(size.x, size.y, 1e-12);
    this.isPlanar =
      size.z <= 1e-6 * Math.max(size.x, size.y, 1e-12) && rawLargest > 0;
    const largest = Math.max(size.x, size.y, size.z, 1e-9);
    if (size.x < largest * 1e-6) {
      bounds.min.x -= largest * 0.05;
      bounds.max.x += largest * 0.05;
    }
    if (size.y < largest * 1e-6) {
      bounds.min.y -= largest * 0.05;
      bounds.max.y += largest * 0.05;
    }
    if (size.z < largest * 1e-6) {
      bounds.min.z -= largest * 0.05;
      bounds.max.z += largest * 0.05;
    }
    this.bounds = bounds;
    this.bounds.getSize(size);
    this.radius = Math.max(size.x, size.y, size.z) * 0.5;
  }

  private addSceneHelpers(): void {
    const size = new THREE.Vector3();
    this.bounds.getSize(size);
    const center = new THREE.Vector3();
    this.bounds.getCenter(center);
    const span = Math.max(size.x, size.y, size.z);
    if (!Number.isFinite(span) || span <= 0) return;
    const axes = new THREE.AxesHelper(span * 0.35);
    axes.position.set(this.bounds.min.x, this.bounds.min.y, this.bounds.min.z);
    (axes.material as THREE.Material).depthWrite = false;
    this.scene.add(axes);
    const gridSize = span * 2.2;
    const grid = new THREE.GridHelper(gridSize, 10, 0x1e293b, 0x172033);
    grid.position.set(center.x, this.bounds.min.y - span * 0.08, center.z);
    (grid.material as THREE.Material).transparent = true;
    (grid.material as THREE.Material).opacity = 0.55;
    grid.visible = this.isPlanar;
    this.scene.add(grid);
  }

  private frameAll(): void {
    const size = new THREE.Vector3();
    this.bounds.getSize(size);
    const center = new THREE.Vector3();
    this.bounds.getCenter(center);
    const radius = Math.max(this.radius, 1e-9);
    const distance = radius * 3.2;
    const planar = this.isPlanar;
    if (planar) {
      this.camera.position.set(center.x, center.y, center.z + distance);
      this.camera.up.set(0, 1, 0);
    } else {
      this.camera.position.set(
        center.x + distance * 0.72,
        center.y + distance * 0.55,
        center.z + distance * 0.78,
      );
      this.camera.up.set(0, 0, 1);
    }
    this.controls.target.copy(center);
    this.camera.near = Math.max(radius * 0.001, 1e-9);
    this.camera.far = radius * 400;
    this.camera.updateProjectionMatrix();
    this.controls.update();
    this.marker.scale.setScalar(radius * 0.018);
    this.dirty = true;
  }

  // -- public controls --------------------------------------------------
  async setActiveLayer(meshId: string, fieldName: string | null): Promise<void> {
    const layer = this.layers.get(meshId);
    if (!layer) return;
    this.activeMeshId = meshId;
    const field = this.bundle.fields.find(
      (candidate) => candidate.mesh_id === meshId && candidate.name === (fieldName ?? ""),
    );
    if (field) {
      await this.ensureFieldData(layer, field);
    }
    this.applyVisibility();
    this.updateColors(true);
    this.emitTimeline();
    this.emitColorbar();
    this.dirty = true;
  }

  private async ensureFieldData(layer: Layer, field: FieldRecord): Promise<void> {
    layer.field = field;
    if (!field.data) return;
    if (
      layer.values &&
      layer.loadedFieldName === field.name &&
      layer.loadedDataPath === field.data
    ) {
      layer.range = field.value_range ?? layer.range;
      return;
    }
    try {
      const flat = await this.resources.float32(field.data);
      const frameInfo = this.resources.fieldFrames(field);
      const nVertices = Math.max(layer.mesh.n_vertices, 1);
      const frameCount = Math.max(Math.round(flat.length / nVertices), 1);
      layer.values = flat;
      layer.loadedFieldName = field.name;
      layer.loadedDataPath = field.data;
      layer.frameCount = frameCount;
      layer.times = frameInfo?.times?.length ? frameInfo.times : field.times ?? [];
      layer.range = field.value_range ?? [0, 1];
    } catch (error) {
      layer.values = null;
      layer.loadedFieldName = null;
      layer.loadedDataPath = null;
      this.options.onStatus?.(`Field ${field.name} unavailable: ${(error as Error).message}`);
    }
  }

  setOverlay(enabled: boolean): void {
    this.overlay = enabled;
    this.applyVisibility();
    this.updateColors(true);
    this.dirty = true;
  }

  setColormap(name: string): void {
    if (!(COLORMAP_NAMES as readonly string[]).includes(name)) return;
    this.colormap = name as ColormapName;
    for (const layer of this.layers.values()) layer.tagColored = false;
    this.updateColors(true);
    this.emitColorbar();
    this.dirty = true;
  }

  setBcTags(enabled: boolean): void {
    this.bcTags = enabled;
    for (const layer of this.layers.values()) {
      layer.tagColored = false;
      if (layer.tagOverlay) {
        layer.tagOverlay.visible = enabled && layer.object.visible;
      }
    }
    this.updateColors(true);
    this.dirty = true;
  }

  setWireframe(enabled: boolean): void {
    for (const layer of this.layers.values()) {
      if (layer.kind === "triangle") layer.material.wireframe = enabled;
    }
    this.dirty = true;
  }

  setClipAxis(axis: "x" | "y" | "z", normalized: number): void {
    const index = axis === "x" ? 0 : axis === "y" ? 1 : 2;
    const min = [this.bounds.min.x, this.bounds.min.y, this.bounds.min.z][index];
    const max = [this.bounds.max.x, this.bounds.max.y, this.bounds.max.z][index];
    const pad = Math.max((max - min) * 0.02, 1e-12);
    const clamped = Math.min(Math.max(normalized, 0), 1);
    const constant = -(min - pad + (max - min + 2 * pad) * clamped);
    this.planes[index].constant = constant;
    this.dirty = true;
  }

  setPlaying(playing: boolean): void {
    if (playing && this.frameCount > 1 && this.frame >= this.frameCount - 1) {
      this.frame = 0;
      this.updateColors();
      this.emitColorbar();
      this.dirty = true;
    }
    this.playing = playing;
    if (playing) {
      this.clock.getDelta();
    }
  }

  get isPlaying(): boolean {
    return this.playing;
  }

  setSpeed(speed: number): void {
    this.speed = speed;
  }

  setLoop(loop: boolean): void {
    this.loop = loop;
  }

  resetView(): void {
    this.frameAll();
    this.dirty = true;
  }

  get frameCount(): number {
    let frames = 1;
    for (const layer of this.layers.values()) frames = Math.max(frames, layer.frameCount);
    return frames;
  }

  setFrame(frame: number): void {
    const last = Math.max(this.frameCount - 1, 0);
    this.frame = Math.min(Math.max(frame, 0), last);
    this.updateColors();
    this.emitColorbar();
    this.dirty = true;
  }

  get currentFrame(): number {
    return this.frame;
  }

  dispose(): void {
    this.disposed = true;
    cancelAnimationFrame(this.animationHandle);
    this.resizeObserver.disconnect();
    this.renderer.domElement.removeEventListener("pointerdown", this.onPointerDown);
    this.renderer.domElement.removeEventListener("pointerup", this.onPointerUp);
    this.controls.dispose();
    for (const layer of this.layers.values()) {
      layer.geometry.dispose();
      layer.material.dispose();
      if (layer.tagOverlay) {
        layer.tagOverlay.traverse((child) => {
          const meshChild = child as THREE.Mesh;
          if (meshChild.geometry) meshChild.geometry.dispose();
          if (meshChild.material) (meshChild.material as THREE.Material).dispose();
        });
      }
    }
    this.marker.geometry.dispose();
    (this.marker.material as THREE.Material).dispose();
    this.scene.clear();
    this.renderer.dispose();
    this.container.replaceChildren();
  }

  // -- internals --------------------------------------------------------
  private applyVisibility(): void {
    const active = this.activeMeshId;
    const activeIsSurface = active?.startsWith("surface_") ?? false;
    const hasSurfaceOverlay = [...this.layers.keys()].some((meshId) =>
      meshId.startsWith("surface_"),
    );
    const hostTriangleId =
      this.layers.has("whole_domain")
        ? "whole_domain"
        : ([...this.layers.values()]
            .filter((item) => item.kind === "triangle" && !item.meshId.startsWith("surface_"))
            .sort((a, b) => b.mesh.n_vertices - a.mesh.n_vertices)[0]?.meshId ?? null);

    for (const layer of this.layers.values()) {
      const isActive = layer.meshId === active;
      const isSurface = layer.meshId.startsWith("surface_");
      let visible = isActive;
      if (!visible && this.overlay && isSurface) visible = true;
      if (!visible && (this.overlay || activeIsSurface) && activeIsSurface && hasSurfaceOverlay) {
        visible = layer.kind === "triangle" && layer.meshId === hostTriangleId;
        layer.material.opacity = isSurface ? 0.95 : 0.22;
        layer.material.depthWrite = false;
      } else {
        layer.material.opacity = 1;
        layer.material.depthWrite = true;
      }
      if (isActive) {
        layer.material.opacity = 1;
        layer.material.depthWrite = true;
      }
      layer.object.visible = visible;
      if (layer.tagOverlay) {
        layer.tagOverlay.visible = this.bcTags && visible;
      }
    }
  }

  /**
   * Map the global timeline position onto *this* layer's own keyframes.
   *
   * A steady layer (``frames = 1``) stays on frame 0 while a transient overlay
   * scrubs, instead of reading past its buffer and rendering zeros.
   */
  private layerFramePosition(layer: Layer): {
    index: number;
    low: number;
    high: number;
    blend: number;
  } {
    const nVertices = Math.max(layer.mesh.n_vertices, 1);
    const derived = layer.values
      ? Math.round(layer.values.length / nVertices)
      : layer.frameCount;
    const count = Math.max(1, derived || 1);
    const index = Math.min(Math.max(this.frame, 0), count - 1);
    const low = Math.floor(index);
    const high = Math.min(Math.ceil(index), count - 1);
    return { index, low, high, blend: index - low };
  }

  private updateColors(force = false): void {
    const lut = buildLut(this.colormap);
    for (const layer of this.layers.values()) {
      if (!layer.object.visible && !force) continue;
      const colors = layer.colors;
      if (layer.values && layer.field) {
        const nVertices = layer.mesh.n_vertices;
        const [low, high] = layer.range;
        const span = high - low || 1;
        const framePosition = this.layerFramePosition(layer);
        const offsetLow = framePosition.low * nVertices;
        const offsetHigh = framePosition.high * nVertices;
        for (let index = 0; index < nVertices; index += 1) {
          const first = layer.values[offsetLow + index] ?? 0;
          const second = layer.values[offsetHigh + index] ?? first;
          const value = first + (second - first) * framePosition.blend;
          let normalized = (value - low) / span;
          if (!Number.isFinite(normalized)) normalized = 0;
          normalized = Math.min(Math.max(normalized, 0), 1);
          const lutIndex = (normalized * (LUT_SIZE - 1)) | 0;
          colors[index * 3] = lut[lutIndex * 3];
          colors[index * 3 + 1] = lut[lutIndex * 3 + 1];
          colors[index * 3 + 2] = lut[lutIndex * 3 + 2];
        }
      } else if (this.bcTags && layer.tags && layer.tags.length) {
        if (!layer.tagColored) {
          this.applyTagColors(layer, colors, lut);
          layer.tagColored = true;
        }
      } else {
        const nVertices = layer.mesh.n_vertices;
        for (let index = 0; index < nVertices; index += 1) {
          colors[index * 3] = 0.23;
          colors[index * 3 + 1] = 0.51;
          colors[index * 3 + 2] = 0.96;
        }
      }
      const attribute = layer.geometry.getAttribute("color") as THREE.BufferAttribute;
      attribute.needsUpdate = true;
    }
  }

  private applyTagColors(layer: Layer, colors: Float32Array, lut: Float32Array): void {
    const tags = layer.tags;
    if (!tags) return;
    const unique = new Set<number>();
    for (let index = 0; index < layer.mesh.n_cells; index += 1) unique.add(tags[index] ?? 0);
    const palette = [...unique].sort((a, b) => a - b);
    const nVertices = layer.mesh.n_vertices;
    const indices = layer.indices;
    for (let index = 0; index < nVertices; index += 1) {
      colors[index * 3] = 0.35;
      colors[index * 3 + 1] = 0.4;
      colors[index * 3 + 2] = 0.48;
    }
    if (!indices) return;
    for (let cell = 0; cell < palette.length; cell += 1) {
      const ratio = palette.length > 1 ? cell / (palette.length - 1) : 0.5;
      const lutIndex = (ratio * (LUT_SIZE - 1)) | 0;
      const red = lut[lutIndex * 3];
      const green = lut[lutIndex * 3 + 1];
      const blue = lut[lutIndex * 3 + 2];
      for (let primitive = 0; primitive < layer.mesh.n_cells; primitive += 1) {
        if ((tags[primitive] ?? 0) !== palette[cell]) continue;
        for (const vertex of this.primitiveVertices(layer, primitive)) {
          if (vertex >= nVertices) continue;
          colors[vertex * 3] = red;
          colors[vertex * 3 + 1] = green;
          colors[vertex * 3 + 2] = blue;
        }
      }
    }
  }

  private primitiveVertices(layer: Layer, primitive: number): number[] {
    if (!layer.indices) return [];
    if (layer.kind === "triangle") {
      return [
        layer.indices[primitive * 3],
        layer.indices[primitive * 3 + 1],
        layer.indices[primitive * 3 + 2],
      ];
    }
    if (layer.kind === "line") {
      return [layer.indices[primitive * 2], layer.indices[primitive * 2 + 1]];
    }
    return [layer.indices[primitive]];
  }

  private emitTimeline(): void {
    let frames = 1;
    let times: number[] = [];
    for (const layer of this.layers.values()) {
      if (layer.frameCount > frames) {
        frames = layer.frameCount;
        times = layer.times;
      }
    }
    this.options.onTimeline?.({ frames, times });
    this.emitColorbar();
  }

  private emitColorbar(): void {
    const layer = this.activeMeshId ? this.layers.get(this.activeMeshId) : undefined;
    if (!layer) return;
    const globalFrame = Math.min(
      Math.round(this.frame),
      Math.max(this.frameCount - 1, 0),
    );
    const position = this.layerFramePosition(layer);
    const layerFrame = Math.round(position.index);
    const time = layer.times[Math.min(layerFrame, layer.times.length - 1)];
    const clamped = layer.frameCount > 1 && layerFrame !== globalFrame;
    const frameLabel =
      `frame ${globalFrame + 1} / ${this.frameCount}` +
      (clamped ? ` · layer ${layerFrame + 1}/${layer.frameCount}` : "") +
      (Number.isFinite(time) ? ` · t = ${formatTime(time)}` : "");
    this.options.onColorbar?.({
      name: layer.field?.name ?? "geometry",
      units: layer.field?.units ?? "",
      range: layer.range,
      colormap: this.colormap,
      frameLabel,
    });
  }

  private onPointerDown = (event: PointerEvent): void => {
    this.pointerStart = { x: event.clientX, y: event.clientY };
  };

  private onPointerUp = (event: PointerEvent): void => {
    if (!this.pointerStart) return;
    const distance = Math.hypot(
      event.clientX - this.pointerStart.x,
      event.clientY - this.pointerStart.y,
    );
    this.pointerStart = null;
    if (distance > 4) return;
    this.probe(event);
  };

  private probe(event: PointerEvent): void {
    const rect = this.renderer.domElement.getBoundingClientRect();
    const ndc = new THREE.Vector2(
      ((event.clientX - rect.left) / rect.width) * 2 - 1,
      -((event.clientY - rect.top) / rect.height) * 2 + 1,
    );
    this.raycaster.setFromCamera(ndc, this.camera);
    this.raycaster.params.Line.threshold = this.radius * 0.02;
    this.raycaster.params.Points.threshold = this.radius * 0.02;
    const visible = [...this.layers.values()]
      .filter((layer) => layer.object.visible)
      .map((layer) => layer.object);
    const hits = this.raycaster.intersectObjects(visible, false);
    if (!hits.length) {
      this.marker.visible = false;
      this.options.onProbe?.(null);
      this.dirty = true;
      return;
    }
    const hit = hits[0];
    const layer = [...this.layers.values()].find((candidate) => candidate.object === hit.object);
    if (!layer) return;
    const face = hit.face;
    let vertices = layer.indices ? [layer.indices[hit.faceIndex ?? 0] ?? 0] : [];
    if (face) vertices = [face.a, face.b, face.c];
    const value = this.sampleField(layer, vertices);
    const tag =
      layer.tags && layer.mesh.cell_type === "triangle" && layer.tags.length > (hit.faceIndex ?? 0)
        ? layer.tags[hit.faceIndex ?? 0]
        : null;
    this.marker.position.copy(hit.point);
    this.marker.visible = true;
    this.options.onProbe?.({
      meshId: layer.meshId,
      meshLabel: layer.label,
      fieldName: layer.field?.name ?? "",
      units: layer.field?.units ?? "",
      value,
      position: [hit.point.x, hit.point.y, hit.point.z],
      tag,
    });
    this.dirty = true;
  }

  private sampleField(layer: Layer, vertices: number[]): number | null {
    if (!layer.values || !layer.field || !vertices.length) return null;
    const nVertices = layer.mesh.n_vertices;
    const framePosition = this.layerFramePosition(layer);
    let total = 0;
    let count = 0;
    for (const vertex of vertices) {
      if (vertex >= nVertices) continue;
      const first = layer.values[framePosition.low * nVertices + vertex] ?? 0;
      const second = layer.values[framePosition.high * nVertices + vertex] ?? first;
      total += first + (second - first) * framePosition.blend;
      count += 1;
    }
    return count ? total / count : null;
  }

  private resize(): void {
    const width = Math.max(this.container.clientWidth, 200);
    const height = Math.max(this.container.clientHeight, 160);
    this.renderer.setSize(width, height, false);
    this.camera.aspect = width / height;
    this.camera.updateProjectionMatrix();
    this.dirty = true;
  }

  private tick = (): void => {
    if (this.disposed) return;
    this.animationHandle = requestAnimationFrame(this.tick);
    const delta = Math.min(this.clock.getDelta(), 0.12);
    if (this.playing) {
      const frames = this.frameCount;
      if (frames > 1) {
        this.frame += delta * this.speed * 4;
        if (this.frame > frames - 1) {
          if (this.loop) {
            this.frame = 0;
          } else {
            this.frame = frames - 1;
            this.playing = false;
          }
        }
        this.updateColors();
        this.emitColorbar();
        this.dirty = true;
      }
    }
    if (this.controls.enabled) this.controls.update();
    if (this.dirty) {
      this.renderer.render(this.scene, this.camera);
      this.dirty = false;
    }
  };
}

export function formatTime(value: number | undefined): string {
  if (value === undefined || !Number.isFinite(value)) return "—";
  const magnitude = Math.abs(value);
  if (magnitude === 0) return "0 s";
  if (magnitude < 1e-3 || magnitude >= 1e5) return `${value.toExponential(2)} s`;
  return `${value.toPrecision(4)} s`;
}
