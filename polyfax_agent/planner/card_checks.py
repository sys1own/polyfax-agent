"""What a person should look at on a card before approving it. Plane 1 only.

The audit is the gate and is unchanged: it decides whether a design can be locked at all. These checks cover what
it cannot decide, and each result is a flag on the card:

- a locked expected value that a second, independent reading of the contract does not reproduce;
- a part the request names that no unit provides;
- an input the preconditions allow for which no output satisfies the postconditions.

A flag is resolved by changing what it points at, or by the approver accepting it by id. A blocking flag cannot be
accepted. Nothing here reads or runs anything the builder wrote.
"""

from __future__ import annotations

import hashlib
import json
import re
from typing import Any

from polyfax_agent.consistency.blueprint_builder import workspace_from_design
from polyfax_agent.consistency.satisfiability import no_output_inputs
from polyfax_agent.emitters.model import drop_nulls, parse_signature, violations
from polyfax_agent.planner.language_preflight import requested_languages
from polyfax_agent.planner.request_parts import missing_parts
from polyfax_agent.schemas.design import AssumptionDesign, BuildSpec, UnitDesign
from polyfax_agent.schemas.errors import IntegrityError, PreflightError
from polyfax_agent.schemas.repeats import RepeatError, expand, expand_text, marked_sizes
from polyfax_agent.storage.sealing import canonical_jcs
from polyfax_agent.verify_core import predicates
from polyfax_agent.verify_core.compare import values_equal

DISPUTED = "DISPUTED_CASE"
MISSING = "REQUESTED_PART_MISSING"
NO_OUTPUT = "NO_OUTPUT_POSSIBLE"


def _identifier(*parts: str) -> str:
    return "chk_" + hashlib.sha256("\x1f".join(parts).encode()).hexdigest()[:10]


def contract_key(unit: UnitDesign, types: dict[str, dict[str, str]]) -> str:
    """Changes whenever anything a witness or a refusal of it rests on changes."""
    return _identifier(unit.signature, unit.spec, *unit.preconditions, "|", *unit.postconditions,
                       canonical_jcs(types))


_OVERFLOW_CODE = re.compile(r"(OVERFLOW|UNDERFLOW|RANGE|BOUNDS?|LIMIT|TOO_LARGE|SAFE_INT|INT_MAX|OUT_OF_RANGE)")
_OVERFLOW_SPEC = re.compile(
    r"(?i)\b(overflow|underflow|out[- ]of[- ]range|wire[- ]range|safe[- ]int|9007199254740991|2\^53|"
    r"exceeds?\s+(?:the\s+)?(?:wire|safe|max|integer|range|limit|bound))")


def _handles_wire_overflow(unit: UnitDesign, errors: tuple[str, ...]) -> bool:
    if not errors:
        return False
    return any(_OVERFLOW_CODE.search(code) for code in errors) or bool(_OVERFLOW_SPEC.search(unit.spec))


def witnesses(design: BuildSpec, known: dict[str, Any] | None = None) -> dict[str, Any]:
    """Per contract key, {"inputs": canonical JSON inputs for which that unit's postconditions allow no output,
    "complete": whether that question was answered in full}.

    `known` holds earlier answers, so only a changed contract is put to the solver again."""
    found: dict[str, Any] = {}
    for unit in design.units:
        key = contract_key(unit, design.types)
        if known is not None and key in known:
            found[key] = known[key]
            continue
        try:
            _, in_type, out_type, errors = parse_signature(unit.signature)
        except PreflightError:
            continue
        if unit.emitter_kind or design.mode != "GREENFIELD":
            continue
        inputs, complete = no_output_inputs(
            design.types, in_type, out_type, unit.preconditions, unit.postconditions,
            enforce_wire_bounds=not _handles_wire_overflow(unit, errors))
        found[key] = {"inputs": [canonical_jcs(value) for value in inputs], "complete": complete}
    return found


def _inputs(impossible: dict[str, Any], key: str) -> list[str]:
    return impossible.get(key, {}).get("inputs", [])


def _errors(unit: UnitDesign) -> tuple[str, ...]:
    try:
        return parse_signature(unit.signature)[3]
    except PreflightError:
        return ()


def cannot_return(unit: UnitDesign | None, expect: Any) -> bool:
    """Whether `expect` is an error that `unit` does not declare, so that no implementation of it could give it. A
    signature that cannot be read says nothing either way."""
    if unit is None or not (isinstance(expect, dict) and set(expect) == {"err"}):
        return False
    try:
        errors = parse_signature(unit.signature)[3]
    except PreflightError:
        return False
    return str(expect["err"]) not in errors


_REFUSAL_FIELD = re.compile(
    r"(?i)(^|_)(err|error|errors|status|code|valid|ok|allowed|reject|reason|flag|warning|message)($|_)")
_REFUSAL_SPEC = re.compile(
    r"(?i)\b(reject|refuse|deny|denied|invalid|error|fail|overflow|underflow|status|clamp|cap|"
    r"never more than|at most|at least|out of range|cannot|forbid|disallow|malformed)\b")


def units_without_rejection_path(design: BuildSpec) -> list[str]:
    """Greenfield model-compiled units that declare no error code, have no refusal-capable output field, and state
    no refusal/error/clamping rule in spec: catching these before `plan:cases` avoids wasted case-drafting calls."""
    if design.mode != "GREENFIELD":
        return []
    found: list[str] = []
    for unit in design.units:
        if unit.emitter_kind or _errors(unit):
            continue
        try:
            _, _, out_type, _ = parse_signature(unit.signature)
        except PreflightError:
            continue
        fields = design.types.get(out_type) or {}
        has_refusal_field = any(
            kind.removesuffix("?") in ("bool", "string", "[string]")
            or kind.removesuffix("?").startswith("enum:")
            or _REFUSAL_FIELD.search(name)
            for name, kind in fields.items()
        )
        if not has_refusal_field and not _REFUSAL_SPEC.search(unit.spec):
            found.append(unit.name)
    return found


def contract_problems(design: BuildSpec, request: str) -> list[tuple[str, str]]:
    """(key, what to fix) for the contract alone, asked before any case is paid for."""
    problems = [(f"missing:{label}", f'{MISSING}: the request names "{quote}" but the design has no {label[2:]}. Add '
                 "it as its own unit and keep every unit the design has.")
                for label, quote in missing_parts(request, design)]
    for name in units_without_rejection_path(design):
        problems.append((f"rejection:{name}", f"NO_REJECTION_SCENARIO: {rejection_request(name)}"))
    impossible = witnesses(design)
    for unit in design.units:
        inputs = _inputs(impossible, contract_key(unit, design.types))
        if inputs:
            problems.append((f"output:{unit.name}", (
                f"{NO_OUTPUT}: unit {unit.name}: the preconditions allow the input {inputs[0][:300]} and no output "
                "satisfies all of its postconditions. Exclude such inputs with a precondition, have the spec refuse "
                "them with a declared error and write each affected postcondition as implies(<accepted>, ...), or "
                "correct the postcondition.")))
    return problems


# ---- a unit the audit cannot pass as drawn ------------------------------------------------------------------

def without_rejection(design: BuildSpec, codes_and_messages: list[tuple[str, str]]) -> list[str]:
    """Model-compiled units that declare no error and got no rejection case at all. The audit asks every such unit
    for two, so drawing cases again cannot be enough where there is nothing to refuse: the contract has to change."""
    short = {message.partition(":")[0] for code, message in codes_and_messages if code == "NO_REJECTION_SCENARIO"}
    refused = {case.unit for case in design.cases if case.kind == "nok"}
    return [u.name for u in design.units
            if u.name in short and u.name not in refused and not u.emitter_kind and not _errors(u)]


def rejection_request(name: str) -> str:
    return (f"unit {name} declares no error and none of its cases is a rejection, and the audit asks every unit for "
            "two. If it already refuses some input through a value it returns, keep its contract as it is. Otherwise "
            "declare an error code in its signature for input that cannot be meant (such as a negative amount or "
            "wire-range overflow outside ±9007199254740991), say which input in its spec, and record that choice in "
            "assumptions.")


_TRIGGER_CHARS = 240


def _triggers(unit: UnitDesign, codes: tuple[str, ...]) -> str:
    """The sentences of the spec that say when each code is returned, whole, as many as fit."""
    sentences = [" ".join(s.split()) for s in re.split(r"(?<=[.;])\s+|\n+", unit.spec)]
    said: list[str] = []
    for code in codes:
        found = next((s for s in sentences if re.search(rf"\b{re.escape(code)}\b", s)), "")
        if not found or found in said:
            continue
        if len(found) > _TRIGGER_CHARS:  # one sentence too long for the card: end at a word, and say it goes on
            found = found[:_TRIGGER_CHARS].rsplit(" ", 1)[0].rstrip(" ,;:.") + " ..."
        if said and len(" ".join([*said, found])) > _TRIGGER_CHARS:
            break
        said.append(found)
    return f" When: {' '.join(said)}" if said else ""


def with_rejections_stated(design: BuildSpec, asked: set[str]) -> BuildSpec:
    """A rejection added for the audit changes what the program does, so it is listed for the approver."""
    listed = {a.statement for a in design.assumptions}
    added = []
    for unit in design.units:
        codes = _errors(unit) if unit.name in asked else ()
        statement = (f"{unit.name} refuses some input with {', '.join(codes)}; its earlier draft refused nothing "
                     f"and the audit needs rejections to test, so check that you want this.{_triggers(unit, codes)}")
        if codes and statement not in listed:
            added.append(AssumptionDesign(category="ERROR_SEMANTICS", statement=statement))
    return design.model_copy(update={"assumptions": (*design.assumptions, *added)}) if added else design


_SHORTFALL = frozenset({"BOUNDARY_GAP", "NO_REJECTION_SCENARIO", "DUPLICATE_ORACLE_CASE", "STUB_PASSES_ORACLE"})


def is_case_shortfall(code: str, message: str) -> bool:
    """A finding that more cases answer: none of those there is wrong."""
    return code in _SHORTFALL or (code == "VACUOUS_ORACLE" and "needs at least 2 distinct" in message)


def short_of_cases(design: BuildSpec, findings: Any) -> list[str]:
    """Model-compiled units whose cases are sound but too few: cases are added to them, never drawn again."""
    short = []
    for unit in design.units:
        labels = (f"{unit.name}:", f"{unit.name}/", f"unit {unit.name} ")
        mine = [f for f in findings if f.stage == 4 and f.message.startswith(labels)]
        if not unit.emitter_kind and mine and all(is_case_shortfall(f.code, f.message) for f in mine):
            short.append(unit.name)
    return short


_NAMED_CASE = re.compile(r"([^/\s]+)/([^:\s]+): (.*)", re.S)
_TWO_ANSWERS = re.compile(r"[^:\s]+: cases (\S+) and (\S+) give the input ")


def faulty_cases(findings: Any) -> dict[str, list[str]]:
    """{case id: what is wrong with it} for the findings that name the very case at fault. Such a case is worked out
    again on its own: neither its unit's other cases nor the contract has to be drawn again for it."""
    found: dict[str, list[str]] = {}
    for finding in findings:
        if finding.stage != 4:
            continue
        if finding.code == "VACUOUS_ORACLE" and (match := _NAMED_CASE.match(finding.message)):
            found.setdefault(match.group(2), []).append(f"{finding.code}: {match.group(3)}")
        elif finding.code == "CONFLICTING_ORACLE_CASE" and (match := _TWO_ANSWERS.match(finding.message)):
            for identifier in match.groups():
                found.setdefault(identifier, []).append(f"{finding.code}: {finding.message}")
    return found


# A coverage gap that only the spec can close, when the output really has one value. The wording is the audit's.
_CONSTANT_GAP = re.compile(r"a case where the output (\S+) is not (.+?) \(if it can only be that")


_UNRAISED = re.compile(r"a case that expects the error ((?:E|ERR)_[A-Z0-9_]+)")


def unraised_errors(findings: list[tuple[str, str]]) -> set[tuple[str, str]]:
    """(unit, code) for every declared error that no case of the unit returns."""
    return {(message.split()[1], error)
            for code, message in findings if code == "BOUNDARY_GAP" for error in _UNRAISED.findall(message)}


def unraised_request(errors: set[tuple[str, str]]) -> str:
    """What the contract drafter is told once drawing the cases again has not shown a declared error."""
    return "\n".join(
        f"unit {unit}: two drafts of its cases hold none that returns {code}. If no input of its declared types that "
        f"meets its preconditions can cause it (a value typed enum:.. or bool is never invalid), remove {code} from "
        "the signature and the spec; when the request itself names that code, keep it and widen the input so it can "
        "be reached (a plain int or string instead of the enum). Otherwise state in the spec exactly which input "
        "returns it." for unit, code in sorted(errors))


def unreachable_reports(design: BuildSpec, batch: list[str], reply: dict[str, Any]) -> dict[str, str]:
    """{"unit/E_CODE": reason} for each declared error that the case writer says no input of `batch` can cause.

    A report naming a unit that was not asked, or a code its signature does not declare, is ignored."""
    named = reply.get("unreachable_errors")
    if not isinstance(named, list):
        return {}
    declared = {u.name: set(_errors(u)) for u in design.units if u.name in batch}
    only = batch[0] if len(batch) == 1 else ""
    found: dict[str, str] = {}
    for item in named:
        entry = item if isinstance(item, dict) else {"error": item}
        unit, code = str(entry.get("unit") or only), str(entry.get("error", ""))
        if code in declared.get(unit, ()):
            found[f"{unit}/{code}"] = " ".join(str(entry.get("reason", "")).split())[:240]
    return found


def unreachable_request(errors: set[tuple[str, str]], reasons: dict[str, str]) -> str:
    """What the contract drafter is told when the case writer reports a declared error that cannot be caused."""
    return "\n".join(
        f"unit {unit}: the case writer reports that no input can return {code}"
        + (f" ({reasons[f'{unit}/{code}']})" if reasons.get(f"{unit}/{code}") else "")
        + f". Check this against the spec and the preconditions. If it is right, remove {code} from the signature and "
        "the spec, or change the bound so that an input of the declared types can cause it (a test list may hold up "
        f"to 70000 items); a code the request itself names must stay and become reachable. If it is wrong, state in "
        f"the spec exactly which input returns {code}." for unit, code in sorted(errors))


_SAYS_REMOVED = re.compile(r"(?i)\b(?:unreachable|omit\w*|remov\w*|drop\w*|no longer)\b")


def with_removals_stated(design: BuildSpec, asked: set[tuple[str, str]]) -> BuildSpec:
    """An error taken out of a contract changes what the program does, so it is listed for the approver: one entry a
    unit, and none for a code that an assumption of the contract's own already says the unit dropped."""
    units = {u.name: u for u in design.units}
    gone: dict[str, list[str]] = {}
    for name, code in sorted(asked):
        if name in units and code not in _errors(units[name]):
            gone.setdefault(name, []).append(code)
    ours = tuple(f"{name} no longer declares " for name in gone)
    kept = [a for a in design.assumptions if not (ours and a.statement.startswith(ours))]
    own = [a.statement for a in kept if _SAYS_REMOVED.search(a.statement)]
    for name, codes in gone.items():
        codes = [c for c in codes if not any(re.search(rf"\b{name}\b", s) and re.search(rf"\b{c}\b", s) for s in own)]
        if codes:
            them = "them" if len(codes) > 1 else "it"
            kept.append(AssumptionDesign(category="ERROR_SEMANTICS", statement=(
                f"{name} no longer declares {', '.join(codes)}: no drafted case could cause {them} with an input of "
                f"its declared types. Check that you do not need {them}.")))
    return design if tuple(kept) == design.assumptions \
        else design.model_copy(update={"assumptions": tuple(kept)})


def constant_gaps(findings: list[tuple[str, str]]) -> set[tuple[str, str, str]]:
    """(unit, output path, value) for every open gap of that kind."""
    return {(message.split()[1], path, value.strip('"'))
            for code, message in findings if code == "BOUNDARY_GAP"
            for path, value in _CONSTANT_GAP.findall(message)}


def only_constant_gaps(findings: list[tuple[str, str]]) -> bool:
    """Whether stating constants is all that stands between this design and a passing audit."""
    return bool(findings) and all(
        code == "BOUNDARY_GAP" and all(_CONSTANT_GAP.match(item)
                                       for item in message.partition(" still needs ")[2].split("; "))
        for code, message in findings)


def constant_request(gaps: set[tuple[str, str, str]]) -> str:
    return "\n".join(f"unit {unit}: new cases could not show a value of the output {path} other than {value}. If no "
                     "allowed input can give another one (a refusal with an error code gives no value at all), add "
                     f'the sentence "{path} is always {value}" to its spec and change nothing else; otherwise leave '
                     "the unit as it is."
                     for unit, path, value in sorted(gaps))


def constant_reports(design: BuildSpec, batch: list[str], reply: dict[str, Any]) -> set[tuple[str, str, str]]:
    """(unit, output path, value) for each output that the case writer says can only have one value.

    It is only a reason to ask at once: the planner still has to state it. A unit that was not asked, or a path its
    output record does not have, is ignored."""
    named = reply.get("constant_outputs")
    if not isinstance(named, list):
        return set()
    units = {u.name: u for u in design.units if u.name in batch}
    only = batch[0] if len(batch) == 1 else ""
    found: set[tuple[str, str, str]] = set()
    for item in named:
        if not isinstance(item, dict) or "value" not in item:
            continue
        unit = units.get(str(item.get("unit") or only))
        path = str(item.get("field", "")).removeprefix("output.")
        value = _canonical(item["value"])
        if unit is None or value is None or not path:
            continue
        try:
            record = design.types.get(parse_signature(unit.signature)[2], {})
        except PreflightError:
            continue
        if path.split(".")[0] in record:
            found.add((unit.name, path, value.strip('"')))
    return found


def with_constant_confirmed(design: BuildSpec, name: str, path: str, value: str) -> BuildSpec:
    """`design` with the approver's own statement that the output `path` of `name` is always `value`."""
    sentence = f"{path} is always {value}."
    units = tuple(u.model_copy(update={"spec": f"{u.spec.rstrip()} {sentence}"}) if u.name == name else u
                  for u in design.units)
    statement = f"{name}: {sentence} You confirmed that no input it accepts gives another value."
    added = AssumptionDesign(category="ERROR_SEMANTICS", provenance="USER_EXPLICIT", statement=statement)
    return design.model_copy(update={"units": units, "assumptions": (*design.assumptions, added)})


def with_language_stated(design: BuildSpec, request: str) -> BuildSpec:
    """A new build from a request that names no language: the planner's choice of one is listed for the approver."""
    if design.mode != "GREENFIELD" or not design.units or requested_languages(request):
        return design
    names = {"rust": "Rust", "python": "Python", "typescript": "TypeScript", "javascript": "JavaScript",
             "cpp20": "C++20", "go": "Go"}
    chosen = sorted({names[u.language] for u in design.units})
    statements = " ".join(a.statement for a in design.assumptions)
    if all(re.search(rf"(?<![\w+]){re.escape(name)}(?![\w+])", statements) for name in chosen):
        return design
    added = AssumptionDesign(category="TOOLCHAIN_PIN", statement=(
        f"The request names no language, so the planner chose {' and '.join(chosen)}. Ask for another if you want "
        "one."))
    return design.model_copy(update={"assumptions": (*design.assumptions, added)})


def with_constants_stated(design: BuildSpec, redrawn: BuildSpec, gaps: set[tuple[str, str, str]]) -> BuildSpec:
    """`design` with each constant the redraw states added to its unit's spec, and listed for the approver.

    Nothing else of the redraw is taken, so every locked case still answers the contract it was written for."""
    said = {u.name: u.spec for u in redrawn.units}
    units, added = [], []
    for unit in design.units:
        spec = unit.spec
        for name, path, value in sorted(gaps):
            stated = rf"\b{re.escape(path)}\s+is\s+always\s+[\"']?{re.escape(value)}(?!\w|\.\d)"
            if name != unit.name or not re.search(stated, said.get(name, ""), re.I):
                continue
            spec = f"{spec.rstrip()} {path} is always {value}."
            added.append(AssumptionDesign(category="ERROR_SEMANTICS", statement=(
                f"{name}: its spec now says {path} is always {value}, because new cases could not show another value "
                "and the planner found none. Check that this is right.")))
        units.append(unit if spec == unit.spec else unit.model_copy(update={"spec": spec}))
    if not added:
        return design
    return design.model_copy(update={"units": tuple(units), "assumptions": (*design.assumptions, *added)})


# ---- the independent second reading ---------------------------------------------------------------------------

_DELIMITERS = ((",", "comma"), ("\t", "tab"), (";", "semicolon"))
_MAX_COUNTED = 40


def input_counts(value: Any) -> dict[str, dict[str, Any]]:
    """Exact sizes of every list and string in one input, keyed by path. A reader that counts 99 fields by eye
    reads 101; the host does not."""
    counts: dict[str, dict[str, Any]] = {}

    def walk(item: Any, path: str) -> None:
        if len(counts) >= _MAX_COUNTED:
            return
        if isinstance(item, str):
            lines = (item[:-1] if item.endswith("\n") else item).split("\n")
            found: dict[str, Any] = {"chars": len(item)}
            if len(lines) > 1:
                found["lines"] = len(lines)
            for mark, word in _DELIMITERS:
                if mark in item:
                    fields = [line.count(mark) + 1 for line in lines]
                    found[f"{word}_fields"] = fields[0] if len(fields) == 1 else fields[:32]
            counts[path or "input"] = found
        elif isinstance(item, list):
            counts[path or "input"] = {"len": len(item)}
            for index, entry in enumerate(item):
                walk(entry, f"{path}[{index}]")
        elif isinstance(item, dict):
            for key, entry in item.items():
                walk(entry, f"{path}.{key}" if path else str(key))

    walk(value, "")
    return counts


def _question(identifier: str, unit: str, value: Any) -> dict[str, Any]:
    """The input as written, repeat markers and all, with the host's count of what it expands to."""
    try:
        counts = input_counts(expand(value))
    except RepeatError:
        counts = {}
    return {"id": identifier, "unit": unit, "input": value, **({"counts": counts} if counts else {})}


def review_questions(design: BuildSpec, names: list[str], cases: list[dict[str, Any]],
                     impossible: dict[str, Any]) -> list[dict[str, Any]]:
    """The inputs a second reader is asked about: never the expected values, never the kind."""
    asked = [_question(c["case_id"], c["unit"], json.loads(c["input_jcs"])) for c in cases if c["unit"] in names]
    for unit in design.units:
        if unit.name in names:
            asked += [_question(f"{contract_key(unit, design.types)}-{n}", unit.name, json.loads(value))
                      for n, value in enumerate(_inputs(impossible, contract_key(unit, design.types)))]
    return asked


def same_answer(left: str, right: str) -> bool:
    """Whether two expected values are one answer. A repeat marker equals what it expands to."""
    try:
        return values_equal(drop_nulls(expand_text(left)), drop_nulls(expand_text(right)))
    except RepeatError:
        return False


# Words that make the spacing of a JSON string part of the answer. "no spaces after" is the opposite of that.
_SPACED = re.compile(r"(?i)\b(?:pretty[- ]?print\w*|pretty[- ]?(?:json|format\w*)|indent\w*|multi[- ]?line json|"
                     r"(?<!no )(?<!without a )(?<!without )(?:single |one )?space after (?:each |every |the )?"
                     r"(?:comma|colon|separator|[\"'`]?[,:])|default json\.dumps (?:spacing|separators|format))")


def squeeze_json(text: str) -> str | None:
    """`text` without the whitespace between its JSON tokens, when it is one JSON object or array; else None.
    Keys, their order, numbers and the inside of every string stay as written."""
    if not text.lstrip().startswith(("{", "[")):
        return None
    try:
        json.loads(text)
    except (ValueError, RecursionError):
        return None
    kept, in_string, escaped = [], False, False
    for char in text:
        if in_string:
            kept.append(char)
            if escaped:
                escaped = False
            elif char == "\\":
                escaped = True
            elif char == '"':
                in_string = False
        elif char not in " \t\r\n":
            kept.append(char)
            in_string = char == '"'
    return "".join(kept)


def _strings(value: Any) -> set[str]:
    if isinstance(value, str):
        return {value}
    if isinstance(value, dict):
        return set().union(*map(_strings, value.values()))
    return set().union(*map(_strings, value)) if isinstance(value, list) else set()


def _squeezed(value: Any, passed_through: set[str]) -> Any:
    """`value` with each JSON text in it written compactly. A string the input holds is left as it is: a unit that
    hands it back must hand it back unchanged."""
    if isinstance(value, str):
        compact_text = squeeze_json(value)
        return value if compact_text is None or value in passed_through else compact_text
    if isinstance(value, dict):
        return {key: _squeezed(item, passed_through) for key, item in value.items()}
    return [_squeezed(item, passed_through) for item in value] if isinstance(value, list) else value


def respaced(unit: UnitDesign | None, request: str, case: dict[str, Any], other: str) -> str | None:
    """The locked expected value written compactly, when the two readings differ only in the spacing of JSON held in
    a string and nothing asks for that spacing. None for any other difference."""
    if unit is None or _SPACED.search(" ".join([unit.spec, *unit.postconditions, request])):
        return None
    try:
        passed = _strings(json.loads(case["input_jcs"]))
        mine = _squeezed(json.loads(case["expect_jcs"]), passed)
        theirs = _squeezed(json.loads(other), passed)
    except (ValueError, RecursionError):
        return None
    written = _canonical(mine)
    second = _canonical(theirs)
    return written if written and second and same_answer(written, second) else None


def _canonical(value: Any) -> str | None:
    try:
        return canonical_jcs(value)
    except (IntegrityError, TypeError, ValueError):
        return None


def output_shape(design: BuildSpec, name: str) -> str:
    """The exact top-level fields of what a unit returns, as a second reader is told them. "" when the design does
    not say."""
    unit = next((u for u in design.units if u.name == name), None)
    try:
        out_type = parse_signature(unit.signature)[2] if unit else ""
    except PreflightError:
        return ""
    fields = design.types.get(out_type)
    if not isinstance(fields, dict) or not fields:
        return ""
    declared = ", ".join(f"{field}: {kind}" for field, kind in fields.items())
    asked = ", ".join(f'"{field}": ..' for field in fields)
    return f'{name} -> {out_type} {{ {declared} }}; every ok reply is {{"ok": {{{asked}}}}}'


class Shapes:
    """Reads a second reader's answer as a value of the unit's declared output type."""

    def __init__(self, design: BuildSpec):
        try:
            self.workspace = workspace_from_design(design)
        except PreflightError:
            self.workspace = None

    def read(self, name: str, expect: Any) -> tuple[Any, str]:
        """(the answer, "") when it is a value the unit can return. A reply that only left out, or wrote twice, the
        name of the one field of the output record is put right first. Otherwise (the answer as given, why it is not
        one). An error answer is judged by `cannot_return`."""
        if self.workspace is None or not (isinstance(expect, dict) and set(expect) == {"ok"}) \
                or name not in self.workspace.units:
            return expect, ""
        out_type = self.workspace.units[name].out_type
        schema = self.workspace.schema(out_type)

        def faults(value: Any) -> list[str]:
            try:
                return violations(drop_nulls(expand(value)), schema)
            except RepeatError as exc:
                return [str(exc)]

        given = expect["ok"]
        found = faults(given)
        if not found:
            return expect, ""
        fields = self.workspace.fields(out_type)
        if len(fields) == 1:
            field = fields[0][0]
            named = isinstance(given, dict) and set(given) == {field}
            if not named and not faults({field: given}):
                return {"ok": {field: given}}, ""
            if named and isinstance(given[field], dict) and set(given[field]) == {field} and not faults(given[field]):
                return {"ok": given[field]}, ""
        return expect, "; ".join(found[:2])


_REAL_COMPONENT = re.compile(
    r"(?i)\b(?:rust|python|typescript|javascript|node\.js|c\+\+|cpp20?|golang|cli|command[- ]line|argv|"
    r"c[- ]abi|ctypes|cbindgen|pyo3|ffi|bridge|wrapper|endpoint|server|client|daemon|exporter|formatter|report)\b"
)
_TEST_OR_SAFETY_PART = re.compile(
    r"(?i)\b(?:tests?|test[- ]?(?:cases?|suite|pack|vectors?|harness|runner)|oracles?|locked[- ]cases?|"
    r"edge[- ]cases?|assertions?|checks?|stack[- ]overflow(?:\s+(?:protection|prevention|guard|safety))?|"
    r"invariants?|postconditions?|preconditions?)\b"
)


def _is_non_unit_requirement(part: str, quote: str, has_cases: bool) -> bool:
    """Filter bogus second-reading missing-part claims that mistake tests, oracles, or safety properties for units."""
    combined = f"{part} {quote}"
    if _REAL_COMPONENT.search(part):
        return False
    if not _TEST_OR_SAFETY_PART.search(part):
        return False
    # Test/oracle phrases are satisfied by the LockedOraclePack when the design already has cases;
    # pure safety/invariant/postcondition phrases are never separate units.
    if re.search(r"(?i)\b(?:stack[- ]overflow|invariants?|postconditions?|preconditions?)\b", combined):
        return True
    return has_cases


def review_results(design: BuildSpec, cases: list[dict[str, Any]], impossible: dict[str, Any],
                   replies: list[dict[str, Any]], request: str) -> dict[str, Any]:
    """Compare a second reading with the drafted cases. A case it did not answer counts as unchecked."""
    answers: dict[str, dict[str, Any]] = {}
    parts: list[dict[str, str]] = []
    said = " ".join(request.split()).lower()
    names = {u.name for u in design.units}
    has_cases = bool(cases or design.cases)
    for reply in replies:
        for raw in reply.get("answers") or []:
            if isinstance(raw, dict) and "expect" in raw:
                answers[str(raw.get("id"))] = raw
        for raw in reply.get("parts") or []:
            if not isinstance(raw, dict):
                continue
            quote = " ".join(str(raw.get("quote", "")).split())
            part_name = str(raw.get("part") or quote)[:120]
            units = raw.get("units")
            # Only words the request really holds, and only when no unit at all is named for them.
            unprovided = isinstance(units, list) and not names & set(map(str, units))
            if unprovided and len(quote) >= 2 and quote.lower() in said \
                    and not _is_non_unit_requirement(part_name, quote, has_cases):
                parts.append({"part": part_name, "quote": quote[:200]})
    disputes, checked, spaced, unreadable = [], [], [], []
    designs = {u.name: u for u in design.units}
    shapes = Shapes(design)
    for case in cases:
        raw = answers.get(case["case_id"])
        if raw is None:
            continue
        expect = raw["expect"]
        if expect is not None and not (isinstance(expect, dict) and len(expect) == 1 and set(expect) <= {"ok", "err"}):
            continue
        expect, fault = shapes.read(case["unit"], expect)
        if fault:  # not an answer the unit could give, so no second answer: the case stays as one not read again
            unreadable.append({"unit": case["unit"], "input_jcs": case["input_jcs"],
                               "expect_jcs": case["expect_jcs"], "why": fault[:200]})
            continue
        other = _canonical(expect)
        if other is None:
            continue
        if expect is not None and same_answer(case["expect_jcs"], other):
            checked.append(case_mark(case))
            continue
        kind = raw.get("kind")
        item = {"unit": case["unit"], "input_jcs": case["input_jcs"], "expect_jcs": case["expect_jcs"],
                "other_jcs": other, "other_kind": kind if kind in ("ok", "nok") else ""}
        compact_expect = None if expect is None else respaced(designs.get(case["unit"]), request, case, other)
        if compact_expect is None:
            checked.append(case_mark(case))
            disputes.append(item)
        else:  # one answer, spaced two ways: the card service locks the compact spelling
            checked.append(case_mark({**case, "expect_jcs": compact_expect}))
            spaced.append({**item, "case_id": case["case_id"], "compact_jcs": compact_expect})
    refused, accepted = [], []
    for unit in design.units:
        key = contract_key(unit, design.types)
        for n, value in enumerate(_inputs(impossible, key)):
            expect = (answers.get(f"{key}-{n}") or {}).get("expect")
            if isinstance(expect, dict) and set(expect) == {"err"} and str(expect["err"]) in _errors(unit):
                refused.append({"contract": key, "input_jcs": value, "code": str(expect["err"])})
            elif isinstance(expect, dict) and set(expect) == {"ok"}:
                accepted.append({"contract": key, "input_jcs": value})
    return {"status": "done", "disputes": disputes, "checked": checked, "parts": parts, "respaced": spaced,
            "unreadable": unreadable,
            "units": sorted(names), "refused": refused, "accepted": accepted}


def case_mark(case: dict[str, Any]) -> str:
    return _identifier(case["unit"], case["input_jcs"], case["expect_jcs"])


# ---- flags -----------------------------------------------------------------------------------------------------

def card_flags(design: BuildSpec, request: str, review: dict[str, Any], impossible: dict[str, Any],
               planned: list[str]) -> tuple[list[dict[str, Any]], list[str]]:
    """(flags, notes) for the design as it is now. `planned` lists the ids of the cases the planner wrote."""
    flags: list[dict[str, Any]] = []
    notes: list[str] = []

    def flag(code: str, unit: str, message: str, *key: str, blocking: bool = False, **extra: Any) -> None:
        flags.append({"id": _identifier(code, unit, *key), "code": code, "unit": unit, "message": message,
                      "blocking": blocking, **extra})

    cases = [c.model_dump(mode="json") for c in design.cases]
    by_input = {(c["unit"], c["input_jcs"]): c for c in cases}
    designs = {u.name: u for u in design.units}
    for item in review.get("disputes", []):
        case = by_input.get((item["unit"], item["input_jcs"]))
        if case is None or case["expect_jcs"] != item["expect_jcs"]:
            continue  # corrected, dropped or redrawn since
        other = item["other_jcs"]
        undecided = other == "null"
        second = "says the spec does not decide this input" if undecided else f"gets {other[:300]}"
        sizes = marked_sizes(json.loads(case["input_jcs"]))
        message = (f"{case['case_id']}: input {case['input_jcs'][:300]}{f' ({sizes})' if sizes else ''} is locked as "
                   f"{case['expect_jcs'][:300]}; a second reading of the contract {second}.")
        answer = {} if undecided else json.loads(other)
        unusable = cannot_return(designs.get(item["unit"]), answer)
        if unusable:
            message = (message[:-1] + f", which {item['unit']} cannot return: its signature declares no such error.")
        if "ok" in answer:
            try:
                broken = [p for p in designs[item["unit"]].postconditions
                          if not predicates.evaluate(p, expand_text(case["input_jcs"]), expand(answer["ok"]))]
            except PreflightError:  # a hand edit left a predicate that does not parse: the audit says so
                broken = []
            if broken:
                message += f" That second answer breaks the postcondition {broken[0]}."
        flag(DISPUTED, item["unit"], message, case["input_jcs"], case["expect_jcs"], other,
             case_id=case["case_id"], other_expect="" if undecided or unusable else other,
             other_kind="" if unusable else item["other_kind"])

    # A case the second reading agreed with, and that a body written from the contract still answers differently.
    for item in review.get("rehearsed", []):
        case = by_input.get((item["unit"], item["input_jcs"]))
        if case is None or case["expect_jcs"] != item["expect_jcs"]:
            continue
        other = item["other_jcs"]
        sizes = marked_sizes(json.loads(case["input_jcs"]))
        # A body held to a confirmed case was shown its value; one beside an unread case was not.
        said = (f"the second reading gave no answer of the declared output type, and a rehearsal body written from "
                f"the contract alone returns {other[:300]}." if item.get("unread") else
                f"a rehearsal body written from the contract alone returns {other[:300]}, even after being shown "
                "the locked value.")
        message = (f"{case['case_id']}: input {case['input_jcs'][:300]}{f' ({sizes})' if sizes else ''} is locked as "
                   f"{case['expect_jcs'][:300]}; {said}")
        flag(DISPUTED, item["unit"], message, "rehearsal", case["input_jcs"], case["expect_jcs"], other,
             case_id=case["case_id"], other_expect=other,
             other_kind="nok" if "err" in json.loads(other) else "")

    for label, quote in missing_parts(request, design):
        flag(MISSING, "", f'The request says "{quote}", and no unit is {label}.', label)
    if review.get("units") == sorted(designs):
        for part in review.get("parts", []):
            flag(MISSING, "", f'The request says "{part["quote"]}", and a second reading finds no unit for '
                              f'{part["part"]}.', part["quote"])

    refused = {(r["contract"], r["input_jcs"]): r["code"] for r in review.get("refused", [])}
    accepted = {(r["contract"], r["input_jcs"]) for r in review.get("accepted", [])}
    for unit in design.units:
        key = contract_key(unit, design.types)
        inputs = _inputs(impossible, key)
        if not inputs and not impossible.get(key, {}).get("complete", True):
            notes.append(f"{unit.name}: whether its postconditions can be met on every allowed input was only partly "
                         "checked.")
        open_inputs = [value for value in inputs if (key, value) not in refused]
        if inputs and not open_inputs:
            notes.append(f"{unit.name}: no output satisfies the postconditions for {inputs[0][:200]}; a second "
                         f"reading says the unit refuses it with {refused[key, inputs[0]]}.")
        if not open_inputs:
            continue
        codes = _errors(unit)
        message = (f"{unit.name}: the preconditions allow {open_inputs[0][:300]} and no output satisfies every "
                   "postcondition. ")
        if not codes:
            message += "The unit declares no error, so no implementation can pass on this input."
        elif (key, open_inputs[0]) in accepted:
            message += "A second reading says the unit accepts this input, so no implementation could pass on it."
        else:
            message += "Unless the unit refuses this input with an error, no implementation can pass on it."
        flag(NO_OUTPUT, unit.name, message, key, blocking=not codes)

    seen_again = set(review.get("checked", []))
    unread: dict[str, list[str]] = {}
    for item in review.get("unreadable", []):
        case = by_input.get((item["unit"], item["input_jcs"]))
        if case is not None and case["expect_jcs"] == item["expect_jcs"] and case_mark(case) not in seen_again:
            unread.setdefault(item["unit"], []).append(case["case_id"])
    for name, identifiers in unread.items():
        notes.append(f"{name}: the second reading twice gave no answer of the declared output type for "
                     f"{', '.join(sorted(set(identifiers))[:6])}, so the locked value stands unread. It passes the "
                     "audit.")

    status = review.get("status", "")
    # A case the approver has answered is theirs, not the planner's, and needs no second reading.
    written = [c for c in cases if c["case_id"] in set(planned) and c["unit"] in designs
               and c["authority"] == "SPEC_DERIVED_PRE_IMPL"]
    if written:
        seen = set(review.get("checked", []))
        unchecked = sum(case_mark(c) not in seen for c in written)
        if status == "done":
            notes.append(f"Expected values: {len(written) - unchecked} of {len(written)} locked case(s) the planner "
                         "wrote were read a second time."
                         + (f" {unchecked} were not." if unchecked else "")
                         + (f" {review['failed']}" if review.get("failed") else ""))
        else:
            notes.append("Expected values were not independently rechecked"
                         + (f": {status}" if status else "") + ".")
    return flags, [re.sub(r"\s+", " ", n) for n in notes]
