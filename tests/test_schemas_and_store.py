"""Tests for the canonical Expr IR, shared artifact schemas, and CAS WorkspaceStore.

This module is intentionally heavy-import free: importing every module under test
must never pull in DOLFINx, FastMCP, the low-level ``mcp`` SDK, SolidCraft, or
FastAPI (see the last two tests in this file).
"""

from __future__ import annotations

import ast
import json
import math
import os
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from physim_mcp.schemas.expr import (
    ALLOWED_FUNCTIONS,
    AddExpr,
    CallExpr,
    ConstExpr,
    Expr,
    ExprAdapter,
    MulExpr,
    PowExpr,
    SymbolExpr,
    TraceExpr,
    add,
    call,
    coerce_expr,
    collect_symbols,
    collect_traces,
    const,
    expr_to_canonical_json,
    expr_to_infix,
    hash_canonical,
    mul,
    parse_expr,
    power,
    symbol,
    trace,
    walk_expr,
)
from physim_mcp.schemas.spec import (
    BCSpec,
    BoundarySpec,
    BulkFieldSpec,
    CharacteristicScales,
    InterfaceSideSpec,
    ObservableSpec,
    OperatingPointSpec,
    ParameterDecl,
    ProjectSpec,
    RateLawSpec,
    SubdomainSpec,
    SurfaceFieldSpec,
    SweepEnvelopeSpec,
    ThermalSpec,
    ValidationIssue,
)
from physim_mcp.schemas.artifacts import (
    GateApproval,
    GeometryArtifact,
    MeshArtifact,
    PhysicsReduction,
    ProgressEvent,
    ProjectRecord,
    RunManifest,
    RunPlan,
    RunStatus,
    SimulationResult,
    SymbolicArtifact,
    VizBundle,
    VizField,
    VizMesh,
    VizTable,
    WorkflowStage,
)
from physim_mcp.store.workspace import (
    ConflictError,
    ProjectNotFoundError,
    WorkspaceStore,
    read_json,
    write_json_atomic,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
SRC_ROOT = REPO_ROOT / "src"
SCHEMA_FILES = (
    SRC_ROOT / "physim_mcp" / "schemas" / "expr.py",
    SRC_ROOT / "physim_mcp" / "schemas" / "spec.py",
    SRC_ROOT / "physim_mcp" / "schemas" / "artifacts.py",
    SRC_ROOT / "physim_mcp" / "store" / "workspace.py",
)
BANNED_MODULES = ("dolfinx", "fastmcp", "mcp", "solidcraft", "fastapi")

BRIEF_EXPR = "k_ads * trace(c_A, '+') * (1 - theta) * exp(-Ea / (R_gas * T))"


# ---------------------------------------------------------------------------
# Brief-provided tests (kept verbatim in behaviour)
# ---------------------------------------------------------------------------


def test_expr_parser_whitelist_and_trace_canonical_hash():
    e1 = parse_expr("k_ads * trace(c_A, '+') * (1 - theta) * exp(-Ea / (R_gas * T))")
    e2 = parse_expr("exp(-Ea / (R_gas * T)) * (1 - theta) * k_ads * trace(c_A, '+')")
    assert hash_canonical(e1) == hash_canonical(e2)
    with pytest.raises(ValueError, match="disallowed"):
        parse_expr("__import__('os').system('echo hi')")
    with pytest.raises(ValueError, match="disallowed"):
        parse_expr("eval('1+1')")


def test_cas_conflict_and_atomic_write(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("sensor-1", domain="sensor_rd", dimension=2, coordinate_system="planar")
    assert rec.revision == 1
    assert rec.stage == WorkflowStage.DRAFT

    rec_a = store.get_project(rec.project_id)
    rec_b = store.get_project(rec.project_id)
    rec_a.stage = WorkflowStage.SPEC_READY
    saved_a = store.save_project(rec_a, expected_revision=1)
    assert saved_a.revision == 2

    rec_b.stage = WorkflowStage.EQUATION_REVIEW
    with pytest.raises(ConflictError):
        store.save_project(rec_b, expected_revision=1)


def test_spec_update_invalidates_downstream_confirmations(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("sensor-2", domain="sensor_rd", dimension=1, coordinate_system="planar")
    rec.stage = WorkflowStage.READY_TO_SOLVE
    rec.gate_a_approved = True
    rec.gate_b_approved = True
    rec = store.save_project(rec, expected_revision=rec.revision)

    updated = store.update_spec(rec.project_id, {"default_zero_flux": True})
    assert updated.stage == WorkflowStage.DRAFT
    assert not updated.gate_a_approved
    assert not updated.gate_b_approved


# ---------------------------------------------------------------------------
# Expression IR: parsing, canonicalization, traversal, serialization
# ---------------------------------------------------------------------------


def test_expr_parser_builds_expected_node_kinds():
    expr = parse_expr(BRIEF_EXPR)
    assert isinstance(expr, MulExpr)
    kinds = {node.kind for node in walk_expr(expr)}
    assert {"const", "symbol", "trace", "call", "add", "pow", "mul"} <= kinds
    traces = collect_traces(expr)
    assert len(traces) == 1
    assert traces[0] == TraceExpr(field="c_A", side="+")
    assert collect_symbols(expr) == {"k_ads", "theta", "Ea", "R_gas", "T"}


def test_expr_canonical_json_and_hash_are_deterministic():
    e1 = parse_expr("b * a + c")
    e2 = parse_expr("c + a * b")
    e3 = parse_expr("(a * b) + c")
    assert expr_to_canonical_json(e1) == expr_to_canonical_json(e2) == expr_to_canonical_json(e3)
    assert hash_canonical(e1) == hash_canonical(e2) == hash_canonical(e3)
    digest = hash_canonical(e1)
    assert len(digest) == 64
    assert int(digest, 16) >= 0
    assert hash_canonical(e1) != hash_canonical(parse_expr("a * b + c + 1"))
    # Canonical JSON is compact, sorted, and exactly what hash_canonical digests.
    import hashlib

    expected = hashlib.sha256(expr_to_canonical_json(e1).encode("utf-8")).hexdigest()
    assert digest == expected


def test_expr_canonicalizes_nested_commutative_operators():
    flattened = parse_expr("a + (b + (c + d))")
    assert isinstance(flattened, AddExpr)
    assert len(flattened.args) == 4
    assert [arg.name for arg in flattened.args] == ["a", "b", "c", "d"]

    product = parse_expr("d * (c * (b * a))")
    assert isinstance(product, MulExpr)
    assert len(product.args) == 4
    assert [arg.name for arg in product.args] == ["a", "b", "c", "d"]

    # Direct construction goes through the same canonicalization validators.
    direct = AddExpr(args=[SymbolExpr(name="b"), SymbolExpr(name="a")])
    assert [arg.name for arg in direct.args] == ["a", "b"]


def test_expr_subtraction_division_and_unary_are_canonical():
    a = SymbolExpr(name="a")
    b = SymbolExpr(name="b")

    assert hash_canonical(a - b) == hash_canonical(parse_expr("a - b"))
    assert hash_canonical(a - b) == hash_canonical(a + (-b))
    assert hash_canonical(1 - a) == hash_canonical(parse_expr("1 - a"))
    assert hash_canonical(a / b) == hash_canonical(parse_expr("a / b"))
    assert hash_canonical(a / b) == hash_canonical(a * parse_expr("b ** -1"))
    assert hash_canonical(-a) == hash_canonical(parse_expr("-a"))

    sub = parse_expr("a - b")
    assert isinstance(sub, AddExpr)
    assert any(isinstance(arg, MulExpr) and arg.args[0] == ConstExpr(value=-1.0) for arg in sub.args)

    div = parse_expr("a / b")
    assert isinstance(div, MulExpr)
    assert any(isinstance(arg, PowExpr) and arg.exponent == ConstExpr(value=-1.0) for arg in div.args)


def test_expr_builders_and_operator_overloads():
    assert const(2) == ConstExpr(value=2.0)
    assert symbol("x") == SymbolExpr(name="x")
    assert trace("c_A", "-") == TraceExpr(field="c_A", side="-")
    assert add(SymbolExpr(name="x")) == SymbolExpr(name="x")
    assert add() == ConstExpr(value=0.0)
    assert mul() == ConstExpr(value=1.0)
    assert mul(SymbolExpr(name="x")) == SymbolExpr(name="x")
    assert power(symbol("x"), 2) == PowExpr(base=SymbolExpr(name="x"), exponent=ConstExpr(value=2.0))
    assert call("exp", symbol("x")) == CallExpr(func="exp", args=[SymbolExpr(name="x")], kind="call")

    x = symbol("x")
    assert hash_canonical(2 * x) == hash_canonical(x * 2)
    assert hash_canonical((x + 1) ** 2) == hash_canonical(parse_expr("(x + 1) ** 2"))
    assert hash_canonical(1 / x) == hash_canonical(parse_expr("1 / x"))
    assert hash_canonical(+x) == hash_canonical(x)


def test_expr_infix_serialization_and_roundtrip():
    assert expr_to_infix(parse_expr("a + b * c")) == "a + b * c"
    assert expr_to_infix(parse_expr("(a + b) * c")) == "c * (a + b)"
    assert expr_to_infix(parse_expr("1 - theta")) == "1 - theta"
    assert expr_to_infix(parse_expr("-x")) == "-x"
    assert expr_to_infix(parse_expr("a / b")) == "a * b ** -1"
    assert expr_to_infix(parse_expr("-Ea / (R_gas * T)")) == "-Ea * (R_gas * T) ** -1"
    assert expr_to_infix(parse_expr("trace(c_A, '+')")) == "trace(c_A, '+')"
    assert expr_to_infix(parse_expr("min(a, b)")) == "min(a, b)"
    assert expr_to_infix(parse_expr("(-2) ** 2")) == "(-2) ** 2"
    assert expr_to_infix(parse_expr("(a ** 2) ** 3")) == "(a ** 2) ** 3"
    assert expr_to_infix(parse_expr("a ** (b ** c)")) == "a ** (b ** c)"

    for source in (
        BRIEF_EXPR,
        "a + b * c",
        "(a + b) * c",
        "1 - theta",
        "min(a, b) + max(c, 2)",
        "a ** 2 / b",
        "sqrt(D_A) + sin(theta)",
        "-Ea / (R_gas * T)",
        "(-2) ** 2",
        "(a ** 2) ** 3",
        "a ** (b ** c)",
        "2 ** -1",
    ):
        original = parse_expr(source)
        assert hash_canonical(parse_expr(expr_to_infix(original))) == hash_canonical(original), source


def test_expr_whitelisted_functions_parse():
    assert ALLOWED_FUNCTIONS == {
        "exp",
        "log",
        "sqrt",
        "sin",
        "cos",
        "tan",
        "sinh",
        "cosh",
        "tanh",
        "abs",
        "min",
        "max",
    }
    for func in sorted(ALLOWED_FUNCTIONS):
        arguments = "x, y" if func in {"min", "max"} else "x"
        expr = parse_expr(f"{func}({arguments})")
        assert isinstance(expr, CallExpr)
        assert expr.func == func
    assert parse_expr("min(a, b, 3)").args[-1] == ConstExpr(value=3.0)
    assert parse_expr("trace('c_A', '+')").field == "c_A"
    assert parse_expr("abs(-1)") == CallExpr(func="abs", args=[ConstExpr(value=-1.0), ], kind="call")


@pytest.mark.parametrize(
    "source",
    [
        "x.y",
        "x[0]",
        "[1, 2]",
        "(1, 2)",
        "{'a': 1}",
        "lambda x: x",
        "x if y else z",
        "x > 1",
        "x and y",
        "not x",
        "x | y",
        "x @ y",
        "x // y",
        "x % y",
        "x << 1",
        "exp(x=1)",
        "exp(*args)",
        "exp()",
        "exp(a, b)",
        "abs(a, b)",
        "min()",
        "min(x)",
        "max(x)",
        "trace(c_A)",
        "trace(c_A, 'x')",
        "trace(c_A + 1, '+')",
        "trace(**kwargs)",
        "'hello'",
        "True",
        "None",
        "f'{x}'",
        "[i for i in y]",
        "await x",
        "x := 1",
        "print(x)",
        "a.__class__",
        "__import__",
        "open('x')",
        "x.real",
    ],
)
def test_parse_expr_rejects_disallowed_constructs(source):
    with pytest.raises(ValueError, match="disallowed"):
        parse_expr(source)


@pytest.mark.parametrize("source", ["", "   ", "1 +", "(a", "a b"])
def test_parse_expr_rejects_invalid_syntax(source):
    with pytest.raises(ValueError):
        parse_expr(source)


def test_parse_expr_rejects_overlong_and_deep_expressions():
    with pytest.raises(ValueError):
        parse_expr("a" + " + a" * 5000)
    with pytest.raises(ValueError):
        parse_expr("-" * 200 + "x")
    with pytest.raises(ValueError):
        parse_expr("9" * 400)  # int literal too large for a float
    with pytest.raises(ValueError):
        parse_expr("1e400")  # non-finite float literal
    with pytest.raises(TypeError):
        parse_expr(123)  # type: ignore[arg-type]


def test_call_expr_enforces_allowlist_and_arity_on_typed_input():
    x = SymbolExpr(name="x")
    y = SymbolExpr(name="y")

    # Direct constructors cannot smuggle in an arbitrary function.
    with pytest.raises(ValidationError):
        CallExpr(func="eval", args=[x])
    with pytest.raises(ValidationError):
        CallExpr(func="__import__", args=[x])
    # Arity is part of the node contract, not just the parser contract.
    with pytest.raises(ValidationError):
        CallExpr(func="exp", args=[])
    with pytest.raises(ValidationError):
        CallExpr(func="exp", args=[x, y])
    with pytest.raises(ValidationError):
        CallExpr(func="min", args=[x])
    assert CallExpr(func="exp", args=[x]).func == "exp"
    assert len(CallExpr(func="min", args=[x, y]).args) == 2

    # Builders go through the same model validation.
    assert call("sqrt", x) == CallExpr(func="sqrt", args=[x])
    with pytest.raises(ValidationError):
        call("eval", x)
    with pytest.raises(ValidationError):
        call("sin", x, y)

    # Raw mappings are validated by the discriminated union (no parser bypass).
    eval_payload = {"kind": "call", "func": "eval", "args": [{"kind": "symbol", "name": "x"}]}
    with pytest.raises(ValidationError):
        ExprAdapter.validate_python(eval_payload)
    with pytest.raises(ValidationError):
        coerce_expr(eval_payload)
    with pytest.raises(ValidationError):
        ExprAdapter.validate_python({"kind": "call", "func": "exp", "args": []})
    with pytest.raises(ValidationError):
        ExprAdapter.validate_python(
            {"kind": "call", "func": "max", "args": [{"kind": "symbol", "name": "x"}]}
        )
    valid_payload = {
        "kind": "call",
        "func": "min",
        "args": [{"kind": "symbol", "name": "x"}, {"kind": "const", "value": 2}],
    }
    assert coerce_expr(valid_payload) == parse_expr("min(x, 2)")

    # ...including through ProjectSpec construction and JSON payloads.
    def spec_payload(expr_payload: dict) -> dict:
        return {
            "dimension": 2,
            "bulk_fields": [{"name": "c_A", "diffusivity": expr_payload}],
        }

    with pytest.raises(ValidationError):
        ProjectSpec.model_validate(spec_payload(eval_payload))
    with pytest.raises(ValidationError):
        ProjectSpec.model_validate_json(json.dumps(spec_payload(eval_payload)))
    with pytest.raises(ValidationError):
        ProjectSpec.model_validate(
            spec_payload({"kind": "call", "func": "log", "args": []})
        )
    accepted = ProjectSpec.model_validate(spec_payload(valid_payload))
    assert accepted.bulk_fields[0].diffusivity == parse_expr("min(x, 2)")


def test_expr_union_is_discriminated_by_kind():
    with pytest.raises(ValidationError) as invalid_tag:
        ExprAdapter.validate_python({"kind": "bogus", "args": []})
    error_types = {error["type"] for error in invalid_tag.value.errors()}
    assert "union_tag_invalid" in error_types

    with pytest.raises(ValidationError) as missing_tag:
        ExprAdapter.validate_python({"value": 1.0})
    assert {error["type"] for error in missing_tag.value.errors()} == {"union_tag_not_found"}

    # The discriminator is declared on the type annotation itself.
    metadata = getattr(Expr, "__metadata__", ())
    assert any(getattr(item, "discriminator", None) == "kind" for item in metadata)


def test_expr_models_validate_literals_and_identifiers():
    with pytest.raises(ValidationError):
        ConstExpr(value=float("inf"))
    with pytest.raises(ValidationError):
        ConstExpr(value=float("nan"))
    zero = ConstExpr(value=-0.0)
    assert zero.value == 0.0
    assert math.copysign(1.0, zero.value) == 1.0
    assert ConstExpr(value=2).value == 2.0

    for bad in ("1abc", "a-b", "a b", "__private", ""):
        with pytest.raises(ValidationError):
            SymbolExpr(name=bad)
    TraceExpr(field="c_A", side="+")
    TraceExpr(field="c_A", side="-")
    with pytest.raises(ValidationError):
        TraceExpr(field="c A", side="+")
    with pytest.raises(ValidationError):
        TraceExpr(field="c_A", side="*")
    with pytest.raises(ValidationError):
        AddExpr(args=[SymbolExpr(name="only_one")])
    with pytest.raises(ValidationError):
        SymbolExpr(name="x", unexpected=1)


def test_expr_json_roundtrip_and_coercion():
    expr = parse_expr(BRIEF_EXPR)
    payload = expr.model_dump(mode="json")
    reloaded = ExprAdapter.validate_python(payload)
    assert hash_canonical(reloaded) == hash_canonical(expr)
    assert ExprAdapter.validate_json(expr.model_dump_json()) == expr
    assert json.loads(expr_to_canonical_json(expr)) == payload

    assert coerce_expr("x + 1") == parse_expr("x + 1")
    assert coerce_expr(2) == ConstExpr(value=2.0)
    assert coerce_expr(2.5) == ConstExpr(value=2.5)
    assert coerce_expr({"kind": "symbol", "name": "x"}) == SymbolExpr(name="x")
    assert coerce_expr(expr) == expr
    for bad in (True, None, [1], object()):
        with pytest.raises(ValueError):
            coerce_expr(bad)


def test_hash_canonical_dict_and_expr_ordering():
    assert hash_canonical({"a": 1, "b": [2, 3]}) == hash_canonical({"b": [2, 3], "a": 1})
    assert hash_canonical({"a": 1}) != hash_canonical({"a": 2})
    assert hash_canonical(parse_expr("a + b")) == hash_canonical({"kind": "add", "args": [
        {"kind": "symbol", "name": "b"},
        {"kind": "symbol", "name": "a"},
    ]})
    with pytest.raises(TypeError):
        hash_canonical(object())  # type: ignore[arg-type]


# ---------------------------------------------------------------------------
# ProjectSpec: ergonomic defaults, string->Expr coercion, strict validation
# ---------------------------------------------------------------------------


def test_project_spec_minimal_and_defaults():
    spec = ProjectSpec()
    assert spec.domain == "sensor_rd"
    assert spec.dimension == 3
    assert spec.coordinate_system == "cartesian"
    assert spec.default_zero_flux is False
    assert spec.bulk_fields == []
    assert spec.surface_fields == []
    assert spec.rate_laws == []
    assert spec.bcs == []
    assert spec.thermal.enabled is False
    assert spec.operating_point.temperature == pytest.approx(298.15)
    assert isinstance(spec.characteristic_scales, CharacteristicScales)
    assert ProjectSpec(coordinate_system="Planar").coordinate_system == "planar"


def test_project_spec_field_defaults():
    assert ParameterDecl(name="D_A", value=1e-9, unit="m^2/s").role == "material"
    assert SubdomainSpec(name="film").predicate == {}
    assert BoundarySpec(name="left").predicate == {}
    iface = InterfaceSideSpec(name="iface", plus_domain="film", minus_domain="substrate")
    assert iface.coupling == "one_sided_exchange"
    assert iface.species_sides == {}
    field = BulkFieldSpec(name="c_A")
    assert field.element_degree == 1
    assert field.unit == "mol/m^3"
    assert field.diffusivity == ConstExpr(value=0.0)
    thermal = ThermalSpec()
    assert thermal.enabled is False and thermal.domains == []
    surf = SurfaceFieldSpec(name="theta", interface="iface")
    assert surf.representation == "coverage"
    assert surf.gamma_max is None
    assert surf.surface_diffusivity == ConstExpr(value=0.0)
    rate = RateLawSpec()
    assert rate.kind == "bulk_source"
    assert rate.side == "none"
    assert rate.stoichiometry == 1.0
    bc = BCSpec(field="c_A", boundary="left")
    assert bc.kind == "dirichlet"
    assert bc.side == "none"
    assert bc.expr == ConstExpr(value=0.0)
    assert bc.htc is None and bc.ambient is None
    obs = ObservableSpec(name="signal")
    assert obs.kind == "volume_average"
    assert obs.scale == 1.0
    sweep = SweepEnvelopeSpec()
    assert sweep.parameters == {} and sweep.max_points == 64
    issue = ValidationIssue(message="bad units")
    assert issue.severity == "error"


def test_project_spec_coerces_string_expressions():
    spec = ProjectSpec(
        name="coercion",
        dimension=2,
        coordinate_system="planar",
        characteristic_scales={"L_z": 1e-6, "W_x": 2e-3, "W_y": 2e-3},
        parameters=[
            {"name": "D_A", "value": 1e-9, "unit": "m^2/s", "role": "material"},
            {"name": "c_bulk", "value": 1000.0, "unit": "umol/L", "role": "operating"},
        ],
        subdomains=[{"name": "film", "predicate": {"volume_by_name": "SensingFilm"}}],
        boundaries=[{"name": "left", "predicate": {"plane": {"axis": "x", "position": "min"}}}],
        interfaces=[
            {
                "name": "iface",
                "plus_domain": "film",
                "minus_domain": "substrate",
                "species_sides": {"c_A": "both"},
                "coupling": "two_sided_exchange",
            }
        ],
        bulk_fields=[
            {
                "name": "c_A",
                "domains": ["film"],
                "diffusivity": "D_A * exp(-Ea / (R_gas * T))",
                "initial_value": "c_bulk",
            }
        ],
        thermal={
            "enabled": True,
            "domains": ["film"],
            "rho": "rho_f",
            "cp": 1000.0,
            "k": "k_f",
            "q_ext": 0.0,
            "initial_value": "T0",
        },
        surface_fields=[
            {
                "name": "theta",
                "interface": "iface",
                "representation": "coverage",
                "gamma_max": {"name": "Gamma_max", "value": 1e-5, "unit": "mol/m^2", "role": "material"},
                "surface_diffusivity": "D_s",
                "initial_value": 0.0,
                "unit": "1",
            }
        ],
        rate_laws=[
            {
                "kind": "surface_source",
                "target_field": "theta",
                "domain_or_interface": "iface",
                "expr": "k_ads * c_A * (1 - theta) - k_des * theta",
            }
        ],
        bcs=[
            {
                "field": "c_A",
                "boundary": "left",
                "kind": "robin",
                "expr": 0.0,
                "htc": "h_m",
                "ambient": "c_bulk",
            }
        ],
        observables=[
            {"name": "I", "kind": "boundary_flux", "field": "c_A", "region": "iface", "scale": 2 * math.pi}
        ],
    )
    assert isinstance(spec.bulk_fields[0].diffusivity, MulExpr)
    assert spec.bulk_fields[0].initial_value == SymbolExpr(name="c_bulk")
    assert isinstance(spec.thermal.rho, SymbolExpr)
    assert spec.thermal.cp == ConstExpr(value=1000.0)
    assert isinstance(spec.surface_fields[0].gamma_max, ParameterDecl)
    assert isinstance(spec.rate_laws[0].expr, AddExpr)
    assert isinstance(spec.bcs[0].htc, SymbolExpr)
    assert isinstance(spec.bcs[0].ambient, SymbolExpr)
    assert spec.observables[0].scale == pytest.approx(2 * math.pi)
    assert spec.interfaces[0].species_sides == {"c_A": "both"}
    assert spec.characteristic_scales.L_z == 1e-6

    reloaded = ProjectSpec.model_validate_json(spec.model_dump_json())
    assert hash_canonical(reloaded) == hash_canonical(spec)
    assert isinstance(reloaded.bulk_fields[0].diffusivity, MulExpr)


def test_project_spec_rejects_invalid_values():
    with pytest.raises(ValidationError):
        ProjectSpec(dimension=4)
    with pytest.raises(ValidationError):
        ProjectSpec(dimension=0)
    with pytest.raises(ValidationError):
        ProjectSpec(unknown_field=1)  # type: ignore[call-arg]
    with pytest.raises(ValidationError):
        ProjectSpec(bulk_fields=[{"name": "c_A", "diffusivity": "x + "}])
    with pytest.raises(ValidationError):
        InterfaceSideSpec(name="i", plus_domain="a", minus_domain="b", coupling="bogus")
    with pytest.raises(ValidationError):
        InterfaceSideSpec(name="i", plus_domain="a", minus_domain="b", species_sides={"c_A": "left"})
    with pytest.raises(ValidationError):
        RateLawSpec(kind="bogus")
    with pytest.raises(ValidationError):
        BCSpec(field="c_A", boundary="left", kind="bogus")
    with pytest.raises(ValidationError):
        SurfaceFieldSpec(name="theta", interface="i", representation="bogus")
    with pytest.raises(ValidationError):
        CharacteristicScales(L_z=-1.0)
    with pytest.raises(ValidationError):
        ObservableSpec(name="x", kind="bogus")


def test_project_spec_accepts_common_field_aliases():
    spec = ProjectSpec.model_validate(
        {
            "boundary_conditions": [{"field": "c_A", "boundary": "left"}],
            "surface_species": [{"name": "theta", "interface": "iface"}],
        }
    )
    assert len(spec.bcs) == 1
    assert len(spec.surface_fields) == 1
    dumped = spec.model_dump(mode="json")
    assert "bcs" in dumped and "boundary_conditions" not in dumped
    assert "surface_fields" in dumped and "surface_species" not in dumped


def test_characteristic_scales_extents_and_operating_point():
    scales = CharacteristicScales(L_z=10e-6, W_x=2e-3, W_y=2e-3, thickness=10e-6)
    assert scales.extent("z") == pytest.approx(10e-6)
    assert scales.extent("x") == pytest.approx(2e-3)
    assert scales.extent("y") == pytest.approx(2e-3)
    assert scales.extent("w") is None
    assert scales.characteristic_length() == pytest.approx(10e-6)

    op = OperatingPointSpec(temperature=310.0, values={"c_A": 1.0, "theta": 0.2})
    assert op.temperature == pytest.approx(310.0)
    assert op.value_for("c_A") == pytest.approx(1.0)
    assert op.value_for("missing", default=7.0) == 7.0


# ---------------------------------------------------------------------------
# Artifacts: workflow stages, gates, records, run/viz payloads
# ---------------------------------------------------------------------------


def test_workflow_stage_ordering_and_coercion():
    assert [stage.name for stage in WorkflowStage] == [
        "DRAFT",
        "SPEC_READY",
        "EQUATION_REVIEW",
        "EQUATION_CONFIRMED",
        "GEOMETRY_READY",
        "MESH_BC_REVIEW",
        "READY_TO_SOLVE",
        "SOLVED",
        "VISUALIZED",
    ]
    assert [int(stage) for stage in WorkflowStage] == list(range(1, 10))
    assert WorkflowStage.DRAFT < WorkflowStage.VISUALIZED
    assert WorkflowStage("SPEC_READY") is WorkflowStage.SPEC_READY
    assert WorkflowStage("mesh_bc_review") is WorkflowStage.MESH_BC_REVIEW
    assert WorkflowStage(7) is WorkflowStage.READY_TO_SOLVE
    with pytest.raises(ValueError):
        WorkflowStage("NOT_A_STAGE")
    assert WorkflowStage.DRAFT.rank == 1
    assert WorkflowStage.VISUALIZED.label == "visualized"
    assert ProjectRecord(stage="SOLVED").stage is WorkflowStage.SOLVED


def test_artifact_minimal_construction_and_defaults():
    record = ProjectRecord()
    assert record.stage is WorkflowStage.DRAFT
    assert record.revision == 1
    assert record.gate_a_approved is False and record.gate_a_approval is None
    assert record.gate_b_approved is False and record.gate_b_approval is None
    assert isinstance(record.spec, ProjectSpec)
    assert record.symbolic is None and record.geometry is None and record.mesh is None

    symbolic = SymbolicArtifact()
    assert symbolic.dimensionless_numbers == {}
    assert symbolic.timescales == {}
    assert symbolic.physics_reductions == []
    assert symbolic.suggested_spec_patch is None

    geometry = GeometryArtifact()
    assert geometry.body_names == []
    assert geometry.preview_pngs == []
    assert geometry.sweep_eligibility == {}

    mesh = MeshArtifact()
    assert mesh.subdomain_tags == {} and mesh.interface_sides == {}
    assert mesh.exterior_coverage_fraction == 0.0

    plan = RunPlan()
    assert plan.run_id and plan.mode == "steady"
    manifest = RunManifest()
    assert manifest.status is RunStatus.RUNNING
    assert RunStatus.COMPLETED == "COMPLETED"
    result = SimulationResult()
    assert result.converged is True
    assert result.status is RunStatus.COMPLETED
    event = ProgressEvent()
    assert event.progress == 0.0
    bundle = VizBundle()
    assert bundle.meshes == {} and bundle.fields == []

    for obj in (record, symbolic, geometry, mesh, plan, manifest, result, event, bundle):
        assert isinstance(obj.model_dump(mode="json"), dict)


def test_gate_approval_and_full_record_roundtrip(tmp_path):
    approval_a = GateApproval(
        gate="A",
        note="equations confirmed",
        spec_hash="spec123",
        weak_form_hash="weak123",
        accepted_reductions=["isothermal"],
    )
    approval_b = GateApproval(gate="B", note="mesh confirmed", geometry_hash="geo123", mesh_hash="mesh123")
    assert approval_a.approved is True
    assert approval_a.approved_at is not None

    record = ProjectRecord(
        project_id="sensor-full",
        name="sensor-full",
        domain="sensor_rd",
        dimension=2,
        coordinate_system="axisymmetric",
        stage=WorkflowStage.READY_TO_SOLVE,
        revision=4,
        spec=ProjectSpec(dimension=2, coordinate_system="axisymmetric"),
        spec_hash="spec123",
        weak_form_hash="weak123",
        geometry_hash="geo123",
        mesh_hash="mesh123",
        gate_a_approved=True,
        gate_a_approval=approval_a,
        gate_b_approved=True,
        gate_b_approval=approval_b,
        symbolic=SymbolicArtifact(
            spec_hash="spec123",
            dimensionless_numbers={"Da": 0.5, "Pe": 10.0},
            timescales={"tau_diff": 1e-3},
            physics_reductions=[PhysicsReduction(id="isothermal", rationale="small dT")],
            suggested_spec_patch={"dimension": 1, "observable_scaling": {"area_scale": 4e-6}},
        ),
        geometry=GeometryArtifact(
            mode="solidcraft_commands",
            body_names=["Substrate", "SensingFilm"],
            total_volume_m3=1e-9,
            preview_pngs=[tmp_path / "geometry" / "iso.png"],
            sweep_eligibility={"geometry_parametric": True},
            geometry_hash="geo123",
            model_sc=tmp_path / "geometry" / "model.sc",
        ),
        mesh=MeshArtifact(
            mesh_hash="mesh123",
            msh_path=tmp_path / "mesh" / "domain.msh",
            subdomain_tags={"Substrate": 1, "SensingFilm": 2},
            boundary_tags={"left": 1},
            interface_tags={"CatalyticInterface": 3},
            interface_sides={"CatalyticInterface": {"plus_domain": "SensingFilm", "minus_domain": "Substrate"}},
            tagged_measures={"CatalyticInterface": 1e-6},
            quality={"min_sicn": 0.5},
            exterior_coverage_fraction=1.0,
        ),
        run_ids=["run-1"],
        active_jobs=["job-1"],
        metadata={"custom": "value"},
    )
    payload = record.model_dump(mode="json")
    reloaded = ProjectRecord.model_validate_json(record.model_dump_json())
    assert reloaded == record
    assert reloaded.geometry.preview_pngs == [tmp_path / "geometry" / "iso.png"]
    assert reloaded.geometry.model_sc == tmp_path / "geometry" / "model.sc"
    assert reloaded.mesh.msh_path == tmp_path / "mesh" / "domain.msh"
    assert isinstance(reloaded.stage, WorkflowStage)
    assert reloaded.symbolic.physics_reductions[0].id == "isothermal"
    assert payload["stage"] == 7


def test_viz_bundle_fields_and_auto_mesh_ids():
    bundle = VizBundle(
        project_id="p",
        run_id="r",
        meshes={"whole_domain": {"n_vertices": 3, "n_cells": 1}, "surface_CatalyticInterface": {}},
        fields=[
            {"name": "c_A", "mesh_id": "whole_domain", "value_range": [0.0, 1.0], "frames": 2, "times": [0.0, 1.0]},
            {"name": "theta", "mesh_id": "surface_CatalyticInterface", "kind": "scalar"},
        ],
        series=[{"name": "I(t)", "x": [0.0, 1.0], "y": [0.0, 2.0]}],
        tables=[{"name": "sweep", "columns": ["k", "S"], "rows": [[1.0, 2.0]]}],
        diagnostics={"converged": True},
        equations={"latex": {"bulk": r"\partial_t c"}},
    )
    assert isinstance(bundle.meshes["whole_domain"], VizMesh)
    assert bundle.meshes["whole_domain"].mesh_id == "whole_domain"
    assert isinstance(bundle.fields[0], VizField)
    assert bundle.fields[0].mesh_id == "whole_domain"
    assert bundle.fields[0].value_range == (0.0, 1.0)
    assert bundle.tables[0].columns == ["k", "S"]
    assert isinstance(bundle.tables[0], VizTable)
    reloaded = VizBundle.model_validate_json(bundle.model_dump_json())
    assert "surface_CatalyticInterface" in reloaded.meshes


# ---------------------------------------------------------------------------
# WorkspaceStore: atomic writes, CAS, listing, spec updates, invalidation
# ---------------------------------------------------------------------------


def test_write_json_atomic_creates_parents_and_preserves_previous_file(tmp_path):
    path = tmp_path / "nested" / "deeper" / "data.json"
    write_json_atomic(path, {"b": 1, "a": [1, 2]})
    assert read_json(path) == {"a": [1, 2], "b": 1}
    text = path.read_text(encoding="utf-8")
    assert text.index('"a"') < text.index('"b"')  # sort_keys=True
    assert text.endswith("\n")

    write_json_atomic(path, {"ok": True})
    with pytest.raises(TypeError):
        write_json_atomic(path, {"bad": object()})
    assert read_json(path) == {"ok": True}
    # No temporary droppings left behind.
    assert [entry.name for entry in path.parent.iterdir()] == ["data.json"]

    model_path = tmp_path / "model.json"
    write_json_atomic(model_path, ParameterDecl(name="D_A", value=1e-9, unit="m^2/s"))
    assert read_json(model_path)["name"] == "D_A"
    WorkspaceStore.write_json_atomic(model_path, {"static": True})
    assert read_json(model_path) == {"static": True}


def test_store_create_get_list_and_paths(tmp_path):
    store = WorkspaceStore(tmp_path)
    assert store.list_projects() == []
    rec = store.create_project("Beta Project", dimension=2, coordinate_system="planar")
    assert rec.project_id == "beta-project"
    assert rec.name == "Beta Project"
    assert rec.spec.name == "Beta Project"
    assert rec.spec.dimension == 2
    assert rec.spec.coordinate_system == "planar"
    assert store.project_dir(rec.project_id) == tmp_path / "beta-project"
    assert store.project_json_path(rec.project_id) == tmp_path / "beta-project" / "project.json"
    assert store.project_json_path(rec.project_id).exists()
    assert (tmp_path / "beta-project" / ".lock").exists()

    alpha = store.create_project("alpha")
    assert [record.project_id for record in store.list_projects()] == ["alpha", "beta-project"]

    fetched = store.get_project(rec.project_id)
    assert fetched.project_id == rec.project_id
    assert fetched.spec_hash == hash_canonical(fetched.spec)
    assert fetched.created_at == rec.created_at

    # get_project always returns a fresh, independent object.
    fetched.stage = WorkflowStage.SOLVED
    assert store.get_project(rec.project_id).stage is WorkflowStage.DRAFT
    assert alpha.revision == 1


def test_store_create_project_with_spec_and_explicit_overrides(tmp_path):
    store = WorkspaceStore(tmp_path)
    spec = ProjectSpec(
        dimension=2,
        coordinate_system="axisymmetric",
        bulk_fields=[{"name": "c_A", "domains": ["film"], "diffusivity": "D_A"}],
    )
    rec = store.create_project("from-spec", spec=spec)
    assert rec.dimension == 2
    assert rec.coordinate_system == "axisymmetric"
    assert rec.spec.name == "from-spec"
    assert rec.spec.bulk_fields[0].diffusivity == SymbolExpr(name="D_A")

    named = store.create_project("ignored-name", spec=ProjectSpec(name="explicit-name", dimension=3))
    assert named.name == "explicit-name"
    assert named.spec.name == "explicit-name"

    override = store.create_project("overridden", dimension=1, spec=spec)
    assert override.dimension == 1
    assert override.spec.dimension == 1
    assert override.spec.bulk_fields[0].name == "c_A"
    with pytest.raises(TypeError):
        store.create_project("bad-spec", spec=object())  # type: ignore[arg-type]


def test_store_duplicate_create_and_unknown_project(tmp_path):
    store = WorkspaceStore(tmp_path)
    store.create_project("dup")
    with pytest.raises(ConflictError):
        store.create_project("dup")
    with pytest.raises(ConflictError):
        store.create_project("other", project_id="dup")
    with pytest.raises(ProjectNotFoundError):
        store.get_project("missing")
    with pytest.raises(ProjectNotFoundError):
        store.save_project(ProjectRecord(project_id="missing"), expected_revision=1)
    assert not (tmp_path / "missing").exists()


@pytest.mark.parametrize("bad_id", ["", " ", "../escape", "a/b", "..", ".hidden", "x" * 200, "a b", "a\tb"])
def test_store_rejects_invalid_project_ids(tmp_path, bad_id):
    store = WorkspaceStore(tmp_path)
    with pytest.raises(ValueError):
        store.get_project(bad_id)
    with pytest.raises(ValueError):
        store.create_project("whatever", project_id=bad_id)


def test_store_rejects_names_that_do_not_slugify(tmp_path):
    store = WorkspaceStore(tmp_path)
    with pytest.raises(ValueError):
        store.create_project("!!!")
    with pytest.raises(ValueError):
        store.create_project("   ")


def test_store_save_project_copies_and_preserves_creation_time(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("sensor-copy")
    original_created = rec.created_at
    rec.stage = WorkflowStage.SPEC_READY
    saved = store.save_project(rec, expected_revision=1)
    assert saved.revision == 2
    assert rec.revision == 1  # caller's object is never mutated
    assert saved.created_at == original_created
    assert saved.updated_at >= original_created
    assert store.get_project(rec.project_id).stage is WorkflowStage.SPEC_READY


def test_store_cas_across_independent_instances(tmp_path):
    writer_a = WorkspaceStore(tmp_path)
    writer_b = WorkspaceStore(tmp_path)
    rec = writer_a.create_project("cas")
    view_a = writer_b.get_project(rec.project_id)
    view_b = writer_a.get_project(rec.project_id)

    view_a.notes = "first"
    assert writer_b.save_project(view_a, expected_revision=1).revision == 2

    view_b.notes = "stale"
    with pytest.raises(ConflictError) as excinfo:
        writer_a.save_project(view_b, expected_revision=1)
    assert excinfo.value.project_id == rec.project_id
    assert excinfo.value.expected_revision == 1
    assert excinfo.value.actual_revision == 2
    store_state = writer_a.get_project(rec.project_id)
    assert store_state.notes == "first"
    assert store_state.revision == 2

    view_b.notes = "second"
    assert writer_a.save_project(view_b, expected_revision=2).revision == 3
    assert writer_a.get_project(rec.project_id).notes == "second"


def test_store_persists_across_new_store_instances(tmp_path):
    first = WorkspaceStore(tmp_path)
    rec = first.create_project("persisted", dimension=1)
    rec.stage = WorkflowStage.EQUATION_REVIEW
    first.save_project(rec, expected_revision=rec.revision)

    second = WorkspaceStore(tmp_path)
    reloaded = second.get_project(rec.project_id)
    assert reloaded.stage is WorkflowStage.EQUATION_REVIEW
    assert reloaded.revision == 2
    assert reloaded.spec.dimension == 1
    assert reloaded.spec_hash == rec.spec_hash


def test_store_list_projects_skips_corrupt_entries(tmp_path):
    store = WorkspaceStore(tmp_path)
    store.create_project("good")
    broken = tmp_path / "broken"
    broken.mkdir()
    (broken / "project.json").write_text("{not json", encoding="utf-8")
    (tmp_path / "not-a-project").mkdir()
    assert [record.project_id for record in store.list_projects()] == ["good"]


def test_store_root_may_be_created_lazily(tmp_path):
    root = tmp_path / "fresh" / "workspace"
    store = WorkspaceStore(root)
    assert store.list_projects() == []
    assert not root.exists()
    rec = store.create_project("lazy")
    assert root.exists()
    assert store.get_project(rec.project_id).project_id == "lazy"


def test_invalidate_downstream_stage_and_gate_matrix(tmp_path):
    store = WorkspaceStore(tmp_path)

    def fresh_record() -> ProjectRecord:
        return ProjectRecord(
            project_id="matrix",
            stage=WorkflowStage.VISUALIZED,
            revision=9,
            gate_a_approved=True,
            gate_a_approval=GateApproval(gate="A", spec_hash="s", weak_form_hash="w"),
            gate_b_approved=True,
            gate_b_approval=GateApproval(gate="B", geometry_hash="g", mesh_hash="m"),
        )

    for from_stage in WorkflowStage:
        record = fresh_record()
        out = store.invalidate_downstream(record, from_stage)
        assert out is record
        assert record.stage is WorkflowStage(min(int(WorkflowStage.VISUALIZED), int(from_stage)))
        if from_stage <= WorkflowStage.EQUATION_REVIEW:
            assert record.gate_a_approved is False
            assert record.gate_a_approval is None
            assert record.gate_b_approved is False
            assert record.gate_b_approval is None
        elif from_stage <= WorkflowStage.MESH_BC_REVIEW:
            assert record.gate_a_approved is True
            assert record.gate_a_approval is not None
            assert record.gate_b_approved is False
            assert record.gate_b_approval is None
        else:
            assert record.gate_a_approved is True
            assert record.gate_a_approval is not None
            assert record.gate_b_approved is True
            assert record.gate_b_approval is not None

    # String stage names are accepted.
    record = fresh_record()
    store.invalidate_downstream(record, "EQUATION_REVIEW")
    assert record.stage is WorkflowStage.EQUATION_REVIEW
    assert record.gate_a_approved is False


def test_invalidate_downstream_does_not_persist(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("no-persist")
    rec.stage = WorkflowStage.READY_TO_SOLVE
    rec.gate_a_approved = True
    rec = store.save_project(rec, expected_revision=rec.revision)

    store.invalidate_downstream(rec, WorkflowStage.DRAFT)
    assert rec.stage is WorkflowStage.DRAFT
    assert store.get_project(rec.project_id).stage is WorkflowStage.READY_TO_SOLVE


def _seed_approved_project(store: WorkspaceStore, name: str = "mutations") -> ProjectRecord:
    """Create a READY_TO_SOLVE project with consistent hashes and both gates."""
    rec = store.create_project(name)
    rec.weak_form_hash = "wf1"
    rec.geometry_hash = "geo1"
    rec.mesh_hash = "mesh1"
    rec = store.save_project(rec, expected_revision=rec.revision)  # hash writes rewind stage

    rec.stage = WorkflowStage.READY_TO_SOLVE
    rec.gate_a_approved = True
    rec.gate_a_approval = GateApproval(gate="A", spec_hash=rec.spec_hash, weak_form_hash="wf1")
    rec.gate_b_approved = True
    rec.gate_b_approval = GateApproval(gate="B", geometry_hash="geo1", mesh_hash="mesh1")
    rec = store.save_project(rec, expected_revision=rec.revision)
    assert rec.stage is WorkflowStage.READY_TO_SOLVE
    assert rec.gate_a_approved and rec.gate_b_approved
    return rec


def test_save_project_rehashes_and_invalidates_directly_mutated_spec(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)

    stale = store.get_project(seeded.project_id)
    stale.spec.default_zero_flux = True
    stale.spec.dimension = 2
    stale.spec.coordinate_system = "planar"
    stale.notes = "spec mutated behind update_spec"
    saved = store.save_project(stale, expected_revision=stale.revision)

    expected_hash = hash_canonical(saved.spec)
    assert saved.spec_hash == expected_hash
    assert expected_hash != seeded.spec_hash
    assert saved.dimension == 2
    assert saved.coordinate_system == "planar"
    assert saved.stage is WorkflowStage.DRAFT
    assert saved.gate_a_approved is False and saved.gate_a_approval is None
    assert saved.gate_b_approved is False and saved.gate_b_approval is None
    assert saved.weak_form_hash == ""  # stale weak form is dropped

    # The caller's in-memory record is never mutated...
    assert stale.revision == seeded.revision
    assert stale.stage is WorkflowStage.READY_TO_SOLVE
    assert stale.gate_a_approved is True and stale.gate_b_approved is True
    # ...and the persisted record is internally consistent.
    on_disk = store.get_project(seeded.project_id)
    assert on_disk.spec_hash == expected_hash
    assert on_disk.stage is WorkflowStage.DRAFT
    assert on_disk.notes == "spec mutated behind update_spec"


def test_save_project_treats_tampered_spec_hash_as_spec_change(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    tampered = store.get_project(seeded.project_id)
    tampered.spec_hash = "0" * 64
    saved = store.save_project(tampered, expected_revision=tampered.revision)
    assert saved.spec_hash == hash_canonical(saved.spec)
    assert saved.stage is WorkflowStage.DRAFT
    assert saved.gate_a_approved is False and saved.gate_b_approved is False


def test_save_project_invalidates_gate_a_when_weak_form_changes(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    mutated = store.get_project(seeded.project_id)
    mutated.weak_form_hash = "wf2"
    saved = store.save_project(mutated, expected_revision=mutated.revision)

    assert saved.weak_form_hash == "wf2"
    assert saved.stage is WorkflowStage.EQUATION_REVIEW
    assert saved.gate_a_approved is False and saved.gate_a_approval is None
    assert saved.gate_b_approved is False and saved.gate_b_approval is None


def test_save_project_keeps_same_save_gate_a_reapproval(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    confirmed = store.get_project(seeded.project_id)
    confirmed.weak_form_hash = "wf2"
    confirmed.stage = WorkflowStage.EQUATION_CONFIRMED
    confirmed.gate_a_approved = True
    confirmed.gate_a_approval = GateApproval(
        gate="A",
        note="re-approved in the same CAS write",
        spec_hash=confirmed.spec_hash,
        weak_form_hash="wf2",
    )
    saved = store.save_project(confirmed, expected_revision=confirmed.revision)

    assert saved.weak_form_hash == "wf2"
    assert saved.stage is WorkflowStage.EQUATION_CONFIRMED
    assert saved.gate_a_approved is True
    assert saved.gate_a_approval.note == "re-approved in the same CAS write"
    # A changed weak form still invalidates the (stale) Gate B confirmation.
    assert saved.gate_b_approved is False and saved.gate_b_approval is None


def test_save_project_does_not_resurrect_unapproved_gate(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    mutated = store.get_project(seeded.project_id)
    mutated.weak_form_hash = "wf2"
    mutated.gate_a_approved = False
    mutated.gate_a_approval = GateApproval(
        gate="A", spec_hash=mutated.spec_hash, weak_form_hash="wf2"
    )
    saved = store.save_project(mutated, expected_revision=mutated.revision)
    assert saved.gate_a_approved is False
    assert saved.gate_a_approval is None


def test_save_project_invalidates_gate_b_when_geometry_changes(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    mutated = store.get_project(seeded.project_id)
    mutated.geometry_hash = "geo2"
    saved = store.save_project(mutated, expected_revision=mutated.revision)

    assert saved.stage is WorkflowStage.GEOMETRY_READY
    assert saved.gate_a_approved is True and saved.gate_a_approval is not None
    assert saved.gate_b_approved is False and saved.gate_b_approval is None


def test_save_project_invalidates_gate_b_when_mesh_changes(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    mutated = store.get_project(seeded.project_id)
    mutated.mesh_hash = "mesh2"
    saved = store.save_project(mutated, expected_revision=mutated.revision)

    assert saved.stage is WorkflowStage.MESH_BC_REVIEW
    assert saved.gate_a_approved is True and saved.gate_a_approval is not None
    assert saved.gate_b_approved is False and saved.gate_b_approval is None


def test_save_project_keeps_same_save_gate_b_reapproval(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    confirmed = store.get_project(seeded.project_id)
    confirmed.geometry_hash = "geo2"
    confirmed.stage = WorkflowStage.READY_TO_SOLVE
    confirmed.gate_b_approved = True
    confirmed.gate_b_approval = GateApproval(
        gate="B",
        note="fresh mesh approval",
        geometry_hash="geo2",
        mesh_hash="mesh1",
    )
    saved = store.save_project(confirmed, expected_revision=confirmed.revision)

    assert saved.stage is WorkflowStage.READY_TO_SOLVE
    assert saved.gate_a_approved is True
    assert saved.gate_b_approved is True
    assert saved.gate_b_approval.note == "fresh mesh approval"


def test_save_project_without_hash_changes_keeps_approvals(tmp_path):
    store = WorkspaceStore(tmp_path)
    seeded = _seed_approved_project(store)
    unchanged = store.get_project(seeded.project_id)
    unchanged.notes = "just a note"
    saved = store.save_project(unchanged, expected_revision=unchanged.revision)
    assert saved.stage is WorkflowStage.READY_TO_SOLVE
    assert saved.gate_a_approved is True and saved.gate_a_approval is not None
    assert saved.gate_b_approved is True and saved.gate_b_approval is not None
    assert saved.spec_hash == seeded.spec_hash


def test_update_spec_merges_nested_patch_and_recomputes_hash(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("nested", dimension=3)
    old_hash = rec.spec_hash

    updated = store.update_spec(
        rec.project_id,
        {
            "characteristic_scales": {"L_z": 1e-6, "W_x": 2e-3},
            "bulk_fields": [
                {
                    "name": "c_A",
                    "domains": ["film"],
                    "diffusivity": "D_A",
                    "initial_value": "c_bulk",
                }
            ],
            "thermal": {"enabled": True, "k": "k_f"},
        },
    )
    assert updated.revision == rec.revision + 1
    assert updated.spec.characteristic_scales.L_z == 1e-6
    assert updated.spec.bulk_fields[0].name == "c_A"
    assert updated.spec.thermal.enabled is True
    assert updated.spec.thermal.domains == []  # untouched nested defaults survive
    assert updated.spec_hash != old_hash
    assert updated.spec_hash == hash_canonical(updated.spec)
    assert updated.stage is WorkflowStage.DRAFT
    assert store.get_project(rec.project_id).spec.bulk_fields[0].name == "c_A"

    # Re-applying an algebraically identical (re-ordered) expression is a no-op
    # with respect to the canonical spec hash.
    stable = store.update_spec(
        rec.project_id,
        {
            "bulk_fields": [
                {
                    "name": "c_A",
                    "domains": ["film"],
                    "diffusivity": "k * a",
                    "initial_value": "c_bulk",
                }
            ]
        },
    )
    reordered = store.update_spec(
        rec.project_id,
        {
            "bulk_fields": [
                {
                    "name": "c_A",
                    "domains": ["film"],
                    "diffusivity": "a * k",
                    "initial_value": "c_bulk",
                }
            ]
        },
    )
    assert reordered.spec_hash == stable.spec_hash


def test_update_spec_keeps_stage_when_hash_unchanged(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("stable", dimension=2)
    rec.stage = WorkflowStage.SPEC_READY
    rec = store.save_project(rec, expected_revision=rec.revision)

    unchanged = store.update_spec(rec.project_id, {"dimension": 2})
    assert unchanged.stage is WorkflowStage.SPEC_READY
    assert unchanged.revision == rec.revision + 1
    assert unchanged.spec_hash == rec.spec_hash


def test_update_spec_clears_weak_form_when_spec_changes(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("weak-form")
    rec.weak_form_hash = "deadbeef"
    rec.gate_a_approved = True
    rec.symbolic = SymbolicArtifact(spec_hash=rec.spec_hash)
    rec = store.save_project(rec, expected_revision=rec.revision)

    updated = store.update_spec(rec.project_id, {"default_zero_flux": True})
    assert updated.weak_form_hash == ""
    assert updated.gate_a_approved is False
    assert updated.symbolic is None


def test_update_spec_expected_revision_conflict(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("conflict-spec")
    rec.notes = "v1"
    rec = store.save_project(rec, expected_revision=rec.revision)
    with pytest.raises(ConflictError):
        store.update_spec(rec.project_id, {"default_zero_flux": True}, expected_revision=1)
    on_disk = store.get_project(rec.project_id)
    assert on_disk.spec.default_zero_flux is False
    assert on_disk.revision == rec.revision


def test_update_spec_rejects_invalid_patch_without_mutating_disk(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("invalid-patch")
    before = store.get_project(rec.project_id)
    with pytest.raises(ValidationError):
        store.update_spec(rec.project_id, {"not_a_real_field": 1})
    with pytest.raises(ValidationError):
        store.update_spec(rec.project_id, {"dimension": 99})
    with pytest.raises(ValidationError):
        store.update_spec(rec.project_id, {"bulk_fields": [{"name": "c_A", "diffusivity": "x + "}]})
    after = store.get_project(rec.project_id)
    assert after.revision == before.revision
    assert after.spec == before.spec
    assert after.spec_hash == before.spec_hash


def test_update_spec_accepts_alias_keys(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("alias-patch")
    updated = store.update_spec(
        rec.project_id,
        {
            "boundary_conditions": [{"field": "c_A", "boundary": "left"}],
            "surface_species": [{"name": "theta", "interface": "iface"}],
        },
    )
    assert [bc.field for bc in updated.spec.bcs] == ["c_A"]
    assert [field.name for field in updated.spec.surface_fields] == ["theta"]
    assert "boundary_conditions" not in updated.spec.model_dump(mode="json")


def test_update_spec_syncs_record_mirrors(tmp_path):
    store = WorkspaceStore(tmp_path)
    rec = store.create_project("mirrors")
    updated = store.update_spec(
        rec.project_id,
        {"name": "renamed", "domain": "sensor_rd", "dimension": 1, "coordinate_system": "1d"},
    )
    assert updated.spec.dimension == 1
    assert updated.dimension == 1
    assert updated.coordinate_system == "1d"
    assert updated.name == "renamed"


# ---------------------------------------------------------------------------
# Zero heavy imports
# ---------------------------------------------------------------------------


def test_schema_and_store_modules_never_import_banned_runtime_packages():
    code = (
        "import json, sys\n"
        "import physim_mcp.schemas.expr\n"
        "import physim_mcp.schemas.spec\n"
        "import physim_mcp.schemas.artifacts\n"
        "import physim_mcp.store.workspace\n"
        "banned = {'dolfinx', 'fastmcp', 'mcp', 'solidcraft', 'fastapi'}\n"
        "print(json.dumps(sorted({m.split('.')[0] for m in sys.modules if m.split('.')[0] in banned})))\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    completed = subprocess.run(
        [sys.executable, "-c", code],
        capture_output=True,
        text=True,
        env=env,
        cwd=str(REPO_ROOT),
        timeout=120,
    )
    assert completed.returncode == 0, completed.stderr
    assert json.loads(completed.stdout) == [], completed.stderr


def test_schema_and_store_sources_have_no_heavy_import_statements():
    for path in SCHEMA_FILES:
        assert path.exists(), path
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        imported: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
                imported.add(node.module.split(".")[0])
        assert not (imported & set(BANNED_MODULES)), f"{path} imports {imported & set(BANNED_MODULES)}"


def test_hash_is_stable_across_interpreter_hash_seeds():
    code = (
        "from physim_mcp.schemas.expr import hash_canonical, parse_expr\n"
        f"print(hash_canonical(parse_expr({BRIEF_EXPR!r})))\n"
    )
    env = os.environ.copy()
    env["PYTHONPATH"] = str(SRC_ROOT) + os.pathsep + env.get("PYTHONPATH", "")
    digests = set()
    for seed in ("1", "424242"):
        child_env = dict(env)
        child_env["PYTHONHASHSEED"] = seed
        completed = subprocess.run(
            [sys.executable, "-c", code],
            capture_output=True,
            text=True,
            env=child_env,
            cwd=str(REPO_ROOT),
            timeout=120,
        )
        assert completed.returncode == 0, completed.stderr
        digests.add(completed.stdout.strip())
    assert len(digests) == 1
