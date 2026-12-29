"""Priority-2 deterministic unit bodies: FSM tables, CLI flag parsers and numerical kernels.

Each emitter takes a closed-world JSON spec and returns a function body per language. No model is involved.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from polyfax_agent.emitters.model import WIRE_INT_MAX, WIRE_INT_MIN, TypeRef, Unit, Workspace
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


@dataclass(frozen=True)
class _Flag:
    name: str
    ref: TypeRef
    required: bool
    default: Any  # None when the flag has none; a switch always has one

    @property
    def switch(self) -> bool:
        return self.ref.kind == "bool"


def _cli_flag(unit: Unit, flag: dict[str, Any], ref: TypeRef) -> _Flag:
    """One flag's rules, refused unless every argument list gives its output field a value of its type.

    A bool field is a switch: never required, false when omitted. Any other flag is required unless it has a
    default (a plain output type) or its output type is optional."""
    name, default = flag["name"], flag.get("default")
    switch = ref.kind == "bool"
    required = flag.get("required", default is None and not switch)

    def refuse(why: str) -> PreflightError:
        return PreflightError(f"CLI unit {unit.name}, flag {name}: {why}")

    if ref.kind not in ("bool", "int", "string"):
        raise refuse("CLI flags are bool, int or string")
    if type(required) is not bool:
        raise refuse('"required" must be true or false')
    if switch and required:
        raise refuse('a bool field is a switch, which is never required: set "required": false')
    if required and ref.optional:
        raise refuse('a required flag has a plain output type, not a "?" type')
    if required and default is not None:
        raise refuse('a flag with a "default" is not required: set "required": false')
    if default is not None:
        fits = {"bool": lambda: type(default) is bool,
                "int": lambda: type(default) is int and WIRE_INT_MIN <= default <= WIRE_INT_MAX,
                "string": lambda: isinstance(default, str) and not any("\ud800" <= c <= "\udfff" for c in default)}
        if not fits[ref.kind]():
            wanted = {"bool": "a bool", "int": "an int within the wire range", "string": "a string"}[ref.kind]
            raise refuse(f'"default" must be {wanted}')
    elif switch:
        default = False
    elif not required and not ref.optional:
        raise refuse('an optional flag needs a "?" output type or a "default"')
    return _Flag(name, ref, required, default)


def _literal(value: Any, language: str) -> str:
    """A default value as a source literal. Everything but printable ASCII is escaped."""
    if type(value) is bool:
        return str(value) if language == "python" else str(value).lower()
    if type(value) is int:
        return {"rust": f"{value}i64", "go": f"int64({value})",
                "cpp20": f"std::int64_t{{{value}LL}}"}.get(language, str(value))
    if language == "python":
        return repr(value)
    if language in ("typescript", "javascript"):
        return json.dumps(value)
    text = []
    for char in value:
        if char in '\\"':
            text.append("\\" + char)
        elif " " <= char <= "~":
            text.append(char)
        elif language == "rust":
            text.append(f"\\u{{{ord(char):x}}}")
        else:  # Go and C++ take the UTF-8 bytes; three octal digits never run into the next character
            text.append("".join(f"\\x{b:02x}" if language == "go" else f"\\{b:03o}" for b in char.encode()))
    quoted = '"' + "".join(text) + '"'
    if language == "rust":
        return f"String::from({quoted})"
    if language == "cpp20":
        return f"std::string({quoted}, {len(value.encode())})"  # the length keeps an embedded NUL
    return quoted


def _cli(ws: Workspace, unit: Unit, language: str) -> str:
    """Input {argv: [string]}; output one field per flag. Accepts `--name value`, `--name=value` and, for a
    bool field, the bare switch `--name`, which never takes the token after it."""
    flags = unit.emitter_spec["flags"]
    declared = {f: r for f, r in ws.fields(unit.out_type)}
    if [f for f, _ in ws.fields(unit.in_type)] != ["argv"] or not unit.errors or \
            {f["name"] for f in flags} != set(declared):
        raise PreflightError("CLI units take {argv}, declare one error code and one output field per flag")
    rules = [_cli_flag(unit, flag, declared[flag["name"]]) for flag in flags]
    err = json.dumps(unit.errors[0])
    known = [f.name for f in rules]
    switches = [f.name for f in rules if f.switch]
    if language == "python":
        out = ["seen = {}", "args = list(input.argv)", "while args:", "    token = args.pop(0)",
               "    if not token.startswith('--'):", f"        raise PolyError({err})",
               "    name, eq, value = token[2:].partition('=')"]
        if switches:
            out += [f"    if name in {switches!r}:", "        if eq or name in seen:",
                    f"            raise PolyError({err})", "        seen[name] = True", "        continue"]
        out += [f"    if name not in {known!r} or name in seen or (not eq and not args):",
                f"        raise PolyError({err})", "    seen[name] = value if eq else args.pop(0)"]
        for flag in rules:
            name = flag.name
            if flag.required:
                out += [f"if {name!r} not in seen:", f"    raise PolyError({err})"]
            if flag.ref.kind == "int":
                out += [f"if {name!r} in seen:", f"    text = seen[{name!r}]",
                        "    digits = text[1:] if text.startswith('-') else text",
                        "    if not (digits.isascii() and digits.isdigit() and len(digits) <= 15):",
                        f"        raise PolyError({err})", f"    seen[{name!r}] = int(text)"]
        values = [f"{f.name}=seen.get({f.name!r})" if f.default is None
                  else f"{f.name}=seen.get({f.name!r}, {_literal(f.default, language)})" for f in rules]
        out.append(f"return {unit.out_type}(" + ", ".join(values) + ")")
        return "\n".join(out)
    if language == "rust":
        names = " | ".join(json.dumps(n) for n in known)
        out = ["let mut seen = std::collections::BTreeMap::<String, String>::new();",
               "let mut args = input.argv.into_iter();",
               "while let Some(token) = args.next() {",
               f"    let rest = token.strip_prefix(\"--\").ok_or({err})?;"]
        if switches:
            out += [f"    if matches!(rest.split('=').next(), Some({' | '.join(map(json.dumps, switches))})) {{",
                    "        if rest.contains('=') || seen.insert(rest.to_string(), String::new()).is_some() "
                    f"{{ return Err({err}); }}",
                    "        continue;", "    }"]
        out += ["    let (name, value) = match rest.split_once('=') {",
               "        Some((n, v)) => (n.to_string(), v.to_string()),",
               f"        None => (rest.to_string(), args.next().ok_or({err})?),",
               "    };",
               f"    if !matches!(name.as_str(), {names}) || seen.insert(name, value).is_some() {{ return Err({err}); }}",
               "}"]
        fields = []
        for flag in rules:
            name = flag.name
            if flag.switch:
                value = f'seen.contains_key("{name}")' + (" || true" if flag.default else "")
                out.append(f"let v_{name}: bool = {value};")
                fields.append(f"{name}: Some(v_{name})" if flag.ref.optional else f"{name}: v_{name}")
                continue
            if flag.ref.kind == "int":
                out += [f"let v_{name}: Option<i64> = match seen.get(\"{name}\") {{ None => None, Some(t) => {{",
                        "    let d = t.strip_prefix('-').unwrap_or(t);",
                        "    if d.is_empty() || d.len() > 15 || !d.bytes().all(|b| b.is_ascii_digit()) "
                        f"{{ return Err({err}); }}",
                        f"    Some(t.parse().map_err(|_| {err})?) }} }};"]
            else:
                out.append(f"let v_{name}: Option<String> = seen.get(\"{name}\").cloned();")
            if flag.default is not None:
                value = f"v_{name}.unwrap_or_else(|| {_literal(flag.default, language)})"
                fields.append(f"{name}: Some({value})" if flag.ref.optional else f"{name}: {value}")
            else:
                fields.append(f"{name}: v_{name}" + (f".ok_or({err})?" if flag.required else ""))
        out.append(f"Ok({unit.out_type} {{ {', '.join(fields)} }})")
        return "\n".join(out)
    if language == "go":
        names = ", ".join(json.dumps(n) + ": true" for n in known)
        bare = ["\tif switches[name] {", "\t\tif _, dup := seen[name]; dup || eq {", f"\t\t\treturn out, PolyError({err})",
                "\t\t}", "\t\tseen[name] = \"\"", "\t\tcontinue", "\t}"] if switches else []
        declare = ["switches := map[string]bool{" + ", ".join(json.dumps(n) + ": true" for n in switches) + "}"] \
            if switches else []
        out = ["seen := map[string]string{}", f"known := map[string]bool{{{names}}}", *declare,
               f"var out {unit.out_type}",
               "for i := 0; i < len(input.Argv); i++ {", "\ttoken := input.Argv[i]",
               "\tif len(token) < 2 || token[:2] != \"--\" {", f"\t\treturn out, PolyError({err})", "\t}",
               "\tname, value, eq := token[2:], \"\", false",
               "\tfor j := 0; j < len(name); j++ {", "\t\tif name[j] == '=' {",
               "\t\t\tname, value, eq = name[:j], name[j+1:], true", "\t\t\tbreak", "\t\t}", "\t}", *bare,
               "\tif !eq {", "\t\tif i+1 >= len(input.Argv) {", f"\t\t\treturn out, PolyError({err})", "\t\t}",
               "\t\ti++", "\t\tvalue = input.Argv[i]", "\t}",
               "\tif _, dup := seen[name]; dup || !known[name] {", f"\t\treturn out, PolyError({err})", "\t}",
               "\tseen[name] = value", "}"]
        for flag in rules:
            name = flag.name
            field = "".join(p.title() for p in name.split("_"))
            if flag.switch:
                on = "on || true" if flag.default else "on"
                out += ["{", f"\t_, on := seen[\"{name}\"]"]
                out += [f"\tset := {on}", f"\tout.{field} = &set"] if flag.ref.optional else [f"\tout.{field} = {on}"]
                out.append("}")
                continue
            if flag.required:
                out += [f"if _, ok := seen[\"{name}\"]; !ok {{", f"\treturn out, PolyError({err})", "}"]
            out.append(f"if text, ok := seen[\"{name}\"]; ok {{")
            if flag.ref.kind == "int":
                out += ["\tdigits := text", "\tif len(digits) > 0 && digits[0] == '-' {", "\t\tdigits = digits[1:]", "\t}",
                        "\tif len(digits) == 0 || len(digits) > 15 {", f"\t\treturn out, PolyError({err})", "\t}",
                        "\tvar n int64", "\tfor _, c := range digits {", "\t\tif c < '0' || c > '9' {",
                        f"\t\t\treturn out, PolyError({err})", "\t\t}", "\t\tn = n*10 + int64(c-'0')", "\t}",
                        "\tif text[0] == '-' {", "\t\tn = -n", "\t}",
                        f"\tout.{field} = {'&n' if flag.ref.optional else 'n'}"]
            else:
                out.append(f"\tout.{field} = {'&text' if flag.ref.optional else 'text'}")
            if flag.default is not None:
                out += ["} else {", f"\tfallback := {_literal(flag.default, language)}",
                        f"\tout.{field} = {'&fallback' if flag.ref.optional else 'fallback'}"]
            out.append("}")
        return "\n".join([*out, "return out, nil"])
    if language == "cpp20":
        cond = " && ".join(f'name != "{n}"' for n in known)
        out = ["std::map<std::string, std::string> seen;",
               "for (std::size_t i = 0; i < input.argv.size(); ++i) {",
               "    const std::string& token = input.argv[i];",
               f"    if (token.rfind(\"--\", 0) != 0) throw PolyError({err});",
               "    std::string name = token.substr(2), value;"]
        if switches:
            test = " || ".join(f'key == "{n}"' for n in switches)
            out += [f"    if (const std::string key = name.substr(0, name.find('=')); {test}) {{",
                    f"        if (key != name || !seen.emplace(key, \"\").second) throw PolyError({err});",
                    "        continue;", "    }"]
        out += [
               "    if (auto at = name.find('='); at != std::string::npos) { value = name.substr(at + 1); name.resize(at); }",
               f"    else {{ if (i + 1 >= input.argv.size()) throw PolyError({err}); value = input.argv[++i]; }}",
               f"    if (({cond}) || !seen.emplace(name, value).second) throw PolyError({err});",
               "}", f"{unit.out_type} out;"]
        for flag in rules:
            name = flag.name
            if flag.switch:
                out.append(f"out.{name} = seen.count(\"{name}\") > 0" + (" || true;" if flag.default else ";"))
                continue
            if flag.required:
                out.append(f"if (!seen.count(\"{name}\")) throw PolyError({err});")
            out.append(f"if (seen.count(\"{name}\")) {{")
            out.append(f"    const std::string t = seen.at(\"{name}\");")
            if flag.ref.kind == "int":
                out += ["    const std::string d = !t.empty() && t[0] == '-' ? t.substr(1) : t;",
                        "    if (d.empty() || d.size() > 15 || d.find_first_not_of(\"0123456789\") != std::string::npos) "
                        f"throw PolyError({err});", f"    out.{name} = std::stoll(t);"]
            else:
                out.append(f"    out.{name} = t;")
            if flag.default is not None:
                out += ["} else {", f"    out.{name} = {_literal(flag.default, language)};"]
            out.append("}")
        return "\n".join([*out, "return out;"])
    out = ["const seen = new Map();", "const args = [...input.argv];", "while (args.length) {",
           "  const token = args.shift();",
           f"  if (!token.startsWith(\"--\")) throw new PolyError({err});"]
    if switches:
        out += [f"  if ({json.dumps(switches)}.includes(token.slice(2).split(\"=\")[0])) {{",
                "    const bare = token.slice(2);",
                f"    if (bare.includes(\"=\") || seen.has(bare)) throw new PolyError({err});",
                "    seen.set(bare, \"\");", "    continue;", "  }"]
    out += ["  const at = token.indexOf(\"=\");", "  const name = token.slice(2, at < 0 ? undefined : at);",
           f"  if (!{json.dumps(known)}.includes(name) || seen.has(name) || (at < 0 && !args.length)) "
           f"throw new PolyError({err});",
           "  seen.set(name, at < 0 ? args.shift() : token.slice(at + 1));", "}"]
    fields = []
    for flag in rules:
        name = flag.name
        given = f"seen.has(\"{name}\")"
        if flag.switch:
            fields.append(f"{name}: {given}" + (" || true" if flag.default else ""))
            continue
        if flag.required:
            out.append(f"if (!{given}) throw new PolyError({err});")
        fallback = "undefined" if flag.default is None else _literal(flag.default, language)
        if flag.ref.kind == "int":
            out.append(f"if ({given} && !/^-?[0-9]{{1,15}}$/.test(seen.get(\"{name}\"))) "
                       f"throw new PolyError({err});")
            fields.append(f"{name}: {given} ? Number(seen.get(\"{name}\")) : {fallback}")
        elif flag.default is None:
            fields.append(f"{name}: seen.get(\"{name}\")")
        else:
            fields.append(f"{name}: {given} ? seen.get(\"{name}\") : {fallback}")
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
    try:
        return builders[unit.emitter_kind](ws, unit, unit.language)
    except PreflightError as exc:
        if re.match(r"[A-Z][A-Z0-9_]{5,}:", str(exc)):
            raise
        raise PreflightError(f"INVALID_EMITTER_SPEC: {exc}") from exc
    except (KeyError, TypeError, ValueError) as exc:  # a spec of the wrong shape
        raise PreflightError(f"INVALID_EMITTER_SPEC: unit {unit.name}: {type(exc).__name__}: {exc}") from exc


GO_IF = "// Code generated. DO NOT EDIT.\npackage main\n\nfunc pfxIf[T any](c bool, a, b T) T {\n\tif c {\n\t\treturn a\n\t}\n\treturn b\n}\n"
