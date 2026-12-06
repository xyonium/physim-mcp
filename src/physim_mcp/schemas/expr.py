"""Canonical, sandboxed expression IR shared by every PhySim layer.

Expressions entered by MCP callers as readable source strings are parsed by
:func:`parse_expr` into a small, strictly-whitelisted Pydantic AST.  The AST only
contains node kinds that a SymPy/Pint/UFL visitor can consume directly:

``const``, ``symbol``, ``trace``, ``add``, ``mul``, ``pow`` and ``call``.

Two invariants make downstream hashing and Gate A/B validation trustworthy:

* the parser never executes or even compiles user code – it walks
  :mod:`ast` nodes produced by ``ast.parse(..., mode="eval")`` and rejects
  anything outside the allowlist, and
* commutative ``add``/``mul`` nodes are flattened and sorted into a
  deterministic canonical order, so algebraically identical orderings produce
  byte-identical :func:`expr_to_canonical_json` output and
  :func:`hash_canonical` digests.

This module must stay import-light: only the standard library and Pydantic.
"""

from __future__ import annotations

import ast
import hashlib
import json
import math
import re
from collections.abc import Iterator, Mapping
from datetime import date, datetime, time, timedelta
from enum import Enum
from pathlib import Path
from typing import Annotated, Any, Literal, TypeAlias, Union

from pydantic import (
    BaseModel,
    BeforeValidator,
    ConfigDict,
    Field,
    TypeAdapter,
    field_validator,
    model_validator,
)

__all__ = [
    "ALLOWED_FUNCTIONS",
    "MAX_EXPR_DEPTH",
    "MAX_EXPR_LENGTH",
    "TRACE_FUNCTION",
    "AddExpr",
    "CallExpr",
    "CoercedExpr",
    "ConstExpr",
    "Expr",
    "ExprAdapter",
    "ExprBase",
    "MulExpr",
    "PowExpr",
    "SymbolExpr",
    "TraceExpr",
    "add",
    "call",
    "canonicalize_expr",
    "coerce_expr",
    "collect_symbols",
    "collect_traces",
    "const",
    "expr_to_canonical_json",
    "expr_to_infix",
    "hash_canonical",
    "json_default",
    "mul",
    "parse_expr",
    "power",
    "symbol",
    "trace",
    "walk_expr",
]

#: Functions a user expression may call.  ``trace(field, '+'|'-')`` is handled
#: separately because its first argument names a field rather than a value.
ALLOWED_FUNCTIONS: set[str] = {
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

TRACE_FUNCTION = "trace"

_VARIADIC_FUNCTIONS = frozenset({"min", "max"})
_UNARY_FUNCTIONS = frozenset(ALLOWED_FUNCTIONS - _VARIADIC_FUNCTIONS)

#: Hard limits that keep the parser cheap even on hostile input.
MAX_EXPR_LENGTH = 8192
MAX_EXPR_DEPTH = 64

_IDENTIFIER_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_EXPR_KINDS = frozenset({"const", "symbol", "trace", "add", "mul", "pow", "call"})

# Canonical operand ordering: constants first, then the simplest node kinds.
# Ties are broken by the operand's canonical JSON, which is a total order.
_SORT_RANK: dict[str, int] = {
    "const": 0,
    "symbol": 1,
    "trace": 2,
    "call": 3,
    "pow": 4,
    "mul": 5,
    "add": 6,
}


def _validate_identifier(value: str, *, what: str) -> str:
    if not isinstance(value, str) or not _IDENTIFIER_RE.match(value):
        raise ValueError(f"{what} must be a Python-style identifier, got {value!r}")
    if value.startswith("__"):
        raise ValueError(f"{what} must not be a private/dunder name, got {value!r}")
    return value


class ExprBase(BaseModel):
    """Shared configuration and operator sugar for every expression node."""

    model_config = ConfigDict(extra="forbid", frozen=False)

    # -- Python operator sugar -------------------------------------------------
    # These let symbolic code read naturally (``2 * D * c + k``) while still
    # producing fully canonical nodes through the same validators used by the
    # parser.

    def __add__(self, other: Any) -> "Expr":
        return add(self, other)

    def __radd__(self, other: Any) -> "Expr":
        return add(other, self)

    def __sub__(self, other: Any) -> "Expr":
        return add(self, mul(-1, other))

    def __rsub__(self, other: Any) -> "Expr":
        return add(other, mul(-1, self))

    def __mul__(self, other: Any) -> "Expr":
        return mul(self, other)

    def __rmul__(self, other: Any) -> "Expr":
        return mul(other, self)

    def __truediv__(self, other: Any) -> "Expr":
        return mul(self, power(other, -1))

    def __rtruediv__(self, other: Any) -> "Expr":
        return mul(other, power(self, -1))

    def __pow__(self, other: Any, modulo: Any = None) -> "Expr":
        if modulo is not None:
            raise TypeError("modular exponentiation is not supported in expressions")
        return power(self, other)

    def __rpow__(self, other: Any) -> "Expr":
        return power(other, self)

    def __neg__(self) -> "Expr":
        return mul(-1, self)

    def __pos__(self) -> "Expr":
        return self


class ConstExpr(ExprBase):
    """A numeric literal (always stored as ``float``; ``-0.0`` normalised)."""

    kind: Literal["const"] = "const"
    value: float = Field(default=0.0, allow_inf_nan=False)

    @field_validator("value", mode="before")
    @classmethod
    def _reject_non_numeric(cls, value: Any) -> Any:
        if isinstance(value, bool):
            raise ValueError("boolean is not a numeric constant")
        if isinstance(value, complex):
            raise ValueError("complex numbers are not supported in expressions")
        return value

    @field_validator("value")
    @classmethod
    def _normalise_zero(cls, value: float) -> float:
        return 0.0 if value == 0.0 else float(value)


class SymbolExpr(ExprBase):
    """A named scalar reference (field, parameter, coordinate or constant)."""

    kind: Literal["symbol"] = "symbol"
    name: str

    @field_validator("name")
    @classmethod
    def _validate_name(cls, value: str) -> str:
        return _validate_identifier(value, what="symbol name")


class TraceExpr(ExprBase):
    """The trace of a bulk field on one side of an internal interface."""

    kind: Literal["trace"] = "trace"
    field: str
    side: Literal["+", "-"] = "+"

    @field_validator("field")
    @classmethod
    def _validate_field(cls, value: str) -> str:
        return _validate_identifier(value, what="trace field")


def _canonical_args(kind: str, args: list[ExprBase]) -> list[ExprBase]:
    flat: list[ExprBase] = []
    for arg in args:
        if isinstance(arg, ExprBase) and arg.kind == kind:
            flat.extend(arg.args)  # type: ignore[attr-defined]
        else:
            flat.append(arg)
    flat.sort(key=lambda node: (_SORT_RANK.get(node.kind, 99), _expr_json(node)))
    return flat


class AddExpr(ExprBase):
    """A flattened, canonically sorted commutative sum."""

    kind: Literal["add"] = "add"
    args: list["Expr"] = Field(min_length=2)

    @model_validator(mode="after")
    def _canonicalise(self) -> "AddExpr":
        self.args = _canonical_args("add", list(self.args))
        return self


class MulExpr(ExprBase):
    """A flattened, canonically sorted commutative product."""

    kind: Literal["mul"] = "mul"
    args: list["Expr"] = Field(min_length=2)

    @model_validator(mode="after")
    def _canonicalise(self) -> "MulExpr":
        self.args = _canonical_args("mul", list(self.args))
        return self


class PowExpr(ExprBase):
    """Exponentiation; division is represented as ``Mul(a, Pow(b, -1))``."""

    kind: Literal["pow"] = "pow"
    base: "Expr"
    exponent: "Expr"


class CallExpr(ExprBase):
    """A call to one of :data:`ALLOWED_FUNCTIONS` with a fixed/validated arity.

    The allowlist and arity are enforced on the node itself (not only in
    :func:`parse_expr`) so that typed input – direct constructors, builders, raw
    JSON mappings, or ``ProjectSpec`` payloads – can never smuggle an arbitrary
    function call into the IR.
    """

    kind: Literal["call"] = "call"
    func: str
    args: list["Expr"]

    @field_validator("func")
    @classmethod
    def _validate_func(cls, value: str) -> str:
        value = _validate_identifier(value, what="call target")
        if value not in ALLOWED_FUNCTIONS:
            raise ValueError(f"disallowed function: {value!r} is not in ALLOWED_FUNCTIONS")
        return value

    @model_validator(mode="after")
    def _validate_arity(self) -> "CallExpr":
        if self.func in _VARIADIC_FUNCTIONS:
            if len(self.args) < 2:
                raise ValueError(
                    f"disallowed call: {self.func}() requires at least 2 arguments, got {len(self.args)}"
                )
        elif len(self.args) != 1:
            raise ValueError(f"disallowed call: {self.func}() expects exactly 1 argument, got {len(self.args)}")
        return self


Expr: TypeAlias = Annotated[
    Union[ConstExpr, SymbolExpr, TraceExpr, AddExpr, MulExpr, PowExpr, CallExpr],
    Field(discriminator="kind"),
]

for _model in (AddExpr, MulExpr, PowExpr, CallExpr):
    _model.model_rebuild()

#: Adapter used for validating raw JSON dictionaries into the discriminated union.
ExprAdapter: TypeAdapter[Any] = TypeAdapter(Expr)


def _as_expr(value: Any) -> Any:
    """Coerce numeric literals for operator sugar; leave expressions alone."""
    if isinstance(value, ExprBase):
        return value
    if isinstance(value, bool):
        raise TypeError("boolean values cannot be used as expressions")
    if isinstance(value, (int, float)):
        return ConstExpr(value=float(value))
    raise TypeError(f"cannot combine an expression with {type(value).__name__}")


def const(value: float) -> ConstExpr:
    """Build a numeric constant node."""
    return ConstExpr(value=value)


def symbol(name: str) -> SymbolExpr:
    """Build a symbol node."""
    return SymbolExpr(name=name)


def trace(field: str, side: Literal["+", "-"] = "+") -> TraceExpr:
    """Build a trace node (field value on the ``+`` or ``-`` interface side)."""
    return TraceExpr(field=field, side=side)


def add(*args: Any) -> "Expr":
    """Build (or collapse) a canonically ordered sum."""
    operands = [_as_expr(arg) for arg in args]
    if not operands:
        return ConstExpr(value=0.0)
    if all(isinstance(operand, ConstExpr) for operand in operands):
        return ConstExpr(value=sum(operand.value for operand in operands))
    if len(operands) == 1:
        return operands[0]
    return AddExpr(args=operands)


def mul(*args: Any) -> "Expr":
    """Build (or collapse) a canonically ordered product."""
    operands = [_as_expr(arg) for arg in args]
    if not operands:
        return ConstExpr(value=1.0)
    if all(isinstance(operand, ConstExpr) for operand in operands):
        product = 1.0
        for operand in operands:
            product *= operand.value
        return ConstExpr(value=product)
    if len(operands) == 1:
        return operands[0]
    return MulExpr(args=operands)


def power(base: Any, exponent: Any) -> "Expr":
    """Build a power node."""
    return PowExpr(base=_as_expr(base), exponent=_as_expr(exponent))


def call(func: str, *args: Any) -> CallExpr:
    """Build a function-call node."""
    return CallExpr(func=func, args=[_as_expr(arg) for arg in args])


def _expr_json(expr: ExprBase) -> str:
    """Serialise an already-validated node; used as the canonical sort key."""
    return json.dumps(
        expr.model_dump(mode="json"),
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    )


def canonicalize_expr(expr: "Expr | Mapping[str, Any]") -> "Expr":
    """Return the canonical node for an expression instance or raw JSON dict."""
    if isinstance(expr, ExprBase):
        payload: Any = expr.model_dump(mode="json")
    elif isinstance(expr, Mapping):
        payload = dict(expr)
    else:  # pragma: no cover - defensive
        raise TypeError(f"cannot canonicalize {type(expr).__name__}")
    return ExprAdapter.validate_python(payload)


def expr_to_canonical_json(expr: "Expr | Mapping[str, Any]") -> str:
    """Serialise an expression to compact, key-sorted, canonical JSON."""
    return _expr_json(canonicalize_expr(expr))


def _canonical_payload(value: Any) -> Any:
    """Recursively normalise a JSON-ish payload, canonicalising nested exprs."""
    if isinstance(value, ExprBase):
        return canonicalize_expr(value).model_dump(mode="json")
    if isinstance(value, BaseModel):
        return _canonical_payload(value.model_dump(mode="json"))
    if isinstance(value, Mapping):
        if value.get("kind") in _EXPR_KINDS:
            try:
                return canonicalize_expr(value).model_dump(mode="json")
            except (ValueError, TypeError):
                pass
        return {str(key): _canonical_payload(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_canonical_payload(item) for item in value]
    if isinstance(value, (set, frozenset)):
        return [_canonical_payload(item) for item in sorted(value, key=repr)]
    return value


def json_default(value: Any) -> Any:
    """``json.dumps`` fallback shared by the store and canonical hashing."""
    if isinstance(value, ExprBase):
        return canonicalize_expr(value).model_dump(mode="json")
    if isinstance(value, BaseModel):
        return value.model_dump(mode="json")
    if isinstance(value, Path):
        return str(value)
    if isinstance(value, (datetime, date, time)):
        return value.isoformat()
    if isinstance(value, timedelta):
        return value.total_seconds()
    if isinstance(value, Enum):
        return value.value
    if isinstance(value, (set, frozenset)):
        return sorted((json_default(item) for item in value), key=repr)
    raise TypeError(f"object of type {type(value).__name__} is not JSON serializable")


def hash_canonical(obj: "BaseModel | Mapping[str, Any]") -> str:
    """Return a stable SHA-256 hex digest of a model or JSON-like mapping."""
    if isinstance(obj, BaseModel) or isinstance(obj, Mapping):
        payload = _canonical_payload(obj)
    else:
        raise TypeError(f"hash_canonical() expects a pydantic model or mapping, got {type(obj).__name__}")
    data = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
        default=json_default,
    )
    return hashlib.sha256(data.encode("utf-8")).hexdigest()


# ---------------------------------------------------------------------------
# Sandboxed parser
# ---------------------------------------------------------------------------


class _ExprParser:
    """Recursive-descent conversion from a whitelisted Python ``ast`` to IR."""

    def parse(self, node: ast.AST, depth: int = 0) -> "Expr":
        if depth > MAX_EXPR_DEPTH:
            raise ValueError(f"disallowed expression: nesting deeper than {MAX_EXPR_DEPTH} levels")
        if isinstance(node, ast.Constant):
            return self._constant(node)
        if isinstance(node, ast.Name):
            return self._name(node)
        if isinstance(node, ast.BinOp):
            return self._binop(node, depth)
        if isinstance(node, ast.UnaryOp):
            return self._unaryop(node, depth)
        if isinstance(node, ast.Call):
            return self._call(node, depth)
        raise ValueError(f"disallowed syntax: {type(node).__name__}")

    # -- node handlers ---------------------------------------------------------

    def _constant(self, node: ast.Constant) -> "Expr":
        value = node.value
        if isinstance(value, bool) or value is None or isinstance(value, (str, bytes, complex)):
            raise ValueError(f"disallowed literal: {value!r}")
        if not isinstance(value, (int, float)):
            raise ValueError(f"disallowed literal: {value!r}")
        try:
            numeric = float(value)
        except OverflowError:
            raise ValueError(f"disallowed literal: numeric overflow in {value!r}") from None
        if not math.isfinite(numeric):
            raise ValueError(f"disallowed literal: non-finite value {value!r}")
        return ConstExpr(value=numeric)

    def _name(self, node: ast.Name) -> "Expr":
        if node.id.startswith("__"):
            raise ValueError(f"disallowed private name: {node.id!r}")
        return SymbolExpr(name=node.id)

    def _binop(self, node: ast.BinOp, depth: int) -> "Expr":
        left = self.parse(node.left, depth + 1)
        right = self.parse(node.right, depth + 1)
        if isinstance(node.op, ast.Add):
            return add(left, right)
        if isinstance(node.op, ast.Sub):
            return add(left, mul(-1, right))
        if isinstance(node.op, ast.Mult):
            return mul(left, right)
        if isinstance(node.op, ast.Div):
            return mul(left, power(right, -1))
        if isinstance(node.op, ast.Pow):
            return power(left, right)
        raise ValueError(f"disallowed operator: {type(node.op).__name__}")

    def _unaryop(self, node: ast.UnaryOp, depth: int) -> "Expr":
        operand = self.parse(node.operand, depth + 1)
        if isinstance(node.op, ast.UAdd):
            return operand
        if isinstance(node.op, ast.USub):
            # Fold ``-1`` (and ``-2.5``) into a single numeric constant so that
            # ``b ** -1`` canonicalises exactly like a division.
            if isinstance(operand, ConstExpr):
                return ConstExpr(value=-operand.value)
            return mul(-1, operand)
        raise ValueError(f"disallowed unary operator: {type(node.op).__name__}")

    def _call(self, node: ast.Call, depth: int) -> "Expr":
        if not isinstance(node.func, ast.Name):
            raise ValueError("disallowed call target: only plain function names may be called")
        name = node.func.id
        if node.keywords:
            raise ValueError(f"disallowed call: keyword arguments are not supported in {name}()")
        for arg in node.args:
            if isinstance(arg, ast.Starred):
                raise ValueError(f"disallowed call: starred arguments are not supported in {name}()")
        if name == TRACE_FUNCTION:
            return self._trace_call(node)
        if name not in ALLOWED_FUNCTIONS:
            raise ValueError(f"disallowed function: {name!r}")
        args = [self.parse(arg, depth + 1) for arg in node.args]
        if name in _VARIADIC_FUNCTIONS:
            if len(args) < 2:
                raise ValueError(f"disallowed call: {name}() requires at least 2 arguments, got {len(args)}")
        elif name in _UNARY_FUNCTIONS:
            if len(args) != 1:
                raise ValueError(f"disallowed call: {name}() expects exactly 1 argument, got {len(args)}")
        return CallExpr(func=name, args=args)

    def _trace_call(self, node: ast.Call) -> "Expr":
        if len(node.args) != 2:
            raise ValueError(
                "disallowed trace() usage: expected trace(field_name, '+') or trace(field_name, '-')"
            )
        field_node, side_node = node.args
        if isinstance(field_node, ast.Name):
            field = field_node.id
        elif isinstance(field_node, ast.Constant) and isinstance(field_node.value, str):
            field = field_node.value
        else:
            raise ValueError("disallowed trace() usage: first argument must be a field name")
        if not (isinstance(side_node, ast.Constant) and isinstance(side_node.value, str)):
            raise ValueError("disallowed trace() usage: second argument must be the string '+' or '-'")
        side = side_node.value
        if side not in {"+", "-"}:
            raise ValueError(f"disallowed trace() side: expected '+' or '-', got {side!r}")
        return TraceExpr(field=field, side=side)  # type: ignore[arg-type]


def parse_expr(source: str) -> "Expr":
    """Parse a readable expression string into the canonical IR (never executes it)."""
    if not isinstance(source, str):
        raise TypeError(f"parse_expr() expects a string, got {type(source).__name__}")
    if len(source) > MAX_EXPR_LENGTH:
        raise ValueError(f"disallowed expression: longer than {MAX_EXPR_LENGTH} characters")
    if not source.strip():
        raise ValueError("disallowed expression: empty source")
    try:
        tree = ast.parse(source, mode="eval")
    except SyntaxError as exc:
        raise ValueError(f"disallowed expression: invalid syntax ({exc.msg})") from exc
    return _ExprParser().parse(tree.body)


def coerce_expr(value: Any) -> "Expr":
    """Coerce user input (string, number, dict or node) into a validated node."""
    if isinstance(value, ExprBase):
        return value
    if isinstance(value, str):
        return parse_expr(value)
    if isinstance(value, bool):
        raise ValueError("disallowed expression value: boolean")
    if isinstance(value, (int, float)):
        return ConstExpr(value=float(value))
    if isinstance(value, Mapping):
        return ExprAdapter.validate_python(dict(value))
    raise ValueError(f"disallowed expression value of type {type(value).__name__}")


#: Field type used by the schemas so JSON strings auto-coerce into typed nodes.
CoercedExpr: TypeAlias = Annotated[Expr, BeforeValidator(coerce_expr)]


# ---------------------------------------------------------------------------
# Traversal and readable rendering
# ---------------------------------------------------------------------------


def walk_expr(expr: "Expr") -> Iterator["Expr"]:
    """Yield every node of the tree in pre-order (parents before children)."""
    yield expr
    kind = expr.kind
    if kind in ("add", "mul"):
        for arg in expr.args:  # type: ignore[attr-defined]
            yield from walk_expr(arg)
    elif kind == "pow":
        yield from walk_expr(expr.base)  # type: ignore[attr-defined]
        yield from walk_expr(expr.exponent)  # type: ignore[attr-defined]
    elif kind == "call":
        for arg in expr.args:  # type: ignore[attr-defined]
            yield from walk_expr(arg)


def collect_symbols(expr: "Expr") -> set[str]:
    """Return the set of free symbol names referenced by ``expr``."""
    return {node.name for node in walk_expr(expr) if node.kind == "symbol"}


def collect_traces(expr: "Expr") -> list[TraceExpr]:
    """Return every :class:`TraceExpr` in ``expr`` (in canonical traversal order)."""
    return [node for node in walk_expr(expr) if node.kind == "trace"]  # type: ignore[misc]


_PRECEDENCE = {"add": 1, "mul": 2, "pow": 3}


def _is_negative_one(node: "Expr") -> bool:
    return node.kind == "const" and node.value == -1.0  # type: ignore[attr-defined]


def _negated_operand(node: "Expr") -> "Expr | None":
    """Return ``X`` for a product that is exactly ``-1 * X`` (else ``None``)."""
    if node.kind != "mul":
        return None
    factors = node.args  # type: ignore[attr-defined]
    if sum(1 for factor in factors if _is_negative_one(factor)) != 1:
        return None
    rest = [factor for factor in factors if not _is_negative_one(factor)]
    if len(rest) == 1:
        return rest[0]
    if not rest:
        return None
    return MulExpr(args=rest)


def _format_number(value: float) -> str:
    if value == int(value) and abs(value) < 1e16:
        return str(int(value))
    return repr(float(value))


def _parenthesise(text: str, precedence: int, parent_precedence: int) -> str:
    if precedence < parent_precedence:
        return f"({text})"
    return text


def _infix(expr: "Expr", parent_precedence: int = 0) -> str:
    kind = expr.kind
    if kind == "const":
        return _format_number(expr.value)  # type: ignore[attr-defined]
    if kind == "symbol":
        return expr.name  # type: ignore[attr-defined]
    if kind == "trace":
        return f"trace({expr.field}, {expr.side!r})"  # type: ignore[attr-defined]
    if kind == "call":
        rendered = ", ".join(_infix(arg) for arg in expr.args)  # type: ignore[attr-defined]
        return f"{expr.func}({rendered})"  # type: ignore[attr-defined]
    if kind == "pow":
        base_expr = expr.base  # type: ignore[attr-defined]
        if base_expr.kind == "const" and base_expr.value < 0:  # type: ignore[attr-defined]
            # ``-2 ** 2`` parses as ``-(2 ** 2)``; keep the negative base atomic.
            base = f"({_format_number(base_expr.value)})"  # type: ignore[attr-defined]
        else:
            base = _infix(base_expr, 4)
        exponent = _infix(expr.exponent, 4)  # type: ignore[attr-defined]
        return _parenthesise(f"{base} ** {exponent}", 3, parent_precedence)
    if kind == "mul":
        factors = expr.args  # type: ignore[attr-defined]
        negated = _negated_operand(expr)
        if negated is not None:
            return _parenthesise(f"-{_infix(negated, 2)}", _PRECEDENCE["mul"], parent_precedence)
        rendered = " * ".join(_infix(factor, 2) for factor in factors)
        return _parenthesise(rendered, 2, parent_precedence)
    if kind == "add":
        terms = expr.args  # type: ignore[attr-defined]
        first = _negated_operand(terms[0])
        if first is not None:
            text = f"-{_infix(first, 2)}"
        else:
            text = _infix(terms[0], 1)
        for term in terms[1:]:
            negated = _negated_operand(term)
            if negated is not None:
                text += f" - {_infix(negated, 2)}"
            else:
                text += f" + {_infix(term, 1)}"
        return _parenthesise(text, 1, parent_precedence)
    raise ValueError(f"cannot render unknown expression kind {kind!r}")  # pragma: no cover


def expr_to_infix(expr: "Expr") -> str:
    """Render an expression as readable, round-trippable infix source."""
    return _infix(expr)
