/**
 * Buffer loading for both viewer modes.
 *
 * * **Live** (daemon): every buffer is fetched from
 *   ``/api/projects/<id>/files/<relative path>``.
 * * **Offline** (single exported HTML): buffers are read from the base64 blob in
 *   ``window.PHYSIM_EMBEDDED_BUNDLE.resources`` — zero network requests.
 *
 * Field archives may be quantized to ``uint16`` by the exporter when the size
 * budget demands it; :meth:`ResourceSet.float32` transparently expands them back
 * to float values using the recorded ``value_range``.
 */

import type {
  EmbeddedPayload,
  EmbeddedResource,
  FieldFrameInfo,
  FieldRecord,
  ResourceSet,
} from "./types";

function base64ToBytes(encoded: string): Uint8Array {
  const binary = atob(encoded);
  const bytes = new Uint8Array(binary.length);
  for (let index = 0; index < binary.length; index += 1) {
    bytes[index] = binary.charCodeAt(index);
  }
  return bytes;
}

function bytesToBase64(bytes: Uint8Array): string {
  let binary = "";
  const chunk = 0x8000;
  for (let offset = 0; offset < bytes.length; offset += chunk) {
    binary += String.fromCharCode(...bytes.subarray(offset, offset + chunk));
  }
  return btoa(binary);
}

function decodeFloat32(
  bytes: Uint8Array,
  encoding: string,
  range?: [number, number] | null,
): Float32Array {
  if (encoding === "u16") {
    const count = Math.floor(bytes.length / 2);
    const raw = new Uint16Array(bytes.buffer, bytes.byteOffset, count);
    const values = new Float32Array(count);
    const [low, high] = range ?? [0, 1];
    const scale = (high - low) / 65535;
    for (let index = 0; index < count; index += 1) {
      values[index] = low + raw[index] * scale;
    }
    return values;
  }
  return new Float32Array(bytes.buffer, bytes.byteOffset, bytes.length >> 2).slice();
}

/** Common implementation; subclasses only supply ``bytes`` and ``url``. */
abstract class BaseResourceSet implements ResourceSet {
  abstract readonly kind: "live" | "embedded";
  private readonly floatCache = new Map<string, Float32Array>();
  private readonly uintCache = new Map<string, Uint32Array>();

  abstract bytes(path: string): Promise<Uint8Array>;
  abstract url(path: string): string;

  descriptor(_path: string): EmbeddedResource | null {
    return null;
  }

  fieldFrames(_field: FieldRecord): FieldFrameInfo | null {
    return null;
  }

  async float32(path: string): Promise<Float32Array> {
    const cached = this.floatCache.get(path);
    if (cached) return cached;
    const descriptor = this.descriptor(path);
    const values = decodeFloat32(
      await this.bytes(path),
      descriptor?.encoding ?? "f4",
      descriptor?.value_range ?? null,
    );
    this.floatCache.set(path, values);
    return values;
  }

  async uint32(path: string): Promise<Uint32Array> {
    const cached = this.uintCache.get(path);
    if (cached) return cached;
    const bytes = await this.bytes(path);
    const values = new Uint32Array(bytes.buffer, bytes.byteOffset, bytes.length >> 2).slice();
    this.uintCache.set(path, values);
    return values;
  }
}

class LiveResourceSet extends BaseResourceSet {
  readonly kind = "live" as const;

  constructor(
    private readonly projectId: string,
    private readonly baseUrl = "",
  ) {
    super();
  }

  url(path: string): string {
    return `${this.baseUrl}/api/projects/${encodeURIComponent(this.projectId)}/files/${encodePath(path)}`;
  }

  async bytes(path: string): Promise<Uint8Array> {
    const response = await fetch(this.url(path), { headers: { Accept: "*/*" } });
    if (!response.ok) {
      throw new Error(`failed to load ${path}: HTTP ${response.status}`);
    }
    return new Uint8Array(await response.arrayBuffer());
  }
}

class EmbeddedResourceSet extends BaseResourceSet {
  readonly kind = "embedded" as const;

  constructor(private readonly payload: EmbeddedPayload) {
    super();
  }

  url(path: string): string {
    const resource = this.payload.resources[path];
    if (!resource) return "";
    return `data:${resource.mime ?? "application/octet-stream"};base64,${resource.base64}`;
  }

  override descriptor(path: string): EmbeddedResource | null {
    return this.payload.resources[path] ?? null;
  }

  override fieldFrames(field: FieldRecord): FieldFrameInfo | null {
    return this.payload.field_frames[`${field.mesh_id}:${field.name}`] ?? null;
  }

  async bytes(path: string): Promise<Uint8Array> {
    const resource = this.payload.resources[path];
    if (!resource) {
      throw new Error(`resource ${path} is not embedded in this report`);
    }
    return base64ToBytes(resource.base64);
  }
}

function encodePath(path: string): string {
  return path
    .split("/")
    .map((segment) => encodeURIComponent(segment))
    .join("/");
}

export function liveResources(projectId: string, baseUrl = ""): ResourceSet {
  return new LiveResourceSet(projectId, baseUrl);
}

export function embeddedResources(payload: EmbeddedPayload): ResourceSet {
  return new EmbeddedResourceSet(payload);
}

export function embeddedLooksTruncated(payload: EmbeddedPayload | null): boolean {
  return Boolean(payload?.meta?.data_omitted);
}

export { bytesToBase64 };
