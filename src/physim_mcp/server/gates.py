"""Hash-gated state machine for the PhySim-MCP workflow.

The MCP facade is deliberately thin; every workflow invariant lives here so it
can be tested (and reasoned about) without FastMCP:

* :func:`require_gate_a` / :func:`require_gate_b` verify a recorded approval
  against the *live* project state – the spec/weak-form/geometry/mesh hashes
  stored in the approval must still equal the hashes on disk, and the generated
  ``symbolic/weak_form.py`` must still hash to ``weak_form_hash``.
* :func:`confirm_gate_a` implements Gate A (equation approval, physics-toggle
  reductions, custom-override reset) and :func:`confirm_gate_b` implements
  Gate B (CAD/mesh/BC approval plus the sweep envelope).
* :func:`try_elicit_confirmation` optionally uses native MCP elicitation when
  the connected client advertises it; otherwise the hash gates are the whole
  enforcement mechanism (the server works identically over stdio for DSH,
  Claude Code and Cursor).

Everything is persisted through :class:`~physim_mcp.store.workspace.WorkspaceStore`
so approvals are compare-and-swap writes against the revisioned project record;
a concurrent mutation can never silently re-validate a stale approval.
"""

from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any, Iterable, Mapping, Sequence

from pydantic import ValidationError

from physim_mcp.schemas.artifacts import (
    GateApproval,
    ProjectRecord,
    SymbolicArtifact,
    WorkflowStage,
    utcnow,
)
from physim_mcp.schemas.expr import hash_canonical, json_default
from physim_mcp.schemas.spec import ProjectSpec, SweepEnvelopeSpec, ValidationIssue
from physim_mcp.store.workspace import WorkspaceStore

__all__ = [
    "GateError",
    "build_symbolic_artifacts",
    "coerce_sweep_envelope",
    "confirm_gate_a",
    "confirm_gate_b",
    "normalise_reductions",
    "persist_symbolic_artifacts",
    "require_gate_a",
    "require_gate_b",
    "sha256_file",
    "symbolic_dir",
    "try_elicit_confirmation",
    "weak_form_path",
]

SYMBOLIC_DIRNAME = "symbolic"
WEAK_FORM_FILENAME = "weak_form.py"
EQUATIONS_FILENAME = "equations.json"
REPORT_FILENAME = "report.md"


class GateError(RuntimeError):
    """A blocked workflow transition, reported as structured tool output.

    ``code`` is a stable machine-readable identifier (``gate_a_required``,
    ``gate_b_required``, ``geometry_sweep_ineligible``, ...) and ``issues`` may
    carry :class:`~physim_mcp.schemas.spec.ValidationIssue` values so a client
    can render field-level guidance.
    """

    def __init__(
        self,
        code: str,
        message: str,
        *,
        gate: str | None = None,
        issues: Sequence[ValidationIssue] | None = None,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.gate = gate
        self.issues = list(issues or ())
        self.details = dict(details or {})


# ---------------------------------------------------------------------------
# Paths & hashing helpers
# ---------------------------------------------------------------------------
def symbolic_dir(project_dir: str | Path) -> Path:
    """Return (creating if needed) the project's ``symbolic`` directory."""
    directory = Path(project_dir).expanduser().resolve() / SYMBOLIC_DIRNAME
    directory.mkdir(parents=True, exist_ok=True)
    return directory


def weak_form_path(project_dir: str | Path) -> Path:
    """Return the canonical ``symbolic/weak_form.py`` path for a project."""
    return Path(project_dir).expanduser().resolve() / SYMBOLIC_DIRNAME / WEAK_FORM_FILENAME


def sha256_file(path: str | Path) -> str:
    """SHA-256 of a file's exact bytes (the weak-form hash convention)."""
    digest = hashlib.sha256()
    with Path(path).open("rb") as handle:
        for chunk in iter(lambda: handle.read(1024 * 1024), b""):
            digest.update(chunk)
    return digest.hexdigest()


def _write_bytes_atomic(path: Path, data: bytes) -> Path:
    """Durably replace ``path`` with ``data`` (never a partial module)."""
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary_name: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="wb",
            dir=str(path.parent),
            prefix=f".{path.name}.",
            suffix=".tmp",
            delete=False,
        ) as handle:
            temporary_name = handle.name
            handle.write(data)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temporary_name, 0o644)
        os.replace(temporary_name, path)
        temporary_name = None
    finally:
        if temporary_name is not None:
            try:
                os.unlink(temporary_name)
            except FileNotFoundError:  # pragma: no cover - already gone
                pass
    return path


def _json_bytes(payload: Mapping[str, Any]) -> bytes:
    """The exact bytes ``WorkspaceStore.write_json_atomic`` writes for ``payload``."""
    text = json.dumps(
        dict(payload),
        indent=2,
        sort_keys=True,
        ensure_ascii=False,
        default=json_default,
    )
    return (text + "\n").encode("utf-8")


def _live_spec_hash(record: ProjectRecord) -> str:
    return hash_canonical(record.spec)


def _record_weak_form_path(record: ProjectRecord) -> Path | None:
    """The weak-form path recorded in the symbolic artifact (if any)."""
    symbolic = record.symbolic
    if symbolic is not None and symbolic.weak_form_source_path is not None:
        return Path(symbolic.weak_form_source_path)
    return None


# ---------------------------------------------------------------------------
# Gate enforcement
# ---------------------------------------------------------------------------
def require_gate_a(record: ProjectRecord) -> GateApproval:
    """Return the Gate A approval, or raise :class:`GateError`.

    Gate A is valid only when the approval exists *and* its ``spec_hash`` and
    ``weak_form_hash`` still match the live project state and the generated
    ``symbolic/weak_form.py`` on disk still hashes to ``weak_form_hash``.
    """
    if not isinstance(record, ProjectRecord):
        raise GateError("invalid_record", "require_gate_a() expects a ProjectRecord")
    approval = record.gate_a_approval
    if not record.gate_a_approved or approval is None or not approval.approved:
        raise GateError(
            "gate_a_required",
            "Gate A is not approved: review the equations and call symbolic_confirm "
            "with an explicit user-confirmation note before building geometry or running.",
            gate="A",
        )
    live_spec_hash = _live_spec_hash(record)
    if approval.spec_hash != live_spec_hash:
        raise GateError(
            "gate_a_required",
            "Gate A is stale: the spec changed after it was approved "
            f"(approved spec_hash={approval.spec_hash or '<none>'}, live spec_hash={live_spec_hash}). "
            "Re-run symbolic_analyze and call symbolic_confirm again.",
            gate="A",
        )
    if not record.weak_form_hash:
        raise GateError(
            "gate_a_required",
            "Gate A is stale: the project has no weak_form_hash. Run symbolic_analyze "
            "to generate symbolic/weak_form.py, then call symbolic_confirm.",
            gate="A",
        )
    if approval.weak_form_hash != record.weak_form_hash:
        raise GateError(
            "gate_a_required",
            "Gate A is stale: the weak form changed after it was approved "
            f"(approved weak_form_hash={approval.weak_form_hash or '<none>'}, "
            f"live weak_form_hash={record.weak_form_hash}). Re-run symbolic_analyze "
            "and call symbolic_confirm again.",
            gate="A",
        )
    path = _record_weak_form_path(record)
    if path is None or not path.is_file():
        raise GateError(
            "gate_a_required",
            "Gate A is stale: symbolic/weak_form.py is missing from the project. "
            "Run symbolic_analyze (or weak_form_override) and call symbolic_confirm again.",
            gate="A",
            details={"weak_form_path": str(path) if path is not None else None},
        )
    on_disk = sha256_file(path)
    if on_disk != record.weak_form_hash:
        raise GateError(
            "gate_a_required",
            "Gate A is stale: symbolic/weak_form.py on disk does not match the approved "
            f"weak_form_hash (on disk={on_disk}, approved={record.weak_form_hash}). "
            "Re-run symbolic_analyze or re-submit the override, then call symbolic_confirm.",
            gate="A",
            details={"weak_form_path": str(path)},
        )
    return approval


def _recorded_file_digest(container: Any, key: str) -> str:
    """Read a recorded SHA-256 digest out of an artifact/report mapping."""
    if container is None:
        return ""
    if isinstance(container, Mapping):
        for candidate in (key, f"{key}_sha256"):
            value = container.get(candidate)
            if isinstance(value, str) and value:
                return value
        nested = container.get("file_sha256")
        if isinstance(nested, Mapping):
            value = nested.get(key)
            if isinstance(value, str) and value:
                return value
    return ""


def _artifact_path(
    path: Any, project_dir: str | Path | None
) -> Path | None:
    """Resolve a recorded artifact path (relative paths use ``project_dir``)."""
    if path is None or not str(path):
        return None
    target = Path(path)
    if not target.is_absolute() and project_dir is not None:
        target = Path(project_dir).expanduser() / target
    return target


#: CAD files that define a geometry, in the order they are preferred.
CAD_ARTIFACT_FILES: tuple[tuple[str, str], ...] = (
    ("model_step", "model.step"),
    ("model_sc", "model.sc"),
    ("native_spec", "native_spec.json"),
)


def _geometry_cad_paths(
    geometry: Any, project_dir: str | Path | None = None
) -> dict[str, Path | None]:
    """Recorded CAD file paths, with the project's conventional names as fallback."""
    recorded = {
        "model_sc": getattr(geometry, "model_sc", None),
        "model_step": getattr(geometry, "model_step", None),
        "native_spec": getattr(geometry, "native_spec_path", None),
    }
    paths: dict[str, Path | None] = {
        key: _artifact_path(value, project_dir) for key, value in recorded.items()
    }
    if project_dir is not None:
        geometry_dir = Path(project_dir).expanduser() / "geometry"
        for key, filename in CAD_ARTIFACT_FILES:
            if paths.get(key) is None:
                candidate = geometry_dir / filename
                if candidate.is_file():
                    paths[key] = candidate
    return paths


def _compute_cad_digests(
    geometry: Any, project_dir: str | Path | None
) -> dict[str, str]:
    """SHA-256 of every CAD file that exists on disk (never invents a digest)."""
    digests: dict[str, str] = {}
    for key, path in _geometry_cad_paths(geometry, project_dir).items():
        if path is None or not Path(path).is_file():
            continue
        digests[key] = sha256_file(Path(path))
    return digests


def _recorded_gate_b_digests(
    record: ProjectRecord, project_dir: str | Path | None
) -> tuple[str, dict[str, str]]:
    """The ``(mesh_sha, cad_digests)`` Gate B recorded (approval first)."""
    approval = record.gate_b_approval
    metadata = dict(getattr(approval, "metadata", None) or {}) if approval else {}
    mesh_sha = str(metadata.get("mesh_file_sha256") or "")
    cad_digests = {
        str(key): str(value)
        for key, value in dict(metadata.get("cad_file_sha256") or {}).items()
        if value
    }
    mesh = record.mesh
    report = dict(getattr(mesh, "predicate_report", None) or {}) if mesh else {}
    mesh_sha = mesh_sha or _recorded_file_digest(report, "mesh_file_sha256")
    if not cad_digests:
        cad_digests = {
            str(key): str(value)
            for key, value in dict(report.get("cad_file_sha256") or {}).items()
            if value
        }
    if not cad_digests:
        geometry = record.geometry
        cad_digests = {
            str(key): str(value)
            for key, value in dict(getattr(geometry, "file_sha256", {}) or {}).items()
            if value
        }
    # Keep only keys that name an actual CAD artifact: a symbolic digest such as
    # ``semantic`` must never satisfy the "a CAD file digest was recorded" rule.
    # Known keys are kept even when their file is gone, so the verification below
    # reports the missing file instead of silently skipping it.
    if project_dir is not None and record.geometry is not None:
        known = set(_geometry_cad_paths(record.geometry, project_dir))
        cad_digests = {
            key: value for key, value in cad_digests.items() if key in known
        }
    return mesh_sha, cad_digests


def _verify_on_disk_file(
    *,
    label: str,
    path: Path | None,
    expected: str,
    code: str = "gate_b_required",
    gate: str = "B",
) -> None:
    """Fail when an approved on-disk file is missing or has changed bytes."""
    if path is None or not str(path):
        return
    target = Path(path)
    if not target.is_file():
        raise GateError(
            code,
            f"Gate B is stale: the approved {label} is missing at {target}. "
            "Rebuild it and re-approve Gate B.",
            gate=gate,
            details={"path": str(target), "label": label},
        )
    if not expected:
        return
    actual = sha256_file(target)
    if actual != expected:
        raise GateError(
            code,
            f"Gate B is stale: the on-disk {label} at {target} no longer matches the "
            f"approved digest (on disk={actual}, approved={expected}). Rebuild it and "
            "call geometry_confirm again.",
            gate=gate,
            details={"path": str(target), "label": label, "expected": expected, "actual": actual},
        )


def require_gate_b(
    record: ProjectRecord, project_dir: str | Path | None = None
) -> GateApproval:
    """Return the Gate B approval, or raise :class:`GateError`.

    Gate B is valid only when the approval exists, its ``geometry_hash`` and
    ``mesh_hash`` still match the live project state, and the *bytes* of the
    approved artifacts are unchanged on disk: overwriting ``mesh/domain.msh`` or
    ``geometry/model.step`` after the approval must invalidate the gate even
    though the recorded hashes in ``project.json`` still look consistent.
    """
    if not isinstance(record, ProjectRecord):
        raise GateError("invalid_record", "require_gate_b() expects a ProjectRecord")
    approval = record.gate_b_approval
    if not record.gate_b_approved or approval is None or not approval.approved:
        raise GateError(
            "gate_b_required",
            "Gate B is not approved: review the geometry, mesh and colour-coded "
            "boundary/interface map, then call geometry_confirm with an explicit "
            "user-confirmation note before running.",
            gate="B",
        )
    if not record.geometry_hash:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the project has no geometry_hash. Build or import geometry, "
            "run mesh_generate and call geometry_confirm.",
            gate="B",
        )
    if approval.geometry_hash != record.geometry_hash:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the geometry changed after it was approved "
            f"(approved geometry_hash={approval.geometry_hash or '<none>'}, "
            f"live geometry_hash={record.geometry_hash}). Re-run mesh_generate and "
            "call geometry_confirm again.",
            gate="B",
        )
    if not record.mesh_hash:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the project has no mesh_hash. Run mesh_generate before "
            "calling geometry_confirm.",
            gate="B",
        )
    if approval.mesh_hash != record.mesh_hash:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the mesh changed after it was approved "
            f"(approved mesh_hash={approval.mesh_hash or '<none>'}, "
            f"live mesh_hash={record.mesh_hash}). Re-run mesh_generate and call "
            "geometry_confirm again.",
            gate="B",
        )
    mesh = record.mesh
    if mesh is None or mesh.msh_path is None:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the project record has no mesh artifact with an msh_path. "
            "Run mesh_generate again.",
            gate="B",
        )
    msh_path = Path(mesh.msh_path)
    if not msh_path.is_file():
        raise GateError(
            "gate_b_required",
            f"Gate B is stale: the mesh file is missing at {msh_path}. Re-run mesh_generate.",
            gate="B",
            details={"msh_path": str(msh_path)},
        )
    if mesh.mesh_hash and mesh.mesh_hash != record.mesh_hash:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the mesh artifact hash does not match record.mesh_hash. "
            "Re-run mesh_generate and call geometry_confirm again.",
            gate="B",
        )
    geometry = record.geometry
    if geometry is None or geometry.geometry_hash != record.geometry_hash:
        raise GateError(
            "gate_b_required",
            "Gate B is stale: the geometry artifact is missing or does not match "
            "record.geometry_hash. Build/import the geometry and re-approve Gate B.",
            gate="B",
        )

    # 3. File-level identity: the recorded SHA-256 of every artifact file must
    # still describe the bytes on disk.  Gate B fails *closed*: an approval that
    # recorded no digest (or whose digests can no longer be established) cannot
    # prove the bytes were not swapped, so it is rejected instead of trusted.
    recorded_mesh_sha, cad_digests = _recorded_gate_b_digests(record, project_dir)
    if project_dir is not None:
        if not recorded_mesh_sha:
            raise GateError(
                "gate_b_required",
                "Gate B approval is missing required mesh/CAD file SHA-256 digests; "
                "re-run geometry_confirm",
                gate="B",
                details={"msh_path": str(msh_path)},
            )
        if not cad_digests:
            raise GateError(
                "gate_b_required",
                "Gate B approval is missing required mesh/CAD file SHA-256 digests; "
                "re-run geometry_confirm",
                gate="B",
                details={"mesh_file_sha256": recorded_mesh_sha},
            )
    if recorded_mesh_sha:
        _verify_on_disk_file(
            label="mesh",
            path=_artifact_path(msh_path, project_dir),
            expected=recorded_mesh_sha,
        )
    cad_paths = _geometry_cad_paths(geometry, project_dir)
    for key, expected in cad_digests.items():
        if not expected:
            continue
        _verify_on_disk_file(
            label=f"CAD file {key}",
            path=cad_paths.get(key),
            expected=str(expected),
        )
    return approval


# ---------------------------------------------------------------------------
# Elicitation (optional native MCP confirmation)
# ---------------------------------------------------------------------------
async def try_elicit_confirmation(ctx: Any, prompt: str) -> bool | None:
    """Ask the client for out-of-band confirmation when it supports it.

    Returns ``True`` when the user accepted, ``False`` when they declined or
    cancelled, and ``None`` when the client cannot elicit (no context, no
    elicitation capability, or a protocol error). ``None`` means "fall back to
    the hash-gated tool confirmation" and never blocks the workflow.
    """
    if ctx is None:
        return None
    elicit = getattr(ctx, "elicit", None)
    if not callable(elicit):
        return None
    try:
        session = ctx.session
    except Exception:
        # In-process/direct tool calls have no request context: no elicitation.
        return None
    check = getattr(session, "check_client_capability", None)
    if callable(check):
        try:
            from mcp.types import ClientCapabilities, ElicitationCapability

            if not check(ClientCapabilities(elicitation=ElicitationCapability())):
                return None
        except Exception:  # pragma: no cover - capability probing is best effort
            pass
    try:
        result = await elicit(prompt, bool)
    except Exception:  # pragma: no cover - protocol/client incompatibility
        return None
    action = getattr(result, "action", None)
    if action == "accept":
        return bool(getattr(result, "data", None))
    if action in {"decline", "cancel"}:
        return False
    return None


# ---------------------------------------------------------------------------
# Symbolic artifact production
# ---------------------------------------------------------------------------
def normalise_reductions(reductions: Iterable[str] | None) -> list[str]:
    """Lower-case, strip and de-duplicate accepted reduction identifiers."""
    normalised: list[str] = []
    for item in reductions or ():
        value = str(item).strip().lower()
        if value and value not in normalised:
            normalised.append(value)
    return normalised


def build_symbolic_artifacts(
    project_dir: str | Path,
    spec: ProjectSpec,
    *,
    accepted_reductions: Sequence[str] | None = None,
) -> tuple[SymbolicArtifact, str, str]:
    """Run SymPy analysis + deterministic UFL codegen for ``spec``.

    Returns ``(artifact, weak_form_source, weak_form_hash)``; the artifact's
    file paths point at the project's ``symbolic/`` directory but nothing is
    written until :func:`persist_symbolic_artifacts` is called.
    """
    from physim_mcp.symbolic.analyzer import analyze_symbolic
    from physim_mcp.symbolic.ufl_codegen import generate_weak_form_source

    reductions = normalise_reductions(accepted_reductions)
    source, digest = generate_weak_form_source(
        spec, accepted_reductions=reductions or None
    )
    artifact = analyze_symbolic(spec)
    directory = symbolic_dir(project_dir)
    artifact.spec_hash = hash_canonical(spec)
    artifact.weak_form_hash = digest
    artifact.weak_form_source_path = directory / WEAK_FORM_FILENAME
    artifact.report_path = directory / REPORT_FILENAME
    return artifact, source, digest


def _expected_equations_payload(
    spec: ProjectSpec, artifact: SymbolicArtifact, digest: str
) -> dict[str, Any]:
    return {
        "spec_hash": artifact.spec_hash,
        "weak_form_hash": digest,
        "accepted_reductions": list(spec.accepted_reductions),
        "equations": dict(artifact.equations),
        "jacobians": dict(artifact.jacobians),
        "dimensionless_numbers": dict(artifact.dimensionless_numbers),
        "timescales": dict(artifact.timescales),
        "physics_reductions": [
            reduction.model_dump(mode="json") for reduction in artifact.physics_reductions
        ],
        "suggested_spec_patch": artifact.suggested_spec_patch,
        "warnings": list(artifact.warnings),
    }


def _render_report(
    spec: ProjectSpec, artifact: SymbolicArtifact, digest: str
) -> str:
    lines = [
        f"# Symbolic analysis — {spec.name or 'project'}",
        "",
        f"- spec_hash: `{artifact.spec_hash}`",
        f"- weak_form_hash: `{digest}`",
        f"- dimension: {spec.dimension} ({spec.coordinate_system})",
        f"- accepted reductions: {', '.join(spec.accepted_reductions) or 'none'}",
        "",
        "## Governing equations",
        "",
    ]
    if artifact.equations:
        lines.extend(f"- **{name}**: ${latex}$" for name, latex in artifact.equations.items())
    else:
        lines.append("_No equations were generated._")
    lines.extend(["", "## Dimensionless numbers", ""])
    if artifact.dimensionless_numbers:
        lines.extend(
            f"- {name} = {value:.6g}" for name, value in artifact.dimensionless_numbers.items()
        )
    else:
        lines.append("_Not available._")
    lines.extend(["", "## Timescales", ""])
    if artifact.timescales:
        lines.extend(f"- {name} = {value:.6g} s" for name, value in artifact.timescales.items())
    else:
        lines.append("_Not available._")
    lines.extend(["", "## Recommended simplifications", ""])
    if artifact.physics_reductions:
        for reduction in artifact.physics_reductions:
            status = "accepted" if reduction.id in spec.accepted_reductions else "proposed"
            lines.append(
                f"- **{reduction.id}** ({status}): {reduction.rationale or reduction.label}"
            )
    else:
        lines.append("_None._")
    if artifact.suggested_spec_patch:
        lines.extend(
            [
                "",
                "## Suggested dimensional reduction patch",
                "",
                "```json",
                json.dumps(artifact.suggested_spec_patch, indent=2, sort_keys=True, default=str),
                "```",
            ]
        )
    if artifact.warnings:
        lines.extend(["", "## Warnings", ""])
        lines.extend(f"- {warning}" for warning in artifact.warnings)
    return "\n".join(lines).rstrip() + "\n"


def persist_symbolic_artifacts(
    project_dir: str | Path,
    spec: ProjectSpec,
    artifact: SymbolicArtifact,
    source: str,
    digest: str,
    *,
    written: dict[Path, bytes] | None = None,
) -> Path:
    """Write ``symbolic/weak_form.py``, ``equations.json`` and ``report.md``.

    When ``written`` is supplied it is filled with the exact bytes this call
    writes (in write order), so a failed CAS can roll back *only* files this
    call actually produced and leave a concurrent winner's artifacts intact.
    """
    directory = symbolic_dir(project_dir)
    equations_payload = _expected_equations_payload(spec, artifact, digest)
    artifacts = (
        (directory / WEAK_FORM_FILENAME, source.encode("utf-8")),
        (directory / EQUATIONS_FILENAME, _json_bytes(equations_payload)),
        (
            directory / REPORT_FILENAME,
            _render_report(spec, artifact, digest).encode("utf-8"),
        ),
    )
    weak_form = artifacts[0][0]
    for path, data in artifacts:
        _write_bytes_atomic(path, data)
        if written is not None:
            written[path] = data
    return weak_form


# ---------------------------------------------------------------------------
# Gate A — equation confirmation
# ---------------------------------------------------------------------------
def _prospective_reduced_spec(
    spec: ProjectSpec, reductions: Sequence[str] | None
) -> ProjectSpec:
    """Return ``spec`` with accepted physics reductions applied (or unchanged)."""
    if reductions is None:
        return spec
    normalised = normalise_reductions(reductions)
    patch: dict[str, Any] = {"accepted_reductions": normalised}
    if "steady_state" in normalised:
        patch["is_steady"] = True
    return ProjectSpec.model_validate({**spec.model_dump(mode="json"), **patch})


_ARTIFACT_FILENAMES = (WEAK_FORM_FILENAME, EQUATIONS_FILENAME, REPORT_FILENAME)


def _snapshot_symbolic_files(project_dir: str | Path) -> dict[Path, bytes | None]:
    """Capture the current symbolic artifacts so a failed CAS can restore them."""
    directory = Path(project_dir).expanduser().resolve() / SYMBOLIC_DIRNAME
    snapshot: dict[Path, bytes | None] = {}
    for name in _ARTIFACT_FILENAMES:
        path = directory / name
        snapshot[path] = path.read_bytes() if path.is_file() else None
    return snapshot


def _restore_symbolic_snapshot(
    before: Mapping[Path, bytes | None],
    written: Mapping[Path, bytes],
    *,
    store: WorkspaceStore | None = None,
    project_id: str = "",
    expected_revision: int | None = None,
    before_weak_form_hash: str = "",
) -> None:
    """Roll back only the symbolic files this call wrote and still owns.

    A concurrent writer may commit new artifacts (and a new ``weak_form_hash``)
    between our write and our failed CAS. Blindly restoring the pre-call bytes
    would then clobber that winner. Rules:

    * if ``project.json`` now records a ``weak_form_hash`` that matches the
      current ``symbolic/weak_form.py`` and it is not the pre-call hash (or the
      project revision moved past ``expected_revision``), a concurrent winner
      owns the symbolic artifacts: restore nothing;
    * otherwise restore a file only when its current bytes are exactly what
      this call wrote (or, for a file this call did not reach, exactly the
      pre-call bytes); never overwrite a file whose bytes differ.
    """
    on_disk: ProjectRecord | None = None
    if store is not None:
        try:
            on_disk = store.get_project(project_id)
        except Exception:  # pragma: no cover - rollback is best effort
            on_disk = None

    weak_form = next((path for path in before if path.name == WEAK_FORM_FILENAME), None)
    if on_disk is not None and on_disk.weak_form_hash and weak_form is not None:
        try:
            current_hash = sha256_file(weak_form) if weak_form.is_file() else ""
        except OSError:  # pragma: no cover - defensive
            current_hash = ""
        if current_hash and current_hash == on_disk.weak_form_hash:
            revision_moved = (
                expected_revision is not None and on_disk.revision != expected_revision
            )
            if revision_moved or on_disk.weak_form_hash != before_weak_form_hash:
                # A concurrent winner committed a different weak form: its
                # symbolic artifacts are authoritative, so touch nothing.
                return

    for path, before_bytes in before.items():
        try:
            if not path.is_file():
                # A concurrent actor removed/replaced it; never resurrect stale bytes.
                continue
            current = path.read_bytes()
        except OSError:  # pragma: no cover - defensive
            continue
        ours = written.get(path)
        if ours is not None:
            if current != ours:
                # Someone replaced the file after we wrote it: keep their bytes.
                continue
        elif current != before_bytes:
            # This call never recorded writing the file and it changed anyway.
            continue
        try:
            if before_bytes is None:
                path.unlink(missing_ok=True)
            else:
                _write_bytes_atomic(path, before_bytes)
        except OSError:  # pragma: no cover - rollback is best effort
            pass


def _verify_weak_form_file(record: ProjectRecord, project_dir: Path) -> Path:
    if not record.weak_form_hash:
        raise GateError(
            "weak_form_required",
            "Gate A requires a generated weak form: run symbolic_analyze "
            "(or weak_form_override) before symbolic_confirm.",
            gate="A",
        )
    path = _record_weak_form_path(record) or weak_form_path(project_dir)
    if not path.is_file():
        raise GateError(
            "weak_form_required",
            f"Gate A requires symbolic/weak_form.py, but {path} does not exist. "
            "Run symbolic_analyze (or weak_form_override) first.",
            gate="A",
            details={"weak_form_path": str(path)},
        )
    on_disk = sha256_file(path)
    if on_disk != record.weak_form_hash:
        raise GateError(
            "weak_form_stale",
            "symbolic/weak_form.py on disk does not match weak_form_hash "
            f"(on disk={on_disk}, recorded={record.weak_form_hash}). Re-run "
            "symbolic_analyze or re-submit the override before symbolic_confirm.",
            gate="A",
            details={"weak_form_path": str(path)},
        )
    return path


async def confirm_gate_a(
    store: WorkspaceStore,
    project_id: str,
    note: str,
    accepted_reductions: Sequence[str] | None = None,
    *,
    ctx: Any = None,
    user: str = "",
) -> ProjectRecord:
    """Record Gate A in **one** CAS save, applying accepted physics reductions.

    Steps (all fail-closed):

    1. require a non-empty user-confirmation ``note``;
    2. re-validate the current spec (structural + Pint);
    3. require an existing, hash-matching ``symbolic/weak_form.py``;
    4. build the prospective reduced spec *and* its symbolic/weak-form
       artifacts in memory (skipped for a custom override);
    5. optionally ask the MCP client for out-of-band confirmation;
    6. snapshot the current ``symbolic/`` artifacts, write the new ones, and
       persist spec + symbolic artifact + hashes + approval + stage together
       through one revision-checked :meth:`WorkspaceStore.save_project` call;
    7. restore the previous ``symbolic/`` artifacts if that save fails, so a
       CAS conflict can never leave the disk inconsistent with ``project.json``.
    """
    cleaned_note = (note or "").strip()
    if not cleaned_note:
        raise GateError(
            "gate_a_note_required",
            "symbolic_confirm requires a non-empty user_confirmation_note: confirm "
            "that the user explicitly approved the equations before passing Gate A.",
            gate="A",
        )
    record = store.get_project(project_id)
    expected_revision = record.revision
    project_dir = store.project_dir(project_id)

    from physim_mcp.symbolic.pint_checker import validate_spec

    valid, issues, _ = validate_spec(record.spec)
    if not valid:
        raise GateError(
            "spec_invalid",
            "symbolic_confirm cannot pass Gate A while the spec has validation errors; "
            "fix the reported issues and re-run spec_validate.",
            gate="A",
            issues=issues,
        )
    weak_form = _verify_weak_form_file(record, project_dir)
    before_weak_form_hash = record.weak_form_hash

    reductions = None if accepted_reductions is None else normalise_reductions(accepted_reductions)
    if reductions == []:
        # An empty accepted list is a no-op (reductions are additive in this flow).
        reductions = None
    if reductions is not None and record.weak_form_override:
        raise GateError(
            "custom_override_active",
            "accepted_reductions cannot be applied while a custom weak-form override is "
            "active. Re-submit the override with the reduced physics, or call "
            "symbolic_confirm without accepted_reductions.",
            gate="A",
        )

    accepted = await try_elicit_confirmation(
        ctx,
        "Approve these governing equations and the accepted physics reductions?",
    )
    if accepted is False:
        raise GateError(
            "gate_a_declined",
            "the user declined the Gate A confirmation request; nothing was approved",
            gate="A",
        )

    # A custom ``weak_form_override`` is user Python: spec §3 allows executing it
    # only *after* Gate A approval, so the synthetic-mesh dry run happens here -
    # after the explicit note/elicitation - and still before the gate is locked.
    if record.weak_form_override:
        from physim_mcp.symbolic.override import validate_override_source

        source = weak_form.read_text(encoding="utf-8")
        issues, _bundle = validate_override_source(
            source, project_dir / WEAK_FORM_FILENAME, spec=record.spec
        )
        errors = [issue for issue in issues if issue.severity == "error"]
        if errors:
            code = (
                "override_form_compile_error"
                if any(issue.code == "override_form_compile_error" for issue in errors)
                else "override_runtime_error"
            )
            raise GateError(
                code,
                "the custom weak-form override cannot be compiled on a synthetic mesh; "
                "Gate A was not locked: "
                + "; ".join(issue.message for issue in errors),
                gate="A",
                issues=errors,
            )

    prospective_spec = _prospective_reduced_spec(record.spec, reductions)
    prospective_spec_hash = hash_canonical(prospective_spec)
    # Mirror ``save_project``'s own "spec changed" definition (it also treats a
    # tampered recorded hash as a change).
    baseline_hash = record.spec_hash or _live_spec_hash(record)
    spec_changed = prospective_spec_hash != baseline_hash
    symbolic = record.symbolic
    weak_form_hash = record.weak_form_hash
    generated_source: str | None = None
    if reductions is not None and spec_changed:
        # Build the reduced equations in memory first: nothing is written until
        # the single CAS save, and a failure rolls the artifacts back.
        artifact, source, digest = build_symbolic_artifacts(
            project_dir,
            prospective_spec,
            accepted_reductions=prospective_spec.accepted_reductions,
        )
        symbolic = artifact
        weak_form_hash = digest
        generated_source = source
    if symbolic is None:
        symbolic = SymbolicArtifact()
    symbolic.spec_hash = prospective_spec_hash
    symbolic.weak_form_hash = weak_form_hash
    if symbolic.weak_form_source_path is None:
        symbolic.weak_form_source_path = weak_form

    approval = GateApproval(
        gate="A",
        approved=True,
        note=cleaned_note,
        approved_at=utcnow(),
        spec_hash=prospective_spec_hash,
        weak_form_hash=weak_form_hash,
        accepted_reductions=list(prospective_spec.accepted_reductions),
        custom_unverified=bool(record.weak_form_override) and generated_source is None,
        user=user,
    )
    record.spec = prospective_spec
    record.symbolic = symbolic
    record.weak_form_hash = weak_form_hash
    if generated_source is not None:
        record.weak_form_override = False
    record.gate_a_approved = True
    record.gate_a_approval = approval
    record.stage = WorkflowStage.EQUATION_CONFIRMED

    snapshot = _snapshot_symbolic_files(project_dir)
    written: dict[Path, bytes] = {}
    committed = False
    try:
        if generated_source is not None:
            persist_symbolic_artifacts(
                project_dir,
                prospective_spec,
                symbolic,
                generated_source,
                weak_form_hash,
                written=written,
            )
        saved = store.save_project(record, expected_revision=expected_revision)
        committed = True
        return saved
    finally:
        if not committed:
            _restore_symbolic_snapshot(
                snapshot,
                written,
                store=store,
                project_id=project_id,
                expected_revision=expected_revision,
                before_weak_form_hash=before_weak_form_hash,
            )


# ---------------------------------------------------------------------------
# Gate B — geometry/mesh/BC confirmation
# ---------------------------------------------------------------------------
def coerce_sweep_envelope(payload: Any) -> SweepEnvelopeSpec:
    if isinstance(payload, SweepEnvelopeSpec):
        return payload
    if not isinstance(payload, Mapping):
        raise GateError(
            "invalid_sweep_envelope",
            "sweep_envelope must be a mapping matching SweepEnvelopeSpec",
            gate="B",
        )
    try:
        return SweepEnvelopeSpec.model_validate(dict(payload))
    except ValidationError as exc:
        issues = [
            ValidationIssue(
                severity="error",
                code="invalid_sweep_envelope",
                message=error["msg"],
                path=".".join(str(part) for part in error.get("loc", ())) or None,
            )
            for error in exc.errors()
        ]
        raise GateError(
            "invalid_sweep_envelope",
            "the sweep envelope is invalid: "
            + "; ".join(issue.message for issue in issues),
            gate="B",
            issues=issues,
        ) from exc


async def confirm_gate_b(
    store: WorkspaceStore,
    project_id: str,
    note: str,
    sweep_envelope: Mapping[str, Any] | SweepEnvelopeSpec | None = None,
    *,
    ctx: Any = None,
    user: str = "",
) -> ProjectRecord:
    """Record Gate B, locking the live ``(geometry_hash, mesh_hash)``.

    A supplied ``sweep_envelope`` is validated and stored in the approval
    metadata (and ``record.metadata['sweep_envelope']``) together with its
    ``sweep_envelope_hash``. It deliberately does **not** rewrite
    ``spec.sweep_envelope``: changing the spec would invalidate Gate A, and the
    envelope is a Gate B safety net, not a physics change.
    """
    cleaned_note = (note or "").strip()
    if not cleaned_note:
        raise GateError(
            "gate_b_note_required",
            "geometry_confirm requires a non-empty user_confirmation_note: confirm "
            "that the user explicitly approved the geometry, mesh and BC map before "
            "passing Gate B.",
            gate="B",
        )
    record = store.get_project(project_id)
    project_path = store.project_dir(project_id)
    require_gate_a(record)

    if record.geometry is None or not record.geometry_hash:
        raise GateError(
            "geometry_required",
            "Gate B requires a built or imported geometry with a geometry_hash. "
            "Call geometry_build or geometry_import first.",
            gate="B",
        )
    if record.mesh is None or not record.mesh_hash:
        raise GateError(
            "mesh_required",
            "Gate B requires a generated mesh with a mesh_hash. Call mesh_generate first.",
            gate="B",
        )
    msh_path = Path(record.mesh.msh_path) if record.mesh.msh_path is not None else None
    if msh_path is None or not msh_path.is_file():
        raise GateError(
            "mesh_required",
            "Gate B requires mesh/domain.msh on disk; call mesh_generate first.",
            gate="B",
            details={"msh_path": str(msh_path) if msh_path is not None else None},
        )
    # The approval binds the *bytes* on disk, not only the recorded hashes: a
    # file overwritten between mesh_generate and geometry_confirm cannot be
    # approved silently.  Gate B must always record a mesh digest, so when the
    # artifact (or an older mesh built before digests were recorded) has none it
    # is computed from the approved ``mesh/domain.msh`` right here - and a
    # missing domain.msh aborts the confirmation.
    geometry = record.geometry
    recorded_mesh_sha, cad_digests = _recorded_gate_b_digests(record, project_path)
    mesh_path = _artifact_path(msh_path, project_path)
    if not recorded_mesh_sha and mesh_path is not None and Path(mesh_path).is_file():
        recorded_mesh_sha = sha256_file(Path(mesh_path))
    if not cad_digests:
        cad_digests = _compute_cad_digests(geometry, project_path)
    if not recorded_mesh_sha and not cad_digests:
        raise GateError(
            "gate_b_required",
            "Gate B requires recorded mesh/CAD file SHA-256 digests, but neither "
            "mesh/domain.msh nor a CAD file (geometry/model.step, geometry/model.sc "
            "or geometry/native_spec.json) could be hashed.",
            gate="B",
        )
    if not recorded_mesh_sha:
        raise GateError(
            "gate_b_required",
            "Gate B cannot record a mesh digest: mesh/domain.msh is missing at "
            f"{mesh_path}. Re-run mesh_generate.",
            gate="B",
            details={"msh_path": str(mesh_path)},
        )
    cad_paths = _geometry_cad_paths(geometry, project_path)
    for key, expected in cad_digests.items():
        if expected:
            _verify_on_disk_file(
                label=f"CAD file {key}",
                path=cad_paths.get(key),
                expected=str(expected),
            )

    envelope = coerce_sweep_envelope(sweep_envelope) if sweep_envelope is not None else None

    accepted = await try_elicit_confirmation(
        ctx,
        "Approve the geometry, mesh and colour-coded boundary/interface map?",
    )
    if accepted is False:
        raise GateError(
            "gate_b_declined",
            "the user declined the Gate B confirmation request; nothing was approved",
            gate="B",
        )

    metadata: dict[str, Any] = {
        "msh_path": str(msh_path),
        "mesh_file_sha256": recorded_mesh_sha,
        "cad_file_sha256": {
            str(key): str(value) for key, value in cad_digests.items() if value
        },
    }
    if envelope is not None:
        envelope_hash = hash_canonical(envelope)
        metadata["sweep_envelope_hash"] = envelope_hash
        metadata["sweep_envelope"] = envelope.model_dump(mode="json")
        record.metadata = {
            **(record.metadata or {}),
            "sweep_envelope": envelope.model_dump(mode="json"),
            "sweep_envelope_hash": envelope_hash,
        }

    approval = GateApproval(
        gate="B",
        approved=True,
        note=cleaned_note,
        approved_at=utcnow(),
        spec_hash=_live_spec_hash(record),
        weak_form_hash=record.weak_form_hash,
        geometry_hash=record.geometry_hash,
        mesh_hash=record.mesh_hash,
        accepted_reductions=list(record.spec.accepted_reductions),
        user=user,
        metadata=metadata,
    )
    record.gate_b_approved = True
    record.gate_b_approval = approval
    record.stage = WorkflowStage.READY_TO_SOLVE
    return store.save_project(record, expected_revision=record.revision)
