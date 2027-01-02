"""Check a predicate against the records its unit declares, before any case is paid for.

The evaluator reads `a.b` as a key of a record. On a list or a string that fails, and `predicates.evaluate` counts
the failure as False, so a predicate such as `output.items.length == 1` would later read as a wrong case. A field
the record does not have is worse: it reads as null and can pass. Both are found here from the types alone.
Nothing is evaluated.

The second half of this module tells a predicate that is false on a case from one that cannot be computed on it.
"""

from __future__ import annotations

import ast
import copy
from typing import Any

from polyfax_agent.emitters.model import TypeRef, Workspace
from polyfax_agent.schemas.errors import PreflightError
from polyfax_agent.verify_core import predicates

_LENGTH_NAMES = frozenset({"length", "len", "size", "count", "is_empty", "isempty", "isEmpty", "empty"})
_MAP_SLIPS = frozenset({"length", "len", "size"})
_ALLOWED = "len, abs, min, max, sum, sorted, set, all, any, implies"
_NOUNS = {"list": "a list", "string": "a string", "int": "an int", "float": "a float", "bool": "a bool",
          "enum": "an enum value", "map": "a map", "struct": "a record"}
_INT, _FLOAT, _BOOL, _STRING = TypeRef("int"), TypeRef("float"), TypeRef("bool"), TypeRef("string")


def _element(ref: TypeRef | None) -> TypeRef | None:
    """What iterating a value of this type yields."""
    if ref is None:
        return None
    if ref.kind == "list":
        return ref.item
    return _STRING if ref.kind in ("string", "map", "struct") else None


def _length_hint(source: str, name: str) -> str:
    if name in ("is_empty", "isempty", "isEmpty", "empty"):
        return f"len({source}) == 0"
    return f"len({source})"


class _Checker:
    def __init__(self, workspace: Workspace | None):  # None: no types are known, only the language is judged
        self.workspace = workspace
        self.found: list[str] = []

    def say(self, node: ast.AST, why: str) -> None:
        line = f"'{ast.unparse(node)}': {why}"
        if line not in self.found:
            self.found.append(line)

    def field(self, node: ast.AST, record: TypeRef, name: str) -> TypeRef | None:
        fields = dict(self.workspace.fields(record.name))
        if name not in fields:
            self.say(node, f"record {record.name} has no field {name}; its fields are {', '.join(fields) or 'none'}")
        return fields.get(name)

    def infer(self, node: ast.AST, env: dict[str, TypeRef | None]) -> TypeRef | None:
        """The type of `node`, or None where it cannot be told, which is never a fault by itself."""
        if isinstance(node, ast.Constant):
            kinds = {bool: _BOOL, int: _INT, float: _FLOAT, str: _STRING}
            if node.value is not None and type(node.value) not in kinds:
                self.say(node, "this kind of constant is not allowed")
            return kinds.get(type(node.value))
        if isinstance(node, ast.Name):
            if node.id in env:
                return env[node.id]
            if node.id not in ("true", "false", "null"):
                self.say(node, "unknown name; only input, output and comprehension variables can be read")
            return _BOOL if node.id in ("true", "false") else None
        if isinstance(node, ast.Attribute):
            return self.attribute(node, env)
        if isinstance(node, ast.Subscript):
            return self.subscript(node, env)
        if isinstance(node, ast.Call):
            return self.call(node, env)
        if isinstance(node, (ast.GeneratorExp, ast.ListComp)):
            return self.comprehension(node, env)
        if isinstance(node, ast.BoolOp):
            for value in node.values:
                self.infer(value, env)
            return _BOOL
        if isinstance(node, ast.Compare):
            for value in (node.left, *node.comparators):
                self.infer(value, env)
            return _BOOL
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, (ast.Not, ast.USub)):
            inner = self.infer(node.operand, env)
            return _BOOL if isinstance(node.op, ast.Not) else inner
        if isinstance(node, ast.BinOp) and isinstance(node.op, (ast.Add, ast.Sub, ast.Mult, ast.FloorDiv,
                                                                 ast.Mod, ast.Div)):
            left, right = self.infer(node.left, env), self.infer(node.right, env)
            if left is None or right is None:
                return None
            if {left.kind, right.kind} <= {"int", "float", "bool"}:
                return _FLOAT if isinstance(node.op, ast.Div) or "float" in (left.kind, right.kind) else _INT
            return left if left.kind == right.kind and isinstance(node.op, ast.Add) else None
        if isinstance(node, ast.IfExp):
            self.infer(node.test, env)
            body, orelse = self.infer(node.body, env), self.infer(node.orelse, env)
            return body if body is not None and orelse is not None and body.kind == orelse.kind else None
        if isinstance(node, (ast.List, ast.Tuple, ast.Set)):
            items = [self.infer(e, env) for e in node.elts]
            return TypeRef("list", item=items[0] if items else None)
        self.say(node, f"this construct ({type(node).__name__}) is not allowed in a predicate")
        return None

    def attribute(self, node: ast.Attribute, env: dict[str, TypeRef | None]) -> TypeRef | None:
        base, name, source = self.infer(node.value, env), node.attr, ast.unparse(node.value)
        if name.startswith("_"):
            self.say(node, "a name that starts with _ cannot be read")
            return None
        if base is None:
            return None
        if base.kind == "struct":
            return self.field(node, base, name)
        if base.kind == "map":
            if name in _MAP_SLIPS:
                self.say(node, f"a map has no .{name} attribute; use len({source}) for its size, or "
                               f"{source}[\"{name}\"] for that key")
            return base.item
        fix = f"; use {_length_hint(source, name)}" if name in _LENGTH_NAMES and base.kind in ("list", "string") \
            else "; only a record has fields"
        self.say(node, f"{_NOUNS[base.kind]} has no .{name} attribute{fix}")
        return None

    def subscript(self, node: ast.Subscript, env: dict[str, TypeRef | None]) -> TypeRef | None:
        base = self.infer(node.value, env)
        if isinstance(node.slice, ast.Slice):
            self.say(node, "slices are not allowed; compare len(..) and index single elements, such as "
                           "all(xs[i] == ys[i] for i in ..) written over one list")
            return None
        index = self.infer(node.slice, env)
        if base is None:
            return None
        if base.kind in ("list", "string"):
            if index is not None and index.kind not in ("int", "bool"):
                self.say(node, f"{_NOUNS[base.kind]} is indexed by an int, such as [0] or [-1] for the last one")
            return base.item if base.kind == "list" else _STRING
        if base.kind == "map":
            return base.item
        if base.kind == "struct":
            key = node.slice.value if isinstance(node.slice, ast.Constant) else None
            return self.field(node, base, key) if isinstance(key, str) else None
        self.say(node, f"{_NOUNS[base.kind]} cannot be indexed")
        return None

    def call(self, node: ast.Call, env: dict[str, TypeRef | None]) -> TypeRef | None:
        if isinstance(node.func, ast.Attribute):
            self.infer(node.func.value, env)
            name, source = node.func.attr, ast.unparse(node.func.value)
            fix = f"use {_length_hint(source, name)}" if name in _LENGTH_NAMES and not node.args \
                else f"only these functions may be called: {_ALLOWED}"
            self.say(node, f"predicates have no methods; {fix}")
            return None
        name = node.func.id if isinstance(node.func, ast.Name) else ""
        args = [self.infer(a, env) for a in node.args]
        if name not in predicates._FUNCTIONS and name != "implies":
            self.say(node, f"{name or 'this'} is not a function of the predicate language; only {_ALLOWED}")
            return None
        if node.keywords:
            self.say(node, "keyword arguments are not allowed")
        first = args[0] if args else None
        if name == "implies":
            if len(args) != 2:
                self.say(node, "implies takes exactly two arguments")
            return _BOOL
        if name == "len":
            if len(args) != 1 or (first is not None and first.kind not in ("list", "string", "map", "struct")):
                self.say(node, "len takes one list, string or map")
            return _INT
        if name in ("all", "any", "sum", "sorted", "set") and first is not None \
                and first.kind not in ("list", "string", "map", "struct"):
            self.say(node, f"{name} takes a list, and this is {_NOUNS[first.kind]}")
            return None
        if name in ("all", "any"):
            return _BOOL
        if name == "sum":
            item = _element(first)
            if item is not None and item.kind not in ("int", "float", "bool"):
                self.say(node, f"sum adds numbers, and these are {item.kind} values; sum one number field, such as "
                               "sum(x.amount for x in xs)")
            return item
        if name in ("sorted", "set"):
            return TypeRef("list", item=_element(first))
        if name in ("min", "max"):
            return _element(first) if len(args) == 1 else first
        return first  # abs

    def comprehension(self, node: ast.GeneratorExp | ast.ListComp,
                      env: dict[str, TypeRef | None]) -> TypeRef | None:
        generator = node.generators[0]
        if len(node.generators) != 1 or not isinstance(generator.target, ast.Name) or generator.is_async:
            self.say(node, "only one 'for' over one variable is allowed")
            return None
        over = self.infer(generator.iter, env)
        if over is not None and over.kind not in ("list", "string", "map", "struct"):
            self.say(generator.iter, f"{_NOUNS[over.kind]} cannot be iterated")
        inner = {**env, generator.target.id: _element(over)}
        for condition in generator.ifs:
            self.infer(condition, inner)
        return TypeRef("list", item=self.infer(node.elt, inner))


def problems(text: str, workspace: Workspace, in_type: str, out_type: str | None) -> list[str]:
    """What is wrong with the predicate `text`, one line for each fault, [] when nothing is. `out_type` is None
    for a precondition, which is judged before there is an output. Text that is not an expression at all is left
    to the parser, which already refuses it."""
    try:
        tree = ast.parse(text, mode="eval")
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return []
    checker = _Checker(workspace)
    env: dict[str, TypeRef | None] = {"input": TypeRef("struct", name=in_type)}
    env["output"] = TypeRef("struct", name=out_type) if out_type else None
    if out_type is None and any(isinstance(n, ast.Name) and n.id == "output" for n in ast.walk(tree)):
        checker.say(tree.body, "a precondition is judged before there is an output and cannot read it")
    try:
        checker.infer(tree.body, env)
        if not checker.found:
            predicates.parse(text)  # whatever else the evaluator itself refuses, such as a very long expression
    except PreflightError as exc:
        return [str(exc)]
    except RecursionError:
        return ["the predicate is nested too deeply"]
    return checker.found


def cannot_run(text: str) -> str:
    """Why the evaluator cannot run `text`, for a predicate written as code over input or output, such as one that
    calls ord() or range(). "" for one it can run, and for a sentence, which no redraft would make checkable by
    being asked again."""
    written = without_length_methods(text).strip()
    try:
        tree = ast.parse(written, mode="eval")
        over_data = any(isinstance(n, ast.Name) and n.id in ("input", "output") for n in ast.walk(tree)) \
            and any(isinstance(n, (ast.Attribute, ast.Subscript)) for n in ast.walk(tree))
        if not over_data:
            return ""
        predicates.parse(written)
    except PreflightError as exc:
        checker = _Checker(None)
        checker.infer(tree.body, {"input": None, "output": None})
        return "; ".join(checker.found[:3]) or str(exc)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return ""
    return ""


def _runs(text: str) -> bool:
    try:
        predicates.parse(without_length_methods(text))
    except (PreflightError, SyntaxError, ValueError, RecursionError, MemoryError):
        return False
    return True


class _Rooted(ast.NodeTransformer):
    """Puts back what a bare name leaves out: "input." or "output.", or the quotes of an enum value. Only where the
    name can mean one thing; anything else is left as written, to be sent back."""

    def __init__(self, fields: dict[str, dict[str, str]], values: frozenset[str]):
        self.fields, self.values = fields, values  # {"input" or "output": {field: type}}
        self.bound: list[str] = []
        self.iterated: list[ast.expr] = []  # what the enclosing comprehensions loop over

    def _comprehension(self, node: ast.GeneratorExp | ast.ListComp) -> ast.AST:
        added = 0
        for generator in node.generators:
            generator.iter = self.visit(generator.iter)
            self.iterated.append(generator.iter)
            if isinstance(generator.target, ast.Name):
                self.bound.append(generator.target.id)
                added += 1
            generator.ifs = [self.visit(c) for c in generator.ifs]
        node.elt = self.visit(node.elt)
        del self.iterated[len(self.iterated) - len(node.generators):]
        del self.bound[len(self.bound) - added:]
        return node

    visit_GeneratorExp = visit_ListComp = _comprehension

    def visit_Call(self, node: ast.Call) -> ast.AST:
        if not isinstance(node.func, ast.Name):
            node.func = self.visit(node.func)
        node.args = [self.visit(a) for a in node.args]
        return node

    def visit_Compare(self, node: ast.Compare) -> ast.AST:
        def side(value: ast.expr) -> ast.expr:
            if isinstance(value, (ast.Tuple, ast.List, ast.Set)):
                value.elts = [side(v) for v in value.elts]
                return value
            # A name that is also a field is that field, not the value of the same spelling.
            if isinstance(value, ast.Name) and value.id in self.values and value.id not in self.bound \
                    and not any(value.id in found for found in self.fields.values()):
                return ast.Constant(value.id)
            return self.visit(value)

        node.left, node.comparators = side(node.left), [side(c) for c in node.comparators]
        return node

    def visit_Name(self, node: ast.Name) -> ast.AST:
        name = node.id
        if name in ("input", "output", "true", "false", "null") or name in self.bound:
            return node
        # "nodes[i]" inside a loop over input.nodes means that list, whatever else holds one of the same name.
        looped = {ast.dump(i): i for i in self.iterated if isinstance(i, ast.Attribute) and i.attr == name}
        if len(looped) == 1:
            return copy.deepcopy(next(iter(looped.values())))
        roots = [root for root, found in self.fields.items() if name in found]
        # Inside a loop a bare scalar is more likely a field of the item than of the whole record.
        if not looped and len(roots) == 1 and (not self.bound or self.fields[roots[0]][name].startswith("[")):
            return ast.Attribute(ast.Name(roots[0], ast.Load()), name, ast.Load())
        return node


def rooted(text: str, fields: dict[str, dict[str, str]], values: frozenset[str]) -> str:
    """`text` as the evaluator can run it, when all it lacks is "input.", "output." or an enum value's quotes;
    otherwise `text` unchanged. A predicate that already runs is never touched."""
    if _runs(text):
        return text
    try:
        tree = ast.parse(text.strip(), mode="eval")
        written = ast.unparse(_Rooted(fields, values).visit(tree))
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return text
    return written if _runs(written) else text


class _LengthMethods(ast.NodeTransformer):
    changed = False

    def visit_Call(self, node: ast.Call) -> ast.AST:
        self.generic_visit(node)
        if isinstance(node.func, ast.Attribute) and node.func.attr in _LENGTH_NAMES \
                and not node.args and not node.keywords:
            self.changed = True
            return node.func
        return node


def without_length_methods(text: str) -> str:
    """`x.len()` written as `x.len`, so that it is read and then refused with the fix, not set aside as a sentence
    that cannot be checked. Any other text comes back as it was."""
    try:
        tree = ast.parse(text, mode="eval")
        rewrite = _LengthMethods()
        tree = rewrite.visit(tree)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return text
    return ast.unparse(tree) if rewrite.changed else text


def judge(text: str, input_value: Any, output_value: Any) -> tuple[bool, str]:
    """(whether it holds, why it could not be computed). `predicates.evaluate` reports both as False; only the
    first says anything about the values."""
    tree = predicates.parse(text)
    try:
        return bool(predicates._evaluate(tree.body, {"input": input_value, "output": output_value})), ""
    except AttributeError:
        return False, "a field is read from a value that is not a record"
    except IndexError:
        return False, "an index is out of range, as on an empty list: guard it with implies(len(xs) > 0, ..)"
    except KeyError as exc:
        return False, f"there is no key {str(exc)[:80]}"
    except ZeroDivisionError:
        return False, "it divides by zero: guard it with implies(d != 0, ..)"
    except (TypeError, ValueError, OverflowError) as exc:
        return False, f"{type(exc).__name__}: {str(exc)[:160]}"
