"""Headless SolidCraft MCP bridge.

SolidCraft is the CAD kernel of the project: it owns the parametric timeline,
stores named parameters inside ``.sc`` designs, and exports STEP files.  This
module drives it over its stdio MCP server in a *headless* session::

    solidcraft-cli mcp --headless --allow-path <dir> --require-allow-path \
        --param-check strict --all-tools

SolidCraft works in millimetres, so every measurement crossing this module is
converted explicitly to SI metres (``mm`` -> ``1e-3 m``) or cubic metres
(``mm^3`` -> ``1e-9 m^3``).  ``cad_unit: "mm"`` is recorded in the geometry
metadata so the mesher can scale STEP imports by ``1e-3`` exactly once.

The MCP tool surface is versioned: v0.55.0 exposes ``new_design``, ``open``,
``save``, ``export``, ``set_parameter``, ``execute``, ``batch``,
``inspect_design``, ``measure`` and ``screenshot`` once ``--all-tools`` is
passed.  ``_call`` normalises all replies (JSON text content, error text, or an
image plus JSON metadata) into dictionaries and raises :class:`SolidCraftError`
with the server's own message when a tool fails.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import tempfile
from contextlib import AsyncExitStack
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from physim_mcp.config import get_config
from physim_mcp.schemas.artifacts import GeometryArtifact

__all__ = [
    "DEFAULT_VIEWS",
    "MM3_TO_M3",
    "MM_TO_M",
    "SolidCraftError",
    "SolidCraftSession",
    "compute_geometry_hash",
    "file_sha256",
    "mm3_to_m3",
    "mm_to_m",
]

MM_TO_M = 1e-3
MM3_TO_M3 = 1e-9

#: Default camera views rendered as geometry previews.
DEFAULT_VIEWS: tuple[str, ...] = ("iso", "front", "top")

_PREVIEW_WIDTH = 960
_PREVIEW_HEIGHT = 600
_STDERR_TAIL_BYTES = 64 * 1024


class SolidCraftError(RuntimeError):
    """A SolidCraft MCP tool failed or returned an unusable reply."""


class _StderrCapture:
    """Capture the CLI's stderr in a real file so it can serve as subprocess stderr.

    The headless server prints a one-line "files limited to ..." banner on
    startup; keeping stderr in a temporary file rather than the test console
    keeps output pristine.  The bounded tail is attached to
    :class:`SolidCraftError` messages when a tool fails and discarded on success.
    """

    def __init__(self, limit: int = _STDERR_TAIL_BYTES) -> None:
        self._handle = tempfile.TemporaryFile()  # binary: safest for the child's bytes
        self._limit = limit

    @property
    def handle(self):
        return self._handle

    def tail(self) -> str:
        try:
            self._handle.flush()
            self._handle.seek(0, os.SEEK_END)
            size = self._handle.tell()
            self._handle.seek(max(0, size - self._limit))
            return self._handle.read().decode("utf-8", errors="replace")
        except (OSError, ValueError):  # pragma: no cover - closed on teardown
            return ""

    def close(self) -> None:
        try:
            self._handle.close()
        except OSError:  # pragma: no cover - already closed
            pass


def mm_to_m(value: float) -> float:
    """Convert a SolidCraft millimetre length to SI metres."""
    return float(value) * MM_TO_M


def mm3_to_m3(value: float) -> float:
    """Convert a SolidCraft cubic-millimetre volume to SI cubic metres."""
    return float(value) * MM3_TO_M3


def _canonical_json(payload: Any) -> str:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def file_sha256(path: str | Path) -> str:
    """SHA-256 of a file's bytes, streamed in modest chunks."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def canonical_commands(commands: Sequence[Mapping[str, Any] | str] | None) -> str:
    """Stable digest of the build command sequence (order-sensitive)."""
    payload = [
        {"command": str(step.get("command")), "params": dict(step.get("params") or {})}
        for step in _normalise_commands(commands or [])
    ]
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def compute_geometry_hash(
    mode: str,
    body_names: Iterable[str],
    parameters: Mapping[str, Any] | None = None,
    file_hashes: Mapping[str, str] | None = None,
    commands: Sequence[Mapping[str, Any] | str] | None = None,
) -> str:
    """Deterministic geometry hash over mode, bodies, parameters, files, commands.

    The command list is part of the hash so two differently-built shapes with
    identical measured volume/bounding box still hash differently, and
    ``file_hashes`` carries the SHA-256 of the actual ``model.sc``/``model.step``
    bytes so any on-disk edit changes the geometry identity.
    """
    payload = {
        "mode": str(mode),
        "body_names": sorted(str(name) for name in body_names),
        "parameters": {
            str(key): str(value)
            for key, value in sorted((parameters or {}).items())
        },
        "files": {
            str(key): str(value)
            for key, value in sorted((file_hashes or {}).items())
        },
        "commands": canonical_commands(commands) if commands is not None else "",
    }
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _bbox_statistics(bboxes: Sequence[Mapping[str, Any]]) -> dict[str, list[float]]:
    """Union of SolidCraft ``{"min": [x, y, z], "max": [...]}`` mm boxes, in metres."""
    mins: list[float] | None = None
    maxs: list[float] | None = None
    for bbox in bboxes:
        if not bbox:
            continue
        low = bbox.get("min")
        high = bbox.get("max")
        if not low or not high or len(low) < 3 or len(high) < 3:
            continue
        low_values = [float(value) * MM_TO_M for value in low[:3]]
        high_values = [float(value) * MM_TO_M for value in high[:3]]
        mins = low_values if mins is None else [min(a, b) for a, b in zip(mins, low_values)]
        maxs = high_values if maxs is None else [max(a, b) for a, b in zip(maxs, high_values)]
    if mins is None or maxs is None:
        return {}
    return {
        "x": [mins[0], maxs[0]],
        "y": [mins[1], maxs[1]],
        "z": [mins[2], maxs[2]],
    }


def _bodies_si(raw_bodies: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Normalise SolidCraft body measurements into SI dictionaries."""
    bodies: list[dict[str, Any]] = []
    for raw in raw_bodies:
        name = str(raw.get("name") or "").strip()
        if not name:
            continue
        volume = raw.get("volume_mm3")
        bbox = _bbox_statistics([raw.get("bbox") or {}])
        bodies.append(
            {
                "name": name,
                "volume_m3": mm3_to_m3(volume) if volume is not None else 0.0,
                "bounding_box_m": bbox,
                "closed": bool(raw.get("closed", True)),
                "faces": int(raw.get("faces") or 0),
            }
        )
    return bodies


def _total_volume_m3(bodies: Iterable[Mapping[str, Any]]) -> float:
    return math.fsum(float(body.get("volume_m3") or 0.0) for body in bodies)


def _semantic_digest(bodies: Iterable[Mapping[str, Any]]) -> str:
    """Stable digest of measured geometry (names, SI volumes and boxes).

    Generated ``.sc``/``.step`` files embed session metadata, so hashing their
    bytes would make an identical rebuild look like a geometry change.  The
    semantic digest keeps ``geometry_hash`` stable for unchanged models while
    still moving whenever a body appears, disappears or changes size.
    """
    payload = [
        {
            "name": str(body.get("name") or ""),
            "volume_m3": round(float(body.get("volume_m3") or 0.0), 15),
            "bounding_box_m": {
                str(axis): [round(float(value), 15) for value in values]
                for axis, values in (body.get("bounding_box_m") or {}).items()
            },
        }
        for body in sorted(bodies, key=lambda item: str(item.get("name") or ""))
    ]
    return hashlib.sha256(_canonical_json(payload).encode("utf-8")).hexdigest()


def _parameters_from_inspect(data: Mapping[str, Any]) -> dict[str, str]:
    """Map each SolidCraft parameter to the expression text it is stored as."""
    parameters: dict[str, str] = {}
    for entry in data.get("params") or []:
        if not isinstance(entry, Mapping):
            continue
        name = str(entry.get("name") or "").strip()
        if not name:
            continue
        expression = entry.get("expression")
        if expression is None:
            expression = entry.get("value")
        parameters[name] = str(expression)
    return parameters


def _parametric_sweep_eligibility(
    parameters: Mapping[str, str], *, has_timeline: bool
) -> dict[str, Any]:
    names = sorted(parameters)
    if has_timeline:
        return {
            "geometry_parametric": True,
            "material_operating": True,
            "reason": (
                "SolidCraft .sc design keeps a parametric timeline, so named "
                "parameters can be changed and re-exported without rebuilding the model"
            ),
            "parameters": names,
            "supported_sweeps": ["material", "operating", "geometry"],
        }
    return {
        "geometry_parametric": False,
        "material_operating": True,
        "reason": (
            "STEP import has no parametric timeline: the file is a frozen boundary "
            "representation. Re-import the editable .sc design to sweep geometry parameters"
        ),
        "parameters": [],
        "supported_sweeps": ["material", "operating"],
    }


def _normalise_commands(commands: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    normalised: list[dict[str, Any]] = []
    for index, step in enumerate(commands):
        if isinstance(step, str):
            normalised.append({"command": step, "params": {}})
            continue
        if not isinstance(step, Mapping):
            raise ValueError(f"commands[{index}] must be a mapping or command id, got {type(step)!r}")
        command = step.get("command") or step.get("id")
        if not command:
            raise ValueError(f"commands[{index}] is missing a 'command' id")
        params = step.get("params") or {}
        if not isinstance(params, Mapping):
            raise ValueError(f"commands[{index}].params must be a mapping")
        normalised.append({"command": str(command), "params": dict(params)})
    return normalised


class SolidCraftSession:
    """Async context manager around one headless ``solidcraft-cli mcp`` server.

    ``out_dir`` is the session's allowed filesystem root: SolidCraft refuses
    every path outside it (``--require-allow-path`` is deliberate so a geometry
    build can never write elsewhere).  The directory is created before the
    process starts because SolidCraft silently ignores ``--allow-path`` targets
    that do not exist yet.
    """

    def __init__(
        self,
        out_dir: str | Path,
        *,
        cli: str | Path | None = None,
        views: Sequence[str] = DEFAULT_VIEWS,
    ) -> None:
        self.root = Path(out_dir).expanduser().resolve()
        self.views = tuple(views)
        self._cli_override = cli
        self._stack: AsyncExitStack | None = None
        self._stderr: _StderrCapture | None = None
        self.session: ClientSession | None = None

    # -- lifecycle ---------------------------------------------------------
    async def __aenter__(self) -> "SolidCraftSession":
        if self.session is not None:
            raise SolidCraftError("SolidCraftSession is already open")
        self.root.mkdir(parents=True, exist_ok=True)
        cli = Path(self._cli_override) if self._cli_override is not None else get_config().solidcraft_cli
        if not Path(cli).exists():
            raise SolidCraftError(f"solidcraft-cli not found at {cli}")

        args = [
            "mcp",
            "--headless",
            "--allow-path",
            str(self.root),
            "--require-allow-path",
            "--param-check",
            "strict",
            "--all-tools",
        ]
        server = StdioServerParameters(
            command=str(cli),
            args=args,
            env=dict(os.environ),
        )
        self._stack = AsyncExitStack()
        self._stderr = _StderrCapture()
        try:
            read_stream, write_stream = await self._stack.enter_async_context(
                stdio_client(server, errlog=self._stderr.handle)
            )
            self.session = await self._stack.enter_async_context(
                ClientSession(read_stream, write_stream)
            )
            await self.session.initialize()
        except BaseException:
            await self.__aexit__(None, None, None)
            raise
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        stack, self._stack = self._stack, None
        self.session = None
        try:
            if stack is not None:
                await stack.aclose()
        finally:
            if self._stderr is not None:
                self._stderr.close()
                self._stderr = None

    # -- MCP plumbing ------------------------------------------------------
    def _require_session(self) -> ClientSession:
        if self.session is None:
            raise SolidCraftError(
                "SolidCraftSession is not open; use 'async with SolidCraftSession(...)'"
            )
        return self.session

    async def _call(self, tool: str, arguments: Mapping[str, Any] | None = None) -> dict[str, Any]:
        session = self._require_session()
        try:
            result = await session.call_tool(tool, dict(arguments or {}))
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # MCP transport/protocol failure
            raise SolidCraftError(f"{tool}: {exc}") from exc

        text_blocks = [
            getattr(item, "text", "")
            for item in result.content
            if getattr(item, "type", None) == "text"
        ]
        reply_text = text_blocks[-1].strip() if text_blocks else ""
        if result.is_error:
            stderr_tail = self._stderr.tail().strip() if self._stderr is not None else ""
            detail = reply_text or stderr_tail or "no error detail"
            raise SolidCraftError(f"{tool}: {detail}")
        if not reply_text:
            return {}
        try:
            payload = json.loads(reply_text)
        except json.JSONDecodeError:
            return {"text": reply_text}
        if isinstance(payload, dict):
            return payload
        return {"value": payload}

    @staticmethod
    def _require_written(path: Path, label: str) -> None:
        """Require a tool to have produced a non-empty file."""
        if not path.exists() or path.stat().st_size <= 0:
            raise SolidCraftError(
                f"{label} did not produce a non-empty file at {path}"
            )

    def _check_inside(self, path: str | Path, *, label: str) -> Path:
        """Resolve ``path`` and require it to live under the allowed root."""
        resolved = Path(path).expanduser().resolve()
        if not resolved.is_relative_to(self.root):
            raise ValueError(
                f"{label} {resolved} is outside the SolidCraft session root {self.root}; "
                "pass a path inside the project's geometry directory"
            )
        return resolved

    # -- high-level workflows ---------------------------------------------
    async def new_design(self, name: str = "PhySimGeometry") -> dict[str, Any]:
        """Start a fresh design, replacing the active (empty) one."""
        return await self._call("new_design", {"name": str(name)})

    async def build_parametric(
        self,
        parameters: Mapping[str, Any] | None,
        commands: Sequence[Mapping[str, Any] | str] | None,
        out_dir: str | Path,
    ) -> GeometryArtifact:
        """Create ``model.sc``/``model.step`` from parameters plus commands.

        Parameters are declared first so command expressions such as
        ``"film_h"`` resolve deterministically.  The command batch is atomic
        (``rollback`` defaults to true); a failed step raises instead of
        leaving a half-built model behind.
        """
        out = self._check_inside(out_dir, label="output directory")
        out.mkdir(parents=True, exist_ok=True)
        await self.new_design(out.name or "PhySimGeometry")

        parameters = dict(parameters or {})
        pending = {str(name): value for name, value in parameters.items()}
        failures: dict[str, str] = {}
        # Retry in passes: declared parameters may reference one another, while
        # SolidCraft only accepts an expression once its dependencies exist.
        while pending:
            progressed = False
            for name, value in list(pending.items()):
                try:
                    reply = await self._call(
                        "set_parameter", {"name": name, "value": value}
                    )
                except SolidCraftError as exc:
                    failures[name] = str(exc)
                    continue
                errors = reply.get("errors") or []
                if errors:
                    failures[name] = "; ".join(str(item) for item in errors)
                    continue
                failures.pop(name, None)
                del pending[name]
                progressed = True
            if not progressed:
                detail = "; ".join(
                    f"{name}: {failures.get(name, 'refused')}" for name in pending
                )
                raise SolidCraftError(f"SolidCraft refused parameters: {detail}")

        steps = _normalise_commands(commands or [])
        if steps:
            reply = await self._call(
                "batch",
                {"commands": steps, "rollback": True, "verbose": False},
            )
            if reply.get("ok") is False:
                raise SolidCraftError(f"SolidCraft command batch failed: {reply!r}")

        inspect = await self._call("inspect_design", {"timeline": True})
        sc_path = out / "model.sc"
        step_path = out / "model.step"
        await self._call("save", {"path": str(sc_path)})
        await self._call("export", {"path": str(step_path), "format": "step"})
        self._require_written(sc_path, "SolidCraft save")
        self._require_written(step_path, "SolidCraft STEP export")
        previews = await self.render_views(out)

        discovered = _parameters_from_inspect(inspect)
        if parameters:
            # The design is authoritative; explicit values remain visible even
            # when SolidCraft prints an equivalent normalised expression.
            for name, value in parameters.items():
                discovered.setdefault(str(name), str(value))
        raw_bodies = list(inspect.get("bodies") or [])
        bodies = _bodies_si(raw_bodies)
        body_names = [body["name"] for body in bodies]
        bbox = _bbox_statistics([body.get("bbox") or {} for body in raw_bodies])
        # ``geometry_hash`` covers the deterministic inputs only: SolidCraft
        # embeds session metadata in the exported files, so hashing their bytes
        # would make an identical rebuild look like a geometry change.  The raw
        # digests are still recorded (and Gate B verifies them) so any on-disk
        # edit of model.sc/model.step invalidates the approval.
        file_hashes = {
            "semantic": _semantic_digest(bodies),
            "model_sc": file_sha256(sc_path),
            "model_step": file_sha256(step_path),
        }
        artifact = GeometryArtifact(
            geometry_hash=compute_geometry_hash(
                "solidcraft_commands",
                body_names,
                discovered,
                {"semantic": file_hashes["semantic"]},
                commands=steps,
            ),
            mode="solidcraft_commands",
            source_kind="sc",
            cad_unit="mm",
            body_names=body_names,
            total_volume_m3=_total_volume_m3(bodies),
            bounding_box_m=bbox,
            preview_pngs=previews,
            sweep_eligibility=_parametric_sweep_eligibility(
                discovered, has_timeline=True
            ),
            parameters=discovered,
            model_sc=sc_path,
            model_step=step_path,
            file_sha256=file_hashes,
            source_meta={"cad_unit": "mm", "bodies": bodies},
            notes="Built headless with solidcraft-cli; lengths converted from mm to SI metres",
        )
        return artifact

    async def update_parameters_and_export(
        self,
        sc_path: str | Path,
        param_updates: Mapping[str, Any],
        out_step_path: str | Path,
    ) -> dict[str, Any]:
        """Open ``.sc``, change parameters in one rebuild, export a fresh STEP.

        Returns SI measurements plus the discovered parameter expressions so a
        sweep loop can compare runs without re-reading the design.
        """
        design = self._check_inside(sc_path, label=".sc design")
        destination = self._check_inside(out_step_path, label="STEP destination")
        destination.parent.mkdir(parents=True, exist_ok=True)
        await self._call("open", {"path": str(design)})

        updates = {str(name): value for name, value in (param_updates or {}).items()}
        if updates:
            reply = await self._call(
                "call_command",
                {"id": "parameters.change", "params": {"changes": updates}},
            )
            errors = reply.get("errors") or []
            if errors:
                raise SolidCraftError(
                    "parameters.change refused: "
                    + "; ".join(str(item) for item in errors)
                )

        inspect = await self._call("inspect_design", {"timeline": True})
        await self._call(
            "export", {"path": str(destination), "format": "step"}
        )
        if not destination.exists():
            raise SolidCraftError(f"SolidCraft did not write {destination}")

        raw_bodies = list(inspect.get("bodies") or [])
        bodies = _bodies_si(raw_bodies)
        parameters = _parameters_from_inspect(inspect)
        for name, value in updates.items():
            parameters.setdefault(name, str(value))
        file_hashes = {
            "semantic": _semantic_digest(bodies),
            "model_sc": file_sha256(design),
            "model_step": file_sha256(destination),
        }
        return {
            "total_volume_m3": _total_volume_m3(bodies),
            "volume_mm3": _total_volume_m3(bodies) / MM3_TO_M3,
            "body_names": [body["name"] for body in bodies],
            "bodies": bodies,
            "bounding_box_m": _bbox_statistics(
                [body.get("bbox") or {} for body in raw_bodies]
            ),
            "parameters": parameters,
            "geometry_hash": compute_geometry_hash(
                "solidcraft_commands",
                [body["name"] for body in bodies],
                parameters,
                {"semantic": file_hashes["semantic"]},
            ),
            "file_sha256": file_hashes,
            "step_path": destination,
            "cwd": str(self.root),
        }

    async def inspect_sc(
        self, sc_path: str | Path, out_dir: str | Path
    ) -> GeometryArtifact:
        """Inspect an editable ``.sc`` design and export its STEP companion."""
        design = self._check_inside(sc_path, label=".sc design")
        out = self._check_inside(out_dir, label="output directory")
        out.mkdir(parents=True, exist_ok=True)
        await self._call("open", {"path": str(design)})
        inspect = await self._call("inspect_design", {"timeline": True})

        step_path = out / "model.step"
        await self._call("export", {"path": str(step_path), "format": "step"})
        self._require_written(step_path, "SolidCraft STEP export")
        previews = await self.render_views(out)
        parameters = _parameters_from_inspect(inspect)
        bodies = _bodies_si(inspect.get("bodies") or [])
        file_hashes = {
            "model_sc": file_sha256(design),
            "model_step": file_sha256(step_path) if step_path.exists() else "",
        }
        return GeometryArtifact(
            geometry_hash=compute_geometry_hash(
                "external_import",
                [body["name"] for body in bodies],
                parameters,
                file_hashes,
            ),
            mode="external_import",
            source_kind="sc",
            cad_unit="mm",
            body_names=[body["name"] for body in bodies],
            total_volume_m3=_total_volume_m3(bodies),
            bounding_box_m=_bbox_statistics(
                [body.get("bbox") or {} for body in inspect.get("bodies") or []]
            ),
            preview_pngs=previews,
            sweep_eligibility=_parametric_sweep_eligibility(
                parameters, has_timeline=True
            ),
            parameters=parameters,
            model_sc=design,
            model_step=step_path if step_path.exists() else None,
            file_sha256=file_hashes,
            source_meta={"cad_unit": "mm", "bodies": bodies},
            notes="Imported .sc design inspected headless; STEP companion exported from the same timeline",
        )

    async def inspect_step(
        self, step_path: str | Path, out_dir: str | Path
    ) -> GeometryArtifact:
        """Inspect a frozen STEP import (no parametric timeline)."""
        step = self._check_inside(step_path, label="STEP file")
        out = self._check_inside(out_dir, label="output directory")
        out.mkdir(parents=True, exist_ok=True)
        await self._call("open", {"path": str(step)})
        inspect = await self._call("inspect_design", {"timeline": True})
        previews = await self.render_views(out)
        bodies = _bodies_si(inspect.get("bodies") or [])
        file_hashes = {"model_step": file_sha256(step)}
        return GeometryArtifact(
            geometry_hash=compute_geometry_hash(
                "external_import",
                [body["name"] for body in bodies],
                {},
                file_hashes,
            ),
            mode="external_import",
            source_kind="step",
            cad_unit="mm",
            body_names=[body["name"] for body in bodies],
            total_volume_m3=_total_volume_m3(bodies),
            bounding_box_m=_bbox_statistics(
                [body.get("bbox") or {} for body in inspect.get("bodies") or []]
            ),
            preview_pngs=previews,
            sweep_eligibility=_parametric_sweep_eligibility({}, has_timeline=False),
            parameters={},
            model_step=step,
            file_sha256=file_hashes,
            source_meta={"cad_unit": "mm", "bodies": bodies},
            notes=(
                "Imported STEP file inspected headless; STEP has no parametric "
                "timeline, so only single runs and material/operating sweeps are eligible"
            ),
        )

    async def render_views(
        self, out_dir: str | Path, views: Sequence[str] | None = None
    ) -> list[Path]:
        """Render standard camera views to ``preview_<view>.png`` files."""
        out = self._check_inside(out_dir, label="output directory")
        out.mkdir(parents=True, exist_ok=True)
        rendered: list[Path] = []
        for view in tuple(views) if views is not None else self.views:
            target = out / f"preview_{view}.png"
            await self._call(
                "screenshot",
                {
                    "view": str(view),
                    "path": str(target),
                    "width": _PREVIEW_WIDTH,
                    "height": _PREVIEW_HEIGHT,
                },
            )
            if not target.exists():
                raise SolidCraftError(f"Screenshot for view {view!r} was not written to {target}")
            rendered.append(target)
        return rendered
