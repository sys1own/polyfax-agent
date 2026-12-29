"""Contract-semantic mutation audit: EffMS = MS_contract x SPR.

The backend here is a deterministic AST-scoped mutator over the synthesized body. Native mutation tools
(mutmut, cargo-mutants, stryker, mull, gremlins) cannot consume locked NDJSON oracle cases, so they are not
dispatched; `ToolchainInventory` records their presence and certificates name this backend.

Only contract kills (a wrong value or error code against the locked oracle or a predicate) count towards
MS_contract. Crash-only kills stay in the denominator and never in the numerator. Unviable mutants (that do
not build) are excluded from both. A surviving mutant that no boundary-directed probe can tell apart from the
candidate is counted as likely equivalent: excluded from the score and reported separately.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from polyfax_agent.schemas.blueprint import MutationAdequacyPolicy
from polyfax_agent.verify_core.ast_guard import parse_body, walk

BACKEND = "polyfax_ast_mutator_v1"

_SWAPS = {
    "<": ("<=", "BOUNDARY_RELATIONAL"), "<=": ("<", "BOUNDARY_RELATIONAL"),
    ">": (">=", "BOUNDARY_RELATIONAL"), ">=": (">", "BOUNDARY_RELATIONAL"),
    "==": ("!=", "BOUNDARY_RELATIONAL"), "!=": ("==", "BOUNDARY_RELATIONAL"),
    "===": ("!==", "BOUNDARY_RELATIONAL"), "!==": ("===", "BOUNDARY_RELATIONAL"),
    "+": ("-", "ARITHMETIC_SIGN"), "-": ("+", "ARITHMETIC_SIGN"),
    "*": ("+", "ARITHMETIC_SIGN"), "+=": ("-=", "ARITHMETIC_SIGN"), "-=": ("+=", "ARITHMETIC_SIGN"),
    "&&": ("||", "BOOLEAN_NEGATION"), "||": ("&&", "BOOLEAN_NEGATION"),
    "and": ("or", "BOOLEAN_NEGATION"), "or": ("and", "BOOLEAN_NEGATION"),
}
_OPERATOR_PARENTS = {
    "binary_expression", "binary_operator", "boolean_operator", "comparison_operator", "augmented_assignment",
    "compound_assignment_expr", "assignment_expression", "augmented_assignment_expression",
    "assignment_statement",
}
_NUMBERS = {"integer", "integer_literal", "number", "number_literal", "int_literal"}
_BOOLEANS = {"true": "false", "false": "true", "True": "False", "False": "True"}

_STRING_NODES = {"string", "concatenated_string", "template_string", "string_literal", "raw_string_literal",
                 "interpreted_string_literal"}
_STRING_FUNCTIONS = {"str", "repr", "format", "String", "std::string", "std::to_string", "String::from",
                     "fmt.Sprintf", "strconv.Itoa"}
_STRING_METHODS = {"to_string", "to_owned", "toString", "toUpperCase", "toLowerCase", "upper", "lower", "strip",
                   "trim", "join", "format"}


def _is_string(node: Any) -> bool:
    """Whether an expression is a string on the face of it: a literal, a conversion, or a concatenation of one."""
    if node is None:
        return False
    if node.type in _STRING_NODES:
        return True
    if node.type == "parenthesized_expression" and node.named_children:
        return _is_string(node.named_children[0])
    if node.type == "reference_expression":
        return _is_string(node.child_by_field_name("value"))
    if node.type == "macro_invocation":
        macro = node.child_by_field_name("macro")
        return macro is not None and macro.text == b"format"
    if node.type in ("call", "call_expression"):
        function = node.child_by_field_name("function")
        if function is None:
            return False
        name = function.text.decode("utf-8", "replace")
        return name in _STRING_FUNCTIONS or ("." in name and name.rsplit(".", 1)[1] in _STRING_METHODS)
    if node.type in ("binary_operator", "binary_expression"):
        operator = node.child_by_field_name("operator")
        return operator is not None and operator.text == b"+" and (
            _is_string(node.child_by_field_name("left")) or _is_string(node.child_by_field_name("right")))
    return False


def _concatenation_edits(node: Any, raw: bytes, offset: int) -> list[tuple[int, int, str, str]] | None:
    """Mutants of a string `+` or `+=`, or None when the operator is not one on the face of it.

    `-` on a string can only raise, which no test expectation can catch. Reordering or dropping a part gives a
    string that is valid and wrong, which the locked cases have to notice."""
    left, right = node.child_by_field_name("left"), node.child_by_field_name("right")
    if left is None or right is None or not (_is_string(left) or _is_string(right)):
        return None

    def span(part: Any) -> tuple[int, int]:
        return part.start_byte - offset, part.end_byte - offset

    (a, b), (c, d) = span(left), span(right)
    if not 0 <= a <= b <= c <= d <= len(raw):
        return None
    first, second = raw[a:b].decode("utf-8", "replace"), raw[c:d].decode("utf-8", "replace")
    if raw[b:c].strip() == b"+=":
        return [(a, d, f"{first} = {second}", "RETURN_VALUE")]
    return [(a, d, f"({second}) + ({first})", "RETURN_VALUE"), (a, d, first, "RETURN_VALUE")]


def _field_value(node: Any) -> Any:
    """The value side of one field in a record construction, or None."""
    if node.type in ("keyword_argument", "field_initializer", "pair"):
        return node.child_by_field_name("value")
    if node.type == "keyed_element":
        return node.named_children[-1]
    if node.type == "expression_statement" and node.named_children \
            and node.named_children[0].type == "assignment_expression":
        assignment = node.named_children[0]
        left = assignment.child_by_field_name("left")
        return assignment.child_by_field_name("right") if left is not None and left.type == "field_expression" else None
    return None


@dataclass(frozen=True)
class Mutant:
    mutant_id: str
    operator_class: str
    description: str
    body: str


def generate_mutants(language: str, body: str, errors: tuple[str, ...] = (),
                     policy: MutationAdequacyPolicy | None = None) -> list[Mutant]:
    policy = policy or MutationAdequacyPolicy()
    root, source, offset = parse_body(language, body)
    raw = body.encode()
    edits: list[tuple[int, int, str, str]] = []
    for node in walk(root):
        # Units that only compose their callees have no operator to flip, but they can still wire a field wrongly.
        values = [v for v in map(_field_value, node.named_children) if v is not None]
        for first, second in zip(values, values[1:], strict=False):
            a, b = first.start_byte - offset, first.end_byte - offset
            c, d = second.start_byte - offset, second.end_byte - offset
            if 0 <= a <= b <= c <= d <= len(raw):
                swapped = raw[c:d] + raw[b:c] + raw[a:b]
                edits.append((a, d, swapped.decode("utf-8", "replace"), "RETURN_VALUE"))
        start, end = node.start_byte - offset, node.end_byte - offset
        if start < 0 or end > len(raw):
            continue
        text = raw[start:end].decode("utf-8", "replace")
        parent = node.parent.type if node.parent else ""
        if not node.is_named and text in _SWAPS and parent in _OPERATOR_PARENTS:
            concatenation = _concatenation_edits(node.parent, raw, offset) if text in ("+", "+=") else None
            if concatenation is None:
                replacement, operator = _SWAPS[text]
                edits.append((start, end, replacement, operator))
            else:
                edits.extend(concatenation)
        elif node.type in _NUMBERS and text.isdigit():
            edits.append((start, end, str(int(text) + 1), "RETURN_VALUE"))
        elif node.type in ("true", "false", "boolean_literal") and text in _BOOLEANS:
            edits.append((start, end, _BOOLEANS[text], "RETURN_VALUE"))
        elif node.type in ("if_statement", "if_expression", "elif_clause", "conditional_expression",
                           "ternary_expression"):
            condition = node.child_by_field_name("condition")
            if condition is None and language == "python" and node.type == "conditional_expression":
                condition = node.named_children[1]
            if condition is None:
                continue
            c_start, c_end = condition.start_byte - offset, condition.end_byte - offset
            inner = raw[c_start:c_end].decode()
            if language == "python":
                edits.append((c_start, c_end, "False", "CONTRACT_GUARD_DROP"))
            else:
                wrapped = inner.startswith("(") and language in ("typescript", "javascript", "cpp20")
                never = "false" if not inner.startswith("let ") else None
                if never:
                    edits.append((c_start, c_end, f"({never})" if wrapped else never, "CONTRACT_GUARD_DROP"))
        elif node.type in ("string_content", "string_fragment", "interpreted_string_literal_content") \
                and text in errors and len(errors) > 1:
            other = errors[(errors.index(text) + 1) % len(errors)]
            edits.append((start, end, other, "ERROR_PATH_BYPASS"))

    mutants: list[Mutant] = []
    seen: set[str] = set()
    for start, end, replacement, operator in sorted(set(edits)):
        if operator not in policy.operator_classes:
            continue
        mutated = (raw[:start] + replacement.encode() + raw[end:]).decode()
        if mutated == body or mutated in seen:
            continue
        seen.add(mutated)
        line = raw[:start].count(b"\n") + 1
        mutants.append(Mutant(f"m{len(mutants):03d}", operator,
                              f"line {line}: {raw[start:end].decode()[:40]!r} -> {replacement[:40]!r}", mutated))
    if len(mutants) > policy.max_mutants_per_unit:
        step = len(mutants) / policy.max_mutants_per_unit
        mutants = [mutants[int(i * step)] for i in range(policy.max_mutants_per_unit)]
    return mutants


@dataclass(frozen=True)
class MutationReport:
    backend: str
    total: int
    contract_kills: int
    crash_only_kills: int
    unviable: int
    spr: float
    ms_contract: float | None
    eff_ms: float | None  # None: no viable mutant exists, so nothing was measured
    required: float
    survivors: tuple[str, ...]
    likely_equivalent: int = 0

    @property
    def adequate(self) -> bool:
        return self.spr == 1.0 and (self.eff_ms is None or self.eff_ms >= self.required)


OUTCOMES = ("contract_kill", "crash_kill", "survived", "unviable", "equivalent")
# Appended to a mutant in `survivors` that a case noticed only because the program died: no contract caught it.
CRASH_ONLY = " (crash-only, not counted)"


def survivor_report(survivors: tuple[str, ...], limit: int = 8) -> str:
    """Mutants no case noticed, and mutants noticed only by a crash, named apart."""
    shown = survivors[:limit]
    alive = [s for s in shown if not s.endswith(CRASH_ONLY)]
    crashed = [s.removesuffix(CRASH_ONLY) for s in shown if s.endswith(CRASH_ONLY)]
    parts = [f"survivors: {'; '.join(alive)}"] if alive else []
    parts += [f"crash-only, not counted: {'; '.join(crashed)}"] if crashed else []
    return "; ".join(parts)


def audit(language: str, body: str, errors: tuple[str, ...], spr: float,
          evaluate: Callable[[list[Mutant]], list[str]], policy: MutationAdequacyPolicy | None = None,
          *, security_boundary: bool = False) -> MutationReport:
    """`evaluate` builds and runs each mutant against the locked oracle and returns one OUTCOMES per mutant."""
    policy = policy or MutationAdequacyPolicy()
    mutants = generate_mutants(language, body, errors, policy)
    outcomes = evaluate(mutants) if mutants else []
    unviable = outcomes.count("unviable")
    equivalent = outcomes.count("equivalent")
    viable = len(mutants) - unviable - equivalent
    kills = outcomes.count("contract_kill")
    ms = None if viable == 0 else round(kills / viable, 6)
    required = policy.min_security_eff_score if security_boundary else policy.min_eff_mutation_score
    return MutationReport(
        BACKEND, len(mutants), kills, outcomes.count("crash_kill"), unviable, spr, ms,
        None if ms is None else round(ms * spr, 6), required,
        tuple(f"{m.mutant_id} {m.operator_class} {m.description}{CRASH_ONLY if o == 'crash_kill' else ''}"
              for m, o in zip(mutants, outcomes, strict=True) if o in ("survived", "crash_kill")),
        equivalent,
    )
