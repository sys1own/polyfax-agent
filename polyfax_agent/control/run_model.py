"""Headless run configuration, events and results shared by the builder and its user interfaces."""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

from polyfax_agent.schemas.exit_codes import PolyfaxExitCode

Event = dict[str, Any]
EventHook = Callable[[Event], None]


class Mode(StrEnum):
    SEED_SKELETON = "SEED_SKELETON"
    KAHN_WAVE_SYNTH = "KAHN_WAVE_SYNTH"
    LOCAL_REPAIR = "LOCAL_REPAIR"
    PRIMAL_ARCH_PIVOT = "PRIMAL_ARCH_PIVOT"
    DUAL_AUDIT_AND_INFEASIBILITY = "DUAL_AUDIT_AND_INFEASIBILITY"
    TERMINATE = "TERMINATE"


@dataclass
class RunConfig:
    budget_usd: float = 1.0
    max_unit_repairs: int = 3
    max_wave_repairs: int = 6
    max_pivots: int = 2
    max_mutants: int = 24
    fuzz_seeds: tuple[int, ...] = (101, 211)
    hidden_cases: tuple[dict[str, Any], ...] = ()
    dual_critic: bool = True
    keep_work: bool = False


@dataclass
class RunResult:
    run_id: str
    exit_code: PolyfaxExitCode
    verdict: str
    tcb_tier: str = "TIER_3_INTEGRATION_BASIC"
    gates: dict[str, bool] = field(default_factory=dict)
    certificates: list[dict[str, Any]] = field(default_factory=list)
    certificate_tag: int = 0
    units: list[dict[str, Any]] = field(default_factory=list)
    mutation: dict[str, dict[str, Any]] = field(default_factory=dict)
    witnesses: list[dict[str, Any]] = field(default_factory=list)
    waves_committed: int = 0
    waves_total: int = 0
    committed_wave_integration_errors: int = 0
    hidden_passed: int = 0
    hidden_total: int = 0
    untouched_byte_identity: float | None = None
    changed_files: list[str] = field(default_factory=list)
    spent_usd: float = 0.0
    budget_cap_usd: float = 0.0
    calls: list[dict[str, Any]] = field(default_factory=list)
    prefix_digests: dict[str, list[str]] = field(default_factory=dict)
    progress: list[dict[str, Any]] = field(default_factory=list)
    p_impossible: float | None = None  # the belief meter's last estimate, when it was ever updated
    epochs: int = 1
    events: list[Event] = field(default_factory=list)
    toolchain: dict[str, Any] = field(default_factory=dict)
    message: str = ""
