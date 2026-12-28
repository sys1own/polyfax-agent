"""Refutational JSON-Schema reasoning and version-interval contradiction proofs.

Covers the closed schema subset the workspace model produces (type, enum, const, properties, required,
additionalProperties, items, minimum, maximum, minLength). Anything else is refused rather than guessed.
"""

from __future__ import annotations

import re
from typing import Any

from polyfax_agent.schemas.errors import PreflightError

_SUPPORTED = {"type", "enum", "const", "properties", "required", "additionalProperties", "items", "minimum",
              "maximum", "minLength", "title", "description", "$schema"}
_TYPES = ("object", "array", "string", "integer", "number", "boolean", "null")
_BIG = 2**53 - 1


def _check(schema: Any) -> dict[str, Any]:
    if schema is True or schema is None:
        return {}
    if not isinstance(schema, dict):
        raise PreflightError("schema must be an object")
    unknown = set(schema) - _SUPPORTED
    if unknown:
        raise PreflightError(f"unsupported schema keyword(s): {sorted(unknown)}")
    return schema


def _types(schema: dict[str, Any]) -> set[str]:
    declared = schema.get("type")
    if declared is None:
        return set(_TYPES)
    names = set([declared] if isinstance(declared, str) else declared)
    if "number" in names:
        names.add("integer")
    return names


def _valid(value: Any, schema: dict[str, Any]) -> bool:
    schema = _check(schema)
    kind = {bool: "boolean", int: "integer", float: "number", str: "string", list: "array",
            dict: "object", type(None): "null"}[type(value)]
    if kind not in _types(schema):
        return False
    if "const" in schema and value != schema["const"]:
        return False
    if "enum" in schema and value not in schema["enum"]:
        return False
    if kind in ("integer", "number") and not schema.get("minimum", value) <= value <= schema.get("maximum", value):
        return False
    if kind == "string" and len(value) < schema.get("minLength", 0):
        return False
    if kind == "array":
        return all(_valid(v, schema.get("items", {})) for v in value)
    if kind == "object":
        props, extra = schema.get("properties", {}), schema.get("additionalProperties", True)
        if any(k not in value for k in schema.get("required", [])):
            return False
        for key, item in value.items():
            if key in props:
                if not _valid(item, props[key]):
                    return False
            elif extra is False or (isinstance(extra, dict) and not _valid(item, extra)):
                return False
    return True


def _property(schema: dict[str, Any], name: str) -> dict[str, Any] | None:
    """Effective schema of a property, or None when the property is forbidden."""
    if name in schema.get("properties", {}):
        return _check(schema["properties"][name])
    extra = schema.get("additionalProperties", True)
    return None if extra is False else _check(extra)


def inhabit(schemas: list[dict[str, Any]], depth: int = 0) -> tuple[bool, Any]:
    """Is there a value valid under every schema? Returns (found, witness)."""
    schemas = [_check(s) for s in schemas]
    if depth > 8:
        raise PreflightError("schema nesting too deep")
    finite = next((s for s in schemas if "const" in s or "enum" in s), None)
    if finite is not None:
        for value in [finite["const"]] if "const" in finite else finite["enum"]:
            if all(_valid(value, s) for s in schemas):
                return True, value
        return False, None
    kinds = set(_TYPES)
    for schema in schemas:
        kinds &= _types(schema)
    for kind in [k for k in _TYPES if k in kinds]:
        if kind == "null":
            return True, None
        if kind == "boolean":
            return True, False
        if kind in ("integer", "number"):
            low = max([s["minimum"] for s in schemas if "minimum" in s], default=-_BIG)
            high = min([s["maximum"] for s in schemas if "maximum" in s], default=_BIG)
            value = max(low, min(0, high))
            if low <= high:
                if kind == "integer":
                    value = -int(-value // 1)
                    if value > high:
                        continue
                return True, value
        if kind == "string":
            return True, "x" * max([s.get("minLength", 0) for s in schemas], default=0)
        if kind == "array":
            return True, []
        if kind == "object":
            result: dict[str, Any] = {}
            for name in sorted({n for s in schemas for n in s.get("required", [])}):
                parts = [_property(s, name) for s in schemas]
                if any(p is None for p in parts):
                    break
                found, value = inhabit([p for p in parts if p is not None], depth + 1)
                if not found:
                    break
                result[name] = value
            else:
                return True, result
    return False, None


def inclusion_counterexample(producer: dict[str, Any], consumer: dict[str, Any], depth: int = 0
                             ) -> tuple[bool, Any]:
    """Search for a value the producer may emit that the consumer rejects (refutes producer ⊆ consumer)."""
    producer, consumer = _check(producer), _check(consumer)
    if not set(consumer) - {"title", "description", "$schema"}:
        return False, None  # the consumer accepts anything, so nothing the producer sends can escape it
    found, base = inhabit([producer], depth)
    if not found:
        return False, None
    finite = producer.get("enum", [producer["const"]] if "const" in producer else None)
    if finite is not None:
        for value in finite:
            if _valid(value, producer) and not _valid(value, consumer):
                return True, value
        return False, None
    for kind in _types(producer):
        if kind not in _types(consumer):
            ok, value = inhabit([{**producer, "type": kind}], depth)
            if ok:
                return True, value
    if "enum" in consumer or "const" in consumer:
        allowed = consumer.get("enum", [consumer.get("const")])
        for probe in (base, "__outside_enum__", 1, True):
            if _valid(probe, producer) and probe not in allowed:
                return True, probe
        return False, None
    kinds = _types(producer) & _types(consumer)
    if kinds & {"integer", "number"}:
        low, high = producer.get("minimum", -_BIG), producer.get("maximum", _BIG)
        if "minimum" in consumer and low < consumer["minimum"]:
            return True, low
        if "maximum" in consumer and high > consumer["maximum"]:
            return True, high
    if "string" in kinds and consumer.get("minLength", 0) > producer.get("minLength", 0):
        return True, "x" * producer.get("minLength", 0)
    if "array" in kinds:
        ok, value = inclusion_counterexample(producer.get("items", {}), consumer.get("items", {}), depth + 1)
        if ok:
            return True, [value]
    if "object" in kinds and isinstance(base, dict):
        for name in consumer.get("required", []):
            if name not in producer.get("required", []):
                return True, {k: v for k, v in base.items() if k != name}
        names = set(producer.get("properties", {})) | set(consumer.get("properties", {}))
        if producer.get("additionalProperties", True) is not False:
            names.add("__extra__")
        for name in sorted(names):
            emitted = _property(producer, name)
            if emitted is None:
                continue
            accepted = _property(consumer, name)
            if accepted is None:
                ok, value = inhabit([emitted], depth + 1)
                if ok:
                    return True, {**base, name: value}
                continue
            ok, value = inclusion_counterexample(emitted, accepted, depth + 1)
            if ok:
                return True, {**base, name: value}
    return False, None


_VERSION = re.compile(r"^(\d+)(?:\.(\d+))?(?:\.(\d+))?$")
_CLAUSE = re.compile(r"^(>=|<=|==|=|>|<|\^|~)?\s*([0-9.]+)$")
Version = tuple[int, int, int]
_TOP: Version = (10**9, 0, 0)


def _version(text: str) -> tuple[Version, int]:
    match = _VERSION.match(text)
    if not match:
        raise PreflightError(f"unsupported version: {text!r}")
    parts = [int(p) for p in match.groups() if p is not None]
    return tuple(parts + [0] * (3 - len(parts))), len(parts)  # type: ignore[return-value]


def interval(constraint: str, ecosystem: str) -> tuple[tuple[Version, bool], tuple[Version, bool]]:
    """((lower, inclusive), (upper, inclusive)) for a comma-separated constraint."""
    low: tuple[Version, bool] = ((0, 0, 0), True)
    high: tuple[Version, bool] = (_TOP, True)

    def raise_low(v: Version, inclusive: bool) -> None:
        nonlocal low
        if v > low[0] or (v == low[0] and not inclusive):
            low = (v, inclusive)

    def cut_high(v: Version, inclusive: bool) -> None:
        nonlocal high
        if v < high[0] or (v == high[0] and not inclusive):
            high = (v, inclusive)

    for clause in (c.strip() for c in constraint.split(",") if c.strip() not in ("", "*")):
        match = _CLAUSE.match(clause)
        if not match:
            raise PreflightError(f"unsupported version constraint: {clause!r}")
        op, text = match.group(1) or ("^" if ecosystem in ("cargo", "npm") else "=="), match.group(2)
        version, precision = _version(text)
        major, minor, patch = version
        if op in (">=", ">"):
            raise_low(version, op == ">=")
        elif op in ("<=", "<"):
            cut_high(version, op == "<=")
        elif op in ("==", "="):
            raise_low(version, True)
            cut_high(version, True)
        elif op == "^":
            raise_low(version, True)
            upper = (major + 1, 0, 0) if major else ((0, minor + 1, 0) if minor or precision < 3
                                                     else (0, 0, patch + 1))
            cut_high(upper, False)
        else:
            raise_low(version, True)
            cut_high((major, minor + 1, 0) if precision > 1 else (major + 1, 0, 0), False)
    return low, high


def version_conflicts(requirements: list[tuple[str, str, str, str]]) -> list[dict[str, Any]]:
    """requirements: (clause_id, ecosystem, package, constraint). Returns one minimal pair per conflict."""
    conflicts: list[dict[str, Any]] = []
    grouped: dict[tuple[str, str], list[tuple[str, str]]] = {}
    for clause_id, ecosystem, package, constraint in requirements:
        grouped.setdefault((ecosystem, package.lower()), []).append((clause_id, constraint))

    def empty(a, b) -> bool:
        low = max(a[0], b[0], key=lambda x: (x[0], not x[1]))
        high = min(a[1], b[1], key=lambda x: (x[0], x[1]))
        return low[0] > high[0] or (low[0] == high[0] and not (low[1] and high[1]))

    for (ecosystem, package), entries in sorted(grouped.items()):
        intervals = [(cid, c, interval(c, ecosystem)) for cid, c in entries]
        for i, (cid_a, con_a, a) in enumerate(intervals):
            clash = next(((cid_b, con_b) for cid_b, con_b, b in intervals[i:] if empty(a, b)), None)
            if clash:
                conflicts.append({"package": package, "ecosystem": ecosystem,
                                  "clause_ids": sorted({cid_a, clash[0]}),
                                  "constraints": [con_a, clash[1]]})
                break
    return conflicts
