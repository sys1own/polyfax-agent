"""One synthesis request: build Block C, call the right role, and turn the reply into code or an escalation."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler
from polyfax_agent.control.deepseek_provider import (
    RECOVERY_TEMPERATURE,
    TRUNCATION_RETRY_TOKENS,
    Provider,
    estimate_tokens,
)
from polyfax_agent.emitters.model import Unit
from polyfax_agent.overlay.workspace import UnitCode

UNDECIDED = re.compile(
    r"(?i)\b(undecided|unspecified|tbd|to be (?:confirmed|decided|determined)|not (?:yet )?(?:decided|specified)|"
    r"open question)\b")
WITNESS_KINDS = ("UNDERSPECIFIED_EDGE_CASE", "DEPENDENCY_INFEASIBLE", "CONTRACT_CONFLICT")
log = logging.getLogger(__name__)


@dataclass(frozen=True)
class Escalation:
    unit: str
    uid: str
    witness_kind: str
    ambiguous: str
    behaviors: tuple[str, ...]
    trace: str


@dataclass(frozen=True)
class Analysis:
    """The architect's reply: a plan to repair, or the claim that no implementation can satisfy what is locked."""
    guidance: str = ""
    case_ids: tuple[str, ...] = ()
    clause: str = ""
    why: str = ""
    contradiction: bool = False


def clip_sentences(text: str, limit: int) -> str:
    """`text` on one line, within `limit`: cut after a sentence where one ends late enough, else after a word."""
    line = " ".join(text.split())
    if len(line) <= limit:
        return line
    head = line[:limit - 2]
    end = max(head.rfind(". "), head.rfind("; "))
    head = head[:end + 1] if end >= limit // 2 else head[:head.rfind(" ")] if " " in head else head
    return f"{head} …"


def parse_escalation(reply: dict[str, Any], unit_name: str, uid: str, spec_text: str) -> Escalation | None:
    """Accept an escalation only when the specification itself says something is undecided."""
    body = reply.get("escalation")
    if not isinstance(body, dict) or not UNDECIDED.search(spec_text):
        return None
    kind = body.get("witness_kind")
    behaviors = body.get("competing_behaviors") or []
    return Escalation(
        unit_name, uid, kind if kind in WITNESS_KINDS else WITNESS_KINDS[0], str(body.get("ambiguous", ""))[:300],
        tuple(str(b)[:200] for b in behaviors[:4]), str(body.get("minimal_repro_trace", ""))[:600])


# The architect's reply is a few lines, and most of what a local repair costs is thought it does not need. In the task
# and not in the prefix, so the cached bytes are the same as the compiler's.
QUICK_ANALYSIS = ("This is a local repair: the failure and the body below are all there is. Decide at once, without "
                  "deriving the contract again or weighing alternatives; keep your reasoning under 200 words.")
COMPACT_CRITIC = ("Your last reply was cut off or was not one JSON object with inputs. Reply with at most 6 inputs, "
                  "each under 200 characters, with no long or repeated filler.")


def salvage_inputs(text: str) -> list[Any]:
    """The complete objects at the start of a broken reply's "inputs" array."""
    found = re.search(r'"inputs"\s*:\s*\[', text)
    if not found:
        return []
    decoder, position, inputs = json.JSONDecoder(), found.end(), []
    while True:
        position = re.compile(r"[\s,]*").match(text, position).end()
        try:
            value, position = decoder.raw_decode(text, position)
        except (ValueError, RecursionError):
            return inputs
        if isinstance(value, dict):
            inputs.append(value)


# The calls that write code: one that is cut off is asked for once more with room to finish.
_BODY_ROLES = ("role3_compiler", "role2_translator")
_CUT_OFF_NOTE = ("\nThe previous reply was cut off at the output token limit. Reply with one complete JSON object and "
                 "keep the code compact.")
# Crates a model reaches for that no greenfield Rust unit has: Cargo.toml lists none.
_CRATES = r"(serde_json|serde|regex|itertools|anyhow|once_cell|lazy_static|chrono|byteorder|crc32fast|sha2|base64)"
_CRATE_USE = re.compile(rf"\b{_CRATES}::|\b(?:use|extern\s+crate)\s+{_CRATES}\b")
_RUST_TEXT = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*.*?\*/', re.S)


def external_crate(body: str, imports: tuple[str, ...]) -> str:
    """The outside crate a Rust body names, "" when it keeps to std. Strings and comments do not count."""
    code = _RUST_TEXT.sub('""', "\n".join([*imports, body]))
    for found in _CRATE_USE.finditer(code):
        name = found.group(1) or found.group(2)
        if not re.search(rf"\bmod\s+{name}\b", code):
            return name
    return ""


class Synthesizer:
    def __init__(self, provider: Provider, compiler: SoftwareEpochContextCompiler):
        self.provider, self.compiler = provider, compiler
        self.notify: Callable[[str, str], None] | None = None  # told why a call is being made again
        self.refusal = ""  # why the last body was not taken, when the host can say
        self.label = ""  # put before the unit's name where the call is reported

    def _send(self, role: str, user: str, label: str, max_tokens: int = 4096,
              effort: str = "", *, reasoning: bool = False) -> dict[str, Any] | None:
        def ask(text: str, ceiling: int, temperature: float = 0.0) -> dict[str, Any] | None:
            return self.provider.call(role, self.compiler.prefix, text, label=label, max_tokens=ceiling,
                                      prefix_digest=self.compiler.prefix_digest, temperature=temperature,
                                      effort=effort, reasoning=reasoning)

        reply = ask(user, max_tokens)
        diagnostic = "" if reply is not None else self.provider.calls[-1].diagnostic
        if role in _BODY_ROLES and diagnostic == "DEGENERATE_LOOP":  # more room would only loop longer
            why = "DEGENERATE_LOOP: the reply repeated itself and was stopped; asking again at temperature 0.2"
            log.warning("%s: %s", label, why)
            if self.notify:
                self.notify(label, why)
            reply = ask(user, max_tokens, RECOVERY_TEMPERATURE)
            if reply is not None:
                return reply
            diagnostic = self.provider.calls[-1].diagnostic
        if role not in _BODY_ROLES or diagnostic != "TRUNCATED_JSON":
            return reply
        used = self.provider.calls[-1].max_tokens
        ceiling = self.provider.governor.affordable_output(
            role, self.provider.model(role), estimate_tokens(self.compiler.prefix + user + _CUT_OFF_NOTE) + 64,
            TRUNCATION_RETRY_TOKENS)
        if ceiling <= used:
            return None
        why = f"TRUNCATED_JSON: cut off at {used} output tokens; retrying with {ceiling}"
        log.warning("%s: %s", label, why)
        if self.notify:
            self.notify(label, why)
        return ask(user + _CUT_OFF_NOTE, ceiling)

    def _call(self, role: str, header: str, details: dict[str, str], label: str,
              max_tokens: int = 4096, effort: str = "", *, reasoning: bool = False) -> dict[str, Any] | None:
        return self._send(role, self.compiler.task(header, details), label, max_tokens, effort, reasoning=reasoning)

    def _compile_request(self, unit: Unit, failure: str, previous: str, guidance: str
                         ) -> tuple[str, str, dict[str, str]]:
        header = f"MODE: COMPILE\nTARGET uid={unit.uid} name={unit.name} language={unit.language}"
        if unit.language == "cpp20":
            header += (f"\nSIGNATURE: {unit.out_type} {unit.name}(const {unit.in_type}& input). Inside it, In is "
                       f"{unit.in_type} and Out is {unit.out_type}.")
        if unit.language == "rust":
            header += (f"\nThe body returns Result<{unit.out_type}, &'static str>: every branch ends with Ok(out), "
                       "with no semicolon after it, or with return Ok(out);")
        role = "role2_translator" if guidance else "role3_compiler"
        return role, header, {"ARCHITECT GUIDANCE": guidance, "PREVIOUS FAILURE": failure, "PREVIOUS BODY": previous}

    def prompt_key(self, unit: Unit, *, failure: str = "", previous: str = "", guidance: str = ""
                   ) -> tuple[str, str, str]:
        """Everything that decides what `compile` would send, after clipping: two equal keys are the same prompt."""
        role, header, details = self._compile_request(unit, failure, previous, guidance)
        return role, self.compiler.prefix_digest, self.compiler.task(header, details)

    def compile(self, unit: Unit, *, failure: str = "", previous: str = "", guidance: str = "",
                reasoning: bool = False, max_tokens: int = 4096
                ) -> tuple[UnitCode | None, dict[str, Any] | None]:
        """(code, raw reply). Code is None when the reply is unusable or an escalation."""
        role, header, details = self._compile_request(unit, failure, previous, guidance)
        self.refusal = ""
        reply = self._call(role, header, details, self.label + unit.name, max_tokens=max_tokens, reasoning=reasoning)
        if not reply or not isinstance(reply.get("body_code"), str) or not reply["body_code"].strip():
            return None, reply
        imports = reply.get("extra_std_imports") or []
        imports = tuple(str(i).strip() for i in imports if str(i).strip()) if isinstance(imports, list) else ()
        crate = external_crate(reply["body_code"], imports) if unit.language == "rust" else ""
        if crate:
            self.refusal = (f"The body uses the crate {crate}, which does not exist here: Rust units compile with std "
                            "only. Write it again with std only.")
            return None, reply
        return UnitCode(reply["body_code"], imports), reply

    def patch(self, uid: str, path: str, names: list[str], source: str, *, failure: str = "",
              guidance: str = "") -> dict[str, Any] | None:
        header = f"MODE: PATCH\nTARGET uid={uid} file={path} units={', '.join(names)}"
        block = self.compiler.task(header, {"ARCHITECT GUIDANCE": guidance, "PREVIOUS FAILURE": failure})
        # The file is the task's payload, so it is carried whole beside the clipped details.
        return self._send("role2_translator" if guidance else "role3_compiler",
                          f"{block}\nCURRENT FILE {path}:\n{source[:9000]}", path)

    def analyse(self, unit: Unit, failure: str, previous: str, refutations: str = "", *, pivot: bool = False,
                weigh: bool = False) -> Analysis:
        """Role 1: root cause and approach, or a contradiction among what was refuted. Never code.

        A local repair is asked briefly. A change of architecture (`pivot`) is given more effort, and where the
        refuted bodies may show a contradiction (`weigh`) nothing tells it to hurry."""
        header = f"ANALYSE\nTARGET uid={unit.uid} name={unit.name}"
        if not pivot and not weigh:
            header += f"\n{QUICK_ANALYSIS}"
        reply = self._call("role1_architect", header,
                           {"REFUTATIONS": refutations, "FAILURE": failure, "PREVIOUS BODY": previous},
                           f"analyse:{unit.name}", 6144, "medium" if pivot else "low")
        if not reply:
            return Analysis()
        guidance = f"{reply.get('diagnosis', '')}\n{reply.get('approach', '')}".strip()[:1500]
        if str(reply.get("decision", "")).strip().upper() != "ESCALATE_CONTRADICTION":
            return Analysis(guidance)
        named = reply.get("case_ids")
        return Analysis(guidance, tuple(dict.fromkeys(str(c) for c in named)) if isinstance(named, list) else (),
                        str(reply.get("contract_clause") or "")[:300],
                        clip_sentences(str(reply.get("why") or ""), 900), True)

    def falsify(self, unit: Unit) -> list[Any] | None:
        """Role 4: blind to every implementation, its inputs are judged only by the host. A reply that is cut off
        or malformed keeps its complete inputs; with none, it is asked for once more, small."""
        header = f"MODE: FALSIFY\nTARGET uid={unit.uid} name={unit.name}"
        for details, temperature in (({}, 0.0), ({"LIMITS": COMPACT_CRITIC}, RECOVERY_TEMPERATURE)):
            reply = self.provider.call(
                "role4_dual_critic", self.compiler.prefix, self.compiler.task(header, details),
                label=f"falsify:{unit.name}", prefix_digest=self.compiler.prefix_digest, temperature=temperature)
            inputs = reply.get("inputs") if reply else salvage_inputs(self.provider.unparsed_reply)
            if isinstance(inputs, list) and inputs:
                return inputs[:12]
        return None
