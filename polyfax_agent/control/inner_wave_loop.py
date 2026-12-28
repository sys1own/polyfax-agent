"""One synthesis request: build Block C, call the right role, and turn the reply into code or an escalation."""

from __future__ import annotations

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


class Synthesizer:
    def __init__(self, provider: Provider, compiler: SoftwareEpochContextCompiler):
        self.provider, self.compiler = provider, compiler

    def _call(self, role: str, header: str, details: dict[str, str], label: str,
              max_tokens: int = 4096) -> dict[str, Any] | None:
        return self.provider.call(role, self.compiler.prefix, self.compiler.task(header, details), label=label,
                                  max_tokens=max_tokens, prefix_digest=self.compiler.prefix_digest)

    def compile(self, unit: Unit, *, failure: str = "", previous: str = "", guidance: str = ""
                ) -> tuple[UnitCode | None, dict[str, Any] | None]:
        """(code, raw reply). Code is None when the reply is unusable or an escalation."""
        header = f"MODE: COMPILE\nTARGET uid={unit.uid} name={unit.name} language={unit.language}"
        role = "role2_translator" if guidance else "role3_compiler"
        reply = self._call(role, header, {"ARCHITECT GUIDANCE": guidance, "PREVIOUS FAILURE": failure,
                                          "PREVIOUS BODY": previous}, unit.name)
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

    def analyse(self, unit: Unit, failure: str, previous: str) -> str:
        """Role 1: root cause and approach, never code."""
        reply = self._call("role1_architect", f"ANALYSE\nTARGET uid={unit.uid} name={unit.name}",
                           {"FAILURE": failure, "PREVIOUS BODY": previous}, f"analyse:{unit.name}", 6144)
        if not reply:
            return ""
        return f"{reply.get('diagnosis', '')}\n{reply.get('approach', '')}".strip()[:1500]

    def falsify(self, unit: Unit) -> list[Any] | None:
        """Role 4: blind to every implementation, its inputs are judged only by the host."""
        reply = self._call("role4_dual_critic", f"MODE: FALSIFY\nTARGET uid={unit.uid} name={unit.name}", {},
                           f"falsify:{unit.name}")
        inputs = reply.get("inputs") if reply else None
        return inputs[:12] if isinstance(inputs, list) else None
