"""Rust backend: std-only JSON, typed codecs, NDJSON dispatcher and cross-language bridge (no crates)."""

from __future__ import annotations

from polyfax_agent.emitters.model import TypeRef, Unit, Workspace

NAME = "rust"
ROOT = "rust"

PFJSON = r'''//! Generated std-only JSON. Do not edit.
use std::collections::BTreeMap;

#[derive(Debug, Clone, PartialEq)]
pub enum Value {
    Null,
    Bool(bool),
    Int(i64),
    Float(f64),
    Str(String),
    Arr(Vec<Value>),
    Obj(BTreeMap<String, Value>),
}

struct Parser<'a> {
    b: &'a [u8],
    i: usize,
    depth: usize,
}

impl<'a> Parser<'a> {
    fn ws(&mut self) {
        while self.i < self.b.len() && matches!(self.b[self.i], b' ' | b'\n' | b'\r' | b'\t') {
            self.i += 1;
        }
    }
    fn eat(&mut self, c: u8) -> Result<(), String> {
        self.ws();
        if self.i < self.b.len() && self.b[self.i] == c {
            self.i += 1;
            Ok(())
        } else {
            Err(format!("expected {}", c as char))
        }
    }
    fn peek(&mut self) -> Result<u8, String> {
        self.ws();
        self.b.get(self.i).copied().ok_or_else(|| "eof".to_string())
    }
    fn hex4(&mut self) -> Result<u32, String> {
        let s = self.b.get(self.i..self.i + 4).ok_or("bad escape")?;
        self.i += 4;
        u32::from_str_radix(std::str::from_utf8(s).map_err(|e| e.to_string())?, 16).map_err(|e| e.to_string())
    }
    fn string(&mut self) -> Result<String, String> {
        self.eat(b'"')?;
        let mut out: Vec<u8> = Vec::new();
        loop {
            let c = *self.b.get(self.i).ok_or("eof in string")?;
            self.i += 1;
            match c {
                b'"' => break,
                b'\\' => {
                    let e = *self.b.get(self.i).ok_or("eof in escape")?;
                    self.i += 1;
                    let ch = match e {
                        b'"' => '"',
                        b'\\' => '\\',
                        b'/' => '/',
                        b'b' => '\u{8}',
                        b'f' => '\u{c}',
                        b'n' => '\n',
                        b'r' => '\r',
                        b't' => '\t',
                        b'u' => {
                            let mut cp = self.hex4()?;
                            if (0xD800..0xDC00).contains(&cp) {
                                self.i += 2;
                                let lo = self.hex4()?;
                                cp = 0x10000 + ((cp - 0xD800) << 10) + (lo.wrapping_sub(0xDC00) & 0x3ff);
                            }
                            char::from_u32(cp).unwrap_or('\u{fffd}')
                        }
                        _ => return Err("bad escape".into()),
                    };
                    let mut buf = [0u8; 4];
                    out.extend_from_slice(ch.encode_utf8(&mut buf).as_bytes());
                }
                other => out.push(other),
            }
        }
        String::from_utf8(out).map_err(|e| e.to_string())
    }
    fn value(&mut self) -> Result<Value, String> {
        self.depth += 1;
        if self.depth > 100 {
            return Err("too deep".into());
        }
        let v = match self.peek()? {
            b'{' => {
                self.i += 1;
                let mut m = BTreeMap::new();
                if self.peek()? == b'}' {
                    self.i += 1;
                } else {
                    loop {
                        let k = self.string()?;
                        self.eat(b':')?;
                        let v = self.value()?;
                        m.insert(k, v);
                        if self.peek()? == b',' {
                            self.i += 1;
                            self.ws();
                        } else {
                            self.eat(b'}')?;
                            break;
                        }
                    }
                }
                Value::Obj(m)
            }
            b'[' => {
                self.i += 1;
                let mut a = Vec::new();
                if self.peek()? == b']' {
                    self.i += 1;
                } else {
                    loop {
                        a.push(self.value()?);
                        if self.peek()? == b',' {
                            self.i += 1;
                        } else {
                            self.eat(b']')?;
                            break;
                        }
                    }
                }
                Value::Arr(a)
            }
            b'"' => Value::Str(self.string()?),
            _ => {
                let start = self.i;
                while self.i < self.b.len() && !matches!(self.b[self.i], b',' | b'}' | b']' | b' ' | b'\n' | b'\r' | b'\t') {
                    self.i += 1;
                }
                match std::str::from_utf8(&self.b[start..self.i]).map_err(|e| e.to_string())? {
                    "null" => Value::Null,
                    "true" => Value::Bool(true),
                    "false" => Value::Bool(false),
                    n if n.contains(['.', 'e', 'E']) => Value::Float(n.parse().map_err(|_| "bad number")?),
                    n => Value::Int(n.parse().map_err(|_| "bad number")?),
                }
            }
        };
        self.depth -= 1;
        Ok(v)
    }
}

pub fn parse(text: &str) -> Result<Value, String> {
    let mut p = Parser { b: text.as_bytes(), i: 0, depth: 0 };
    let v = p.value()?;
    p.ws();
    if p.i != p.b.len() {
        return Err("trailing data".into());
    }
    Ok(v)
}

fn escape(s: &str, out: &mut String) {
    out.push('"');
    for c in s.chars() {
        match c {
            '"' => out.push_str("\\\""),
            '\\' => out.push_str("\\\\"),
            '\n' => out.push_str("\\n"),
            '\r' => out.push_str("\\r"),
            '\t' => out.push_str("\\t"),
            c if (c as u32) < 0x20 => out.push_str(&format!("\\u{:04x}", c as u32)),
            c => out.push(c),
        }
    }
    out.push('"');
}

pub fn dump(v: &Value, out: &mut String) {
    match v {
        Value::Null => out.push_str("null"),
        Value::Bool(b) => out.push_str(if *b { "true" } else { "false" }),
        Value::Int(i) => out.push_str(&i.to_string()),
        Value::Float(f) if f.is_finite() => out.push_str(&format!("{f:?}")),
        Value::Float(_) => out.push_str("null"),
        Value::Str(s) => escape(s, out),
        Value::Arr(a) => {
            out.push('[');
            for (i, x) in a.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                dump(x, out);
            }
            out.push(']');
        }
        Value::Obj(m) => {
            out.push('{');
            for (i, (k, x)) in m.iter().enumerate() {
                if i > 0 {
                    out.push(',');
                }
                escape(k, out);
                out.push(':');
                dump(x, out);
            }
            out.push('}');
        }
    }
}
'''

MAIN = r'''//! Generated NDJSON dispatcher. Do not edit.
#![allow(dead_code, unused_imports, unused_variables, non_snake_case)]
mod bridge;
mod pfjson;
mod types;
mod units;

use pfjson::Value;
use std::collections::BTreeMap;
use std::io::{BufRead, Write};

fn obj(key: &str, v: Value) -> Value {
    let mut m = BTreeMap::new();
    m.insert(key.to_string(), v);
    Value::Obj(m)
}

fn handle(unit: &str, input: &Value) -> Value {
    match unit {
__ARMS__        _ => obj("crash", Value::Str("unknown unit".into())),
    }
}

fn main() {
    std::panic::set_hook(Box::new(|_| {}));
    let stdin = std::io::stdin();
    let out = std::io::stdout();
    for line in stdin.lock().lines() {
        let Ok(line) = line else { break };
        if line.trim().is_empty() {
            continue;
        }
        let (id, reply) = match pfjson::parse(&line) {
            Ok(Value::Obj(req)) => {
                let id = req.get("id").cloned().unwrap_or(Value::Null);
                let unit = match req.get("unit") {
                    Some(Value::Str(s)) => s.clone(),
                    _ => String::new(),
                };
                let input = req.get("input").cloned().unwrap_or(Value::Null);
                let reply = std::panic::catch_unwind(|| handle(&unit, &input))
                    .unwrap_or_else(|p| {
                        let msg = p.downcast_ref::<&str>().map(|s| s.to_string())
                            .or_else(|| p.downcast_ref::<String>().cloned())
                            .unwrap_or_else(|| "panic".into());
                        obj("crash", Value::Str(msg))
                    });
                (id, reply)
            }
            _ => (Value::Null, obj("crash", Value::Str("bad request".into()))),
        };
        let mut reply = match reply {
            Value::Obj(m) => m,
            _ => BTreeMap::new(),
        };
        reply.insert("id".into(), id);
        let mut text = String::new();
        pfjson::dump(&Value::Obj(reply), &mut text);
        let mut lock = out.lock();
        let _ = writeln!(lock, "{text}");
        let _ = lock.flush();
    }
}
'''


def type_text(ref: TypeRef) -> str:
    if ref.kind == "struct":
        base = ref.name
    elif ref.kind == "list":
        base = f"Vec<{type_text(ref.item)}>"
    elif ref.kind == "map":
        base = f"std::collections::BTreeMap<String, {type_text(ref.item)}>"
    else:
        base = {"int": "i64", "float": "f64", "string": "String", "bool": "bool", "enum": "String"}[ref.kind]
    return f"Option<{base}>" if ref.optional else base


def _decode(ref: TypeRef, v: str) -> str:
    """Expression of type Result<T, String> decoding `v: &Value`."""
    bare = TypeRef(ref.kind, False, ref.name, ref.item, ref.values)
    if ref.kind == "int":
        return f"match {v} {{ Value::Int(i) if i.unsigned_abs() <= 9007199254740991 => Ok(*i), _ => Err(\"int\".to_string()) }}"
    if ref.kind == "float":
        return f"match {v} {{ Value::Float(f) if f.is_finite() => Ok(*f), Value::Int(i) => Ok(*i as f64), _ => Err(\"float\".to_string()) }}"
    if ref.kind == "string":
        return f"match {v} {{ Value::Str(s) => Ok(s.clone()), _ => Err(\"string\".to_string()) }}"
    if ref.kind == "bool":
        return f"match {v} {{ Value::Bool(b) => Ok(*b), _ => Err(\"bool\".to_string()) }}"
    if ref.kind == "enum":
        arms = " | ".join(f'"{x}"' for x in ref.values)
        return f"match {v} {{ Value::Str(s) if matches!(s.as_str(), {arms}) => Ok(s.clone()), _ => Err(\"enum\".to_string()) }}"
    if ref.kind == "struct":
        return f"{ref.name}::from_value({v})"
    if ref.kind == "list":
        return (f"match {v} {{ Value::Arr(a) => a.iter().map(|x| {_decode(ref.item, 'x')})"
                f".collect::<Result<{type_text(bare)}, String>>(), _ => Err(\"list\".to_string()) }}")
    return (f"match {v} {{ Value::Obj(m) => m.iter().map(|(k, x)| ({_decode(ref.item, 'x')}).map(|t| (k.clone(), t)))"
            f".collect::<Result<{type_text(bare)}, String>>(), _ => Err(\"map\".to_string()) }}")


def _encode(ref: TypeRef, v: str, path: str = "$") -> str:
    """Expression of type Result<Value, String> encoding `v: &T`."""
    if ref.kind == "int":
        return (f"if ({v}).unsigned_abs() <= 9007199254740991 {{ Ok(Value::Int(*({v}))) }} "
                f"else {{ Err(format!(\"int out of wire range at {path}: {{}}\", *({v}))) }}")
    if ref.kind == "float":
        return (f"if ({v}).is_finite() {{ Ok(Value::Float(*({v}))) }} "
                f"else {{ Err(format!(\"non-finite float at {path}: {{}}\", *({v}))) }}")
    if ref.kind == "string":
        return f"Ok::<Value, String>(Value::Str(({v}).clone()))"
    if ref.kind == "bool":
        return f"Ok::<Value, String>(Value::Bool(*({v})))"
    if ref.kind == "enum":
        arms = " | ".join(f'"{x}"' for x in ref.values)
        return (f"if matches!(({v}).as_str(), {arms}) {{ Ok(Value::Str(({v}).clone())) }}"
                f" else {{ Err(format!(\"invalid enum value {{}}\", {v})) }}")
    if ref.kind == "struct":
        return f"({v}).to_value()"
    if ref.kind == "list":
        return f"({v}).iter().map(|x| {_encode(ref.item, 'x', path + '[]')}).collect::<Result<Vec<Value>, String>>().map(Value::Arr)"
    return (f"({v}).iter().map(|(k, x)| ({_encode(ref.item, 'x', path + '.*')}).map(|t| (k.clone(), t)))"
            f".collect::<Result<std::collections::BTreeMap<String, Value>, String>>().map(Value::Obj)")


def types_module(ws: Workspace) -> str:
    out = ["//! Generated data model and codecs. Do not edit.",
           "#![allow(dead_code, unused_imports, unused_variables, non_snake_case, clippy::all)]",
           "use crate::pfjson::Value;", "",
           "pub const WIRE_INT_MIN: i64 = -9007199254740991;",
           "pub const WIRE_INT_MAX: i64 = 9007199254740991;", ""]
    plain: set[str] = set()  # records of numbers and bools only, which pass by copy as their fields do
    for name in ws.type_order():
        fields = ws.fields(name)
        copy = all(r.kind in ("int", "float", "bool") or (r.kind == "struct" and r.name in plain) for _, r in fields)
        if copy:
            plain.add(name)
        derives = "Debug, Clone, Copy, PartialEq, Default" if copy else "Debug, Clone, PartialEq, Default"
        out += [f"#[derive({derives})]", f"pub struct {name} {{"]
        out += [f"    pub {f}: {type_text(r)}," for f, r in fields]
        out += ["}", "", f"impl {name} {{"]
        out += ["    pub fn from_value(v: &Value) -> Result<Self, String> {",
                "        let Value::Obj(m) = v else { return Err(\"object\".to_string()) };"]
        keys = " | ".join(f'"{f}"' for f, _ in fields) or '""'
        out.append(f"        if let Some(k) = m.keys().find(|k| !matches!(k.as_str(), {keys})) "
                   "{ return Err(format!(\"unknown field {k}\")); }")
        out.append(f"        Ok({name} {{")
        for f, r in fields:
            if r.optional:
                out.append(f'            {f}: match m.get("{f}") {{ None | Some(Value::Null) => None, '
                           f"Some(x) => Some(({_decode(r, 'x')})?) }},")
            else:
                out.append(f'            {f}: {{ let x = m.get("{f}").ok_or_else(|| "missing {f}".to_string())?; '
                           f"({_decode(r, 'x')})? }},")
        out += ["        })", "    }", "",
                "    pub fn to_value(&self) -> Result<Value, String> {",
                "        let mut m = std::collections::BTreeMap::new();"]
        for f, r in fields:
            if r.optional:
                out.append(f'        if let Some(x) = &self.{f} {{ m.insert("{f}".to_string(), ({_encode(r, "x", f"{name}.{f}")})?); }}')
            else:
                out.append(f'        m.insert("{f}".to_string(), ({_encode(r, f"&self.{f}", f"{name}.{f}")})?);')
        out += ["        Ok(Value::Obj(m))", "    }", "}", ""]
    return "\n".join(out)


def signature(ws: Workspace, unit: Unit) -> str:
    return f"pub fn {unit.name}(input: {unit.in_type}) -> Result<{unit.out_type}, &'static str>"


def import_line(ws: Workspace, unit: Unit, callee: str) -> str:
    if ws.units[callee].language == NAME:
        return f"use crate::units::{callee}::{callee};"
    return f"use crate::bridge::{callee};"


def unit_file(ws: Workspace, unit: Unit, body: str, imports: tuple[str, ...]) -> tuple[str, str]:
    head = ["#![allow(unused_imports, unused_variables, unused_mut, dead_code, non_snake_case, clippy::all)]",
            "use crate::types::*;", *[f"use {m};" for m in imports],
            *[import_line(ws, unit, c) for c in unit.callees], "", signature(ws, unit) + " {"]
    return f"{ROOT}/src/units/{unit.name}.rs", "\n".join(head) + "\n" + body.strip("\n").rstrip() + "\n}\n"


def sentinel_body(unit: Unit) -> str:
    return f"    std::process::exit(254) // polyfax_sentinel:{unit.uid}"


def bridge_module(ws: Workspace, commands: dict[str, list[str]]) -> str:
    out = ["//! Generated cross-language bridge. Do not edit.", "#![allow(dead_code, unused_imports)]",
           "use crate::pfjson::{dump, parse, Value};", "use crate::types::*;", "use std::io::Write;", ""]
    foreign = [u for u in ws.units.values() if u.language != NAME and u.language in commands]
    if foreign:
        out += [
            "fn call(argv: &[&str], unit: &str, input: Value) -> Result<Value, &'static str> {",
            "    let mut req = std::collections::BTreeMap::new();",
            "    req.insert(\"id\".to_string(), Value::Int(0));",
            "    req.insert(\"unit\".to_string(), Value::Str(unit.to_string()));",
            "    req.insert(\"input\".to_string(), input);",
            "    let mut line = String::new();",
            "    dump(&Value::Obj(req), &mut line);",
            "    line.push('\\n');",
            "    let mut child = std::process::Command::new(argv[0]).args(&argv[1..])",
            "        .stdin(std::process::Stdio::piped()).stdout(std::process::Stdio::piped())",
            "        .spawn().expect(\"bridge spawn\");",
            "    child.stdin.take().expect(\"stdin\").write_all(line.as_bytes()).expect(\"bridge write\");",
            "    let done = child.wait_with_output().expect(\"bridge wait\");",
            "    if done.status.code() == Some(254) { std::process::exit(254); }",
            "    let text = String::from_utf8(done.stdout).expect(\"bridge reply is not UTF-8\");",
            "    let Ok(Value::Obj(reply)) = parse(text.lines().last().unwrap_or(\"\")) else { panic!(\"bridge reply\") };",
            "    if let Some(v) = reply.get(\"ok\") { return Ok(v.clone()); }",
            "    if let Some(Value::Str(code)) = reply.get(\"err\") {",
            "        return Err(Box::leak(code.clone().into_boxed_str()));",
            "    }",
            "    panic!(\"bridge failure\")",
            "}", "",
        ]
    for unit in foreign:
        argv = ", ".join(f'"{a}"' for a in commands[unit.language])
        out += [f"pub {signature(ws, unit)[4:]} {{",
                f"    let v = call(&[{argv}], \"{unit.name}\", input.to_value().map_err(|_| \"E_SCHEMA\")?)?;",
                f"    {unit.out_type}::from_value(&v).map_err(|_| \"E_SCHEMA\")", "}", ""]
    return "\n".join(out)


def support_files(ws: Workspace, commands: dict[str, list[str]]) -> dict[str, str]:
    units = ws.units_for(NAME)
    arms = ""
    for u in units:
        arms += (f'        "{u.name}" => match types::{u.in_type}::from_value(input) {{\n'
                 f'            Err(e) => obj("err", Value::Str("E_SCHEMA".into())),\n'
                 f'            Ok(typed) => match units::{u.name}::{u.name}(typed) {{\n'
                 f'                Ok(out) => match out.to_value() {{ Ok(v) => obj("ok", v), '
                 f'Err(e) => obj("schema_violation", Value::Str(e)) }},\n'
                 f'                Err(code) => obj("err", Value::Str(code.to_string())),\n'
                 f"            }},\n        }},\n")
    return {
        f"{ROOT}/Cargo.toml": '[package]\nname = "pfx_rust"\nversion = "0.1.0"\nedition = "2021"\n\n[workspace]\n\n'
                              '[dependencies]\n\n[profile.dev]\ndebug = 0\noverflow-checks = true\n',
        f"{ROOT}/src/pfjson.rs": PFJSON,
        f"{ROOT}/src/types.rs": types_module(ws),
        f"{ROOT}/src/bridge.rs": bridge_module(ws, commands),
        f"{ROOT}/src/main.rs": MAIN.replace("__ARMS__", arms),
        f"{ROOT}/src/units/mod.rs": "".join(f"pub mod {u.name};\n" for u in units),
    }


def build_commands(ws: Workspace) -> list[list[str]]:
    return [["cargo", "build", "--offline", "--quiet", "--manifest-path", f"{ROOT}/Cargo.toml"]]


def artifact(target_dir: str) -> tuple[str, str]:
    return f"{target_dir}/debug/pfx_rust", "bin/pfx_rust"


def run_argv() -> list[str]:
    return ["bin/pfx_rust"]
