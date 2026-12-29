"""Language-neutral workspace model shared by every emitter.

Type grammar: `int` `float` `string` `bool` `enum:a|b` `TypeName` `[T]` `map<T>` and a trailing `?` for optional.
Every unit is `name(InputStruct) -> OutputStruct ! E_CODE|E_CODE`.
"""

from __future__ import annotations

import math
import re
from dataclasses import dataclass, field
from typing import Any

from polyfax_agent.schemas.errors import PreflightError

MAX_SAFE = 2**53 - 1
WIRE_INT_MIN = -MAX_SAFE
WIRE_INT_MAX = MAX_SAFE
NAME_RE = re.compile(r"^[a-z][a-z0-9_]{0,47}$")
TYPE_RE = re.compile(r"^[A-Z][A-Za-z0-9]{0,47}$")
# "ERR_" as well as "E_": a code a user's specification names is kept as written.
ERROR_RE = re.compile(r"^(?:E|ERR)_[A-Z0-9_]{1,40}$")
SIGNATURE_RE = re.compile(r"^(\w+)\((\w+)\) -> (\w+)(?: ! ([A-Z0-9_|]+))?$")
RESERVED = frozenset("""
abstract alias as assert async auto await become bool box break byte case catch chan char class const constexpr
continue crate debugger declare def default defer del delete do double dyn elif else enum except explicit export
extends extern fallthrough false final finally float fn for friend from func function global go goto if impl
implements import in inline instanceof int interface is lambda let long loop map match mod move mut mutable
namespace new nil noexcept nonlocal not null offsetof operator or override package pass priv private protected pub
public raise range ref register requires return select self short signed sizeof static str string struct super
switch template this throw trait true try type typedef typeid typename typeof undefined union unsafe unsigned
unsized use using var virtual void volatile where while with yield and error len main input abs min max
""".split())


@dataclass(frozen=True)
class TypeRef:
    kind: str  # int float string bool enum struct list map
    optional: bool = False
    name: str = ""
    item: TypeRef | None = None
    values: tuple[str, ...] = ()


def parse_type(text: str, types: dict[str, Any]) -> TypeRef:
    text = text.strip()
    optional = text.endswith("?")
    if optional:
        text = text[:-1]
    if text in ("int", "float", "string", "bool"):
        return TypeRef(text, optional)
    if text.startswith("enum:"):
        values = tuple(v for v in text[5:].split("|") if v)
        if not values or not all(re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", v) for v in values):
            raise PreflightError(f"bad enum type {text!r}")
        return TypeRef("enum", optional, values=values)
    if text.startswith("[") and text.endswith("]"):
        return TypeRef("list", optional, item=parse_type(text[1:-1], types))
    if text.startswith("map<") and text.endswith(">"):
        return TypeRef("map", optional, item=parse_type(text[4:-1], types))
    if text in types:
        return TypeRef("struct", optional, name=text)
    raise PreflightError(f"DANGLING_SYMBOL_REF: unknown type {text!r}")


@dataclass(frozen=True)
class Unit:
    uid: str
    name: str
    language: str
    in_type: str
    out_type: str
    errors: tuple[str, ...] = ()
    callees: tuple[str, ...] = ()
    lane: str = "LLM_BLU_NARROW"
    emitter_kind: str = ""
    emitter_spec: dict[str, Any] = field(default_factory=dict)
    spec: str = ""

    @property
    def signature(self) -> str:
        tail = f" ! {'|'.join(self.errors)}" if self.errors else ""
        return f"{self.name}({self.in_type}) -> {self.out_type}{tail}"


def parse_signature(text: str) -> tuple[str, str, str, tuple[str, ...]]:
    match = SIGNATURE_RE.match(text.strip())
    if not match:
        raise PreflightError(f"unparseable signature: {text!r}")
    name, in_type, out_type, errors = match.groups()
    return name, in_type, out_type, tuple(errors.split("|")) if errors else ()


@dataclass
class Workspace:
    types: dict[str, dict[str, str]]  # TypeName -> {field: type expression}
    units: dict[str, Unit]

    def fields(self, type_name: str) -> list[tuple[str, TypeRef]]:
        """In canonical (name) order, so a design read back from its sorted JSON generates the same code."""
        return [(f, parse_type(t, self.types)) for f, t in sorted(self.types[type_name].items())]

    @property
    def languages(self) -> tuple[str, ...]:
        return tuple(sorted({u.language for u in self.units.values()}))

    def units_for(self, language: str) -> list[Unit]:
        return sorted((u for u in self.units.values() if u.language == language), key=lambda u: u.name)

    def type_order(self) -> list[str]:
        """Types in dependency order (needed by C++)."""
        done: list[str] = []
        visiting: set[str] = set()

        def refs(ref: TypeRef) -> list[str]:
            if ref.kind == "struct":
                return [ref.name]
            return refs(ref.item) if ref.item else []

        def visit(name: str) -> None:
            if name in done:
                return
            if name in visiting:
                raise PreflightError(f"CYCLIC_DEPENDENCY_SCC: recursive type {name}")
            visiting.add(name)
            for _, ref in self.fields(name):
                for child in refs(ref):
                    visit(child)
            visiting.discard(name)
            done.append(name)

        for name in sorted(self.types):
            visit(name)
        return done

    def validate(self) -> None:
        for type_name, fields in self.types.items():
            if not TYPE_RE.match(type_name) or type_name in ("Value", "PolyError", "Option", "Result", "String"):
                raise PreflightError(f"bad type name {type_name!r}")
            for fname in fields:
                if not NAME_RE.match(fname) or (fname in RESERVED and fname not in ("len",)):
                    raise PreflightError(f"field name {type_name}.{fname} is reserved or malformed")
            self.fields(type_name)
        self.type_order()
        for name, unit in self.units.items():
            if name != unit.name or not NAME_RE.match(name) or name in RESERVED:
                raise PreflightError(f"unit name {name!r} is reserved or malformed")
            for type_name in (unit.in_type, unit.out_type):
                if type_name not in self.types:
                    raise PreflightError(f"{name} uses unknown type {type_name}; a unit takes and returns one record "
                                         "type declared in types, never a bare scalar or list")
            for code in unit.errors:
                if not ERROR_RE.match(code):
                    raise PreflightError(f"bad error code {code!r}")
            for callee in unit.callees:
                if callee not in self.units:
                    raise PreflightError(f"DANGLING_SYMBOL_REF: {name} calls unknown unit {callee}")

    def schema(self, ref_or_name: TypeRef | str) -> dict[str, Any]:
        """JSON Schema equivalent of a type (used by the schema prover and runtime validators)."""
        ref = TypeRef("struct", name=ref_or_name) if isinstance(ref_or_name, str) else ref_or_name
        if ref.kind == "int":
            return {"type": "integer", "minimum": -MAX_SAFE, "maximum": MAX_SAFE}
        if ref.kind == "float":
            return {"type": "number"}
        if ref.kind == "string":
            return {"type": "string"}
        if ref.kind == "bool":
            return {"type": "boolean"}
        if ref.kind == "enum":
            return {"type": "string", "enum": list(ref.values)}
        if ref.kind == "list":
            return {"type": "array", "items": self.schema(ref.item)}
        if ref.kind == "map":
            return {"type": "object", "additionalProperties": self.schema(ref.item)}
        fields = self.fields(ref.name)
        return {
            "type": "object",
            "properties": {name: self.schema(sub) for name, sub in fields},
            "required": [name for name, sub in fields if not sub.optional],
            "additionalProperties": False,
        }


def violations(value: Any, schema: dict[str, Any], path: str = "$") -> list[str]:
    """Validate a JSON value against the schema subset produced by `Workspace.schema`."""
    kind = schema.get("type")
    if kind == "integer":
        if type(value) is not int or not schema.get("minimum", -MAX_SAFE) <= value <= schema.get("maximum", MAX_SAFE):
            return [f"{path}: not an integer in range"]
    elif kind == "number":
        if type(value) not in (int, float) or (isinstance(value, float) and not math.isfinite(value)):
            return [f"{path}: not a finite number"]
    elif kind == "string":
        if not isinstance(value, str) or ("enum" in schema and value not in schema["enum"]):
            return [f"{path}: not {'one of ' + str(schema['enum']) if 'enum' in schema else 'a string'}"]
    elif kind == "boolean":
        if type(value) is not bool:
            return [f"{path}: not a boolean"]
    elif kind == "array":
        if not isinstance(value, list):
            return [f"{path}: not an array"]
        return [v for i, item in enumerate(value) for v in violations(item, schema["items"], f"{path}[{i}]")]
    elif kind == "object":
        if not isinstance(value, dict):
            return [f"{path}: not an object"]
        found = [f"{path}.{k}: missing" for k in schema.get("required", []) if value.get(k) is None]
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            sub = schema.get("properties", {}).get(key)
            if sub is None:
                if extra is False:
                    found.append(f"{path}.{key}: not allowed")
                elif isinstance(extra, dict):
                    found += violations(item, extra, f"{path}.{key}")
            elif item is not None:
                found += violations(item, sub, f"{path}.{key}")
        return found
    return []


def drop_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {k: drop_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [drop_nulls(v) for v in value]
    return value


def values_equal(a: Any, b: Any, tolerance: float = 1e-11) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and \
            math.isfinite(a) and math.isfinite(b) and \
            abs(a - b) <= tolerance * max(1.0, abs(a), abs(b))
    if isinstance(a, dict):
        return isinstance(b, dict) and a.keys() == b.keys() and all(values_equal(a[k], b[k], tolerance) for k in a)
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and \
            all(values_equal(x, y, tolerance) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b
