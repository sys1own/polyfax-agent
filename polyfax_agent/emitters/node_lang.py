"""TypeScript and JavaScript backends (Node, erasable syntax only for `--experimental-strip-types`)."""

from __future__ import annotations

import json
import textwrap

from polyfax_agent.emitters.model import TypeRef, Unit, Workspace

RUNTIME = '''// Generated codec runtime. Do not edit.
export const WIRE_INT_MIN = -9007199254740991;
export const WIRE_INT_MAX = 9007199254740991;
export class PolyError extends Error {
  code__T_DECL__;
  constructor(code__T_STR__) { super(code); this.code = code; }
}
export class SchemaViolation extends Error {}
export const SCHEMAS__T_ANY__ = __SCHEMAS__;

export function check(value__T_ANY__, schema__T_ANY__, path__T_STR__ = "$")__T_VOID__ {
  const kind = schema.type;
  const bad = () => { throw new SchemaViolation(path + ": bad " + kind); };
  if (kind === "integer") {
    if (!Number.isSafeInteger(value)) throw new SchemaViolation(path + ": int out of wire range: " + String(value));
  } else if (kind === "number") {
    if (typeof value !== "number" || !Number.isFinite(value)) throw new SchemaViolation(path + ": non-finite float: " + String(value));
  } else if (kind === "string") {
    if (typeof value !== "string" || (schema.enum && !schema.enum.includes(value))) bad();
    if (/[\\uD800-\\uDFFF]/u.test(value)) bad();  // with the u flag this finds only a lone surrogate
  } else if (kind === "boolean") {
    if (typeof value !== "boolean") bad();
  } else if (kind === "array") {
    if (!Array.isArray(value)) bad();
    value.forEach((item__T_ANY__, i__T_NUM__) => check(item, schema.items, path + "[" + i + "]"));
  } else if (kind === "object") {
    if (value === null || typeof value !== "object" || Array.isArray(value)) bad();
    for (const key of schema.required ?? []) {
      if (value[key] === undefined || value[key] === null) throw new SchemaViolation(path + "." + key + ": missing");
    }
    for (const [key, item] of Object.entries(value)) {
      const known = schema.properties && Object.hasOwn(schema.properties, key);
      if (!known) {
        if (schema.additionalProperties === false) throw new SchemaViolation(path + "." + key + ": not allowed");
        check(item, schema.additionalProperties, path + "." + key);
      } else if (item !== null && item !== undefined) {
        check(item, schema.properties[key], path + "." + key);
      }
    }
  }
}

export function toWire(value__T_ANY__)__T_ANY__ {
  if (Array.isArray(value)) return value.map(toWire);
  if (value !== null && typeof value === "object") {
    return Object.fromEntries(Object.entries(value).filter(([, v]) => v !== undefined && v !== null)
      .map(([k, v]) => [k, toWire(v)]));
  }
  return value;
}
'''

DISPATCH = '''// Generated NDJSON dispatcher. Do not edit.
import { PolyError, SchemaViolation, SCHEMAS, check, toWire } from "./pfruntime.__EXT__";
__IMPORTS__
const UNITS__T_ANY__ = { __UNITS__ };

function handle(request__T_ANY__)__T_ANY__ {
  const entry = UNITS[request.unit];
  if (!entry) return { crash: "unknown unit" };
  const [fn, inType, outType] = entry;
  try { check(request.input, SCHEMAS[inType]); } catch (e) { return { err: "E_SCHEMA" }; }
  try {
    const wire = toWire(fn(request.input));
    check(wire, SCHEMAS[outType]);
    return { ok: wire };
  } catch (e__T_ANY__) {
    if (e instanceof PolyError) return { err: e.code };
    if (e instanceof SchemaViolation) return { schema_violation: e.message };
    return { crash: String(e).slice(0, 300) };
  }
}

function serve(line__T_STR__)__T_VOID__ {
  if (!line.trim()) return;
  const request = JSON.parse(line);
  const reply = handle(request);
  reply.id = request.id;
  process.stdout.write(JSON.stringify(reply) + "\\n");
}

// NDJSON ends a record with "\\n" only. `readline` may also split on U+2028 and U+2029, which JSON leaves raw.
let pending = "";
process.stdin.setEncoding("utf8");
process.stdin.on("data", (chunk__T_STR__) => {
  const lines = (pending + chunk).split("\\n");
  pending = lines.pop() ?? "";
  lines.forEach(serve);
});
process.stdin.on("end", () => serve(pending));
'''

AMBIENT = '''// Generated ambient declarations so `tsc --noEmit` needs no @types/node.
declare const process: any;
declare const TextDecoder: any;
declare module "node:child_process";
'''


class NodeBackend:
    def __init__(self, typed: bool):
        self.typed = typed
        self.NAME = "typescript" if typed else "javascript"
        self.ROOT = "ts" if typed else "js"
        self.ext = "ts" if typed else "js"

    def _adapt(self, text: str) -> str:
        marks = {"__T_DECL__": ": string", "__T_STR__": ": string", "__T_ANY__": ": any", "__T_NUM__": ": number",
                 "__T_VOID__": ": void"}
        for mark, typed in marks.items():
            text = text.replace(mark, typed if self.typed else "")
        return text

    def type_text(self, ref: TypeRef) -> str:
        if ref.kind == "struct":
            base = ref.name
        elif ref.kind == "list":
            base = f"Array<{self.type_text(ref.item)}>"
        elif ref.kind == "map":
            base = f"Record<string, {self.type_text(ref.item)}>"
        elif ref.kind == "enum":
            base = " | ".join(f'"{v}"' for v in ref.values)
        else:
            base = {"int": "number", "float": "number", "string": "string", "bool": "boolean"}[ref.kind]
        return f"({base}) | undefined" if ref.optional else base

    def types_module(self, ws: Workspace) -> str:
        out = ["// Generated data model. Do not edit."]
        for name in ws.type_order():
            out.append(f"export interface {name} {{")
            out += [f"  {f}{'?' if r.optional else ''}: {self.type_text(r)};" for f, r in ws.fields(name)]
            out += ["}", ""]
        return "\n".join(out)

    def signature(self, ws: Workspace, unit: Unit) -> str:
        if self.typed:
            return f"export function {unit.name}(input: {unit.in_type}): {unit.out_type}"
        return f"export function {unit.name}(input)"

    def import_line(self, ws: Workspace, unit: Unit, callee: str) -> str:
        if ws.units[callee].language == self.NAME:
            return f'import {{ {callee} }} from "./{callee}.{self.ext}";'
        return f'import {{ {callee} }} from "../bridge.{self.ext}";'

    def unit_file(self, ws: Workspace, unit: Unit, body: str, imports: tuple[str, ...]) -> tuple[str, str]:
        head = [f'import * as {m.split(":")[-1]} from "{m}";' for m in imports]
        head.append(f'import {{ PolyError, WIRE_INT_MIN, WIRE_INT_MAX }} from "../pfruntime.{self.ext}";')
        if self.typed:
            names = ", ".join(sorted(ws.types))
            head.append(f'import type {{ {names} }} from "../types.ts";')
        head += [self.import_line(ws, unit, c) for c in unit.callees]
        text = textwrap.indent(textwrap.dedent(body.strip("\n")).rstrip(), "  ")
        return (f"{self.ROOT}/units/{unit.name}.{self.ext}",
                "\n".join(head) + f"\n\n{self.signature(ws, unit)} {{\n{text}\n}}\n")

    def sentinel_body(self, unit: Unit) -> str:
        # `process` is ambient `any`, so only the throw tells `tsc` that no value is missing here.
        return f'process.exit(254); throw new Error("polyfax sentinel"); // polyfax_sentinel:{unit.uid}'

    def bridge_module(self, ws: Workspace, commands: dict[str, list[str]]) -> str:
        t = self.typed
        out = ["// Generated cross-language bridge. Do not edit.", 'import * as cp from "node:child_process";',
               f'import {{ PolyError, toWire }} from "./pfruntime.{self.ext}";', ""]
        foreign = [u for u in ws.units.values() if u.language != self.NAME and u.language in commands]
        if foreign:
            out += [f"function call(argv{': string[]' if t else ''}, unit{': string' if t else ''}, "
                    f"value{': any' if t else ''}){': any' if t else ''} {{",
                    '  const line = JSON.stringify({ id: 0, unit, input: toWire(value) }) + "\\n";',
                    '  const done = cp.spawnSync(argv[0], argv.slice(1), { input: line });',
                    "  if (done.status === 254) process.exit(254);",
                    '  const text = new TextDecoder("utf-8", { fatal: true }).decode(done.stdout);  // a bad byte is an error',
                    '  const reply = JSON.parse(text.trim().split("\\n").pop());',
                    "  if (reply.ok !== undefined) return reply.ok;",
                    "  if (reply.err !== undefined) throw new PolyError(reply.err);",
                    '  throw new Error("bridge failure");', "}", ""]
        for unit in foreign:
            sig = f"(input{': any' if t else ''}){': any' if t else ''}"
            out += [f"export function {unit.name}{sig} {{",
                    f"  return call({json.dumps(commands[unit.language])}, {unit.name!r}, input);", "}", ""]
        return "\n".join(out)

    def support_files(self, ws: Workspace, commands: dict[str, list[str]]) -> dict[str, str]:
        schemas = json.dumps({name: ws.schema(name) for name in ws.types})
        units = ws.units_for(self.NAME)
        imports = "".join(f'import {{ {u.name} }} from "./units/{u.name}.{self.ext}";\n' for u in units)
        table = ", ".join(f'{u.name}: [{u.name}, "{u.in_type}", "{u.out_type}"]' for u in units)
        files = {
            f"{self.ROOT}/pfruntime.{self.ext}": self._adapt(RUNTIME).replace("__SCHEMAS__", schemas),
            f"{self.ROOT}/bridge.{self.ext}": self.bridge_module(ws, commands),
            f"{self.ROOT}/dispatch.{self.ext}": self._adapt(DISPATCH).replace("__EXT__", self.ext)
            .replace("__IMPORTS__", imports).replace("__UNITS__", table),
            f"{self.ROOT}/package.json": '{"type": "module"}\n',
        }
        if self.typed:
            files[f"{self.ROOT}/types.ts"] = self.types_module(ws)
            files[f"{self.ROOT}/ambient.d.ts"] = AMBIENT
            files[f"{self.ROOT}/tsconfig.json"] = json.dumps({
                "compilerOptions": {"noEmit": True, "strict": False, "target": "es2022", "module": "esnext",
                                    "moduleResolution": "bundler", "allowImportingTsExtensions": True,
                                    "lib": ["es2022"], "types": [], "skipLibCheck": True},
                "include": ["**/*.ts"]}, indent=1) + "\n"
        return files

    def build_commands(self, ws: Workspace) -> list[list[str]]:
        import shutil

        if self.typed and shutil.which("tsc"):
            return [["tsc", "-p", f"{self.ROOT}/tsconfig.json"]]
        files = [f"{self.ROOT}/units/{u.name}.{self.ext}" for u in ws.units_for(self.NAME)]
        flags = ["--experimental-strip-types"] if self.typed else []
        return [["node", *flags, "--check", f] for f in files]

    def run_argv(self) -> list[str]:
        flags = ["--experimental-strip-types", "--no-warnings"] if self.typed else ["--no-warnings"]
        return ["node", *flags, f"{self.ROOT}/dispatch.{self.ext}"]
