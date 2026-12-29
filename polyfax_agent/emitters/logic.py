"""Priority-2 deterministic unit bodies: FSM tables, CLI flag parsers and numerical kernels.

Each emitter takes a closed-world JSON spec and returns a function body per language. No model is involved.
"""

from __future__ import annotations

import json
from typing import Any

from polyfax_agent.emitters.model import Unit, Workspace
from polyfax_agent.schemas.errors import PreflightError

EMITTER_VERSION = "1.0"
BINARY = {"add": "+", "sub": "-", "mul": "*", "div": "/", "lt": "<", "le": "<=", "gt": ">", "ge": ">=",
          "eq": "==", "and": "&&", "or": "||"}
IMPLEMENTED = ("NUMERICAL_MATH_KERNEL", "FSM_TRANSITION_TABLE", "CLI_ARG_PARSER", "DATA_SCHEMA_CODEC",
               "FFI_PYO3_CBINDGEN_GLUE")


def kernel_expr(node: dict[str, Any], language: str, kind: str, names: set[str], field_of) -> str:
    if "var" in node:
        if node["var"] not in names:
            raise PreflightError(f"kernel references unknown input {node['var']!r}")
        return field_of(node["var"])
    if "const" in node:
        value = node["const"]
        if kind == "float":
            text = repr(float(value))
        elif type(value) is int:
            text = str(value)
        else:
            raise PreflightError("integer kernel constant must be an integer")
        if language == "cpp20" and kind == "int":
            return f"std::int64_t{{{text}}}"
        if language == "go":
            return f"{'float64' if kind == 'float' else 'int64'}({text})"
        return f"({text})"
    op = node.get("op")
    args = [kernel_expr(a, language, kind, names, field_of) for a in node.get("args", [])]
    if op == "if":
        cond, then, other = args
        if language == "python":
            return f"({then} if {cond} else {other})"
        if language == "rust":
            return f"(if {cond} {{ {then} }} else {{ {other} }})"
        if language == "go":
            return f"pfxIf({cond}, {then}, {other})"
        return f"({cond} ? {then} : {other})"
    if op in ("min", "max"):
        a, b = args
        sym = "<" if op == "min" else ">"
        if language == "python":
            return f"({a} if {a} {sym} {b} else {b})"
        if language == "rust":
            return f"(if {a} {sym} {b} {{ {a} }} else {{ {b} }})"
        if language == "go":
            return f"pfxIf({a} {sym} {b}, {a}, {b})"
        return f"({a} {sym} {b} ? {a} : {b})"
    if op == "neg":
        return f"(-{args[0]})"
    if op == "div" and kind == "int":
        raise PreflightError("integer division is not lowered: semantics differ across languages")
    if op not in BINARY:
        raise PreflightError(f"unsupported kernel operator {op!r}")
    symbol = BINARY[op]
    if language == "python" and op in ("and", "or"):
        symbol = op
    if language in ("typescript", "javascript") and op == "eq":
        symbol = "==="
    return f"({args[0]} {symbol} {args[1]})"


def _kernel(ws: Workspace, unit: Unit, language: str) -> str:
    spec = unit.emitter_spec
    kind = spec.get("numeric", "float")
    inputs = dict(ws.fields(unit.in_type))
    if any(r.kind != kind or r.optional for r in inputs.values()):
        raise PreflightError(f"kernel {unit.name}: every input must be a required {kind}")
    outputs = spec["outputs"]
    field_of = {
        "go": lambda n: "input." + "".join(p.title() for p in n.split("_")),
    }.get(language, lambda n: f"input.{n}")
    exprs = {k: kernel_expr(v, language, kind, set(inputs), field_of) for k, v in outputs.items()}
    if set(exprs) != {f for f, _ in ws.fields(unit.out_type)}:
        raise PreflightError(f"kernel {unit.name}: outputs must match the fields of {unit.out_type}")
    if language == "python":
        return f"return {unit.out_type}({', '.join(f'{k}={e}' for k, e in exprs.items())})"
    if language == "rust":
        return f"Ok({unit.out_type} {{ {', '.join(f'{k}: {e}' for k, e in exprs.items())} }})"
    if language == "go":
        body = [f"var out {unit.out_type}"]
        body += [f"out.{''.join(p.title() for p in k.split('_'))} = {e}" for k, e in exprs.items()]
        return "\n".join([*body, "return out, nil"])
    if language == "cpp20":
        body = [f"{unit.out_type} out;", *[f"out.{k} = {e};" for k, e in exprs.items()], "return out;"]
        return "\n".join(body)
    return f"return {{ {', '.join(f'{k}: {e}' for k, e in exprs.items())} }};"


def _fsm(ws: Workspace, unit: Unit, language: str) -> str:
    """Input {state, event}; output {state}; unknown pairs raise the first declared error."""
    table = unit.emitter_spec["transitions"]
    inputs, outputs = dict(ws.fields(unit.in_type)), dict(ws.fields(unit.out_type))
    if set(inputs) != {"state", "event"} or set(outputs) != {"state"} or not unit.errors or \
            any(r.kind not in ("string", "enum") or r.optional for r in (*inputs.values(), *outputs.values())):
        raise PreflightError("FSM units take {state, event}, return {state} and declare one error code")
    seen: set[tuple[str, str]] = set()
    for source, event, _ in table:
        if (source, event) in seen:
            raise PreflightError(f"nondeterministic FSM: duplicate transition from {source} on {event}")
        seen.add((source, event))
    rows = [(json.dumps(s), json.dumps(e), json.dumps(t)) for s, e, t in table]
    error = json.dumps(unit.errors[0])
    if language == "python":
        lines = [f"if input.state == {s} and input.event == {e}:\n    return {unit.out_type}(state={t})"
                 for s, e, t in rows]
        return "\n".join([*lines, f"raise PolyError({error})"])
    if language == "rust":
        arms = "\n".join(f"    ({s}, {e}) => Ok({unit.out_type} {{ state: {t}.to_string() }})," for s, e, t in rows)
        return f"match (input.state.as_str(), input.event.as_str()) {{\n{arms}\n    _ => Err({error}),\n}}"
    if language == "go":
        lines = [f"if input.State == {s} && input.Event == {e} {{\n\treturn {unit.out_type}{{State: {t}}}, nil\n}}"
                 for s, e, t in rows]
        return "\n".join([*lines, f"return {unit.out_type}{{}}, PolyError({error})"])
    if language == "cpp20":
        lines = [f"if (input.state == {s} && input.event == {e}) return {unit.out_type}{{{t}}};" for s, e, t in rows]
        return "\n".join([*lines, f"throw PolyError({error});"])
    lines = [f"if (input.state === {s} && input.event === {e}) return {{ state: {t} }};" for s, e, t in rows]
    return "\n".join([*lines, f"throw new PolyError({error});"])


def _cli(ws: Workspace, unit: Unit, language: str) -> str:
    """Input {argv: [string]}; output one field per flag. Accepts `--name value` and `--name=value`."""
    flags = unit.emitter_spec["flags"]
    declared = {f: r for f, r in ws.fields(unit.out_type)}
    if [f for f, _ in ws.fields(unit.in_type)] != ["argv"] or not unit.errors or \
            {f["name"] for f in flags} != set(declared):
        raise PreflightError("CLI units take {argv}, declare one error code and one output field per flag")
    for flag in flags:
        ref = declared[flag["name"]]
        if ref.kind not in ("int", "string") or flag.get("required", True) is ref.optional:
            raise PreflightError("CLI flags are int or string; optional output fields mean optional flags")
    err = json.dumps(unit.errors[0])
    known = [f["name"] for f in flags]
    if language == "python":
        out = ["seen = {}", "args = list(input.argv)", "while args:", "    token = args.pop(0)",
               "    if not token.startswith('--'):", f"        raise PolyError({err})",
               "    name, eq, value = token[2:].partition('=')",
               f"    if name not in {known!r} or name in seen or (not eq and not args):",
               f"        raise PolyError({err})", "    seen[name] = value if eq else args.pop(0)"]
        for flag in flags:
            name = flag["name"]
            if flag.get("required", True):
                out += [f"if {name!r} not in seen:", f"    raise PolyError({err})"]
            if declared[name].kind == "int":
                out += [f"if {name!r} in seen:", f"    text = seen[{name!r}]",
                        "    digits = text[1:] if text.startswith('-') else text",
                        "    if not (digits.isascii() and digits.isdigit() and len(digits) <= 15):",
                        f"        raise PolyError({err})", f"    seen[{name!r}] = int(text)"]
        out.append(f"return {unit.out_type}(" + ", ".join(f"{n}=seen.get({n!r})" for n in known) + ")")
        return "\n".join(out)
    if language == "rust":
        names = " | ".join(json.dumps(n) for n in known)
        out = ["let mut seen = std::collections::BTreeMap::<String, String>::new();",
               "let mut args = input.argv.into_iter();",
               "while let Some(token) = args.next() {",
               f"    let rest = token.strip_prefix(\"--\").ok_or({err})?;",
               "    let (name, value) = match rest.split_once('=') {",
               "        Some((n, v)) => (n.to_string(), v.to_string()),",
               f"        None => (rest.to_string(), args.next().ok_or({err})?),",
               "    };",
               f"    if !matches!(name.as_str(), {names}) || seen.insert(name, value).is_some() {{ return Err({err}); }}",
               "}"]
        fields = []
        for flag in flags:
            name = flag["name"]
            if declared[name].kind == "int":
                out += [f"let v_{name}: Option<i64> = match seen.get(\"{name}\") {{ None => None, Some(t) => {{",
                        "    let d = t.strip_prefix('-').unwrap_or(t);",
                        "    if d.is_empty() || d.len() > 15 || !d.bytes().all(|b| b.is_ascii_digit()) "
                        f"{{ return Err({err}); }}",
                        f"    Some(t.parse().map_err(|_| {err})?) }} }};"]
            else:
                out.append(f"let v_{name}: Option<String> = seen.get(\"{name}\").cloned();")
            fields.append(f"{name}: v_{name}" + (f".ok_or({err})?" if flag.get("required", True) else ""))
        out.append(f"Ok({unit.out_type} {{ {', '.join(fields)} }})")
        return "\n".join(out)
    if language == "go":
        names = ", ".join(json.dumps(n) + ": true" for n in known)
        out = ["seen := map[string]string{}", f"known := map[string]bool{{{names}}}", f"var out {unit.out_type}",
               "for i := 0; i < len(input.Argv); i++ {", "\ttoken := input.Argv[i]",
               "\tif len(token) < 2 || token[:2] != \"--\" {", f"\t\treturn out, PolyError({err})", "\t}",
               "\tname, value, eq := token[2:], \"\", false",
               "\tfor j := 0; j < len(name); j++ {", "\t\tif name[j] == '=' {",
               "\t\t\tname, value, eq = name[:j], name[j+1:], true", "\t\t\tbreak", "\t\t}", "\t}",
               "\tif !eq {", "\t\tif i+1 >= len(input.Argv) {", f"\t\t\treturn out, PolyError({err})", "\t\t}",
               "\t\ti++", "\t\tvalue = input.Argv[i]", "\t}",
               "\tif _, dup := seen[name]; dup || !known[name] {", f"\t\treturn out, PolyError({err})", "\t}",
               "\tseen[name] = value", "}"]
        for flag in flags:
            name = flag["name"]
            field = "".join(p.title() for p in name.split("_"))
            required = flag.get("required", True)
            if required:
                out += [f"if _, ok := seen[\"{name}\"]; !ok {{", f"\treturn out, PolyError({err})", "}"]
            out.append(f"if text, ok := seen[\"{name}\"]; ok {{")
            if declared[name].kind == "int":
                out += ["\tdigits := text", "\tif len(digits) > 0 && digits[0] == '-' {", "\t\tdigits = digits[1:]", "\t}",
                        "\tif len(digits) == 0 || len(digits) > 15 {", f"\t\treturn out, PolyError({err})", "\t}",
                        "\tvar n int64", "\tfor _, c := range digits {", "\t\tif c < '0' || c > '9' {",
                        f"\t\t\treturn out, PolyError({err})", "\t\t}", "\t\tn = n*10 + int64(c-'0')", "\t}",
                        "\tif text[0] == '-' {", "\t\tn = -n", "\t}",
                        f"\tout.{field} = {'n' if required else '&n'}"]
            else:
                out.append(f"\tout.{field} = {'text' if required else '&text'}")
            out.append("}")
        return "\n".join([*out, "return out, nil"])
    if language == "cpp20":
        cond = " && ".join(f'name != "{n}"' for n in known)
        out = ["std::map<std::string, std::string> seen;",
               "for (std::size_t i = 0; i < input.argv.size(); ++i) {",
               "    const std::string& token = input.argv[i];",
               f"    if (token.rfind(\"--\", 0) != 0) throw PolyError({err});",
               "    std::string name = token.substr(2), value;",
               "    if (auto at = name.find('='); at != std::string::npos) { value = name.substr(at + 1); name.resize(at); }",
               f"    else {{ if (i + 1 >= input.argv.size()) throw PolyError({err}); value = input.argv[++i]; }}",
               f"    if (({cond}) || !seen.emplace(name, value).second) throw PolyError({err});",
               "}", f"{unit.out_type} out;"]
        for flag in flags:
            name = flag["name"]
            if flag.get("required", True):
                out.append(f"if (!seen.count(\"{name}\")) throw PolyError({err});")
            out.append(f"if (seen.count(\"{name}\")) {{")
            out.append(f"    const std::string t = seen.at(\"{name}\");")
            if declared[name].kind == "int":
                out += ["    const std::string d = !t.empty() && t[0] == '-' ? t.substr(1) : t;",
                        "    if (d.empty() || d.size() > 15 || d.find_first_not_of(\"0123456789\") != std::string::npos) "
                        f"throw PolyError({err});", f"    out.{name} = std::stoll(t);"]
            else:
                out.append(f"    out.{name} = t;")
            out.append("}")
        return "\n".join([*out, "return out;"])
    out = ["const seen = new Map();", "const args = [...input.argv];", "while (args.length) {",
           "  const token = args.shift();",
           f"  if (!token.startsWith(\"--\")) throw new PolyError({err});",
           "  const at = token.indexOf(\"=\");", "  const name = token.slice(2, at < 0 ? undefined : at);",
           f"  if (!{json.dumps(known)}.includes(name) || seen.has(name) || (at < 0 && !args.length)) "
           f"throw new PolyError({err});",
           "  seen.set(name, at < 0 ? args.shift() : token.slice(at + 1));", "}"]
    fields = []
    for flag in flags:
        name = flag["name"]
        if flag.get("required", True):
            out.append(f"if (!seen.has(\"{name}\")) throw new PolyError({err});")
        if declared[name].kind == "int":
            out.append(f"if (seen.has(\"{name}\") && !/^-?[0-9]{{1,15}}$/.test(seen.get(\"{name}\"))) "
                       f"throw new PolyError({err});")
            fields.append(f"{name}: seen.has(\"{name}\") ? Number(seen.get(\"{name}\")) : undefined")
        else:
            fields.append(f"{name}: seen.get(\"{name}\")")
    out.append(f"return {{ {', '.join(fields)} }};")
    return "\n".join(out)


def _codec(ws: Workspace, unit: Unit, language: str) -> str:
    """Record in, the same record out: the generated per-language codec validates and re-encodes it."""
    if unit.in_type != unit.out_type:
        raise PreflightError("codec units take and return the same record type")
    return {"python": "return input", "rust": "Ok(input)", "go": "return input, nil"}.get(language, "return input;")


def _ffi(ws: Workspace, unit: Unit, language: str) -> str:
    """A Python unit that calls one Rust unit in-process through the generated C ABI (PyO3 is not used)."""
    callee = ws.units.get(unit.callees[0]) if len(unit.callees) == 1 else None
    if language != "python" or callee is None or callee.language != "rust" or \
            (callee.in_type, callee.out_type) != (unit.in_type, unit.out_type):
        raise PreflightError("FFI glue units are Python, with one Rust callee of the same input and output types")
    return "\n".join([
        "import os", "from pffi import RustLibrary", "from pfruntime import to_wire", "import pftypes",
        "path = os.path.join(os.path.dirname(os.path.abspath(__file__)), '..', '..', 'bin', 'libpfx.so')",
        f"reply = RustLibrary(path).call({callee.name!r}, to_wire(input))",
        "if 'ok' in reply:", f"    return pftypes.dec_{unit.out_type}(reply['ok'])",
        "if 'err' in reply:", "    raise PolyError(reply['err'])",
        "raise RuntimeError('ffi failure: ' + str(reply)[:200])"])


def emit_body(ws: Workspace, unit: Unit) -> str:
    builders = {"NUMERICAL_MATH_KERNEL": _kernel, "FSM_TRANSITION_TABLE": _fsm, "CLI_ARG_PARSER": _cli,
                "DATA_SCHEMA_CODEC": _codec, "FFI_PYO3_CBINDGEN_GLUE": _ffi}
    if unit.emitter_kind not in builders:
        raise PreflightError(f"UNSUPPORTED_LANGUAGE_EMITTER: {unit.emitter_kind or 'none'}")
    return builders[unit.emitter_kind](ws, unit, unit.language)


GO_IF = "// Code generated. DO NOT EDIT.\npackage main\n\nfunc pfxIf[T any](c bool, a, b T) T {\n\tif c {\n\t\treturn a\n\t}\n\treturn b\n}\n"
