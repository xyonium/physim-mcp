"""Atomic, revision-checked persistence for PhySim projects.

``WorkspaceStore`` is the only component allowed to touch ``project.json``.  It
implements optimistic concurrency (compare-and-swap on ``revision``), an
exclusive per-project ``fcntl`` lock for the check+write window, and durable
writes through ``NamedTemporaryFile`` + ``fsync`` + ``os.replace``.

The store imports no solver/MCP runtime: it is safe for detached workers, the
MCP server, and unit tests alike.
"""

from __future__ import annotations

import fcntl
import json
import os
import re
import tempfile
from collections.abc import Iterator, Mapping
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from pydantic import BaseModel

from physim_mcp.schemas.artifacts import (
    GateApproval,
    ProjectRecord,
    WorkflowStage,
    coerce_stage,
    utcnow,
)
from physim_mcp.schemas.expr import hash_canonical, json_default
from physim_mcp.schemas.spec import ProjectSpec

__all__ = [
    "ConflictError",
    "ProjectNotFoundError",
    "WorkspaceStore",
    "WorkspaceStoreError",
    "read_json",
    "write_json_atomic",
]

PROJECT_FILE = "project.json"
LOCK_FILE = ".lock"

_PROJECT_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_SLUG_RE = re.compile(r"[^a-z0-9]+")

#: Accepted alternative top-level spec keys mapped onto their canonical field.
_SPEC_FIELD_ALIASES = {
    "boundary_conditions": "bcs",
    "surface_species": "surface_fields",
}


class WorkspaceStoreError(RuntimeError):
    """Base class for workspace persistence failures."""


class ProjectNotFoundError(WorkspaceStoreError):
    """Raised when a project id has no persisted ``project.json``."""

    def __init__(self, project_id: str, path: Path | None = None) -> None:
        self.project_id = project_id
        self.path = path
        location = f" at {path}" if path is not None else ""
        super().__init__(f"project {project_id!r} not found{location}")


class ConflictError(WorkspaceStoreError):
    """Raised when a compare-and-swap revision check fails (or an id exists)."""

    def __init__(
        self,
        message: str,
        *,
        project_id: str | None = None,
        expected_revision: int | None = None,
        actual_revision: int | None = None,
    ) -> None:
        super().__init__(message)
        self.project_id = project_id
        self.expected_revision = expected_revision
        self.actual_revision = actual_revision


def _json_payload(payload: "Mapping[str, Any] | BaseModel") -> dict[str, Any]:
    if isinstance(payload, BaseModel):
        return payload.model_dump(mode="json")
    if isinstance(payload, Mapping):
        return dict(payload)
    raise TypeError(f"write_json_atomic() expects a mapping or pydantic model, got {type(payload).__name__}")


def write_json_atomic(path: str | Path, payload: "Mapping[str, Any] | BaseModel") -> Path:
    """Atomically write ``payload`` to ``path`` as stable, key-sorted JSON.

    The payload is serialised *before* the temporary file is created, so a
    non-serialisable value can never damage or truncate the existing file.
    """
    target = Path(path)
    data = json.dumps(
        _json_payload(payload),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
        default=json_default,
    )
    data += "\n"
    target.parent.mkdir(parents=True, exist_ok=True)

    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(target.parent),
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o644)
        os.replace(temporary_name, target)
        temporary_name = None
        _fsync_directory(target.parent)
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:  # pragma: no cover - already gone
                pass
    return target


def _fsync_directory(directory: Path) -> None:
    """Best-effort directory fsync so the rename survives a crash."""
    try:
        descriptor = os.open(str(directory), os.O_RDONLY)
    except OSError:  # pragma: no cover - platform dependent
        return
    try:
        os.fsync(descriptor)
    except OSError:  # pragma: no cover - some filesystems reject directory fsync
        pass
    finally:
        os.close(descriptor)


def read_json(path: str | Path) -> dict[str, Any]:
    """Read a JSON object from ``path`` (used for project/run artifacts)."""
    text = Path(path).read_text(encoding="utf-8")
    payload = json.loads(text)
    if not isinstance(payload, dict):
        raise WorkspaceStoreError(f"{path} does not contain a JSON object")
    return payload


def _slugify(name: str) -> str:
    slug = _SLUG_RE.sub("-", name.strip().lower()).strip("-")
    return slug


def _deep_merge(base: dict[str, Any], patch: Mapping[str, Any]) -> dict[str, Any]:
    """Recursively merge ``patch`` into ``base`` (lists and scalars replace)."""
    for key, value in patch.items():
        if isinstance(value, Mapping) and isinstance(base.get(key), Mapping):
            base[key] = _deep_merge(dict(base[key]), value)
        else:
            base[key] = value
    return base


def _normalise_spec_patch(patch: Mapping[str, Any]) -> dict[str, Any]:
    """Map accepted key aliases onto their canonical field names."""
    return {_SPEC_FIELD_ALIASES.get(str(key), str(key)): value for key, value in patch.items()}


def _approval_has_evidence(
    approval: GateApproval | None,
    expected: Mapping[str, str],
    required: tuple[str, ...],
) -> bool:
    """True when an approval records the *new* hashes for the changed content.

    Used only for same-save re-approvals (e.g. ``symbolic_confirm`` writing a new
    ``weak_form_hash`` and the Gate A approval atomically): an old approval whose
    recorded hash differs is stale and is cleared by ``invalidate_downstream``.
    Any recorded hash that disagrees disqualifies the approval, and every field
    in ``required`` (the hashes that actually changed) must be recorded.
    """
    if approval is None or not approval.approved:
        return False
    for name, value in expected.items():
        actual = getattr(approval, name)
        if actual is not None and actual != value:
            return False
    return all(getattr(approval, name) is not None for name in required)


class WorkspaceStore:
    """Filesystem-backed project store rooted at ``root``.

    Layout per project::

        <root>/<project_id>/project.json   # revisioned ProjectRecord
        <root>/<project_id>/.lock          # fcntl advisory lock
        <root>/<project_id>/symbolic|geometry|mesh|runs|viz/...
    """

    def __init__(self, root: str | Path) -> None:
        self.root = Path(root).expanduser()
        self._root_resolved = self.root.resolve()

    # -- path helpers ---------------------------------------------------------

    @staticmethod
    def _validate_project_id(project_id: str) -> str:
        if not isinstance(project_id, str) or not _PROJECT_ID_RE.match(project_id):
            raise ValueError(
                f"invalid project id {project_id!r}: expected 1-128 characters of "
                "letters, digits, '.', '_' or '-' and a non-punctuation first character"
            )
        if project_id in {".", ".."}:
            raise ValueError(f"invalid project id {project_id!r}")
        return project_id

    def project_dir(self, project_id: str) -> Path:
        """Return (and validate) the directory that owns ``project_id``."""
        self._validate_project_id(project_id)
        project_dir = self.root / project_id
        resolved = project_dir.resolve()
        if resolved != self._root_resolved / project_id:
            raise ValueError(f"project id {project_id!r} escapes the workspace root")
        return project_dir

    def project_json_path(self, project_id: str) -> Path:
        """Return the ``project.json`` path for ``project_id``."""
        return self.project_dir(project_id) / PROJECT_FILE

    # -- locking --------------------------------------------------------------

    @contextmanager
    def _project_lock(self, project_dir: Path, *, create: bool) -> Iterator[None]:
        project_json = project_dir / PROJECT_FILE
        if not create and not project_json.exists():
            raise ProjectNotFoundError(project_dir.name, project_json)
        project_dir.mkdir(parents=True, exist_ok=True)
        descriptor = os.open(str(project_dir / LOCK_FILE), os.O_RDWR | os.O_CREAT, 0o644)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX)
            yield
        finally:
            try:
                fcntl.flock(descriptor, fcntl.LOCK_UN)
            finally:
                os.close(descriptor)

    # -- record IO ------------------------------------------------------------

    def _load_project(self, project_id: str) -> ProjectRecord:
        path = self.project_json_path(project_id)
        try:
            payload = read_json(path)
        except FileNotFoundError:
            raise ProjectNotFoundError(project_id, path) from None
        except json.JSONDecodeError as exc:
            raise WorkspaceStoreError(f"corrupt project file {path}: {exc}") from exc
        try:
            return ProjectRecord.model_validate(payload)
        except Exception as exc:
            raise WorkspaceStoreError(f"invalid project record {path}: {exc}") from exc

    @staticmethod
    def write_json_atomic(path: str | Path, payload: "Mapping[str, Any] | BaseModel") -> Path:
        """Static convenience wrapper around :func:`write_json_atomic`."""
        return write_json_atomic(path, payload)

    # -- public API -----------------------------------------------------------

    def create_project(
        self,
        name: str,
        *,
        domain: str | None = None,
        dimension: int | None = None,
        coordinate_system: str | None = None,
        project_id: str | None = None,
        spec: "ProjectSpec | Mapping[str, Any] | None" = None,
    ) -> ProjectRecord:
        """Create a project workspace at :attr:`DRAFT` stage, revision 1."""
        if not isinstance(name, str) or not name.strip():
            raise ValueError("project name must be a non-empty string")
        name = name.strip()
        resolved_id = project_id if project_id is not None else _slugify(name)
        if not resolved_id:
            raise ValueError(f"cannot derive a project id from name {name!r}; pass project_id explicitly")
        self._validate_project_id(resolved_id)
        project_dir = self.project_dir(resolved_id)
        self.root.mkdir(parents=True, exist_ok=True)

        if spec is None:
            resolved_spec = ProjectSpec(
                name=name,
                domain=domain or "sensor_rd",
                dimension=3 if dimension is None else dimension,
                coordinate_system=coordinate_system or "cartesian",
            )
        else:
            if isinstance(spec, ProjectSpec):
                resolved_spec = spec.model_copy(deep=True)
            elif isinstance(spec, Mapping):
                resolved_spec = ProjectSpec.model_validate(dict(spec))
            else:
                raise TypeError(f"spec must be a ProjectSpec or mapping, got {type(spec).__name__}")
            overrides: dict[str, Any] = {}
            if domain is not None:
                overrides["domain"] = domain
            if dimension is not None:
                overrides["dimension"] = dimension
            if coordinate_system is not None:
                overrides["coordinate_system"] = coordinate_system
            if not resolved_spec.name:
                overrides["name"] = name
            if overrides:
                merged_spec = {**resolved_spec.model_dump(mode="json"), **overrides}
                resolved_spec = ProjectSpec.model_validate(merged_spec)

        with self._project_lock(project_dir, create=True):
            project_json = project_dir / PROJECT_FILE
            if project_json.exists():
                existing = self._load_project(resolved_id)
                raise ConflictError(
                    f"project {resolved_id!r} already exists at revision {existing.revision}",
                    project_id=resolved_id,
                    actual_revision=existing.revision,
                )
            timestamp = utcnow()
            record = ProjectRecord(
                project_id=resolved_id,
                name=resolved_spec.name or name,
                domain=resolved_spec.domain,
                dimension=resolved_spec.dimension,
                coordinate_system=resolved_spec.coordinate_system,
                stage=WorkflowStage.DRAFT,
                revision=1,
                spec=resolved_spec,
                spec_hash=hash_canonical(resolved_spec),
                created_at=timestamp,
                updated_at=timestamp,
            )
            write_json_atomic(project_json, record)
            return record

    def get_project(self, project_id: str) -> ProjectRecord:
        """Load a project record (a fresh, independent object on every call)."""
        return self._load_project(project_id)

    def list_projects(self) -> list[ProjectRecord]:
        """Return every readable project, ordered by ``project_id``.

        Unreadable/corrupt project files are skipped so one bad workspace cannot
        break cross-session resume for every other project.
        """
        if not self.root.exists():
            return []
        records: list[ProjectRecord] = []
        for entry in sorted(self.root.iterdir(), key=lambda path: path.name):
            if not entry.is_dir() or not _PROJECT_ID_RE.match(entry.name):
                continue
            if not (entry / PROJECT_FILE).exists():
                continue
            try:
                records.append(self._load_project(entry.name))
            except (WorkspaceStoreError, OSError, ValueError):
                continue
        return records

    def save_project(self, record: ProjectRecord, expected_revision: int) -> ProjectRecord:
        """Persist ``record`` iff the on-disk revision equals ``expected_revision``.

        ``save_project`` is the generic write path, so it re-establishes the
        store's invariants that ``update_spec`` already enforces: the
        ``spec_hash`` is recomputed from ``record.spec`` and the record mirrors
        (``name``/``domain``/``dimension``/``coordinate_system``) are synced.
        Any upstream mutation relative to disk rewinds the workflow and clears
        the now-stale confirmation(s):

        * spec changed → ``invalidate_downstream(..., DRAFT)``;
        * ``weak_form_hash`` changed → rewind from ``EQUATION_REVIEW``;
        * ``geometry_hash`` changed → rewind from ``GEOMETRY_READY``;
        * ``mesh_hash`` changed → rewind from ``MESH_BC_REVIEW``.

        A gate approval recorded *in the same save* for the new hash is honoured
        (that is exactly what ``symbolic_confirm``/``geometry_confirm`` do); an
        approval holding a stale hash is cleared.
        """
        if not isinstance(record, ProjectRecord):
            raise TypeError(f"save_project() expects a ProjectRecord, got {type(record).__name__}")
        project_id = record.project_id
        self._validate_project_id(project_id)
        project_dir = self.project_dir(project_id)
        with self._project_lock(project_dir, create=False):
            on_disk = self._load_project(project_id)
            if expected_revision != on_disk.revision:
                raise ConflictError(
                    f"revision conflict for project {project_id!r}: "
                    f"expected {expected_revision}, found {on_disk.revision}",
                    project_id=project_id,
                    expected_revision=expected_revision,
                    actual_revision=on_disk.revision,
                )
            updated = record.model_copy(deep=True)
            updated.project_id = project_id
            updated.created_at = on_disk.created_at

            # --- re-establish spec/hash invariants ---------------------------
            new_spec_hash = hash_canonical(updated.spec)
            spec_changed = (
                new_spec_hash != on_disk.spec_hash or updated.spec_hash != on_disk.spec_hash
            )
            updated.spec_hash = new_spec_hash
            updated.name = updated.spec.name or updated.name
            updated.domain = updated.spec.domain
            updated.dimension = updated.spec.dimension
            updated.coordinate_system = updated.spec.coordinate_system

            weak_form_changed = updated.weak_form_hash != on_disk.weak_form_hash
            geometry_changed = updated.geometry_hash != on_disk.geometry_hash
            mesh_changed = updated.mesh_hash != on_disk.mesh_hash

            fresh_gate_a: GateApproval | None = None
            fresh_gate_b: GateApproval | None = None
            if spec_changed:
                # Upstream spec mutation invalidates both confirmations.
                if updated.weak_form_hash == on_disk.weak_form_hash:
                    updated.weak_form_hash = ""
                if updated.symbolic is not None and updated.symbolic.spec_hash != new_spec_hash:
                    updated.symbolic = None
                # ``symbolic_confirm`` applies accepted physics reductions and
                # locks the new equations in one CAS write: a Gate A approval
                # that carries the new spec *and* new weak-form hash is a fresh
                # re-approval, not a stale one.  It must be backed by the new
                # symbolic artifact, otherwise the equations would be unlocked.
                if (
                    updated.gate_a_approved
                    and updated.weak_form_hash
                    and updated.symbolic is not None
                    and updated.symbolic.spec_hash == new_spec_hash
                    and _approval_has_evidence(
                        updated.gate_a_approval,
                        {"spec_hash": new_spec_hash, "weak_form_hash": updated.weak_form_hash},
                        ("spec_hash", "weak_form_hash"),
                    )
                ):
                    fresh_gate_a = updated.gate_a_approval
                self.invalidate_downstream(updated, WorkflowStage.DRAFT)
            else:
                if weak_form_changed:
                    if updated.gate_a_approved and _approval_has_evidence(
                        updated.gate_a_approval,
                        {"spec_hash": new_spec_hash, "weak_form_hash": updated.weak_form_hash},
                        ("weak_form_hash",),
                    ):
                        fresh_gate_a = updated.gate_a_approval
                    self.invalidate_downstream(updated, WorkflowStage.EQUATION_REVIEW)
                if geometry_changed or mesh_changed:
                    required: tuple[str, ...] = tuple(
                        name
                        for name, changed in (
                            ("geometry_hash", geometry_changed),
                            ("mesh_hash", mesh_changed),
                        )
                        if changed
                    )
                    if (
                        not weak_form_changed
                        and updated.gate_b_approved
                        and _approval_has_evidence(
                            updated.gate_b_approval,
                            {"geometry_hash": updated.geometry_hash, "mesh_hash": updated.mesh_hash},
                            required,
                        )
                    ):
                        fresh_gate_b = updated.gate_b_approval
                    rewind = (
                        WorkflowStage.GEOMETRY_READY
                        if geometry_changed
                        else WorkflowStage.MESH_BC_REVIEW
                    )
                    self.invalidate_downstream(updated, rewind)

            if fresh_gate_a is not None:
                updated.gate_a_approved = True
                updated.gate_a_approval = fresh_gate_a
                # A same-save re-approval *is* the confirmation step: keep the
                # workflow at (at least) EQUATION_CONFIRMED rather than the
                # conservative rewind we applied for the hash change.
                updated.stage = max(updated.stage, WorkflowStage.EQUATION_CONFIRMED)
            if fresh_gate_b is not None:
                updated.gate_b_approved = True
                updated.gate_b_approval = fresh_gate_b
                updated.stage = max(updated.stage, WorkflowStage.READY_TO_SOLVE)

            updated.updated_at = utcnow()
            updated.revision = on_disk.revision + 1
            write_json_atomic(project_dir / PROJECT_FILE, updated)
            return updated

    def update_spec(
        self,
        project_id: str,
        patch: Mapping[str, Any],
        expected_revision: int | None = None,
    ) -> ProjectRecord:
        """Deep-merge ``patch`` into the spec, re-hash it, and invalidate gates.

        ``expected_revision=None`` means "latest revision wins" (still guarded by
        the exclusive lock).  A patch that leaves the canonical spec hash
        unchanged keeps the current stage and approvals; a hash-changing patch
        resets the project to :attr:`WorkflowStage.DRAFT`, clears both gate
        approvals, and drops the stale weak-form hash.
        """
        if not isinstance(patch, Mapping):
            raise TypeError(f"update_spec() expects a mapping patch, got {type(patch).__name__}")
        project_dir = self.project_dir(project_id)
        with self._project_lock(project_dir, create=False):
            on_disk = self._load_project(project_id)
            if expected_revision is not None and expected_revision != on_disk.revision:
                raise ConflictError(
                    f"revision conflict for project {project_id!r}: "
                    f"expected {expected_revision}, found {on_disk.revision}",
                    project_id=project_id,
                    expected_revision=expected_revision,
                    actual_revision=on_disk.revision,
                )

            merged = _deep_merge(
                on_disk.spec.model_dump(mode="json"),
                _normalise_spec_patch(patch),
            )
            new_spec = ProjectSpec.model_validate(merged)
            previous_hash = on_disk.spec_hash or hash_canonical(on_disk.spec)
            new_hash = hash_canonical(new_spec)

            on_disk.spec = new_spec
            on_disk.spec_hash = new_hash
            on_disk.name = new_spec.name or on_disk.name
            on_disk.domain = new_spec.domain
            on_disk.dimension = new_spec.dimension
            on_disk.coordinate_system = new_spec.coordinate_system
            if new_hash != previous_hash:
                on_disk.weak_form_hash = ""
                on_disk.symbolic = None
                self.invalidate_downstream(on_disk, WorkflowStage.DRAFT)
            on_disk.revision = on_disk.revision + 1
            on_disk.updated_at = utcnow()
            write_json_atomic(project_dir / PROJECT_FILE, on_disk)
            return on_disk

    def invalidate_downstream(self, record: ProjectRecord, from_stage: "WorkflowStage | int | str") -> ProjectRecord:
        """Rewind ``record`` to ``from_stage`` and clear now-stale gate approvals.

        The record is mutated in memory and returned; persistence is the caller's
        responsibility (usually ``save_project``).  Gate rules:

        * ``from_stage <= EQUATION_REVIEW``: clear Gate A *and* Gate B.
        * ``EQUATION_CONFIRMED <= from_stage <= MESH_BC_REVIEW``: keep Gate A,
          clear Gate B.
        * later stages: rewind the stage only, leaving both approvals intact
          (their recorded hashes still gate execution).
        """
        if not isinstance(record, ProjectRecord):
            raise TypeError(
                f"invalidate_downstream() expects a ProjectRecord, got {type(record).__name__}"
            )
        stage = coerce_stage(from_stage)
        record.stage = WorkflowStage(min(int(record.stage), int(stage)))
        if stage <= WorkflowStage.EQUATION_REVIEW:
            record.gate_a_approved = False
            record.gate_a_approval = None
            record.gate_b_approved = False
            record.gate_b_approval = None
        elif stage <= WorkflowStage.MESH_BC_REVIEW:
            record.gate_b_approved = False
            record.gate_b_approval = None
        return record
