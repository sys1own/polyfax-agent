"""Go backend (standard library only)."""

from __future__ import annotations

import json
import textwrap

from polyfax_agent.emitters.model import TypeRef, Unit, Workspace

NAME = "go"
ROOT = "go"

RUNTIME = '''// Code generated. DO NOT EDIT.
package main

import (
	"bufio"
	"bytes"
	"encoding/json"
	"fmt"
	"math"
	"os"
	"os/exec"
	"reflect"
	"strings"
	"unicode/utf8"
)

const WIRE_INT_MIN int64 = -9007199254740991
const WIRE_INT_MAX int64 = 9007199254740991

var _ = exec.Command

type polyError string

func (e polyError) Error() string { return string(e) }

// PolyError builds a typed error carrying a wire error code.
func PolyError(code string) error { return polyError(code) }

var schemas map[string]any

func init() {
	if err := json.Unmarshal([]byte(__SCHEMAS__), &schemas); err != nil {
		panic(err)
	}
}

func check(value any, schema map[string]any, path string) error {
	bad := fmt.Errorf("%s: schema violation", path)
	switch schema["type"] {
	case "integer":
		n, ok := value.(json.Number)
		if !ok {
			return bad
		}
		i, err := n.Int64()
		if err != nil || i > WIRE_INT_MAX || i < WIRE_INT_MIN {
			return fmt.Errorf("%s: int out of wire range: %s", path, n.String())
		}
	case "number":
		n, ok := value.(json.Number)
		if !ok {
			return bad
		}
		f, err := n.Float64()
		if err != nil || math.IsNaN(f) || math.IsInf(f, 0) {
			return fmt.Errorf("%s: non-finite float: %s", path, n.String())
		}
	case "string":
		s, ok := value.(string)
		if !ok {
			return bad
		}
		if values, has := schema["enum"].([]any); has {
			for _, v := range values {
				if v == s {
					return nil
				}
			}
			return bad
		}
	case "boolean":
		if _, ok := value.(bool); !ok {
			return bad
		}
	case "array":
		items, ok := value.([]any)
		if !ok {
			return bad
		}
		for i, item := range items {
			if err := check(item, schema["items"].(map[string]any), fmt.Sprintf("%s[%d]", path, i)); err != nil {
				return err
			}
		}
	case "object":
		object, ok := value.(map[string]any)
		if !ok {
			return bad
		}
		if required, has := schema["required"].([]any); has {
			for _, key := range required {
				if object[key.(string)] == nil {
					return bad
				}
			}
		}
		properties, _ := schema["properties"].(map[string]any)
		for key, item := range object {
			sub, known := properties[key].(map[string]any)
			if !known {
				extra, has := schema["additionalProperties"].(map[string]any)
				if !has {
					return bad
				}
				sub = extra
			}
			if item == nil {
				continue
			}
			if err := check(item, sub, path+"."+key); err != nil {
				return err
			}
		}
	}
	return nil
}

// encoding/json replaces invalid UTF-8 with U+FFFD without saying so, so strings are checked before it sees them.
type textError string

func (e textError) Error() string { return string(e) }

const notUTF8 = textError("string is not valid UTF-8")

func validText(v reflect.Value) bool {
	switch v.Kind() {
	case reflect.String:
		return utf8.ValidString(v.String())
	case reflect.Pointer, reflect.Interface:
		return v.IsNil() || validText(v.Elem())
	case reflect.Struct:
		for i := 0; i < v.NumField(); i++ {
			if !validText(v.Field(i)) {
				return false
			}
		}
	case reflect.Slice, reflect.Array:
		for i := 0; i < v.Len(); i++ {
			if !validText(v.Index(i)) {
				return false
			}
		}
	case reflect.Map:
		for entry := v.MapRange(); entry.Next(); {
			if !validText(entry.Key()) || !validText(entry.Value()) {
				return false
			}
		}
	}
	return true
}

func decodeGeneric(data []byte) (any, error) {
	d := json.NewDecoder(bytes.NewReader(data))
	d.UseNumber()
	var out any
	err := d.Decode(&out)
	return out, err
}

func run[I any, O any](raw json.RawMessage, in, out string, fn func(I) (O, error)) (reply map[string]any) {
	defer func() {
		if r := recover(); r != nil {
			reply = map[string]any{"crash": fmt.Sprint(r)}
		}
	}()
	generic, err := decodeGeneric(raw)
	if err != nil || check(generic, schemas[in].(map[string]any), "$") != nil {
		return map[string]any{"err": "E_SCHEMA"}
	}
	var typed I
	if err := json.Unmarshal(raw, &typed); err != nil {
		return map[string]any{"err": "E_SCHEMA"}
	}
	result, err := fn(typed)
	if err != nil {
		if code, ok := err.(polyError); ok {
			return map[string]any{"err": string(code)}
		}
		if bad, ok := err.(textError); ok {
			return map[string]any{"schema_violation": string(bad)}
		}
		return map[string]any{"crash": err.Error()}
	}
	if !validText(reflect.ValueOf(result)) {
		return map[string]any{"schema_violation": string(notUTF8)}
	}
	encoded, err := json.Marshal(result)
	if err != nil {
		return map[string]any{"schema_violation": err.Error()}
	}
	wire, _ := decodeGeneric(encoded)
	if err := check(wire, schemas[out].(map[string]any), "$"); err != nil {
		return map[string]any{"schema_violation": err.Error()}
	}
	return map[string]any{"ok": wire}
}

func bridgeCall[O any](argv []string, unit string, input any) (O, error) {
	var out O
	if !validText(reflect.ValueOf(input)) {
		return out, notUTF8
	}
	line, _ := json.Marshal(map[string]any{"id": 0, "unit": unit, "input": input})
	command := exec.Command(argv[0], argv[1:]...)
	command.Stdin = strings.NewReader(string(line) + "\\n")
	stdout, err := command.Output()
	if exit, ok := err.(*exec.ExitError); ok && exit.ExitCode() == 254 {
		os.Exit(254)
	}
	if !utf8.Valid(stdout) {
		return out, notUTF8
	}
	lines := strings.Split(strings.TrimSpace(string(stdout)), "\\n")
	var reply struct {
		Ok  json.RawMessage `json:"ok"`
		Err string          `json:"err"`
	}
	if err := json.Unmarshal([]byte(lines[len(lines)-1]), &reply); err != nil {
		panic("bridge reply")
	}
	if reply.Err != "" {
		return out, PolyError(reply.Err)
	}
	if reply.Ok == nil {
		panic("bridge failure")
	}
	return out, json.Unmarshal(reply.Ok, &out)
}

func main() {
	scanner := bufio.NewScanner(os.Stdin)
	scanner.Buffer(make([]byte, 1<<20), 1<<24)
	for scanner.Scan() {
		if len(bytes.TrimSpace(scanner.Bytes())) == 0 {
			continue
		}
		var request struct {
			ID    any             `json:"id"`
			Unit  string          `json:"unit"`
			Input json.RawMessage `json:"input"`
		}
		if err := json.Unmarshal(scanner.Bytes(), &request); err != nil {
			continue
		}
		reply := handle(request.Unit, request.Input)
		reply["id"] = request.ID
		encoded, _ := json.Marshal(reply)
		fmt.Println(string(encoded))
	}
}
'''


def _field(name: str) -> str:
    return "".join(part.title() for part in name.split("_")) or "F"


def type_text(ref: TypeRef) -> str:
    if ref.kind == "struct":
        base = ref.name
    elif ref.kind == "list":
        base = f"[]{type_text(ref.item)}"
    elif ref.kind == "map":
        base = f"map[string]{type_text(ref.item)}"
    else:
        base = {"int": "int64", "float": "float64", "string": "string", "bool": "bool", "enum": "string"}[ref.kind]
    return f"*{base}" if ref.optional and ref.kind not in ("list", "map") else base


def types_module(ws: Workspace) -> str:
    out = ["// Code generated. DO NOT EDIT.", "package main", ""]
    for name in ws.type_order():
        out.append(f"type {name} struct {{")
        for f, r in ws.fields(name):
            tag = f"{f},omitempty" if r.optional else f
            out.append(f'\t{_field(f)} {type_text(r)} `json:"{tag}"`')
        out += ["}", ""]
    return "\n".join(out)


def signature(ws: Workspace, unit: Unit) -> str:
    return f"func {unit.name}(input {unit.in_type}) ({unit.out_type}, error)"


def unit_file(ws: Workspace, unit: Unit, body: str, imports: tuple[str, ...]) -> tuple[str, str]:
    head = ["package main", ""]
    head += [f'import "{m}"' for m in imports]
    text = textwrap.indent(textwrap.dedent(body.strip("\n")).rstrip(), "\t")
    return f"{ROOT}/unit_{unit.name}.go", "\n".join(head) + f"\n{signature(ws, unit)} {{\n{text}\n}}\n"


def sentinel_body(unit: Unit) -> str:
    return f'println("polyfax_sentinel:{unit.uid}")\nbridgeExit()\nvar out {unit.out_type}\nreturn out, nil'


def support_files(ws: Workspace, commands: dict[str, list[str]]) -> dict[str, str]:
    schemas = json.dumps(json.dumps({name: ws.schema(name) for name in ws.types}))
    bridge = ["// Code generated. DO NOT EDIT.", "package main", "", 'import "os"', "",
              "func bridgeExit() { os.Exit(254) }", ""]
    for unit in ws.units.values():
        if unit.language != NAME and unit.language in commands:
            argv = ", ".join(json.dumps(a) for a in commands[unit.language])
            bridge += [f"{signature(ws, unit)} {{",
                       f'\treturn bridgeCall[{unit.out_type}]([]string{{{argv}}}, "{unit.name}", input)', "}", ""]
    handle = ["// Code generated. DO NOT EDIT.", "package main", "", 'import "encoding/json"', "",
              "func handle(unit string, raw json.RawMessage) map[string]any {", "\tswitch unit {"]
    for u in ws.units_for(NAME):
        handle += [f'\tcase "{u.name}":', f'\t\treturn run(raw, "{u.in_type}", "{u.out_type}", {u.name})']
    handle += ["\t}", '\treturn map[string]any{"crash": "unknown unit"}', "}", ""]
    return {
        f"{ROOT}/go.mod": "module pfx\n\ngo 1.22\n",
        f"{ROOT}/runtime.go": RUNTIME.replace("__SCHEMAS__", schemas),
        f"{ROOT}/types.go": types_module(ws),
        f"{ROOT}/bridge.go": "\n".join(bridge),
        f"{ROOT}/handle.go": "\n".join(handle),
    }


def build_commands(ws: Workspace) -> list[list[str]]:
    return [["go", "build", "-C", ROOT, "-o", "../bin/pfx_go", "."]]


def run_argv() -> list[str]:
    return ["bin/pfx_go"]
