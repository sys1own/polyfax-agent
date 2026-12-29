"""One synthesis request: build Block C, call the right role, and turn the reply into code or an escalation."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from polyfax_agent.control.context_compiler import SoftwareEpochContextCompiler
from polyfax_agent.control.deepseek_provider import Provider
from polyfax_agent.emitters.model import Unit
from polyfax_agent.overlay.workspace import UnitCode

UNDECIDED = re.compile(
    r"(?i)\b(undecided|unspecified|tbd|to be (?:confirmed|decided|determined)|not (?:yet )?(?:decided|specified)|"
    r"open question)\b")
WITNESS_KINDS = ("UNDERSPECIFIED_EDGE_CASE", "DEPENDENCY_INFEASIBLE", "CONTRACT_CONFLICT")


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


class Synthesizer:
    def __init__(self, provider: Provider, compiler: SoftwareEpochContextCompiler):
        self.provider, self.compiler = provider, compiler

    def _call(self, role: str, header: str, details: dict[str, str], label: str,
              max_tokens: int = 4096) -> dict[str, Any] | None:
        return self.provider.call(role, self.compiler.prefix, self.compiler.task(header, details), label=label,
                                  max_tokens=max_tokens, prefix_digest=self.compiler.prefix_digest)

    def _compile_request(self, unit: Unit, failure: str, previous: str, guidance: str
                         ) -> tuple[str, str, dict[str, str]]:
        header = f"MODE: COMPILE\nTARGET uid={unit.uid} name={unit.name} language={unit.language}"
        role = "role2_translator" if guidance else "role3_compiler"
        return role, header, {"ARCHITECT GUIDANCE": guidance, "PREVIOUS FAILURE": failure, "PREVIOUS BODY": previous}

    def prompt_key(self, unit: Unit, *, failure: str = "", previous: str = "", guidance: str = ""
                   ) -> tuple[str, str, str]:
        """Everything that decides what `compile` would send, after clipping: two equal keys are the same prompt."""
        role, header, details = self._compile_request(unit, failure, previous, guidance)
        return role, self.compiler.prefix_digest, self.compiler.task(header, details)

    def compile(self, unit: Unit, *, failure: str = "", previous: str = "", guidance: str = ""
                ) -> tuple[UnitCode | None, dict[str, Any] | None]:
        """(code, raw reply). Code is None when the reply is unusable or an escalation."""
        role, header, details = self._compile_request(unit, failure, previous, guidance)
        reply = self._call(role, header, details, unit.name)
        if not reply or not isinstance(reply.get("body_code"), str) or not reply["body_code"].strip():
            return None, reply
        imports = reply.get("extra_std_imports") or []
        imports = tuple(str(i).strip() for i in imports if str(i).strip()) if isinstance(imports, list) else ()
        return UnitCode(reply["body_code"], imports), reply

    def patch(self, uid: str, path: str, names: list[str], source: str, *, failure: str = "",
              guidance: str = "") -> dict[str, Any] | None:
        header = f"MODE: PATCH\nTARGET uid={uid} file={path} units={', '.join(names)}"
        block = self.compiler.task(header, {"ARCHITECT GUIDANCE": guidance, "PREVIOUS FAILURE": failure})
        # The file is the task's payload, so it is carried whole beside the clipped details.
        return self.provider.call("role2_translator" if guidance else "role3_compiler", self.compiler.prefix,
                                  f"{block}\nCURRENT FILE {path}:\n{source[:9000]}", label=path,
                                  prefix_digest=self.compiler.prefix_digest)

    def analyse(self, unit: Unit, failure: str, previous: str, refutations: str = "") -> Analysis:
        """Role 1: root cause and approach, or a contradiction among what was refuted. Never code."""
        reply = self._call("role1_architect", f"ANALYSE\nTARGET uid={unit.uid} name={unit.name}",
                           {"REFUTATIONS": refutations, "FAILURE": failure, "PREVIOUS BODY": previous},
                           f"analyse:{unit.name}", 6144)
        if not reply:
            return Analysis()
        guidance = f"{reply.get('diagnosis', '')}\n{reply.get('approach', '')}".strip()[:1500]
        if str(reply.get("decision", "")).strip().upper() != "ESCALATE_CONTRADICTION":
            return Analysis(guidance)
        named = reply.get("case_ids")
        return Analysis(guidance, tuple(dict.fromkeys(str(c) for c in named)) if isinstance(named, list) else (),
                        str(reply.get("contract_clause") or "")[:300], str(reply.get("why") or "")[:300], True)

    def falsify(self, unit: Unit) -> list[Any] | None:
        """Role 4: blind to every implementation, its inputs are judged only by the host. A reply that is cut off
        or malformed keeps its complete inputs; with none, it is asked for once more, small."""
        header = f"MODE: FALSIFY\nTARGET uid={unit.uid} name={unit.name}"
        for details, penalty in (({}, 0.0), ({"LIMITS": COMPACT_CRITIC}, 0.15)):
            reply = self.provider.call(
                "role4_dual_critic", self.compiler.prefix, self.compiler.task(header, details),
                label=f"falsify:{unit.name}", prefix_digest=self.compiler.prefix_digest, frequency_penalty=penalty)
            inputs = reply.get("inputs") if reply else salvage_inputs(self.provider.unparsed_reply)
            if isinstance(inputs, list) and inputs:
                return inputs[:12]
        return None
