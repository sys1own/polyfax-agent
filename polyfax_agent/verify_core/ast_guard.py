"""Polyglot tree-sitter purity guard and lookup-table heuristic over synthesized unit bodies."""

from __future__ import annotations

import importlib
import re
from functools import cache
from typing import Any

from tree_sitter import Language, Node, Parser

_GRAMMARS = {
    "python": ("tree_sitter_python", "language"),
    "rust": ("tree_sitter_rust", "language"),
    "typescript": ("tree_sitter_typescript", "language_typescript"),
    "javascript": ("tree_sitter_javascript", "language"),
    "cpp20": ("tree_sitter_cpp", "language"),
    "go": ("tree_sitter_go", "language"),
}
_WRAP = {
    "python": ("", ""),
    "rust": ("fn _pf() {\n", "\n}\n"),
    "typescript": ("function _pf() {\n", "\n}\n"),
    "javascript": ("function _pf() {\n", "\n}\n"),
    "cpp20": ("void _pf() {\n", "\n}\n"),
    "go": ("package p\nfunc _pf() {\n", "\n}\n"),
}

PYTHON_MODULES = frozenset("""
math itertools functools collections dataclasses typing re heapq bisect hashlib hmac json datetime decimal
fractions enum string struct base64 copy operator textwrap unicodedata zlib binascii statistics
""".split())

FORBIDDEN_NAMES = {
    "python": {"eval", "exec", "compile", "__import__", "open", "input_", "globals", "locals", "vars", "getattr",
               "setattr", "delattr", "breakpoint", "exit", "quit", "memoryview"},
    "rust": {"asm", "include_str", "include_bytes", "include", "env", "option_env", "todo", "unimplemented",
             "polyfax_sentinel"},
    "typescript": {"eval", "Function", "require", "process", "globalThis", "global", "fetch", "XMLHttpRequest",
                   "WebSocket", "Deno", "Bun", "Reflect", "WebAssembly", "Proxy"},
    "cpp20": {"system", "popen", "fork", "execve", "execl", "execv", "execvp", "socket", "connect", "dlopen",
              "ofstream", "fstream", "fopen", "remove", "rename", "getenv", "setenv", "syscall", "__builtin_trap",
              "abort", "exit", "_Exit", "quick_exit", "asm"},
    "go": {"recover", "print", "println"},
}
FORBIDDEN_NAMES["javascript"] = FORBIDDEN_NAMES["typescript"]

FORBIDDEN_TEXT = {
    "python": [r"__\w+__", r"\bos\.", r"\bsys\.", r"\bsubprocess\b", r"\bsocket\b", r"\bbuiltins\b",
               r"\bNotImplementedError\b", r"\bSystemExit\b"],
    "rust": [r"\bunsafe\b", r"\bstd::process\b", r"\bstd::net\b", r"\bstd::fs\b", r"\bstd::env\b",
             r"\bextern\b", r"#\s*\[\s*(?:no_mangle|link)", r"\bprocess::exit\b"],
    "typescript": [r"\bimport\s*\(", r"\bimport\.meta\b", r"\bconstructor\s*\.\s*constructor\b", r"__proto__",
                   r"\[\s*[\"']constructor[\"']\s*\]"],
    "cpp20": [r"#\s*include", r"#\s*define", r"#\s*pragma", r"\basm\b", r"\bstd::filesystem\b",
              r"\breinterpret_cast\b"],
    "go": [r"\bunsafe\.", r"\bos\.", r"\bexec\.", r"\bnet\.", r"\bsyscall\.", r"//\s*go:", r"\bimport\b",
           r"\bpanic\("],
}
FORBIDDEN_TEXT["javascript"] = FORBIDDEN_TEXT["typescript"]

IMPORT_ALLOW = {
    "python": PYTHON_MODULES,
    "rust": frozenset({"std::collections", "std::cmp", "std::fmt", "std::iter", "std::str", "std::string",
                       "std::vec", "std::convert", "std::num", "std::borrow", "std::hash", "std::ops"}),
    "go": frozenset({"sort", "strings", "strconv", "math", "errors", "unicode", "unicode/utf8", "slices", "maps",
                     "fmt", "bytes", "crypto/sha256", "crypto/sha512", "crypto/hmac", "encoding/hex",
                     "encoding/base64", "encoding/binary", "time", "regexp", "math/bits"}),
    "cpp20": frozenset({"algorithm", "array", "cmath", "cstdint", "deque", "map", "optional", "set", "string",
                        "string_view", "unordered_map", "unordered_set", "vector", "numeric", "limits",
                        "utility", "tuple", "functional", "charconv", "bit", "ranges", "iterator", "cctype"}),
    "typescript": frozenset(),
    "javascript": frozenset(),
}


@cache
def parser(language: str) -> Parser:
    module, attr = _GRAMMARS[language]
    return Parser(Language(getattr(importlib.import_module(module), attr)()))


def parse_body(language: str, body: str) -> tuple[Node, bytes, int]:
    """Parse a unit body inside a neutral wrapper. Returns (root, source bytes, body byte offset)."""
    prefix, suffix = _WRAP[language]
    source = (prefix + body + suffix).encode()
    return parser(language).parse(source).root_node, source, len(prefix.encode())


def walk(node: Node):
    stack = [node]
    while stack:
        current = stack.pop()
        yield current
        stack.extend(reversed(current.children))


def _strip_literals(root: Node, source: bytes) -> str:
    """Source with string literals and comments blanked, so text rules never fire on data."""
    buffer = bytearray(source)
    for node in walk(root):
        if node.type in ("string_content", "raw_string_content", "interpreted_string_literal_content",
                         "string_fragment", "comment", "line_comment", "block_comment"):
            text = source[node.start_byte:node.end_byte]
            if node.type.endswith("comment") and text.startswith(b"//go:"):
                continue
            buffer[node.start_byte:node.end_byte] = b" " * (node.end_byte - node.start_byte)
    return buffer.decode("utf-8", "replace")


def check_imports(language: str, imports: tuple[str, ...], extra_allowed: tuple[str, ...] = ()) -> list[str]:
    allowed = IMPORT_ALLOW[language] | set(extra_allowed)
    found = []
    for name in imports:
        base = name.strip().strip('<>"').split("::{")[0]
        ok = base in allowed or (language == "python" and base.split(".")[0] in allowed) or \
            (language == "rust" and any(base == a or base.startswith(a + "::") for a in allowed))
        if not ok:
            found.append(f"import not allowed: {name}")
    return found


def purity_violations(language: str, body: str, imports: tuple[str, ...] = (),
                      extra_allowed: tuple[str, ...] = ()) -> list[str]:
    root, source, _ = parse_body(language, body)
    found = check_imports(language, imports, extra_allowed)
    if root.has_error:
        found.append("body does not parse")
    code = _strip_literals(root, source)
    for pattern in FORBIDDEN_TEXT[language]:
        match = re.search(pattern, code)
        if match:
            found.append(f"forbidden construct: {match.group(0).strip()}")
    for node in walk(root):
        if node.type in ("call", "call_expression", "new_expression", "macro_invocation"):
            target = node.child_by_field_name("function") or node.child_by_field_name("constructor") or \
                node.child_by_field_name("macro")
            if target is not None:
                text = source[target.start_byte:target.end_byte].decode()
                name = text.split("::")[-1] if language in ("rust", "cpp20") else text
                if name in FORBIDDEN_NAMES[language]:
                    found.append(f"forbidden call: {text}")
        elif node.type in ("import_statement", "import_from_statement") and language == "python":
            module = node.child_by_field_name("module_name") or node.child_by_field_name("name")
            if module is not None:
                found += check_imports(language, (source[module.start_byte:module.end_byte].decode(),),
                                       extra_allowed)
        elif node.type == "use_declaration" and language == "rust":
            text = source[node.start_byte:node.end_byte].decode()[4:].rstrip(";").strip()
            if text.startswith(("std::", "core::", "alloc::")):
                found += check_imports(language, (text,), extra_allowed)
        elif node.type == "identifier" and language in ("typescript", "javascript"):
            if source[node.start_byte:node.end_byte].decode() in FORBIDDEN_NAMES[language]:
                found.append(f"forbidden global: {source[node.start_byte:node.end_byte].decode()}")
    return sorted(set(found))


_STRING_LITERAL = re.compile(r"\"((?:[^\"\\\n]|\\.)*)\"|'((?:[^'\\\n]|\\.)*)'")
_NUMBER_LITERAL = re.compile(r"(?<![\w.])\d{3,}(?![\w.])")


def _leaves(value: Any):
    if isinstance(value, dict):
        for item in value.values():
            yield from _leaves(item)
    elif isinstance(value, list):
        for item in value:
            yield from _leaves(item)
    else:
        yield value


def lookup_table_evidence(body: str, case_inputs: list[Any], spec_text: str) -> list[str]:
    """Fixture values that appear hard-coded in the body although the specification never mentions them."""
    literals = {a or b for a, b in _STRING_LITERAL.findall(body)} | set(_NUMBER_LITERAL.findall(body))
    fixture = {str(v) for case in case_inputs for v in _leaves(case)
               if (isinstance(v, str) and len(v) >= 2) or (type(v) is int and abs(v) >= 100)}
    return sorted(v for v in literals & fixture if not re.search(rf"(?<!\w){re.escape(v)}(?!\w)", spec_text))


LOOKUP_THRESHOLD = 3
