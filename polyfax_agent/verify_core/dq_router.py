"""Duhem-Quine four-way fault attribution, evaluated in strict precedence order.

0 security/tamper or oracle inadequacy, 1 toolchain, 2 certified spec contradiction, 3 boundary or
architecture mismatch, 4 local unit bug. Infrastructure and specification faults never become coding bugs.
"""

from __future__ import annotations

from dataclasses import dataclass

from polyfax_agent.schemas.exit_codes import PolyfaxExitCode


@dataclass(frozen=True)
class Evidence:
    security_violation: str | None = None
    oracle_inadequate: str | None = None
    toolchain_fault: str | None = None
    contradiction_backend: str | None = None
    failing_uids: tuple[str, ...] = ()
    sentinel_reached: bool = False
    boundary_contract_failed: str | None = None
    interface_parity: float = 1.0
    escalation: bool = False
    diagnostic: str = ""


@dataclass(frozen=True)
class Route:
    precedence: int
    fault_class: str
    cert_tag: int
    action: str
    exit_code: PolyfaxExitCode
    spends_repair_budget: bool
    records_mep: bool


def route(evidence: Evidence, wave_uids: tuple[str, ...] = ()) -> Route:
    if evidence.security_violation:
        return Route(0, "SECURITY_OR_TAMPER_HALT", 0x25, "HALT",
                     PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT, False, False)
    if evidence.oracle_inadequate:
        return Route(0, "ORACLE_INADEQUACY", 0x24, "HALT",
                     PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, False, False)
    if evidence.toolchain_fault:
        return Route(1, "TOOLCHAIN_ENV_FAULT", 0x20, "HALT", PolyfaxExitCode.FATAL_TOOLCHAIN_HALT, False, False)
    if evidence.contradiction_backend:
        return Route(2, "SPEC_CONTRADICTION_CERTIFIED", 0x23, "HALT",
                     PolyfaxExitCode.SPEC_INFEASIBILITY_CERTIFIED, False, False)
    if evidence.escalation:
        return Route(3, "BOUNDARY_OR_ARCH_MISMATCH", 0x27, "ESCALATE",
                     PolyfaxExitCode.STALLED_OR_ESCALATION_HALT, False, False)
    spans_modules = len(set(evidence.failing_uids)) >= 2 and evidence.boundary_contract_failed is not None
    outside_wave = bool(wave_uids) and bool(evidence.failing_uids) and \
        not set(evidence.failing_uids) <= set(wave_uids)
    if evidence.sentinel_reached or spans_modules or outside_wave or evidence.interface_parity < 1.0:
        return Route(3, "BOUNDARY_OR_ARCH_MISMATCH", 0x22, "ARCH_PIVOT",
                     PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, False, True)
    return Route(4, "LOCAL_UNIT_IMPL_BUG", 0x21, "LOCAL_REPAIR",
                 PolyfaxExitCode.INCONCLUSIVE_UNVERIFIED, True, True)
