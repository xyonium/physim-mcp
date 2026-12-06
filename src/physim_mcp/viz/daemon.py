"""Detached, loopback-only web viewer daemon for PhySim visualization bundles.

The MCP server never blocks on a browser: :func:`ensure_viewer_daemon` makes
sure one long-lived viewer process exists for a workspace and returns its URL.
The process is spawned with :func:`physim_mcp.runtime.supervisor.spawn_detached`
(its own session, stdout/stderr appended to ``.runtime/viewer.log``) so it
survives the MCP client disconnecting.

Lifecycle contract
------------------
* The daemon binds **strictly to ``127.0.0.1``** — never ``0.0.0.0``.
* ``.runtime/viewer.json`` is the durable record: process identity (PID +
  kernel ``start_ticks`` + argv), host, port and token.  A record is trusted only
  when the process is alive *and* ``GET /health`` answers with the same token and
  magic string; otherwise it is discarded and a new daemon is spawned.
* If the preferred port (default ``18420``) is occupied, an ephemeral loopback
  port is chosen with ``bind(("127.0.0.1", 0))``.
* A running daemon is **reused**: passing a ``project_id``/``run_id`` POSTs
  ``/api/refresh`` so already-open browser tabs pick up a freshly built bundle
  without restarting the server.
* :func:`stop_viewer_daemon` terminates the process group, waits for exit and
  removes the record; it is idempotent and never signals an unrelated process.

HTTP surface
------------
``/`` (SPA), ``/health``, ``/api/projects``,
``/api/projects/<id>/bundle``, ``/api/projects/<id>/files/<path>``,
``/api/refresh`` and ``/api/projects/<id>/refresh`` (POST),
``/api/projects/<id>/export-html`` (POST).
"""

from __future__ import annotations

import argparse
import json
import mimetypes
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone
from pathlib import Path, PurePosixPath
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, HTMLResponse
from fastapi.staticfiles import StaticFiles

from physim_mcp.runtime.supervisor import (
    ProcessRecord,
    is_process_alive,
    spawn_detached,
    terminate_process_group,
)
from physim_mcp.store.workspace import read_json, write_json_atomic

__all__ = [
    "VIEWER_MAGIC",
    "create_app",
    "ensure_viewer_daemon",
    "main",
    "stop_viewer_daemon",
]

VIEWER_MAGIC = "physim-viz-viewer"
VIEWER_RECORD = Path(".runtime") / "viewer.json"
VIEWER_LOG = Path(".runtime") / "viewer.log"
DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 18420
HEALTH_TIMEOUT_S = 5.0
HEALTH_POLL_S = 0.08
LOOPBACK_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})
_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")

_MEDIA_TYPES = {
    ".bin": "application/octet-stream",
    ".json": "application/json",
    ".png": "image/png",
    ".csv": "text/csv",
    ".sc": "text/plain; charset=utf-8",
    ".step": "text/plain; charset=utf-8",
    ".stp": "text/plain; charset=utf-8",
    ".msh": "text/plain; charset=utf-8",
    ".html": "text/html; charset=utf-8",
    ".txt": "text/plain; charset=utf-8",
}


# ---------------------------------------------------------------------------
# Small HTTP helpers (stdlib only: the MCP server imports this module)
# ---------------------------------------------------------------------------
def _http_json(
    url: str, *, payload: dict | None = None, timeout: float = 3.0
) -> dict[str, Any]:
    data = None
    headers = {"Accept": "application/json"}
    method = "GET"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
        method = "POST"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    with urllib.request.urlopen(request, timeout=timeout) as response:
        body = response.read().decode("utf-8")
    parsed = json.loads(body)
    if not isinstance(parsed, dict):
        raise ValueError(f"{url} returned a non-object JSON payload")
    return parsed


def _health_ok(host: str, port: int, token: str) -> bool:
    try:
        payload = _http_json(f"http://{host}:{int(port)}/health", timeout=2.0)
    except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError):
        return False
    return (
        payload.get("status") == "ok"
        and payload.get("magic") == VIEWER_MAGIC
        and token in {"", str(payload.get("token") or "")}
        and int(payload.get("port") or 0) == int(port)
    )


def _tail(path: Path, lines: int = 12) -> str:
    try:
        content = path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return ""
    return "\n".join(content[-lines:])


# ---------------------------------------------------------------------------
# Port selection
# ---------------------------------------------------------------------------
def _port_is_free(port: int, host: str = DEFAULT_HOST) -> bool:
    if port <= 0:
        return False
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, int(port)))
        except OSError:
            return False
    return True


def _ephemeral_port(host: str = DEFAULT_HOST) -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as probe:
        probe.bind((host, 0))
        return int(probe.getsockname()[1])


def _choose_port(preferred_port: int) -> int:
    preferred = int(preferred_port)
    if preferred > 0 and _port_is_free(preferred):
        return preferred
    return _ephemeral_port()


# ---------------------------------------------------------------------------
# Viewer record
# ---------------------------------------------------------------------------
def _record_path(workspace_root: Path) -> Path:
    return Path(workspace_root) / VIEWER_RECORD


def _read_record(workspace_root: Path) -> dict[str, Any] | None:
    path = _record_path(workspace_root)
    if not path.is_file():
        return None
    try:
        payload = read_json(path)
    except (json.JSONDecodeError, OSError, ValueError):
        return None
    return payload if isinstance(payload, dict) else None


def _record_process(record: dict[str, Any]) -> ProcessRecord:
    process = record.get("process")
    return ProcessRecord.from_dict(process if isinstance(process, dict) else {})


def _record_is_live(record: dict[str, Any]) -> bool:
    """A record is trustworthy only when the process *and* its HTTP server agree."""
    if record.get("magic") != VIEWER_MAGIC:
        return False
    host = str(record.get("host") or "")
    if host not in LOOPBACK_HOSTS:
        return False
    try:
        port = int(record.get("port") or 0)
    except (TypeError, ValueError):
        return False
    process = _record_process(record)
    if not is_process_alive(process):
        return False
    return _health_ok(host, port, str(record.get("token") or ""))


def _viewer_info(
    record: dict[str, Any],
    *,
    project_id: str | None = None,
    run_id: str | None = None,
    revision: int = 0,
) -> dict[str, Any]:
    host = str(record.get("host") or DEFAULT_HOST)
    port = int(record.get("port") or 0)
    url = f"http://{host}:{port}"
    selected_project = project_id or record.get("project_id")
    selected_run = run_id or record.get("run_id")
    if selected_project:
        project_url = f"{url}/?project={selected_project}"
        if selected_run:
            project_url += f"&run={selected_run}"
    else:
        project_url = f"{url}/"
    return {
        "url": url,
        "host": host,
        "port": port,
        "pid": _record_process(record).pid,
        "token": str(record.get("token") or ""),
        "project_id": selected_project,
        "run_id": selected_run,
        "project_url": project_url,
        "revision": int(revision),
        "started": False,
    }


def _remove_record(workspace_root: Path) -> None:
    try:
        _record_path(workspace_root).unlink()
    except FileNotFoundError:
        pass
    except OSError:
        pass


# ---------------------------------------------------------------------------
# Public lifecycle API
# ---------------------------------------------------------------------------
def ensure_viewer_daemon(
    workspace_root: Path | str,
    preferred_port: int = DEFAULT_PORT,
    *,
    project_id: str | None = None,
    run_id: str | None = None,
) -> dict[str, Any]:
    """Return a live viewer daemon for ``workspace_root``, starting one if needed.

    The returned mapping is ``{"url", "host", "port", "pid", "token",
    "project_id", "run_id", "project_url", "revision", "started"}``.
    """
    root = Path(workspace_root).expanduser()
    root.mkdir(parents=True, exist_ok=True)

    record = _read_record(root)
    if record is not None and _record_is_live(record):
        revision = 0
        if project_id:
            try:
                response = _http_json(
                    f"http://{record['host']}:{int(record['port'])}/api/refresh",
                    payload={"project_id": project_id, "run_id": run_id},
                    timeout=120.0,
                )
                revision = int(response.get("revision") or 0)
                record["project_id"] = project_id
                record["run_id"] = run_id or response.get("run_id")
                record["revision"] = revision
                record["updated_at"] = _utcnow()
                write_json_atomic(_record_path(root), record)
            except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
                revision = int(record.get("revision") or 0)
                record["warning"] = f"refresh failed: {exc}"
        info = _viewer_info(record, project_id=project_id, run_id=run_id, revision=revision)
        if record.get("warning"):
            info["warning"] = record["warning"]
        return info

    # A stale/foreign record: drop it before spawning a replacement.
    _remove_record(root)
    port = _choose_port(preferred_port)
    token = os.urandom(16).hex()
    log_path = root / VIEWER_LOG
    python = sys.executable or "python3"
    cmd = [
        python,
        "-m",
        "physim_mcp.viz.daemon",
        "--workspace-root",
        str(root),
        "--host",
        DEFAULT_HOST,
        "--port",
        str(port),
        "--token",
        token,
    ]
    process = spawn_detached(
        cmd,
        log_path=log_path,
        cwd=root,
        env={
            "PHYSIM_VIEWER_TOKEN": token,
            "PHYSIM_VIEWER_MAGIC": VIEWER_MAGIC,
        },
    )
    record = {
        "schema_version": 1,
        "magic": VIEWER_MAGIC,
        "host": DEFAULT_HOST,
        "port": port,
        "url": f"http://{DEFAULT_HOST}:{port}",
        "token": token,
        "pid": process.pid,
        "project_id": project_id,
        "run_id": run_id,
        "revision": 0,
        "created_at": _utcnow(),
        "updated_at": _utcnow(),
        "process": process.as_dict(),
        "log_path": str(log_path),
    }
    try:
        _wait_for_health(process, port, token, timeout_s=HEALTH_TIMEOUT_S)
    except RuntimeError as exc:
        terminate_process_group(process, grace_s=2.0)
        _remove_record(root)
        raise RuntimeError(f"{exc}\nviewer log tail:\n{_tail(log_path)}") from exc

    revision = 0
    if project_id:
        try:
            response = _http_json(
                f"http://{DEFAULT_HOST}:{port}/api/refresh",
                payload={"project_id": project_id, "run_id": run_id},
                timeout=180.0,
            )
            revision = int(response.get("revision") or 0)
            record["run_id"] = run_id or response.get("run_id")
        except (urllib.error.URLError, OSError, ValueError, json.JSONDecodeError) as exc:
            record["warning"] = f"refresh failed: {exc}"
    record["revision"] = revision
    write_json_atomic(_record_path(root), record)
    info = _viewer_info(record, project_id=project_id, run_id=run_id, revision=revision)
    info["started"] = True
    if record.get("warning"):
        info["warning"] = record["warning"]
    return info


def stop_viewer_daemon(workspace_root: Path | str) -> bool:
    """Stop the recorded viewer daemon (if any) and remove its record.

    Returns ``True`` only when a live daemon was actually stopped.  Never signals
    a PID whose kernel identity no longer matches the recorded one.
    """
    root = Path(workspace_root).expanduser()
    record = _read_record(root)
    if record is None:
        return False
    process = _record_process(record)
    alive = is_process_alive(process)
    stopped = False
    if alive:
        stopped = terminate_process_group(process, grace_s=4.0)
    _remove_record(root)
    return bool(alive and stopped)


def _wait_for_health(
    process: ProcessRecord, port: int, token: str, *, timeout_s: float
) -> None:
    deadline = time.monotonic() + max(float(timeout_s), 0.1)
    while time.monotonic() < deadline:
        if not is_process_alive(process):
            raise RuntimeError(
                f"viewer daemon (pid {process.pid}) exited before becoming healthy"
            )
        if _health_ok(DEFAULT_HOST, port, token):
            return
        time.sleep(HEALTH_POLL_S)
    raise RuntimeError(
        f"viewer daemon did not answer /health on 127.0.0.1:{port} "
        f"within {timeout_s:.1f}s"
    )


def _utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# FastAPI application
# ---------------------------------------------------------------------------
def create_app(workspace_root: Path | str, *, token: str = "") -> FastAPI:
    """Build the viewer FastAPI app for ``workspace_root``."""
    root = Path(workspace_root).expanduser().resolve()
    static_dir = Path(__file__).with_name("static")
    assets_dir = static_dir / "assets"
    app = FastAPI(
        title="PhySim Viewer",
        version="0.1.0",
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
    )
    state: dict[str, Any] = {
        "revision": 0,
        "project_id": None,
        "run_id": None,
        "created_at": _utcnow(),
    }

    if assets_dir.is_dir():
        app.mount("/assets", StaticFiles(directory=str(assets_dir)), name="assets")

    def _project_dir(project_id: str) -> Path:
        if not _PROJECT_ID_RE.match(str(project_id)):
            raise HTTPException(status_code=404, detail=f"unknown project {project_id!r}")
        candidate = (root / project_id).resolve()
        if candidate.parent != root or not (candidate / "project.json").is_file():
            raise HTTPException(status_code=404, detail=f"unknown project {project_id!r}")
        return candidate

    def _project_record(project_dir: Path) -> dict[str, Any]:
        try:
            return read_json(project_dir / "project.json")
        except (json.JSONDecodeError, OSError, ValueError):
            return {}

    def _run_ids(project_dir: Path) -> list[str]:
        runs_dir = project_dir / "runs"
        if not runs_dir.is_dir():
            return []
        return sorted(
            path.name
            for path in runs_dir.iterdir()
            if path.is_dir() and (path / "manifest.json").is_file()
        )

    def _resolve_run(project_dir: Path, run_id: str | None) -> str:
        if run_id:
            from physim_mcp.viz.bundler import ManifestIncompleteError, validate_run_id

            try:
                return validate_run_id(project_dir, str(run_id))
            except ManifestIncompleteError as exc:
                raise HTTPException(status_code=400, detail=str(exc)) from exc
        project = _project_record(project_dir)
        candidate = str(project.get("last_run_id") or "")
        if candidate:
            return candidate
        runs = _run_ids(project_dir)
        return runs[-1] if runs else ""

    def _bundle_response(project_id: str, run_id: str | None, *, force: bool) -> dict[str, Any]:
        from physim_mcp.viz.bundler import (
            ManifestIncompleteError,
            build_viz_bundle,
            bundle_payload,
            load_bundle,
        )

        project_dir = _project_dir(project_id)
        resolved_run = _resolve_run(project_dir, run_id)
        if not resolved_run:
            raise HTTPException(
                status_code=404,
                detail=f"project {project_id!r} has no completed runs to visualize",
            )
        try:
            # A cached bundle is only reusable while its manifest/hash gate is
            # still valid; load_bundle raises for an invalidated run.
            bundle = None if force else load_bundle(project_dir, resolved_run)
            if bundle is None:
                bundle, _ = build_viz_bundle(project_dir, resolved_run)
        except ManifestIncompleteError as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        payload = bundle_payload(bundle, project_dir)
        state["revision"] = int(state["revision"]) + 1
        state["project_id"] = project_id
        state["run_id"] = resolved_run
        state["updated_at"] = _utcnow()
        return {
            "project_id": project_id,
            "run_id": resolved_run,
            "revision": state["revision"],
            "bundle": payload,
            "created_at": state["created_at"],
            "updated_at": state["updated_at"],
        }

    started_at = time.monotonic()

    @app.get("/health")
    def health() -> dict[str, Any]:
        return {
            "status": "ok",
            "magic": VIEWER_MAGIC,
            "token": token,
            "pid": os.getpid(),
            "host": DEFAULT_HOST,
            "port": int(os.environ.get("PHYSIM_VIEWER_PORT") or 0),
            "workspace_root": str(root),
            "revision": state["revision"],
            "uptime_s": round(time.monotonic() - started_at, 3),
        }

    @app.get("/")
    def index() -> Any:
        index_path = static_dir / "index.html"
        if index_path.is_file():
            return FileResponse(
                index_path,
                media_type="text/html; charset=utf-8",
                headers={"Cache-Control": "no-store"},
            )
        return HTMLResponse(
            "<!doctype html><html><head><title>PhySim Viewer</title></head>"
            "<body style='background:#06090f;color:#e6edf7;font-family:system-ui;padding:3rem'>"
            "<h1>PhySim viewer assets are not built</h1>"
            "<p>Run <code>pnpm install &amp;&amp; pnpm run build</code> in "
            "<code>src/physim_mcp/viz/frontend</code>.</p></body></html>",
            status_code=200,
        )

    @app.get("/api/projects")
    def projects() -> dict[str, Any]:
        items: list[dict[str, Any]] = []
        if root.is_dir():
            for entry in sorted(root.iterdir(), key=lambda path: path.name):
                if not entry.is_dir() or not (entry / "project.json").is_file():
                    continue
                project = _project_record(entry)
                items.append(
                    {
                        "project_id": entry.name,
                        "name": str(project.get("name") or entry.name),
                        "stage": str(project.get("stage") or ""),
                        "last_run_id": project.get("last_run_id"),
                        "runs": _run_ids(entry),
                        "revision": project.get("revision"),
                    }
                )
        return {"projects": items, "workspace_root": str(root)}

    @app.get("/api/projects/{project_id}/bundle")
    def project_bundle(project_id: str, run_id: str | None = None) -> dict[str, Any]:
        return _bundle_response(project_id, run_id, force=False)

    @app.post("/api/projects/{project_id}/refresh")
    def project_refresh(
        project_id: str, body: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        return _bundle_response(project_id, (body or {}).get("run_id"), force=True)

    @app.post("/api/refresh")
    def refresh(body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        data = body or {}
        project_id = str(data.get("project_id") or state.get("project_id") or "")
        if not project_id:
            raise HTTPException(
                status_code=400, detail="project_id is required to refresh the viewer"
            )
        return _bundle_response(project_id, data.get("run_id"), force=True)

    @app.get("/api/projects/{project_id}/files/{path:path}")
    def project_file(project_id: str, path: str) -> Any:
        project_dir = _project_dir(project_id)
        relative = PurePosixPath(path)
        if relative.is_absolute() or ".." in relative.parts or not path:
            raise HTTPException(status_code=404, detail="invalid file path")
        candidate = (project_dir / Path(*relative.parts)).resolve()
        try:
            candidate.relative_to(project_dir.resolve())
        except ValueError:
            raise HTTPException(status_code=404, detail="invalid file path") from None
        if not candidate.is_file():
            raise HTTPException(status_code=404, detail=f"no such file: {path}")
        media_type = _MEDIA_TYPES.get(candidate.suffix.lower()) or mimetypes.guess_type(
            candidate.name
        )[0] or "application/octet-stream"
        return FileResponse(
            candidate,
            media_type=media_type,
            headers={"Cache-Control": "no-store"},
        )

    @app.post("/api/projects/{project_id}/export-html")
    def project_export(
        project_id: str, body: dict[str, Any] | None = Body(default=None)
    ) -> dict[str, Any]:
        from physim_mcp.viz.export_html import export_standalone_html

        data = body or {}
        project_dir = _project_dir(project_id)
        run_id = data.get("run_id") or None
        max_size_mb = float(data.get("max_size_mb") or 20.0)
        try:
            result = export_standalone_html(
                project_dir, run_id, max_size_mb=max_size_mb
            )
        except (ValueError, RuntimeError) as exc:
            raise HTTPException(status_code=409, detail=str(exc)) from exc
        result["relative_path"] = "viz/report.html"
        result["download_url"] = f"/api/projects/{project_id}/files/viz/report.html"
        return result

    @app.middleware("http")
    async def _no_store(request: Request, call_next):  # type: ignore[no-untyped-def]
        response = await call_next(request)
        response.headers.setdefault("Cache-Control", "no-store")
        return response

    app.state.workspace_root = root
    app.state.token = token
    return app


# ---------------------------------------------------------------------------
# CLI entry point (spawned detached by ensure_viewer_daemon)
# ---------------------------------------------------------------------------
def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="PhySim detached viewer daemon")
    parser.add_argument("--workspace-root", required=True)
    parser.add_argument("--host", default=DEFAULT_HOST)
    parser.add_argument("--port", type=int, default=DEFAULT_PORT)
    parser.add_argument("--token", default=os.environ.get("PHYSIM_VIEWER_TOKEN", ""))
    args = parser.parse_args(argv)

    if args.host not in LOOPBACK_HOSTS:
        print(
            f"refusing to bind viewer daemon to {args.host!r}: only loopback hosts "
            f"({', '.join(sorted(LOOPBACK_HOSTS))}) are permitted",
            file=sys.stderr,
        )
        return 2

    import uvicorn

    os.environ["PHYSIM_VIEWER_PORT"] = str(args.port)
    app = create_app(Path(args.workspace_root), token=args.token)
    uvicorn.run(
        app,
        host=DEFAULT_HOST,
        port=int(args.port),
        log_level="warning",
        access_log=False,
        server_header=False,
        date_header=False,
    )
    return 0


if __name__ == "__main__":  # pragma: no cover - exercised through a subprocess
    raise SystemExit(main())
