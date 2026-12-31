"""Typed errors. Every error carries the exit code it terminates a run with."""

from __future__ import annotations

from polyfax_agent.schemas.exit_codes import PolyfaxExitCode


class PolyfaxError(Exception):
    exit_code = PolyfaxExitCode.PREFLIGHT_OR_INTERNAL_ERROR


class PreflightError(PolyfaxError):
    """Refused before any work: bad input, unsupported request, missing approval."""


class CardError(PreflightError):
    """Action Card refusal carrying the HTTP status a web layer must answer with (400/409/422)."""

    def __init__(self, http_status: int, message: str):
        super().__init__(message)
        self.http_status = http_status


class IntegrityError(PolyfaxError):
    exit_code = PolyfaxExitCode.FATAL_INTEGRITY_OR_SECURITY_HALT


class SecurityError(IntegrityError):
    pass


class ToolchainFault(PolyfaxError):
    exit_code = PolyfaxExitCode.FATAL_TOOLCHAIN_HALT

    def __init__(self, message: str, subclass: str = "MISSING_BINARY", argv: tuple[str, ...] = ()):
        super().__init__(message)
        self.subclass = subclass
        self.argv = argv


class LanguageUnavailable(ToolchainFault):
    """A request for a language this host cannot build, refused before any model call."""

    code = "LANGUAGE_UNAVAILABLE"
    http_status = 422


class CallCancelled(PolyfaxError):
    """The operator stopped the run while a model call or a build step was in flight."""

    exit_code = PolyfaxExitCode.STALLED_OR_ESCALATION_HALT


class BudgetExhausted(PolyfaxError):
    exit_code = PolyfaxExitCode.BUDGET_EXHAUSTED_CHECKPOINTED


class ProviderError(PolyfaxError):
    exit_code = PolyfaxExitCode.PREFLIGHT_OR_INTERNAL_ERROR


class VaultError(PreflightError):
    """A Context Vault refusal: a stable code and the HTTP status a web layer must answer with."""

    def __init__(self, http_status: int, code: str, message: str):
        super().__init__(message)
        self.http_status = http_status
        self.code = code
