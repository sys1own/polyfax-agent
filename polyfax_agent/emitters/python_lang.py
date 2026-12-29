"""Python backend: dataclasses, schema codec, NDJSON dispatcher and cross-language bridge."""

from __future__ import annotations

import json
import textwrap

from polyfax_agent.emitters.model import TypeRef, Unit, Workspace

NAME = "python"
ROOT = "py"

RUNTIME = '''"""Generated codec runtime. Do not edit."""
import dataclasses
import math

WIRE_INT_MIN = -9007199254740991
WIRE_INT_MAX = 9007199254740991
SCHEMAS = __SCHEMAS__


class PolyError(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.code = code


class SchemaViolation(Exception):
    pass


def check(value, schema, path="$"):
    kind = schema.get("type")
    if kind == "integer":
        if type(value) is not int:
            raise SchemaViolation(path + ": bad integer")
        if not schema["minimum"] <= value <= schema["maximum"]:
            raise SchemaViolation(f"{path}: int out of wire range: {value}")
    elif kind == "number":
        if type(value) not in (int, float) or (isinstance(value, float) and not math.isfinite(value)):
            raise SchemaViolation(f"{path}: non-finite float: {value!r}")
    elif kind == "string":
        if not isinstance(value, str) or ("enum" in schema and value not in schema["enum"]):
            raise SchemaViolation(path + ": bad string")
        if any(0xD800 <= ord(c) <= 0xDFFF for c in value):
            raise SchemaViolation(path + ": lone surrogate, not valid Unicode")
    elif kind == "boolean":
        if type(value) is not bool:
            raise SchemaViolation(path + ": bad boolean")
    elif kind == "array":
        if not isinstance(value, list):
            raise SchemaViolation(path + ": bad array")
        for i, item in enumerate(value):
            check(item, schema["items"], path + "[%d]" % i)
    elif kind == "object":
        if not isinstance(value, dict):
            raise SchemaViolation(path + ": bad object")
        for key in schema.get("required", []):
            if value.get(key) is None:
                raise SchemaViolation(path + "." + key + ": missing")
        extra = schema.get("additionalProperties", True)
        for key, item in value.items():
            sub = schema.get("properties", {}).get(key)
            if sub is None:
                if extra is False:
                    raise SchemaViolation(path + "." + key + ": not allowed")
                check(item, extra, path + "." + key)
            elif item is not None:
                check(item, sub, path + "." + key)


def to_wire(value):
    if dataclasses.is_dataclass(value):
        out = {}
        for field in dataclasses.fields(value):
            item = getattr(value, field.name)
            if item is not None:
                out[field.name] = to_wire(item)
        return out
    if isinstance(value, dict):
        return {k: to_wire(v) for k, v in value.items() if v is not None}
    if isinstance(value, (list, tuple)):
        return [to_wire(v) for v in value]
    return value
'''

DISPATCH = '''"""Generated NDJSON dispatcher. Do not edit."""
import importlib
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))

import pftypes  # noqa: E402
from pfruntime import PolyError, SchemaViolation, check, to_wire, SCHEMAS  # noqa: E402

UNITS = __UNITS__


def handle(request):
    name = request.get("unit")
    if name not in UNITS:
        return {"crash": "unknown unit"}
    in_type, out_type = UNITS[name]
    try:
        check(request.get("input"), SCHEMAS[in_type])
    except SchemaViolation as exc:
        return {"err": "E_SCHEMA", "detail": str(exc)}
    try:
        module = importlib.import_module("units." + name)
        result = getattr(module, name)(getattr(pftypes, "dec_" + in_type)(request["input"]))
        wire = to_wire(result)
        check(wire, SCHEMAS[out_type])
        return {"ok": wire}
    except PolyError as exc:
        return {"err": exc.code}
    except SchemaViolation as exc:
        return {"schema_violation": str(exc)}
    except SystemExit:
        raise
    except BaseException as exc:
        return {"crash": type(exc).__name__ + ": " + str(exc)[:300]}


for line in sys.stdin:
    if line.strip():
        request = json.loads(line)
        reply = handle(request)
        reply["id"] = request.get("id")
        sys.stdout.write(json.dumps(reply, allow_nan=False) + "\\n")
        sys.stdout.flush()
'''


CHECK = '''"""Generated import check. Do not edit."""
import importlib
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
for name in sys.argv[1:]:
    source = os.path.join(os.path.dirname(os.path.abspath(__file__)), "units", name + ".py")
    with open(source, encoding="utf-8") as handle:
        compile(handle.read(), source, "exec")
    importlib.import_module("units." + name)
'''


def type_text(ref: TypeRef) -> str:
    base = {"int": "int", "float": "float", "string": "str", "bool": "bool", "enum": "str"}.get(ref.kind)
    if ref.kind == "struct":
        base = f'"{ref.name}"'
    elif ref.kind == "list":
        base = f"list[{type_text(ref.item)}]"
    elif ref.kind == "map":
        base = f"dict[str, {type_text(ref.item)}]"
    return f"{base} | None" if ref.optional else str(base)


def _decode(ref: TypeRef, expr: str) -> str:
    if ref.kind == "struct":
        inner = f"dec_{ref.name}({expr})"
    elif ref.kind == "list":
        inner = f"[{_decode(ref.item, 'x')} for x in {expr}]"
    elif ref.kind == "map":
        inner = f"{{k: {_decode(ref.item, 'x')} for k, x in {expr}.items()}}"
    else:
        return expr
    return f"(None if {expr} is None else {inner})" if ref.optional else inner


def types_module(ws: Workspace) -> str:
    out = ['"""Generated data model. Do not edit."""', "from __future__ import annotations", "",
           "from dataclasses import dataclass, field  # noqa: F401", ""]
    for name in ws.type_order():
        fields = ws.fields(name)
        required = [(f, r) for f, r in fields if not r.optional]
        optional = [(f, r) for f, r in fields if r.optional]
        out += ["", "@dataclass", f"class {name}:"]
        out += [f"    {f}: {type_text(r)}" for f, r in required]
        out += [f"    {f}: {type_text(r)} = None" for f, r in optional]
        if not fields:
            out.append("    pass")
        args = ", ".join(
            f"{f}={_decode(r, f'd.get({f!r})' if r.optional else f'd[{f!r}]')}" for f, r in fields)
        out += ["", "", f"def dec_{name}(d):", f"    return {name}({args})", ""]
    return "\n".join(out)


def signature(ws: Workspace, unit: Unit) -> str:
    return f"def {unit.name}(input: {unit.in_type}) -> {unit.out_type}:"


def import_line(ws: Workspace, unit: Unit, callee: str) -> str:
    if ws.units[callee].language == NAME:
        return f"from units.{callee} import {callee}"
    return f"from pfbridge import {callee}"


def unit_file(ws: Workspace, unit: Unit, body: str, imports: tuple[str, ...]) -> tuple[str, str]:
    head = ["from __future__ import annotations", "", *[f"import {m}" for m in imports],
            "from pfruntime import PolyError, WIRE_INT_MIN, WIRE_INT_MAX  # noqa: F401",
            "from pftypes import *  # noqa: F403",
            *[import_line(ws, unit, c) for c in unit.callees], "", "", signature(ws, unit)]
    text = textwrap.dedent(body.strip("\n")).rstrip() or "pass"
    return f"{ROOT}/units/{unit.name}.py", "\n".join(head) + "\n" + textwrap.indent(text, "    ") + "\n"


def sentinel_body(unit: Unit) -> str:
    return f"raise SystemExit(254)  # polyfax_sentinel:{unit.uid}"


def bridge_module(ws: Workspace, commands: dict[str, list[str]]) -> str:
    out = ['"""Generated cross-language bridge. Do not edit."""', "import json", "import subprocess", "import sys",
           "", "import pftypes", "from pfruntime import PolyError, to_wire", "", "",
           "def _call(argv, unit, value):",
           '    line = json.dumps({"id": 0, "unit": unit, "input": to_wire(value)}) + "\\n"',
           '    done = subprocess.run(argv, input=line, capture_output=True, encoding="utf-8")  # strict decoding',
           "    if done.returncode == 254:", "        sys.exit(254)",
           '    lines = done.stdout.rstrip("\\r\\n").split("\\n")  # NDJSON: U+2028 and U+0085 are data',
           '    reply = json.loads(lines[-1]) if done.stdout.strip() else {"crash": done.stderr[-200:]}',
           '    if "ok" in reply:', '        return reply["ok"]',
           '    if "err" in reply:', '        raise PolyError(reply["err"])',
           '    raise RuntimeError("bridge failure: " + json.dumps(reply)[:200])']
    for unit in ws.units.values():
        if unit.language != NAME and unit.language in commands:
            out += ["", "", f"def {unit.name}(value):",
                    f"    return pftypes.dec_{unit.out_type}(_call({commands[unit.language]!r}, {unit.name!r}, value))"]
    return "\n".join(out) + "\n"


def support_files(ws: Workspace, commands: dict[str, list[str]]) -> dict[str, str]:
    schemas = {name: ws.schema(name) for name in ws.types}
    units = {u.name: (u.in_type, u.out_type) for u in ws.units_for(NAME)}
    return {
        f"{ROOT}/pfruntime.py": RUNTIME.replace("__SCHEMAS__", repr(json.loads(json.dumps(schemas)))),
        f"{ROOT}/pftypes.py": types_module(ws),
        f"{ROOT}/pfbridge.py": bridge_module(ws, commands),
        f"{ROOT}/dispatch.py": DISPATCH.replace("__UNITS__", repr(units)),
        f"{ROOT}/units/__init__.py": "",
        f"{ROOT}/pfcheck.py": CHECK,
    }


def build_commands(ws: Workspace) -> list[list[str]]:
    """Import every unit: catches syntax errors, unknown names at module level and bad imports."""
    return [["python3", f"{ROOT}/pfcheck.py", *[u.name for u in ws.units_for(NAME)]]]


def run_argv() -> list[str]:
    return ["python3", f"{ROOT}/dispatch.py"]
