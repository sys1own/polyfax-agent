"""Unified process exit codes and upstream subprocess translation."""

from __future__ import annotations

from enum import IntEnum


class PolyfaxExitCode(IntEnum):
    BUILD_CERTIFIED = 0
    INCONCLUSIVE_UNVERIFIED = 1
    SPEC_INFEASIBILITY_CERTIFIED = 2
    BUDGET_EXHAUSTED_CHECKPOINTED = 3
    STALLED_OR_ESCALATION_HALT = 4
    PREFLIGHT_OR_INTERNAL_ERROR = 5
    FATAL_INTEGRITY_OR_SECURITY_HALT = 6
    FATAL_TOOLCHAIN_HALT = 7


def translate_context_builder_exit(tool: str, code: int, reason: str = "") -> PolyfaxExitCode:
    """Map a `context-builder` / `context-bundler` exit status onto the unified table.

    `tool` is "builder" or "bundler"; `reason` is the failure reason or stderr text.
    Upstream exit 2 is never read as infeasibility: only the native provers certify exit 2.
    """
    text = reason.lower()
    exits = PolyfaxExitCode
    if code == 0:
        return exits.BUILD_CERTIFIED
    if tool == "builder":
        if code == 3:
            if "sandboxunavailable" in text or "sandbox unavailable" in text or "sandbox_unavailable" in text:
                return exits.FATAL_TOOLCHAIN_HALT
            return exits.FATAL_INTEGRITY_OR_SECURITY_HALT
        if code == 4:
            if "toolchain_failure" in text:
                return exits.FATAL_TOOLCHAIN_HALT
            if "oracle_incomplete" in text:
                return exits.FATAL_INTEGRITY_OR_SECURITY_HALT
            if any(k in text for k in ("repair_exhausted", "repair_budget", "circuit_breaker", "diverging")):
                return exits.STALLED_OR_ESCALATION_HALT
            return exits.INCONCLUSIVE_UNVERIFIED
        if code == 2:
            return exits.INCONCLUSIVE_UNVERIFIED
        if code == 6:
            return exits.BUDGET_EXHAUSTED_CHECKPOINTED
        if code == 7:
            return exits.STALLED_OR_ESCALATION_HALT
        return exits.PREFLIGHT_OR_INTERNAL_ERROR
    if tool == "bundler":
        if code in (2, 4):
            return exits.INCONCLUSIVE_UNVERIFIED
        if code == 3:
            return exits.FATAL_INTEGRITY_OR_SECURITY_HALT
        if code == 6:
            return exits.BUDGET_EXHAUSTED_CHECKPOINTED
        return exits.PREFLIGHT_OR_INTERNAL_ERROR
    raise ValueError(f"unknown upstream tool {tool!r}")
