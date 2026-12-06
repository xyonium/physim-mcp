"""Validation and persistence for ``weak_form_override`` modules.

A user override is plain Python that must define::

    def build_forms(ctx: FormContext) -> FormBundle:

Gate A runs four checks before the source is allowed to replace the generated
``symbolic/weak_form.py``:

1. **Syntax** – ``ast.parse`` rejects malformed Python.
2. **Imports** – dangerous modules (``subprocess``, ``shutil``, ``socket``,
   ``ctypes``, ...) and star imports are rejected; the permitted surface is
   ``ufl``, ``dolfinx``, ``numpy``, ``math`` and ``physim_mcp.solver.protocol``.
3. **Signature** – a top-level, synchronous ``build_forms(ctx)`` must exist.
4. **Dry run** – the module is executed against a minimal synthetic
   :class:`~physim_mcp.solver.protocol.FormContext` and ``build_forms`` is
   invoked, catching missing field keys and UFL shape/domain mismatch errors
   before a solve is ever launched.

Check 4 executes user Python, so it is the *trust boundary* of spec §3: the MCP
``weak_form_override`` tool runs checks 1-3 only (``run_dry_run=False``), and
check 4 runs inside ``confirm_gate_a`` - after the user approved the equations,
and before Gate A is locked.  A form that does not compile therefore rejects the
confirmation instead of running later against a real mesh.

Structural problems (syntax / missing entry point) raise :class:`ValueError`;
content problems are reported as :class:`~physim_mcp.schemas.spec.ValidationIssue`
values so the MCP layer can surface them at Gate A.  A source with any error
issue is never written to disk.
"""

from __future__ import annotations

import ast
import hashlib
import os
import tempfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from physim_mcp.schemas.spec import ProjectSpec, ValidationIssue
from physim_mcp.solver.protocol import FormBundle, FormContext

__all__ = ["validate_and_save_override", "validate_override_source"]

#: Modules an override must never import (directly or as a submodule).
DENIED_IMPORTS: frozenset[str] = frozenset(
    {
        "builtins",
        "code",
        "codeop",
        "ctypes",
        "gc",
        "http",
        "importlib",
        "multiprocessing",
        "os",
        "pathlib",
        "pickle",
        "pty",
        "requests",
        "runpy",
        "shutil",
        "site",
        "socket",
        "subprocess",
        "sys",
        "tempfile",
        "urllib",
    }
)

#: Builtins that would let an override escape the declarative UFL surface.
DENIED_CALLS: frozenset[str] = frozenset(
    {"__import__", "breakpoint", "compile", "eval", "exec", "input", "open"}
)

_DEFAULT_FIELD_NAMES: tuple[str, ...] = ("c_A", "theta", "T")

_ENTRY_POINT = "build_forms"

#: Issue codes surfaced at Gate A.
_CODE_SIGNATURE = "override_signature"
_CODE_IMPORT = "override_import"
_CODE_CALL = "override_call"
_CODE_ATTRIBUTE = "override_attribute"
_CODE_DRY_RUN = "override_dry_run"
_CODE_BUNDLE = "override_bundle"
_CODE_FORM_COMPILE = "override_form_compile_error"
_CODE_UNVERIFIED = "override_custom_unverified"


def _issue(
    severity: str,
    code: str,
    message: str,
    *,
    path: str | None = None,
    suggestion: str | None = None,
) -> ValidationIssue:
    return ValidationIssue(
        severity=severity,  # type: ignore[arg-type]
        code=code,
        message=message,
        path=path,
        suggestion=suggestion,
    )


def _module_denied(module: str | None) -> str | None:
    if not module:
        return None
    root = module.split(".", 1)[0]
    if root in DENIED_IMPORTS:
        return root
    return None


def _check_imports(tree: ast.AST) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                denied = _module_denied(alias.name)
                if denied is not None:
                    issues.append(
                        _issue(
                            "error",
                            _CODE_IMPORT,
                            f"importing {alias.name!r} is not allowed in a weak_form_override "
                            f"(denied module {denied!r})",
                            path=f"line {node.lineno}",
                            suggestion="Use only ufl/dolfinx/numpy/math and "
                            "physim_mcp.solver.protocol.",
                        )
                    )
        elif isinstance(node, ast.ImportFrom):
            if node.level:
                issues.append(
                    _issue(
                        "error",
                        _CODE_IMPORT,
                        "relative imports are not allowed in a weak_form_override",
                        path=f"line {node.lineno}",
                    )
                )
                continue
            for alias in node.names:
                if alias.name == "*":
                    issues.append(
                        _issue(
                            "error",
                            _CODE_IMPORT,
                            f"star import from {node.module!r} is not allowed in a "
                            "weak_form_override",
                            path=f"line {node.lineno}",
                        )
                    )
            denied = _module_denied(node.module)
            if denied is not None:
                issues.append(
                    _issue(
                        "error",
                        _CODE_IMPORT,
                        f"importing from {node.module!r} is not allowed in a weak_form_override "
                        f"(denied module {denied!r})",
                        path=f"line {node.lineno}",
                    )
                )
    return issues


def _check_calls(tree: ast.AST) -> list[ValidationIssue]:
    issues: list[ValidationIssue] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            function = node.func
            if isinstance(function, ast.Name) and function.id in DENIED_CALLS:
                issues.append(
                    _issue(
                        "error",
                        _CODE_CALL,
                        f"calling {function.id!r} is not allowed in a weak_form_override",
                        path=f"line {node.lineno}",
                    )
                )
        if isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            issues.append(
                _issue(
                    "error",
                    _CODE_ATTRIBUTE,
                    f"accessing private attribute {node.attr!r} is not allowed in a "
                    "weak_form_override",
                    path=f"line {node.lineno}",
                )
            )
    return issues


def _check_return_structure(tree: ast.Module, function: ast.FunctionDef) -> list[ValidationIssue]:
    """Static (no-execution) check that the entry point actually returns a bundle.

    The real structural proof is the synthetic dry run, but that must not run
    inside the MCP server before Gate A.  A function with no ``return``
    statement can never satisfy ``FormBundle``, so reject it statically and let
    the post-approval dry run catch the rest.
    """
    returns = [node for node in ast.walk(function) if isinstance(node, ast.Return)]
    if not returns:
        return [
            _issue(
                "error",
                _CODE_SIGNATURE,
                "weak_form_override's build_forms(ctx) never returns a FormBundle",
                path=f"line {function.lineno}",
                suggestion="End build_forms with 'return FormBundle(...)'.",
            )
        ]
    return []


def _find_entry_point(tree: ast.Module) -> ast.FunctionDef:
    functions = [
        node
        for node in tree.body
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and node.name == _ENTRY_POINT
    ]
    if not functions:
        raise ValueError(
            "weak_form_override must define a top-level function "
            f"'{_ENTRY_POINT}(ctx)' returning a FormBundle"
        )
    if len(functions) > 1:
        raise ValueError(f"weak_form_override defines '{_ENTRY_POINT}' more than once")
    function = functions[0]
    if isinstance(function, ast.AsyncFunctionDef):
        raise ValueError(f"'{_ENTRY_POINT}' must be a synchronous function, not async def")
    arguments = function.args
    if (
        len(arguments.args) != 1
        or arguments.vararg is not None
        or arguments.kwarg is not None
        or arguments.kwonlyargs
        or arguments.posonlyargs
    ):
        raise ValueError(
            f"'{_ENTRY_POINT}' must accept exactly one positional argument 'ctx', e.g. "
            f"def {_ENTRY_POINT}(ctx): ..."
        )
    return function


class _LazyConstants(dict[str, Any]):
    """Permissive parameter map used only for spec-less dry runs."""

    def __init__(self, mesh: Any) -> None:
        super().__init__()
        self._mesh = mesh

    def __missing__(self, key: str) -> Any:
        import numpy as np
        from dolfinx import fem

        value = fem.Constant(self._mesh, np.float64(1.0))
        self[key] = value
        return value


class _LazyMeasures(dict[str, Any]):
    """Permissive interface-measure map used only for spec-less dry runs."""

    def __init__(self, mesh: Any, kind: str) -> None:
        super().__init__()
        self._mesh = mesh
        self._kind = kind

    def __missing__(self, key: str) -> Any:
        import ufl

        measure = ufl.Measure(self._kind, domain=self._mesh)
        self[key] = measure
        return measure


def _synthetic_context(spec: ProjectSpec | None) -> FormContext:
    """Build a tiny but real FormContext for the Gate-A dry run."""
    import numpy as np
    import ufl
    from dolfinx import fem, mesh as dmesh
    from mpi4py import MPI

    dimension = spec.dimension if spec is not None else 2
    if dimension == 1:
        mesh = dmesh.create_interval(MPI.COMM_WORLD, 2, np.asarray([0.0, 1.0]))
    elif dimension == 2:
        mesh = dmesh.create_unit_square(MPI.COMM_WORLD, 1, 1)
    else:
        mesh = dmesh.create_unit_cube(MPI.COMM_WORLD, 1, 1, 1)

    if spec is None:
        field_names = list(_DEFAULT_FIELD_NAMES)
        parameter_values: dict[str, float] = {}
        coordinate_system = "cartesian"
        surface_names = ["theta"]
        params: Mapping[str, Any] = _LazyConstants(mesh)
        interface_measures: Mapping[str, Any] = _LazyMeasures(mesh, "dS")
        surface_measures: Mapping[str, Any] = _LazyMeasures(mesh, "dx")
        cell_tag_ids = {}
        facet_tag_ids = {}
        submeshes: dict[str, Any] = {}
    else:
        field_names = [field.name for field in spec.bulk_fields]
        surface_names = [field.name for field in spec.surface_fields]
        if spec.thermal.enabled:
            field_names.append("T")
        field_names.extend(surface_names)
        # The Gate-A dry run must see exactly the constants the solver builds:
        # canonical SI values (``1 mm^2/s`` -> ``1e-6 m^2/s``), every
        # ``SurfaceFieldSpec.gamma_max`` (which may not be duplicated in
        # ``spec.parameters``) and the live ``T_operating`` scalar.
        from physim_mcp.symbolic.pint_checker import collect_si_parameters

        si_values = collect_si_parameters(spec)
        constant_names = {parameter.name for parameter in spec.parameters}
        constant_names.update(
            field.gamma_max.name
            for field in spec.surface_fields
            if field.gamma_max is not None
        )
        constant_names.add("T_operating")
        parameter_values = {
            name: float(si_values[name])
            for name in sorted(constant_names)
            if name in si_values
        }
        # ``t``/``time`` are implicit model symbols; surface forms resolve them
        # through ctx.params (and per-submesh copies).
        parameter_values.setdefault("t", 0.0)
        coordinate_system = spec.coordinate_system or "cartesian"
        params = {
            name: fem.Constant(mesh, np.float64(value))
            for name, value in parameter_values.items()
        }
        interface_measures = {
            interface.name: ufl.Measure("dS", domain=mesh) for interface in spec.interfaces
        }
        surface_measures = {
            **{interface.name: ufl.Measure("dx", domain=mesh) for interface in spec.interfaces},
            **{boundary.name: ufl.Measure("dx", domain=mesh) for boundary in spec.boundaries},
        }
        # Gate A runs before meshing, so declared physical tags may not exist
        # yet.  Assign deterministic placeholder tags for the dry run; the real
        # FormContext is built from MeshArtifact after Gate B.
        cell_tag_ids: dict[str, int] = {}
        next_cell_tag = 1
        for subdomain in spec.subdomains:
            tag = (
                int(subdomain.physical_tag)
                if subdomain.physical_tag is not None
                else next_cell_tag
            )
            cell_tag_ids[subdomain.name] = tag
            next_cell_tag = max(next_cell_tag, tag) + 1
        facet_tag_ids: dict[str, int] = {}
        next_facet_tag = 1
        for item in (*spec.boundaries, *spec.interfaces):
            tag = int(item.physical_tag) if item.physical_tag is not None else next_facet_tag
            facet_tag_ids[item.name] = tag
            next_facet_tag = max(next_facet_tag, tag) + 1
        submeshes = {
            item.name: mesh for item in (*spec.boundaries, *spec.interfaces)
        }

    # A real (if synthetic) MeshTags pair so overrides that build Dirichlet
    # boundary conditions can exercise the same code path as the solver.  Every
    # declared tag is assigned to at least one entity when the mesh is large
    # enough; the actual geometry binding happens after Gate B.
    tdim = mesh.topology.dim
    cell_count = mesh.topology.index_map(tdim).size_local
    cell_values = sorted(set(cell_tag_ids.values())) or [1]
    cell_tags = dmesh.meshtags(
        mesh,
        tdim,
        np.arange(cell_count, dtype=np.int32),
        np.asarray(
            [cell_values[index % len(cell_values)] for index in range(cell_count)],
            dtype=np.int32,
        ),
    )
    mesh.topology.create_entities(tdim - 1)
    mesh.topology.create_connectivity(tdim - 1, tdim)
    facet_count = mesh.topology.index_map(tdim - 1).size_local
    facet_values = sorted(set(facet_tag_ids.values())) or [1]
    facet_tags = dmesh.meshtags(
        mesh,
        tdim - 1,
        np.arange(facet_count, dtype=np.int32),
        np.asarray(
            [facet_values[index % len(facet_values)] for index in range(facet_count)],
            dtype=np.int32,
        ),
    )

    # Put surface species on codim-1 facet submeshes (with their entity maps)
    # exactly as Task 7 will, so the dry run exercises genuine mixed-domain
    # compilation rather than a parent-mesh approximation.
    surface_regions: dict[str, tuple[Any, Any]] = {}
    surface_region_by_name: dict[str, str] = {}
    if spec is not None and dimension >= 2:
        for surface_field in spec.surface_fields:
            region = surface_field.interface
            surface_region_by_name[surface_field.name] = region
            if region in surface_regions:
                continue
            tag = facet_tag_ids.get(region)
            if tag is None:
                continue
            region_facets = facet_tags.indices[facet_tags.values == tag]
            if region_facets.size == 0:
                region_facets = np.arange(facet_count, dtype=np.int32)
            submesh, entity_map = dmesh.create_submesh(
                mesh, tdim - 1, region_facets
            )[:2]
            surface_regions[region] = (submesh, entity_map)

    spaces: dict[str, Any] = {}
    functions: dict[str, Any] = {}
    prev_functions: dict[str, Any] = {}
    test_functions: dict[str, Any] = {}
    for name in field_names:
        region = surface_region_by_name.get(name)
        source_mesh = surface_regions[region][0] if region in surface_regions else mesh
        space = fem.functionspace(source_mesh, ("Lagrange", 1))
        spaces[name] = space
        functions[name] = fem.Function(space)
        prev_functions[name] = fem.Function(space)
        test_functions[name] = ufl.TestFunction(space)

    point_scalar_values = {
        name: fem.Constant(mesh, np.float64(0.0)) for name in surface_names
    }

    submeshes = dict(submeshes)
    for region, (submesh, _entity_map) in surface_regions.items():
        submeshes[region] = submesh
    if spec is None:
        dx_surface_measures: Mapping[str, Any] = surface_measures
    else:
        dx_surface_measures = {
            name: ufl.Measure("dx", domain=mesh) for name in surface_measures
        }
        for region, (submesh, _entity_map) in surface_regions.items():
            dx_surface_measures[region] = ufl.Measure("dx", domain=submesh)

    return FormContext(
        mesh=mesh,
        submeshes=submeshes,
        entity_maps=[entity_map for _submesh, entity_map in surface_regions.values()],
        cell_tags=cell_tags,
        facet_tags=facet_tags,
        dx_parent=ufl.Measure("dx", domain=mesh, subdomain_data=cell_tags),
        ds_parent=ufl.Measure("ds", domain=mesh, subdomain_data=facet_tags),
        dS_interfaces=(
            interface_measures
            if spec is None
            else {
                name: ufl.Measure("dS", domain=mesh, subdomain_data=facet_tags)
                for name in interface_measures
            }
        ),
        dx_surfaces=dx_surface_measures,  # type: ignore[arg-type]
        spaces=spaces,
        functions=functions,
        prev_functions=prev_functions,
        test_functions=test_functions,
        params=params,  # type: ignore[arg-type]
        dt=fem.Constant(mesh, np.float64(0.1)),
        coordinate_system=coordinate_system,
        area_scale=1.0,
        is_steady=False,
        point_scalar_values=point_scalar_values,
        cell_tag_ids=cell_tag_ids,
        facet_tag_ids=facet_tag_ids,
    )


def _form_validation_issues(
    bundle: FormBundle,
    context: FormContext,
    target_path: Path,
) -> list[ValidationIssue]:
    """Compile every returned UFL form against the synthetic context.

    Construction alone only proves that Python/UFL accepted the objects; the
    form compiler is what rejects bare expressions, wrong integration meshes and
    shape mismatches.  Failures are reported as Gate-A issues instead of
    surfacing at solve time.
    """
    import dolfinx.fem
    import ufl

    issues: list[ValidationIssue] = []
    entity_maps = list(bundle.entity_maps) or list(context.entity_maps)
    path = str(target_path)

    def compile_term(term: Any, label: str) -> None:
        if not isinstance(term, ufl.Form):
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"{label} is {type(term).__name__}, not an integrated ufl.Form; "
                    "multiply the integrand by a measure (e.g. ctx.dx_parent)",
                    path=path,
                    suggestion="Wrap every residual term with its integration measure.",
                )
            )
            return
        try:
            dolfinx.fem.form(term, entity_maps=entity_maps)
        except Exception as error:
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"{label} failed to compile: {type(error).__name__}: {error}",
                    path=path,
                    suggestion="Check element/measure compatibility and that every "
                    "coefficient/test function lives on the integration mesh.",
                )
            )

    if bundle.unknowns and not bundle.residual_blocks:
        issues.append(
            _issue(
                "error",
                _CODE_FORM_COMPILE,
                "FormBundle declares unknowns but no residual_blocks",
                path=path,
            )
        )
    for block in bundle.residual_blocks:
        if not block.terms:
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"ResidualBlock({block.unknown_name!r}) has no terms",
                    path=path,
                )
            )
            continue
        for index, term in enumerate(block.terms):
            compile_term(term, f"residual_blocks[{block.unknown_name!r}].terms[{index}]")

    for name, term in (bundle.conservation_terms or {}).items():
        compile_term(term, f"conservation_terms[{name!r}]")

    for name, descriptor in bundle.observables.items():
        label = f"observables[{name!r}]"
        if isinstance(descriptor, ufl.Form):
            compile_term(descriptor, label)
            continue
        if not isinstance(descriptor, Mapping):
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"{label} must be a ufl.Form or a descriptor mapping, got "
                    f"{type(descriptor).__name__}",
                    path=path,
                )
            )
            continue
        expression = descriptor.get("expr")
        measure = descriptor.get("measure")
        if expression is None:
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"{label} descriptor has no 'expr' integrand",
                    path=path,
                )
            )
            continue
        if not isinstance(expression, ufl.core.expr.Expr):
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"{label}['expr'] must be a UFL expression, got "
                    f"{type(expression).__name__}",
                    path=path,
                )
            )
            continue
        if measure is None:
            # Point observables are evaluated directly, not assembled.
            continue
        try:
            combined = expression * measure
        except Exception as error:
            issues.append(
                _issue(
                    "error",
                    _CODE_FORM_COMPILE,
                    f"{label} could not combine 'expr' with its measure: "
                    f"{type(error).__name__}: {error}",
                    path=path,
                )
            )
            continue
        compile_term(combined, label)
    return issues


def _dry_run(source: str, target_path: Path, spec: ProjectSpec | None) -> tuple[list[ValidationIssue], FormBundle | None]:
    issues: list[ValidationIssue] = []
    context = _synthetic_context(spec)
    namespace: dict[str, Any] = {
        "__name__": "physim_weak_form_override_dry_run",
        "__file__": str(target_path),
    }
    try:
        compiled = compile(source, str(target_path), "exec")
        exec(compiled, namespace)  # noqa: S102 - source is AST-vetted above
    except (Exception, SystemExit) as error:  # pragma: no cover - exercised through bad overrides
        issues.append(
            _issue(
                "error",
                _CODE_DRY_RUN,
                f"weak_form_override failed to import: {type(error).__name__}: {error}",
                path=str(target_path),
            )
        )
        return issues, None

    builder = namespace.get(_ENTRY_POINT)
    if not callable(builder):
        issues.append(
            _issue(
                "error",
                _CODE_SIGNATURE,
                f"weak_form_override does not define a callable '{_ENTRY_POINT}(ctx)'",
                path=str(target_path),
            )
        )
        return issues, None

    try:
        bundle = builder(context)
    except (Exception, SystemExit) as error:
        issues.append(
            _issue(
                "error",
                _CODE_DRY_RUN,
                f"build_forms(ctx) raised on a synthetic FormContext: "
                f"{type(error).__name__}: {error}",
                path=str(target_path),
                suggestion="Check that every ctx.functions/ctx.params key exists and that "
                "every UFL form is integrated on a matching mesh/measure.",
            )
        )
        return issues, None

    if not isinstance(bundle, FormBundle):
        issues.append(
            _issue(
                "error",
                _CODE_BUNDLE,
                f"build_forms(ctx) must return a FormBundle, got {type(bundle).__name__}",
                path=str(target_path),
            )
        )
        return issues, None
    issues.extend(_form_validation_issues(bundle, context, target_path))
    return issues, bundle


def _write_atomically(target_path: Path, source: str) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    handle = tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=target_path.parent,
        prefix=f".{target_path.name}.",
        suffix=".tmp",
        delete=False,
    )
    temporary = Path(handle.name)
    try:
        with handle:
            handle.write(source)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(temporary, target_path)
    finally:
        if temporary.exists():
            temporary.unlink()


def _static_override_issues(
    source: str, target_path: Path
) -> tuple[list[ValidationIssue], ast.Module, ast.FunctionDef]:
    """Syntax + import/call policy + entry-point signature (never executes)."""
    try:
        tree = ast.parse(source, filename=str(target_path))
    except SyntaxError as error:
        raise ValueError(
            f"weak_form_override has invalid Python syntax at line {error.lineno}: {error.msg}"
        ) from error
    function = _find_entry_point(tree)
    issues = _check_imports(tree)
    issues.extend(_check_calls(tree))
    issues.extend(_check_return_structure(tree, function))
    return issues, tree, function


def validate_override_source(
    source: str,
    target_path: Path,
    *,
    spec: ProjectSpec | None = None,
) -> tuple[list[ValidationIssue], FormBundle | None]:
    """Static validation plus the synthetic-mesh dry run, *without writing*.

    Gate A calls this after the user approves the equations: executing the
    candidate override (and compiling its UFL forms) is exactly the point where
    Python code is allowed to run, so a form that does not compile is rejected
    before Gate A is locked.  The MCP ``weak_form_override`` tool must *not*
    call this - it runs the static checks only.
    """
    issues, _tree, _function = _static_override_issues(source, target_path)
    if any(issue.severity == "error" for issue in issues):
        return issues, None
    dry_run_issues, bundle = _dry_run(source, target_path, spec)
    issues.extend(dry_run_issues)
    return issues, bundle


def validate_and_save_override(
    source: str,
    target_path: Path,
    *,
    spec: ProjectSpec | None = None,
    run_dry_run: bool = True,
) -> tuple[str, list[ValidationIssue]]:
    """Validate ``source`` and, when clean, atomically write it to ``target_path``.

    Returns ``(sha256_of_source, issues)``.  ``spec`` is optional but strongly
    recommended: it makes the synthetic dry-run context use the real field and
    parameter names so missing keys are caught at Gate A.
    """
    if not isinstance(source, str):
        raise TypeError(f"weak_form_override source must be str, got {type(source).__name__}")
    target_path = Path(target_path)

    issues, _tree, _function = _static_override_issues(source, target_path)

    # ``run_dry_run=False`` is the pre-Gate-A submission path: the MCP server
    # must never execute user Python before the user approved the equations
    # (spec §3).  Gate A itself runs the dry run after approval.
    bundle: FormBundle | None = None
    if run_dry_run and not any(issue.severity == "error" for issue in issues):
        dry_run_issues, bundle = _dry_run(source, target_path, spec)
        issues.extend(dry_run_issues)

    if bundle is not None and not bundle.custom_unverified:
        issues.append(
            _issue(
                "warning",
                _CODE_UNVERIFIED,
                "weak_form_override returned custom_unverified=False; custom forms bypass "
                "automatic conservation checks and should be marked unverified",
                path=str(target_path),
            )
        )

    digest = hashlib.sha256(source.encode("utf-8")).hexdigest()
    if any(issue.severity == "error" for issue in issues):
        return digest, issues

    _write_atomically(target_path, source)
    return digest, issues
