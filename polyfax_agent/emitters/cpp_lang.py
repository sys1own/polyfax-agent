"""C++20 backend (standard library and POSIX only)."""

from __future__ import annotations

import json
import textwrap

from polyfax_agent.emitters.model import TypeRef, Unit, Workspace

NAME = "cpp20"
ROOT = "cpp"

PFJSON = r'''// Generated std-only JSON. Do not edit.
#pragma once
#include <cerrno>
#include <charconv>
#include <cmath>
#include <cstdint>
#include <cstdlib>
#include <map>
#include <memory>
#include <optional>
#include <stdexcept>
#include <string>
#include <vector>

namespace pfj {

struct Value {
    enum Kind { Null, Bool, Int, Float, Str, Arr, Obj } kind = Null;
    bool b = false;
    std::int64_t i = 0;
    double f = 0;
    std::string s;
    std::vector<Value> a;
    std::map<std::string, Value> o;
    static Value boolean(bool v) { Value x; x.kind = Bool; x.b = v; return x; }
    static Value integer(std::int64_t v) { Value x; x.kind = Int; x.i = v; return x; }
    static Value number(double v) { Value x; x.kind = Float; x.f = v; return x; }
    static Value text(std::string v) { Value x; x.kind = Str; x.s = std::move(v); return x; }
    static Value array() { Value x; x.kind = Arr; return x; }
    static Value object() { Value x; x.kind = Obj; return x; }
};

struct Parser {
    const std::string& t;
    std::size_t i = 0;
    int depth = 0;
    void ws() { while (i < t.size() && (t[i] == ' ' || t[i] == '\n' || t[i] == '\r' || t[i] == '\t')) ++i; }
    char peek() { ws(); if (i >= t.size()) throw std::runtime_error("eof"); return t[i]; }
    void eat(char c) { if (peek() != c) throw std::runtime_error("unexpected"); ++i; }
    unsigned hex4() {
        unsigned v = 0;
        auto r = std::from_chars(t.data() + i, t.data() + i + 4, v, 16);
        if (i + 4 > t.size() || r.ptr != t.data() + i + 4) throw std::runtime_error("escape");
        i += 4;
        return v;
    }
    static void utf8(unsigned cp, std::string& out) {
        if (cp < 0x80) out += static_cast<char>(cp);
        else if (cp < 0x800) { out += static_cast<char>(0xC0 | (cp >> 6)); out += static_cast<char>(0x80 | (cp & 63)); }
        else if (cp < 0x10000) { out += static_cast<char>(0xE0 | (cp >> 12)); out += static_cast<char>(0x80 | ((cp >> 6) & 63)); out += static_cast<char>(0x80 | (cp & 63)); }
        else { out += static_cast<char>(0xF0 | (cp >> 18)); out += static_cast<char>(0x80 | ((cp >> 12) & 63)); out += static_cast<char>(0x80 | ((cp >> 6) & 63)); out += static_cast<char>(0x80 | (cp & 63)); }
    }
    std::string string() {
        eat('"');
        std::string out;
        while (true) {
            if (i >= t.size()) throw std::runtime_error("eof");
            char c = t[i++];
            if (c == '"') return out;
            if (c != '\\') { out += c; continue; }
            char e = t.at(i++);
            switch (e) {
                case 'b': out += '\b'; break;
                case 'f': out += '\f'; break;
                case 'n': out += '\n'; break;
                case 'r': out += '\r'; break;
                case 't': out += '\t'; break;
                case 'u': {
                    unsigned cp = hex4();
                    if (cp >= 0xD800 && cp < 0xDC00) { i += 2; unsigned lo = hex4(); cp = 0x10000 + ((cp - 0xD800) << 10) + (lo - 0xDC00); }
                    utf8(cp, out);
                    break;
                }
                default: out += e;
            }
        }
    }
    static double real(const std::string& w) {
        // strtod, not stod: stod throws out_of_range for a subnormal such as 1e-308, which is a finite double.
        if (w.empty() || w[0] == '+' || w.find_first_not_of("0123456789+-.eE") != std::string::npos)
            throw std::runtime_error("number");
        errno = 0;
        char* end = nullptr;
        const double val = std::strtod(w.c_str(), &end);
        // ERANGE with a finite result is underflow (a subnormal or zero). Only overflow is infinite.
        if (end != w.c_str() + w.size() || !std::isfinite(val) || (errno != 0 && errno != ERANGE))
            throw std::runtime_error("number");
        return val;
    }
    Value value() {
        if (++depth > 100) throw std::runtime_error("depth");
        Value v;
        char c = peek();
        if (c == '{') {
            ++i;
            v = Value::object();
            if (peek() != '}') {
                while (true) {
                    std::string k = string();
                    eat(':');
                    v.o[k] = value();
                    if (peek() == ',') { ++i; ws(); continue; }
                    break;
                }
            }
            eat('}');
        } else if (c == '[') {
            ++i;
            v = Value::array();
            if (peek() != ']') {
                while (true) {
                    v.a.push_back(value());
                    if (peek() == ',') { ++i; continue; }
                    break;
                }
            }
            eat(']');
        } else if (c == '"') {
            v = Value::text(string());
        } else {
            std::size_t start = i;
            while (i < t.size() && std::string(",}] \n\r\t").find(t[i]) == std::string::npos) ++i;
            std::string w = t.substr(start, i - start);
            if (w == "null") {
            } else if (w == "true" || w == "false") {
                v = Value::boolean(w == "true");
            } else if (w.find_first_of(".eE") != std::string::npos) {
                v = Value::number(real(w));
            } else {
                std::int64_t n = 0;
                auto r = std::from_chars(w.data(), w.data() + w.size(), n);
                if (r.ec != std::errc() || r.ptr != w.data() + w.size()) throw std::runtime_error("number");
                v = Value::integer(n);
            }
        }
        --depth;
        return v;
    }
};

inline Value parse(const std::string& text) {
    Parser p{text};
    Value v = p.value();
    p.ws();
    if (p.i != text.size()) throw std::runtime_error("trailing");
    return v;
}

// The wire is UTF-8. A body that cut a character apart must not send the pieces on.
struct Utf8Error : std::runtime_error {
    Utf8Error() : std::runtime_error("string is not valid UTF-8") {}
};

inline bool utf8_valid(const std::string& s) {
    const std::size_t n = s.size();
    for (std::size_t i = 0; i < n;) {
        const unsigned char c = static_cast<unsigned char>(s[i]);
        if (c < 0x80) { ++i; continue; }
        std::size_t len = 0;
        unsigned cp = 0, low = 0;
        if ((c & 0xE0) == 0xC0) { len = 2; cp = c & 0x1F; low = 0x80; }
        else if ((c & 0xF0) == 0xE0) { len = 3; cp = c & 0x0F; low = 0x800; }
        else if ((c & 0xF8) == 0xF0) { len = 4; cp = c & 0x07; low = 0x10000; }
        else return false;
        if (i + len > n) return false;
        for (std::size_t k = 1; k < len; ++k) {
            const unsigned char next = static_cast<unsigned char>(s[i + k]);
            if ((next & 0xC0) != 0x80) return false;
            cp = (cp << 6) | (next & 0x3F);
        }
        if (cp < low || cp > 0x10FFFF || (cp >= 0xD800 && cp <= 0xDFFF)) return false;
        i += len;
    }
    return true;
}

inline void escape(const std::string& s, std::string& out) {
    if (!utf8_valid(s)) throw Utf8Error();
    out += '"';
    for (unsigned char c : s) {
        if (c == '"') out += "\\\"";
        else if (c == '\\') out += "\\\\";
        else if (c == '\n') out += "\\n";
        else if (c < 0x20) { static const char* h = "0123456789abcdef"; out += "\\u00"; out += h[c >> 4]; out += h[c & 15]; }
        else out += static_cast<char>(c);
    }
    out += '"';
}

inline void dump(const Value& v, std::string& out) {
    switch (v.kind) {
        case Value::Null: out += "null"; break;
        case Value::Bool: out += v.b ? "true" : "false"; break;
        case Value::Int: out += std::to_string(v.i); break;
        case Value::Float: {
            if (!std::isfinite(v.f)) { out += "null"; break; }
            char buf[64];
            auto r = std::to_chars(buf, buf + sizeof buf, v.f);
            std::string s(buf, r.ptr);
            if (s.find_first_of(".eE") == std::string::npos) s += ".0";
            out += s;
            break;
        }
        case Value::Str: escape(v.s, out); break;
        case Value::Arr: {
            out += '[';
            for (std::size_t k = 0; k < v.a.size(); ++k) { if (k) out += ','; dump(v.a[k], out); }
            out += ']';
            break;
        }
        case Value::Obj: {
            out += '{';
            bool first = true;
            for (const auto& [k, x] : v.o) { if (!first) out += ','; first = false; escape(k, out); out += ':'; dump(x, out); }
            out += '}';
            break;
        }
    }
}

}  // namespace pfj

struct PolyError : std::runtime_error {
    explicit PolyError(const std::string& code) : std::runtime_error(code) {}
};
struct SchemaError : std::runtime_error {
    explicit SchemaError(const std::string& what) : std::runtime_error(what) {}
};
'''


def type_text(ref: TypeRef) -> str:
    if ref.kind == "struct":
        base = ref.name
    elif ref.kind == "list":
        base = f"std::vector<{type_text(ref.item)}>"
    elif ref.kind == "map":
        base = f"std::map<std::string, {type_text(ref.item)}>"
    else:
        base = {"int": "std::int64_t", "float": "double", "string": "std::string", "bool": "bool",
                "enum": "std::string"}[ref.kind]
    return f"std::optional<{base}>" if ref.optional else base


def _decode(ref: TypeRef, v: str) -> str:
    bare = TypeRef(ref.kind, False, ref.name, ref.item, ref.values)
    if ref.kind == "int":
        return f"dec_int({v})"
    if ref.kind == "float":
        return f"dec_float({v})"
    if ref.kind == "string":
        return f"dec_string({v})"
    if ref.kind == "bool":
        return f"dec_bool({v})"
    if ref.kind == "enum":
        values = ", ".join(json.dumps(x) for x in ref.values)
        return f"dec_enum({v}, {{{values}}})"
    if ref.kind == "struct":
        return f"{ref.name}::from_value({v})"
    if ref.kind == "list":
        return (f"[&](const pfj::Value& y) {{ want(y, pfj::Value::Arr); {type_text(bare)} r; "
                f"for (const auto& x : y.a) r.push_back({_decode(ref.item, 'x')}); return r; }}({v})")
    return (f"[&](const pfj::Value& y) {{ want(y, pfj::Value::Obj); {type_text(bare)} r; "
            f"for (const auto& [k, x] : y.o) r[k] = {_decode(ref.item, 'x')}; return r; }}({v})")


def _encode(ref: TypeRef, v: str, path: str = "$") -> str:
    if ref.kind == "int":
        return f'enc_int({v}, "{path}")'
    if ref.kind == "float":
        return f'enc_float({v}, "{path}")'
    if ref.kind == "string":
        return f"pfj::Value::text({v})"
    if ref.kind == "bool":
        return f"pfj::Value::boolean({v})"
    if ref.kind == "enum":
        values = ", ".join(json.dumps(x) for x in ref.values)
        return f"pfj::Value::text(dec_enum(pfj::Value::text({v}), {{{values}}}))"
    if ref.kind == "struct":
        return f"({v}).to_value()"
    if ref.kind == "list":
        return (f"[&](const auto& y) {{ pfj::Value r = pfj::Value::array(); "
                f"for (const auto& x : y) r.a.push_back({_encode(ref.item, 'x', path + '[]')}); return r; }}({v})")
    return (f"[&](const auto& y) {{ pfj::Value r = pfj::Value::object(); "
            f"for (const auto& [k, x] : y) r.o[k] = {_encode(ref.item, 'x', path + '.*')}; return r; }}({v})")


HELPERS = '''inline constexpr std::int64_t WIRE_INT_MIN = -9007199254740991LL;
inline constexpr std::int64_t WIRE_INT_MAX = 9007199254740991LL;
inline void want(const pfj::Value& v, pfj::Value::Kind k) { if (v.kind != k) throw SchemaError("kind"); }
inline std::int64_t dec_int(const pfj::Value& v) {
    want(v, pfj::Value::Int);
    if (v.i > WIRE_INT_MAX || v.i < WIRE_INT_MIN) throw SchemaError("int out of wire range");
    return v.i;
}
inline pfj::Value enc_int(std::int64_t i, const char* path = "$") {
    if (i > WIRE_INT_MAX || i < WIRE_INT_MIN)
        throw SchemaError(std::string("int out of wire range at ") + path + ": " + std::to_string(i));
    return pfj::Value::integer(i);
}
inline double dec_float(const pfj::Value& v) {
    if (v.kind == pfj::Value::Int) return static_cast<double>(v.i);
    want(v, pfj::Value::Float);
    if (!std::isfinite(v.f)) throw SchemaError("non-finite float");
    return v.f;
}
inline pfj::Value enc_float(double f, const char* path = "$") {
    if (!std::isfinite(f)) throw SchemaError(std::string("non-finite float at ") + path);
    return pfj::Value::number(f);
}
inline std::string dec_string(const pfj::Value& v) { want(v, pfj::Value::Str); return v.s; }
inline bool dec_bool(const pfj::Value& v) { want(v, pfj::Value::Bool); return v.b; }
inline std::string dec_enum(const pfj::Value& v, std::initializer_list<const char*> values) {
    want(v, pfj::Value::Str);
    for (const char* x : values) if (v.s == x) return v.s;
    throw SchemaError("enum");
}
'''


def types_header(ws: Workspace) -> str:
    out = ["// Generated data model and codecs. Do not edit.", "#pragma once", "#include <algorithm>",
           '#include "pfjson.hpp"', "", HELPERS]
    for name in ws.type_order():
        fields = ws.fields(name)
        out.append(f"struct {name} {{")
        out += [f"    {type_text(r)} {f}{{}};" for f, r in fields]
        out += [f"    static {name} from_value(const pfj::Value& v) {{", "        want(v, pfj::Value::Obj);"]
        keys = " || ".join(f'k == "{f}"' for f, _ in fields) or "false"
        out.append(f'        for (const auto& [k, x] : v.o) {{ if (!({keys})) throw SchemaError("unknown field"); }}')
        out.append(f"        {name} r;")
        for f, r in fields:
            get = f'v.o.find("{f}")'
            if r.optional:
                out.append(f"        {{ auto it = {get}; if (it != v.o.end() && it->second.kind != pfj::Value::Null) "
                           f"r.{f} = {_decode(r, 'it->second')}; }}")
            else:
                out.append(f'        {{ auto it = {get}; if (it == v.o.end()) throw SchemaError("missing {f}"); '
                           f"r.{f} = {_decode(r, 'it->second')}; }}")
        out += ["        return r;", "    }", "    pfj::Value to_value() const {",
                "        pfj::Value m = pfj::Value::object();"]
        for f, r in fields:
            if r.optional:
                out.append(f'        if ({f}) m.o["{f}"] = {_encode(r, "(*" + f + ")", f"{name}.{f}")};')
            else:
                out.append(f'        m.o["{f}"] = {_encode(r, f, f"{name}.{f}")};')
        out += ["        return m;", "    }", "};", ""]
    return "\n".join(out)


def signature(ws: Workspace, unit: Unit) -> str:
    return f"{unit.out_type} {unit.name}(const {unit.in_type}& input)"


def unit_file(ws: Workspace, unit: Unit, body: str, imports: tuple[str, ...]) -> tuple[str, str]:
    head = [*[f"#include <{m}>" for m in imports], '#include "../units.hpp"', "", signature(ws, unit) + " {"]
    text = textwrap.indent(textwrap.dedent(body.strip("\n")).rstrip(), "    ")
    # A body may call its records In and Out, as the signature line in the compiler's instructions does.
    aliases = "".join(f"    using {alias} [[maybe_unused]] = {record};\n"
                      for alias, record in (("In", unit.in_type), ("Out", unit.out_type)) if alias not in ws.types)
    return f"{ROOT}/units/{unit.name}.cpp", "\n".join(head) + f"\n{aliases}{text}\n}}\n"


def sentinel_body(unit: Unit) -> str:
    return f"std::_Exit(254); // polyfax_sentinel:{unit.uid}"


BRIDGE_HEAD = '''// Generated cross-language bridge. Do not edit.
#include <sys/wait.h>
#include <unistd.h>
#include <cstdlib>
#include "units.hpp"

static pfj::Value pfx_call(const std::vector<std::string>& argv, const std::string& unit, const pfj::Value& input) {
    pfj::Value req = pfj::Value::object();
    req.o["id"] = pfj::Value::integer(0);
    req.o["unit"] = pfj::Value::text(unit);
    req.o["input"] = input;
    std::string line;
    pfj::dump(req, line);
    line += '\\n';
    int in[2], out[2];
    if (pipe(in) != 0 || pipe(out) != 0) throw std::runtime_error("pipe");
    pid_t pid = fork();
    if (pid == 0) {
        dup2(in[0], 0);
        dup2(out[1], 1);
        close(in[1]);
        close(out[0]);
        std::vector<char*> args;
        for (const auto& a : argv) args.push_back(const_cast<char*>(a.c_str()));
        args.push_back(nullptr);
        execvp(args[0], args.data());
        std::_Exit(127);
    }
    close(in[0]);
    close(out[1]);
    if (write(in[1], line.data(), line.size()) != static_cast<ssize_t>(line.size())) throw std::runtime_error("write");
    close(in[1]);
    std::string text;
    char buf[4096];
    ssize_t n;
    while ((n = read(out[0], buf, sizeof buf)) > 0) text.append(buf, static_cast<std::size_t>(n));
    close(out[0]);
    int status = 0;
    waitpid(pid, &status, 0);
    if (WIFEXITED(status) && WEXITSTATUS(status) == 254) std::_Exit(254);
    while (!text.empty() && text.back() == '\\n') text.pop_back();
    pfj::Value reply = pfj::parse(text.substr(text.find_last_of('\\n') + 1));
    if (reply.o.count("ok")) return reply.o.at("ok");
    if (reply.o.count("err")) throw PolyError(reply.o.at("err").s);
    throw std::runtime_error("bridge failure");
}
'''


def support_files(ws: Workspace, commands: dict[str, list[str]]) -> dict[str, str]:
    mine = ws.units_for(NAME)
    foreign = [u for u in ws.units.values() if u.language != NAME and u.language in commands]
    declarations = ["// Generated declarations. Do not edit.", "#pragma once", "#include <cstdlib>",
                    '#include "types.hpp"', ""]
    declarations += [signature(ws, u) + ";" for u in [*mine, *foreign]]
    bridge = [BRIDGE_HEAD]
    for unit in foreign:
        argv = ", ".join(json.dumps(a) for a in commands[unit.language])
        bridge += [f"{signature(ws, unit)} {{",
                   f'    return {unit.out_type}::from_value(pfx_call({{{argv}}}, "{unit.name}", input.to_value()));',
                   "}"]
    arms = ""
    for u in mine:
        arms += (f'    if (unit == "{u.name}") {{\n        {u.in_type} typed;\n'
                 f"        try {{ typed = {u.in_type}::from_value(input); }} "
                 f'catch (const SchemaError&) {{ return one("err", pfj::Value::text("E_SCHEMA")); }}\n'
                 f'        try {{ return one("ok", {u.name}(typed).to_value()); }}\n'
                 f'        catch (const PolyError& e) {{ return one("err", pfj::Value::text(e.what())); }}\n'
                 f'        catch (const SchemaError& e) {{ return one("schema_violation", pfj::Value::text(e.what())); }}\n'
                 f"    }}\n")
    main = ('// Generated NDJSON dispatcher. Do not edit.\n#include <iostream>\n#include "units.hpp"\n\n'
            "static pfj::Value one(const char* key, pfj::Value v) {\n"
            "    pfj::Value m = pfj::Value::object();\n    m.o[key] = std::move(v);\n    return m;\n}\n\n"
            "static pfj::Value handle(const std::string& unit, const pfj::Value& input) {\n" + arms +
            '    return one("crash", pfj::Value::text("unknown unit"));\n}\n\n'
            "int main() {\n    std::string line;\n    while (std::getline(std::cin, line)) {\n"
            "        if (line.empty()) continue;\n        pfj::Value reply, id;\n        try {\n"
            "            pfj::Value req = pfj::parse(line);\n            id = req.o[\"id\"];\n"
            '            reply = handle(req.o["unit"].s, req.o["input"]);\n'
            "        } catch (const pfj::Utf8Error& e) {\n"
            '            reply = one("schema_violation", pfj::Value::text(e.what()));\n'
            "        } catch (const std::exception& e) {\n"
            '            reply = one("crash", pfj::Value::text(e.what()));\n        }\n'
            '        reply.o["id"] = id;\n        std::string out;\n        try {\n'
            "            pfj::dump(reply, out);\n        } catch (const pfj::Utf8Error& e) {\n"
            '            reply = one("schema_violation", pfj::Value::text(e.what()));\n'
            '            reply.o["id"] = id;\n            out.clear();\n            pfj::dump(reply, out);\n'
            "        }\n"
            '        std::cout << out << "\\n" << std::flush;\n    }\n}\n')
    return {
        f"{ROOT}/pfjson.hpp": PFJSON,
        f"{ROOT}/types.hpp": types_header(ws),
        f"{ROOT}/units.hpp": "\n".join(declarations) + "\n",
        f"{ROOT}/bridge.cpp": "\n".join(bridge) + "\n",
        f"{ROOT}/main.cpp": main,
    }


def build_commands(ws: Workspace, compiler: str = "g++") -> list[list[str]]:
    sources = [f"{ROOT}/main.cpp", f"{ROOT}/bridge.cpp", *[f"{ROOT}/units/{u.name}.cpp" for u in ws.units_for(NAME)]]
    return [[compiler, "-std=c++20", "-O0", "-fwrapv", "-ffp-contract=off", "-o", "bin/pfx_cpp", *sources]]


def run_argv() -> list[str]:
    return ["bin/pfx_cpp"]
