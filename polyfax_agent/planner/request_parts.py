"""Parts a request names that no unit of the design provides. Words only, zero model calls.

The audit judges the units a design has; it cannot miss one that was never drafted. This looks for the parts
people name outright: a language, a command line, a C ABI boundary. A match is a question for the approver, not
a verdict: a language can be named for another reason, so each finding quotes the words it rests on.
"""

from __future__ import annotations

import re
from collections.abc import Callable

from polyfax_agent.planner.language_preflight import requested_languages
from polyfax_agent.schemas.design import BuildSpec, UnitDesign

_LANGUAGES = (
    ("rust", "Rust", re.compile(r"\bRust\b", re.I)),
    ("python", "Python", re.compile(r"\bPython\b", re.I)),
    ("typescript", "TypeScript", re.compile(r"\bTypeScript\b", re.I)),
    ("javascript", "JavaScript", re.compile(r"\bJavaScript\b|\bNode\.js\b", re.I)),
    ("cpp20", "C++", re.compile(r"(?<![\w+])C\+\+|\bCpp(?:20)?\b", re.I)),
    # "Go" is also a verb, so only the forms that can mean nothing else.
    ("go", "Go", re.compile(r"\b[Gg]olang\b|\b(?:in|[Ii]n a|[Ww]ith a|[Aa]) Go\b(?! (?:ahead|back|to|through)\b)"
                            r"|\bGo (?:unit|service|module|function|program|package|layer|side|code|library|CLI)\b")),
)
_ABI = re.compile(r"\bC[- ]ABI\b|\bctypes\b|\bcbindgen\b|\bPyO3\b|\bFFI\b|extern \"C\"", re.I)
_CLI = re.compile(r"\bCLI\b|\bcommand[- ]line\b|\bargv\b", re.I)
_BETWEEN = r"(?:(?!\b(?:no|not|without)\b)[^.;\n]){0,24}?"  # "a Python library, not a CLI" asks for no CLI
_PYTHON_CLI = re.compile(rf"\bPython\b{_BETWEEN}(?:\bCLI\b|\bcommand[- ]line\b)"
                         rf"|(?:\bCLI\b|\bcommand[- ]line\b){_BETWEEN}\bin Python\b", re.I)
_REFUSED_BEFORE = re.compile(r"\b(?:no|not|without|never|don't|do not|instead of|rather than|drop|skip|remove)\b"
                             r"[^.;:,\n]{0,24}$", re.I)
_REFUSED_AFTER = re.compile(r"^[^.;,\n]{0,24}?\b(?:(?:is|are) not (?:needed|required|wanted)|unnecessary)\b", re.I)
_ARGUMENT_FIELDS = frozenset({"argv", "args", "arguments", "command_line"})


def _asked(pattern: re.Pattern[str], request: str) -> str:
    """The words that ask for a part, or "" when it is not named, or named to be left out anywhere."""
    found = ""
    for match in pattern.finditer(request):
        if _REFUSED_BEFORE.search(request[:match.start()]) or _REFUSED_AFTER.search(request[match.end():]):
            return ""
        if not found:
            # The words around it, up to 24 characters either way, never cut inside one of them.
            start, end = max(0, match.start() - 24), min(len(request), match.end() + 24)
            while start and not request[start - 1].isspace():
                start -= 1
            while end < len(request) and end > match.end() and not request[end].isspace() \
                    and not request[end - 1].isspace():
                end -= 1
            found = " ".join(request[start:end].split())
    return found


def required_languages(request: str) -> list[str]:
    """The languages the request plainly asks to build in, for the drafter to hear before it starts. A name must
    pass both readings: the one that refuses unbuildable requests and the one that later looks for missing units."""
    targets = requested_languages(request)
    return [language for language, _, pattern in _LANGUAGES if language in targets and _asked(pattern, request)]


def required_parts(request: str) -> list[str]:
    """What the drafter is told, before it starts, about the parts missing_parts() will look for."""
    said = []
    python = bool(_asked(_PYTHON_CLI, request))
    if python or _asked(_CLI, request):
        said.append(f"The request asks for a {'Python ' if python else ''}command line: give the "
                    f"{'Python ' if python else ''}unit the user runs a field argv: [string] in its input, and say in "
                    "its spec how it reads it. Where other units do the work it calls them itself, so it is an "
                    "ordinary unit: a CLI_ARG_PARSER only parses flags and calls nothing.")
    if _asked(_ABI, request):
        said.append("It asks for a C ABI boundary: give that a unit with emitter_kind FFI_PYO3_CBINDGEN_GLUE.")
    return said


def _reads_arguments(design: BuildSpec, unit: UnitDesign) -> bool:
    if unit.emitter_kind == "CLI_ARG_PARSER" or re.search(r"\bargv\b|\bcommand[- ]line\b", unit.spec, re.I):
        return True
    taken = re.search(r"\(\s*(\w+)\s*\)", unit.signature)
    fields = design.types.get(taken.group(1), {}) if taken else {}
    return any(name in _ARGUMENT_FIELDS and kind.startswith("[") for name, kind in fields.items())


def missing_parts(request: str, design: BuildSpec) -> list[tuple[str, str]]:
    """(what is missing, the request's words for it), for a new build. A patch keeps what the repository has."""
    if design.mode != "GREENFIELD" or not design.units:
        return []
    units = design.units
    languages = {u.language for u in units}
    found: list[tuple[str, str]] = []

    def need(label: str, pattern: re.Pattern[str], provided: Callable[[], bool]) -> None:
        quote = _asked(pattern, request)
        if quote and not provided():
            found.append((label, quote))

    for language, label, pattern in _LANGUAGES:
        need(f"a {label} unit", pattern, lambda language=language: language in languages)

    def bridged() -> bool:
        if any(u.emitter_kind == "FFI_PYO3_CBINDGEN_GLUE" for u in units):
            return True
        by_name = {u.name: u for u in units}
        # With no Python caller asked for, the generated bridge between two languages is the boundary.
        return not _asked(_LANGUAGES[1][2], request) and any(
            c in by_name and by_name[c].language != u.language for u in units for c in u.callees)

    need("a C ABI bridge unit", _ABI, bridged)
    need("a Python command line unit", _PYTHON_CLI,
         lambda: any(u.language == "python" and _reads_arguments(design, u) for u in units))
    if not any(label == "a Python command line unit" for label, _ in found):
        need("a command line unit", _CLI, lambda: any(_reads_arguments(design, u) for u in units))
    return found
