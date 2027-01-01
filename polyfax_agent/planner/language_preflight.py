"""Refuse a request for a language this host cannot build, before any model call is paid for.

Words only. A language counts as asked for when the request names it as something to build in: not when it is
ruled out, named as what code is being ported from, or named as the kind of data a unit reads.
"""

from __future__ import annotations

import re

from polyfax_agent.schemas.errors import LanguageUnavailable
from polyfax_agent.toolchain import discovery

_PATTERNS = {
    "typescript": re.compile(r"\btypescript\b", re.I),
    "javascript": re.compile(r"\bjavascript\b", re.I),
    "rust": re.compile(r"\brust\b", re.I),
    "python": re.compile(r"\bpython\b", re.I),
    "cpp20": re.compile(r"(?<![\w+])c\+\+(?:20)?(?![\w+])|\bcpp20\b", re.I),
    # "go" is an ordinary English verb, so only the phrasings that can mean nothing but the language.
    "go": re.compile(r"\bgolang\b|\b(?:in|using|with)\s+go\b(?![-/]|\s+(?:ahead|back|to|through)\b)"
                     r"|\bgo\s+(?:function|module|package|cli|program|service|library|code|crate)\b", re.I),
}
# Attached directly to the name, so that "no dependencies, in TypeScript" still asks for TypeScript.
_NOT_WANTED_BEFORE = re.compile(r"\b(?:no|not|without|never|don't|do not|instead of|rather than|from)\s+"
                                r"(?:(?:in|using|use|with|writ\w+|a|an|any|the)\s+){0,3}$", re.I)
_NOT_WANTED_AFTER = re.compile(r"^[^.;,\n]{0,24}?\b(?:(?:is|are) not (?:needed|required|wanted)|unnecessary)\b", re.I)
_DATA_AFTER = re.compile(r"^[\s-]+(?:source(?:\s+files?)?|files?|snippets?|input)\b", re.I)


def requested_languages(request: str) -> set[str]:
    """The languages the request names as targets."""
    found = set()
    for language, pattern in _PATTERNS.items():
        for match in pattern.finditer(request):
            before, after = request[:match.start()], request[match.end():]
            if not (_NOT_WANTED_BEFORE.search(before) or _NOT_WANTED_AFTER.search(after)
                    or _DATA_AFTER.search(after)):
                found.add(language)
                break
    return found


def require_buildable(request: str) -> None:
    """Raise LanguageUnavailable (exit 7, HTTP 422) when the request asks for a language this host lacks."""
    asked = requested_languages(request)
    if not asked:
        return
    blocked = discovery.unavailable_languages()
    refused = sorted(asked & set(blocked))
    if refused:
        raise LanguageUnavailable(
            f"LANGUAGE_UNAVAILABLE: {'; '.join(blocked[name] for name in refused)}. The request asks for "
            f"{', '.join(refused)}, which this host cannot build, so nothing was sent to a model.")


# A verb of building and then a thing: "Build a rate limiter", "make me a cache", "I need a config parser".
_GOAL = re.compile(r"(?i)\b(?:build|implement|create|make|write|design|develop|code|add|need|want)\b"
                   r"(?:\s+(?:me|us))?(?:\s+(?:a|an|the|some|my|our))?\s+(?!(?:it|this|that|something|anything)\b)"
                   r"[a-z][a-z-]{2,}")


def names_a_goal(request: str) -> bool:
    """Whether the words plainly ask for something to be built, however briefly. Such a request is drafted in full,
    never answered with a question about what to build."""
    return _GOAL.search(request) is not None
