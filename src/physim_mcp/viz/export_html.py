"""Single-file, fully offline HTML export of a PhySim visualization bundle.

``export_standalone_html`` inlines three things into one ``viz/report.html``:

* the compiled SPA from :mod:`physim_mcp.viz.static` (CSS in a ``<style>`` tag,
  JavaScript gzip-compressed and executed from a blob module);
* the bundle metadata JSON;
* every binary buffer (mesh vertices/indices/tags and field frames) as base64,
  with per-field keyframe plans for downsampled exports.

No ``node`` process, HTTP server or network access is needed to open the result:
the document sets ``window.PHYSIM_EMBEDDED_BUNDLE`` and the viewer reads every
buffer from it.

Size budget
-----------
``max_size_mb`` is enforced on the *final file size*.  When the payload is too
large the exporter walks a deterministic reduction ladder:

1. keep the optional Plotly.js engine (``assets/plotly.min.js``, ~1.4 MB
   gzipped) → drop it and fall back to the built-in interactive SVG charts;
2. inline every KaTeX font (best typography) → inline only the ``woff2`` fonts
   → drop ``@font-face`` blocks entirely (system fallback fonts);
3. halve the number of transient keyframes repeatedly (always keeping frame
   ``0`` and frame ``-1``, down to a minimum of 2 frames);
4. quantize Float32 field frames to Uint16 with a per-field value range;
5. trim redundant buffers (cell tags, then field data entirely).

Each step is measured against the budget and the first fitting combination is
written, so a sub-megabyte report is possible while a 20 MB export keeps full
precision *and* the real Plotly.js charts.
"""

from __future__ import annotations

import base64
import gzip
import html as html_module
import json
import math
import os
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import numpy as np

from physim_mcp.viz.bundler import build_viz_bundle, bundle_payload, load_bundle

__all__ = [
    "ExportBudgetExceeded",
    "export_standalone_html",
    "STATIC_DIR",
    "MIN_FRAMES",
]


class ExportBudgetExceeded(ValueError):
    """The requested ``max_size_mb`` cannot be met even at minimum fidelity."""

STATIC_DIR = Path(__file__).with_name("static")
MIN_FRAMES = 2

_SCRIPT_SRC_RE = re.compile(r"<script\b[^>]*\bsrc=[\"']([^\"']+)[\"'][^>]*>", re.IGNORECASE)
#: Optional global engines referenced from ``index.html`` but *not* part of the
#: single self-contained SPA module (they are embedded as their own payload).
_OPTIONAL_GLOBAL_ASSETS = ("plotly.min.js",)
_LINK_TAG_RE = re.compile(r"<link\b[^>]*>", re.IGNORECASE)
_ATTRIBUTE_RE = re.compile(r"\b(href|rel)=[\"']([^\"']+)[\"']", re.IGNORECASE)
_FONT_FACE_RE = re.compile(r"@font-face\s*\{[^}]*\}", re.DOTALL)
_FONT_SOURCE_RE = re.compile(
    r"url\(\s*[\"']?([^)\"']+)[\"']?\s*\)\s*format\(\s*[\"']?([\w-]+)[\"']?\s*\)",
    re.IGNORECASE,
)
_FONT_FAMILY_RE = re.compile(r"font-family\s*:\s*([^;}]+)", re.IGNORECASE)
_FONT_STYLE_RE = re.compile(r"font-style\s*:\s*([^;}]+)", re.IGNORECASE)
_FONT_WEIGHT_RE = re.compile(r"font-weight\s*:\s*([^;}]+)", re.IGNORECASE)
_FONT_MIME = {
    ".woff2": "font/woff2",
    ".woff": "font/woff",
    ".ttf": "font/ttf",
    ".otf": "font/otf",
}

_BOOTSTRAP = r"""
window.PHYSIM_EMBEDDED_BUNDLE = null;
window.PHYSIM_EMBEDDED_HTML = true;
(function () {
  "use strict";
  function decodePayload(text) {
    var binary = atob(text.trim());
    var bytes = new Uint8Array(binary.length);
    for (var index = 0; index < binary.length; index += 1) {
      bytes[index] = binary.charCodeAt(index);
    }
    if (typeof DecompressionStream === "undefined") {
      return Promise.reject(
        new Error("This browser does not support DecompressionStream; open the report in a current browser.")
      );
    }
    return new Response(
      new Blob([bytes]).stream().pipeThrough(new DecompressionStream("gzip"))
    ).text();
  }
  function evaluateGlobal(source) {
    var script = document.createElement("script");
    script.textContent = source;
    var parent = document.head || document.documentElement;
    parent.appendChild(script);
    if (script.parentNode) {
      script.parentNode.removeChild(script);
    }
  }
  // The Plotly.js engine is optional: generous exports embed it, lean <2 MB
  // exports drop it in the size-budget ladder.  Either way the report must
  // start, so a missing/failed payload resolves to the SVG chart engine.
  function loadPlotly() {
    var node = document.getElementById("physim-plotly-payload");
    if (!node) {
      return Promise.resolve(false);
    }
    return decodePayload(node.textContent)
      .then(function (source) {
        evaluateGlobal(source);
        return Boolean(window.Plotly);
      })
      .catch(function (error) {
        if (window.console) {
          window.console.warn("PhySim: Plotly.js payload unavailable, using SVG charts", error);
        }
        return false;
      });
  }
  loadPlotly()
    .then(function () {
      return decodePayload(document.getElementById("physim-bundle-payload").textContent);
    })
    .then(function (bundleJson) {
      window.PHYSIM_EMBEDDED_BUNDLE = JSON.parse(bundleJson);
      return decodePayload(document.getElementById("physim-app-payload").textContent);
    })
    .then(function (source) {
      var url = URL.createObjectURL(new Blob([source], { type: "text/javascript" }));
      return import(url).finally(function () {
        URL.revokeObjectURL(url);
      });
    })
    .catch(function (error) {
      var target = document.getElementById("app") || document.body;
      target.innerHTML =
        '<div class="fatal"><h1>Offline report could not start</h1>' +
        '<p class="fatal-detail"></p></div>';
      var detail = target.querySelector(".fatal-detail");
      if (detail) {
        detail.textContent = String(error && error.message ? error.message : error);
      }
      if (window.console) {
        window.console.error(error);
      }
    });
})();
"""

_HTML_TEMPLATE = """<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8" />
<meta name="viewport" content="width=device-width, initial-scale=1" />
<meta name="color-scheme" content="dark" />
<meta name="generator" content="PhySim viz_export_html" />
<title>{title}</title>
<style>
{css}
</style>
</head>
<body>
<div id="app"></div>
<noscript>This PhySim report needs JavaScript to render its interactive Three.js scene.</noscript>
{plotly_payload}<script id="physim-bundle-payload" type="application/gzip-base64">{bundle_payload}</script>
<script id="physim-app-payload" type="application/gzip-base64">{app_payload}</script>
<script>{bootstrap}</script>
</body>
</html>
"""

_PLOTLY_PAYLOAD_TEMPLATE = (
    '<script id="physim-plotly-payload" type="application/x-physim-gzip-base64">'
    "{payload}</script>\n"
)


# ---------------------------------------------------------------------------
# Static SPA assets
# ---------------------------------------------------------------------------
def _parse_index(index_html: str) -> tuple[list[str], list[str]]:
    scripts = [
        match.group(1)
        for match in _SCRIPT_SRC_RE.finditer(index_html)
        if match.group(1).startswith("/")
    ]
    styles: list[str] = []
    for tag in _LINK_TAG_RE.findall(index_html):
        attributes = {key.lower(): value for key, value in _ATTRIBUTE_RE.findall(tag)}
        if "stylesheet" in attributes.get("rel", "").lower() and "href" in attributes:
            href = attributes["href"]
            if href.startswith("/"):
                styles.append(href)
    return scripts, styles


def _load_assets(static_dir: Path) -> tuple[str, str, dict[str, Path], bytes | None]:
    """Read the built SPA: ``(javascript, css, font files by /assets URL, plotly)``.

    ``index.html`` may reference one optional global engine (``plotly.min.js``)
    as its own classic script in addition to the single self-contained ES
    module chunk.  The engine is returned as raw bytes so the budget ladder can
    decide whether to embed it; the "exactly one module chunk" invariant still
    applies to everything else.
    """
    index_path = static_dir / "index.html"
    if not index_path.is_file():
        raise RuntimeError(
            f"viewer static assets are missing at {static_dir}; build the frontend with "
            "`cd src/physim_mcp/viz/frontend && pnpm install && pnpm run build`"
        )
    scripts, styles = _parse_index(index_path.read_text(encoding="utf-8"))
    module_scripts = [
        url for url in scripts if not any(url.endswith(name) for name in _OPTIONAL_GLOBAL_ASSETS)
    ]
    optional_urls = [
        url for url in scripts if any(url.endswith(name) for name in _OPTIONAL_GLOBAL_ASSETS)
    ]
    if not module_scripts:
        raise RuntimeError(f"{index_path} does not reference any built JavaScript chunk")
    javascript_parts: list[str] = []
    for url in module_scripts:
        path = static_dir / url.lstrip("/")
        if not path.is_file():
            raise RuntimeError(f"viewer asset {url} referenced by index.html is missing")
        javascript_parts.append(path.read_text(encoding="utf-8"))
    if len(javascript_parts) > 1:
        raise RuntimeError(
            "viewer build must emit a single self-contained JavaScript chunk "
            f"(found {len(javascript_parts)}); check vite.config.ts"
        )
    plotly_bytes: bytes | None = None
    for url in optional_urls:
        path = static_dir / url.lstrip("/")
        if path.is_file():
            # The optional engine is embedded as its own gzip payload, never as
            # a network/relative reference, so the report stays self-contained.
            plotly_bytes = path.read_bytes()
            break
    if not styles:
        raise RuntimeError(f"{index_path} does not reference any built stylesheet")
    css_parts: list[str] = []
    for url in styles:
        path = static_dir / url.lstrip("/")
        if not path.is_file():
            raise RuntimeError(f"viewer stylesheet {url} referenced by index.html is missing")
        css_parts.append(path.read_text(encoding="utf-8"))
    css = "\n".join(css_parts)
    fonts: dict[str, Path] = {}
    for match in re.finditer(r"url\(\s*[\"']?(/assets/[^)\"']+)[\"']?\s*\)", css):
        url = match.group(1)
        path = static_dir / url.lstrip("/")
        if path.is_file():
            fonts[url] = path
    return "\n".join(javascript_parts), css, fonts, plotly_bytes


def _data_uri(path: Path) -> str:
    mime = _FONT_MIME.get(path.suffix.lower(), "application/octet-stream")
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime};base64,{encoded}"


def _rewrite_fonts(css: str, fonts: dict[str, Path], mode: str) -> str:
    """Rewrite ``@font-face`` blocks: ``all`` | ``woff2`` | ``none``."""
    if mode == "none":
        return _FONT_FACE_RE.sub("", css)

    def rewrite(block: str) -> str:
        family_match = _FONT_FAMILY_RE.search(block)
        style_match = _FONT_STYLE_RE.search(block)
        weight_match = _FONT_WEIGHT_RE.search(block)
        if family_match is None:
            return ""
        sources: list[str] = []
        for url, font_format in _FONT_SOURCE_RE.findall(block):
            if mode == "woff2" and font_format.lower() != "woff2":
                continue
            path = fonts.get(url)
            if path is None:
                continue
            sources.append(f'src:url("{_data_uri(path)}") format("{font_format}")')
        if not sources:
            return ""
        declarations = [f"font-family:{family_match.group(1).strip()}"]
        if style_match is not None:
            declarations.append(f"font-style:{style_match.group(1).strip()}")
        if weight_match is not None:
            declarations.append(f"font-weight:{weight_match.group(1).strip()}")
        declarations.append("font-display:swap")
        # A single @font-face carries one src list; multiple sources are joined.
        src = sources[0] if len(sources) == 1 else "src:" + ",".join(
            source[len("src:") :] for source in sources
        )
        return "@font-face{" + ";".join(declarations) + ";" + src + "}"

    return _FONT_FACE_RE.sub(lambda match: rewrite(match.group(0)), css)


# ---------------------------------------------------------------------------
# Frame selection / payload assembly
# ---------------------------------------------------------------------------
def _stride_indices(total: int, keep: int) -> list[int]:
    """Evenly strided indices that always keep the first and last entry."""
    if total <= 0:
        return []
    if keep >= total:
        return list(range(total))
    keep = max(int(keep), MIN_FRAMES if total > 1 else 1)
    keep = min(keep, total)
    if keep == total:
        return list(range(total))
    step = (total - 1) / (keep - 1)
    indices = sorted({int(round(index * step)) for index in range(keep)})
    for candidate in range(total):
        if len(indices) >= keep:
            break
        if candidate not in indices:
            indices.append(candidate)
    return sorted(indices)[:keep]


def _field_frames(field: dict[str, Any]) -> int:
    try:
        return max(int(field.get("frames") or 1), 1)
    except (TypeError, ValueError):
        return 1


def _frame_plan(bundle: dict[str, Any], keep: int | None) -> tuple[dict[str, list[int]], int]:
    """Return ``(field key -> kept frame indices, max original frames)``."""
    plan: dict[str, list[int]] = {}
    original = 1
    for field in bundle.get("fields") or []:
        if not isinstance(field, dict) or not field.get("data"):
            continue
        frames = _field_frames(field)
        original = max(original, frames)
        key = f"{field.get('mesh_id')}:{field.get('name')}"
        plan[key] = _stride_indices(frames, frames if keep is None else keep)
    return plan, original


def _resolve_path(project_dir: Path, value: Any) -> Path | None:
    if value in (None, ""):
        return None
    path = Path(str(value))
    if not path.is_absolute():
        path = project_dir / path
    return path if path.is_file() else None


def _relative_key(project_dir: Path, path: Path) -> str:
    """Project-relative POSIX key; falls back to the bare name outside the root."""
    try:
        return path.resolve().relative_to(project_dir.resolve()).as_posix()
    except ValueError:
        return path.name


def _read_field(project_dir: Path, field: dict[str, Any], n_vertices: int) -> np.ndarray | None:
    path = _resolve_path(project_dir, field.get("data"))
    if path is None or n_vertices <= 0:
        return None
    try:
        flat = np.fromfile(path, dtype="<f4")
    except OSError:
        return None
    if flat.size % n_vertices:
        flat = flat[: (flat.size // n_vertices) * n_vertices]
    if not flat.size:
        return None
    frames = flat.size // n_vertices
    return flat.reshape(frames, n_vertices)


def _encode_bytes(payload: bytes) -> str:
    return base64.b64encode(payload).decode("ascii")


def _quantize(array: np.ndarray) -> tuple[bytes, list[float]]:
    finite = array[np.isfinite(array)]
    if finite.size:
        low = float(finite.min())
        high = float(finite.max())
    else:
        low, high = 0.0, 1.0
    if high <= low:
        quantized = np.zeros(array.shape, dtype="<u2")
        return quantized.tobytes(), [low, max(high, low)]
    scaled = (array.astype(np.float64) - low) / (high - low)
    scaled = np.nan_to_num(scaled, nan=0.0, posinf=1.0, neginf=0.0)
    scaled = np.clip(np.round(scaled * 65535.0), 0.0, 65535.0)
    quantized = scaled.astype("<u2")
    return quantized.tobytes(), [low, high]


def _build_data_payload(
    project_dir: Path,
    payload: dict[str, Any],
    *,
    frame_plan: dict[str, list[int]],
    quantize: bool,
    include_tags: bool,
    include_fields: bool,
    max_size_mb: float,
    static_size: int,
) -> tuple[dict[str, Any], int]:
    """Assemble the embedded payload and return ``(payload, frames_kept)``."""
    resources: dict[str, Any] = {}
    field_frames: dict[str, Any] = {}
    meshes = payload.get("meshes") or {}
    n_vertices_by_mesh: dict[str, int] = {}
    for mesh_id, mesh in meshes.items():
        if not isinstance(mesh, dict) or mesh.get("metadata", {}).get("hidden") is True:
            continue
        try:
            n_vertices_by_mesh[mesh_id] = int(mesh.get("n_vertices") or 0)
        except (TypeError, ValueError):
            n_vertices_by_mesh[mesh_id] = 0
        for key, encoding in (("vertices", "f4"), ("indices", "u4"), ("cell_tags", "u4")):
            value = mesh.get(key)
            if value in (None, ""):
                continue
            if key == "cell_tags" and not include_tags:
                continue
            path = _resolve_path(project_dir, value)
            if path is None:
                continue
            resources[_relative_key(project_dir, path)] = {
                "encoding": encoding,
                "base64": _encode_bytes(path.read_bytes()),
            }

    frames_kept = 0
    if include_fields:
        for field in payload.get("fields") or []:
            if not isinstance(field, dict) or not field.get("data"):
                continue
            mesh_id = str(field.get("mesh_id") or "")
            n_vertices = n_vertices_by_mesh.get(mesh_id, 0)
            array = _read_field(project_dir, field, n_vertices)
            if array is None:
                continue
            key = f"{mesh_id}:{field.get('name')}"
            indices = frame_plan.get(key) or list(range(array.shape[0]))
            indices = [index for index in indices if 0 <= index < array.shape[0]]
            if not indices:
                indices = [0]
            selected = array[indices]
            path = _resolve_path(project_dir, field.get("data"))
            if path is None:
                continue
            relative = _relative_key(project_dir, path)
            entry: dict[str, Any] = {}
            value_range: list[float] | None = None
            if quantize:
                encoded, value_range = _quantize(selected)
                entry["encoding"] = "u16"
                entry["value_range"] = value_range
            else:
                encoded = np.ascontiguousarray(selected, dtype="<f4").tobytes()
                entry["encoding"] = "f4"
            entry["base64"] = _encode_bytes(encoded)
            resources[relative] = entry
            times = list(field.get("times") or [])
            field_times = [
                _finite(times[index]) if index < len(times) else float(index) for index in indices
            ]
            field_frames[key] = {
                "frame_indices": indices,
                "times": field_times,
                "frames": len(indices),
                "encoding": entry["encoding"],
                "value_range": value_range,
            }
            frames_kept = max(frames_kept, len(indices))

    # Small text downloads (observables/sweep CSV) stay usable offline; large
    # CAD artifacts (.sc/.step) are intentionally not embedded.
    for download in payload.get("downloads") or []:
        if not isinstance(download, dict) or str(download.get("kind")) != "csv":
            continue
        path = _resolve_path(project_dir, download.get("path"))
        if path is None or path.stat().st_size > 2 * 1024 * 1024:
            continue
        resources[_relative_key(project_dir, path)] = {
            "encoding": "text",
            "mime": "text/csv; charset=utf-8",
            "base64": _encode_bytes(path.read_bytes()),
        }

    data = {
        "schema_version": 1,
        "project_id": payload.get("project_id") or "",
        "run_id": payload.get("run_id") or "",
        "bundle": payload,
        "resources": resources,
        "field_frames": field_frames,
        "meta": {
            "data_omitted": not include_fields,
            "quantized": bool(quantize),
            "cell_tags_included": bool(include_tags),
            "max_size_mb": float(max_size_mb),
            "static_bytes": int(static_size),
            "created_at": datetime.now(timezone.utc).isoformat(),
        },
    }
    return data, frames_kept


def _finite(value: Any, default: float = 0.0) -> float:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return default
    return number if math.isfinite(number) else default


def _json_safe(value: Any) -> Any:
    """Replace non-finite floats so the embedded JSON stays standards-compliant."""
    if isinstance(value, float):
        return value if math.isfinite(value) else None
    if isinstance(value, dict):
        return {str(key): _json_safe(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_json_safe(item) for item in value]
    if isinstance(value, np.generic):
        return _json_safe(value.item())
    return value


def _gzip_b64(text: str) -> str:
    return base64.b64encode(gzip.compress(text.encode("utf-8"), compresslevel=9, mtime=0)).decode(
        "ascii"
    )


def _gzip_b64_bytes(payload: bytes) -> str:
    return base64.b64encode(gzip.compress(payload, compresslevel=9, mtime=0)).decode("ascii")


def _render_html(
    *,
    css: str,
    app_payload: str,
    bundle_payload: str,
    plotly_payload: str | None,
    title: str,
) -> str:
    return _HTML_TEMPLATE.format(
        title=title,
        css=css,
        bundle_payload=bundle_payload,
        app_payload=app_payload,
        plotly_payload=(
            _PLOTLY_PAYLOAD_TEMPLATE.format(payload=plotly_payload)
            if plotly_payload
            else ""
        ),
        bootstrap=_BOOTSTRAP,
    )


def _resolve_run_id(project_dir: Path, run_id: str | None) -> str:
    if run_id:
        from physim_mcp.viz.bundler import validate_run_id

        return validate_run_id(project_dir, str(run_id))
    project_path = project_dir / "project.json"
    if project_path.is_file():
        try:
            project = json.loads(project_path.read_text(encoding="utf-8"))
        except (json.JSONDecodeError, OSError, ValueError):
            project = {}
        candidate = str(project.get("last_run_id") or "")
        if candidate:
            return candidate
    runs_dir = project_dir / "runs"
    if runs_dir.is_dir():
        runs = sorted(
            path.name for path in runs_dir.iterdir() if (path / "manifest.json").is_file()
        )
        if runs:
            return runs[-1]
    raise ValueError(f"project {project_dir.name!r} has no completed runs to export")


def export_standalone_html(
    project_dir: Path | str,
    run_id: str | None = None,
    max_size_mb: float = 20.0,
) -> dict[str, Any]:
    """Write ``viz/report.html``: a single offline file with the SPA + bundle.

    Returns ``{"html_path", "size_bytes", "original_frames",
    "downsampled_frames", "run_id", "budget_reduced", ...}``.
    """
    try:
        budget = float(max_size_mb)
    except (TypeError, ValueError):
        raise ValueError("max_size_mb must be a positive number") from None
    if not math.isfinite(budget) or budget <= 0:
        raise ValueError("max_size_mb must be a positive number")
    budget_bytes = int(budget * 1024 * 1024)

    project_dir = Path(project_dir)
    resolved_run = _resolve_run_id(project_dir, run_id)
    bundle = load_bundle(project_dir, resolved_run)
    if bundle is None:
        bundle, _ = build_viz_bundle(project_dir, resolved_run)
    payload = bundle_payload(bundle, project_dir)

    static_dir = Path(STATIC_DIR)
    javascript, raw_css, fonts, plotly_bytes = _load_assets(static_dir)
    app_payload = _gzip_b64(javascript)
    static_size = len(app_payload)
    # Gzipped once: the ladder only decides whether the payload is embedded.
    plotly_payload = _gzip_b64_bytes(plotly_bytes) if plotly_bytes else None
    project_label = html_module.escape(
        str(payload.get("project_id") or project_dir.name), quote=True
    )
    run_label = html_module.escape(str(resolved_run), quote=True)
    title = f"PhySim · {project_label} · {run_label}"
    html_path = project_dir / "viz" / "report.html"
    html_path.parent.mkdir(parents=True, exist_ok=True)

    css_cache: dict[str, str] = {}

    def css_for(mode: str) -> str:
        if mode not in css_cache:
            css_cache[mode] = _rewrite_fonts(raw_css, fonts, mode)
        return css_cache[mode]

    plan_all, original_frames = _frame_plan(payload, None)
    attempts: list[dict[str, Any]] = []

    def add_ladder(*, plotly: bool) -> None:
        """The full fidelity ladder for one Plotly decision (richest first)."""
        for font_mode in ("all", "woff2", "none"):
            attempts.append(
                {
                    "font_mode": font_mode,
                    "keep": None,
                    "quantize": False,
                    "tags": True,
                    "fields": True,
                    "plotly": plotly,
                }
            )
        keep = original_frames
        while keep > MIN_FRAMES:
            keep = max(MIN_FRAMES, int(math.ceil(keep / 2)))
            attempts.append(
                {
                    "font_mode": "none",
                    "keep": keep,
                    "quantize": False,
                    "tags": True,
                    "fields": True,
                    "plotly": plotly,
                }
            )

    # Generous budgets keep the real Plotly.js engine; the lean ladder drops it
    # first (it is by far the largest optional payload) exactly like the "none"
    # font mode drops the KaTeX fonts, leaving the interactive SVG engine.
    add_ladder(plotly=True)
    add_ladder(plotly=False)
    for quantize, tags, fields in ((True, True, True), (True, False, True), (True, False, False)):
        attempts.append(
            {
                "font_mode": "none",
                "keep": MIN_FRAMES,
                "quantize": quantize,
                "tags": tags,
                "fields": fields,
                "plotly": False,
            }
        )

    # The embedded data payload depends only on the frame plan and the trim
    # flags, so identical attempts (Plotly on/off, different font modes) reuse
    # one build instead of re-reading and re-gzipping every buffer.
    data_cache: dict[tuple[Any, ...], tuple[dict[str, Any], int, str]] = {}

    def data_for(attempt: dict[str, Any]) -> tuple[dict[str, Any], int, str]:
        key = (
            "all" if attempt["keep"] is None else int(attempt["keep"]),
            bool(attempt["quantize"]),
            bool(attempt["tags"]),
            bool(attempt["fields"]),
        )
        if key not in data_cache:
            plan = plan_all if attempt["keep"] is None else _frame_plan(payload, attempt["keep"])[0]
            data, frames_kept = _build_data_payload(
                project_dir,
                payload,
                frame_plan=plan,
                quantize=attempt["quantize"],
                include_tags=attempt["tags"],
                include_fields=attempt["fields"],
                max_size_mb=budget,
                static_size=static_size,
            )
            encoded = _gzip_b64(json.dumps(_json_safe(data), allow_nan=False))
            data_cache[key] = (data, frames_kept, encoded)
        return data_cache[key]

    best: tuple[int, str, dict[str, Any], dict[str, Any]] | None = None
    reductions: list[str] = []
    chosen_attempt: dict[str, Any] | None = None
    chosen_data: dict[str, Any] | None = None
    chosen_frames = 0
    for attempt in attempts:
        data, frames_kept, bundle_payload_b64 = data_for(attempt)
        css = css_for(attempt["font_mode"])
        html = _render_html(
            css=css,
            app_payload=app_payload,
            bundle_payload=bundle_payload_b64,
            plotly_payload=plotly_payload if attempt["plotly"] else None,
            title=title,
        )
        size = len(html.encode("utf-8"))
        description = (
            f"fonts={attempt['font_mode']} "
            f"frames={frames_kept if attempt['fields'] else 0} "
            f"quantized={attempt['quantize']} tags={attempt['tags']} "
            f"fields={attempt['fields']} plotly={attempt['plotly']}"
        )
        if size <= budget_bytes:
            chosen_attempt = attempt
            chosen_data = data
            chosen_frames = frames_kept
            best = (size, html, attempt, data)
            break
        reductions.append(f"{description} -> {size} bytes (over budget)")
        if best is None or size < best[0]:
            best = (size, html, attempt, data)
        chosen_frames = frames_kept
    if chosen_attempt is None or chosen_data is None or best is None:
        # Nothing fits - not even the minimum 2-frame, quantized, trimmed
        # payload.  Writing an over-budget file while reporting ``ok: True``
        # would silently break the caller's size contract, so fail loudly with
        # the measured minimum.
        assert best is not None
        size, html, chosen_attempt, chosen_data = best
        raise ExportBudgetExceeded(
            f"Cannot export standalone HTML within max_size_mb={budget:g}: "
            f"minimum achievable size is {size / (1024 * 1024):.3f} MB "
            f"({size} bytes) at fonts={chosen_attempt['font_mode']}, "
            f"{MIN_FRAMES} quantized frames and no cell tags/field data."
        )
    else:
        size, html = best[0], best[1]

    temporary_path = html_path.with_name(f".{html_path.name}.tmp")
    temporary_path.write_text(html, encoding="utf-8")
    os.replace(temporary_path, html_path)

    budget_satisfied = html_path.stat().st_size <= budget_bytes
    return {
        "html_path": str(html_path),
        "size_bytes": html_path.stat().st_size,
        "original_frames": int(original_frames),
        "downsampled_frames": int(chosen_frames),
        "run_id": resolved_run,
        "project_id": payload.get("project_id") or project_dir.name,
        "max_size_mb": budget,
        "budget_satisfied": bool(budget_satisfied),
        "font_mode": str(chosen_attempt["font_mode"]),
        "plotly_included": bool(chosen_attempt["plotly"]),
        "quantized": bool(chosen_attempt["quantize"]),
        "cell_tags_included": bool(chosen_attempt["tags"]),
        "fields_included": bool(chosen_attempt["fields"]),
        "reductions": reductions,
    }
