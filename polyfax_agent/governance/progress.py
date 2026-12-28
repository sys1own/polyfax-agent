"""Oscillation-proof telescoping progress (tag 0x33). Never shown to a model.

P = 0.50 * best(waves) + 0.35 * best(gates) + 0.15 * best(locked suites) + min(0.40, 0.05 * unique refutations).
Every term is a high-water mark or a set, so regressing and recovering earns nothing twice.
"""

from __future__ import annotations

from polyfax_agent.schemas.control_contracts import ProgressReceipt

W_WAVE, W_GATE, W_DUAL = 0.50, 0.35, 0.15
C_REF_MAX, DELTA_M = 0.40, 0.05
ZERO_CREDIT = frozenset({
    "SYNTAX_ERROR", "JSON_PARSE_ERROR", "TOOLCHAIN_ENV_FAULT", "RUNG0_DUPLICATE", "VACUOUS_EDIT",
    "LOCAL_REPAIR_REPEAT",
})


class ProgressTracker:
    def __init__(self) -> None:
        self.turn = 0
        self.wave_best = self.gate_best = self.dual_best = 0.0
        self.refutations: set[str] = set()
        self.history: list[ProgressReceipt] = []

    @property
    def credit(self) -> float:
        return min(C_REF_MAX, DELTA_M * len(self.refutations))

    @property
    def value(self) -> float:
        return W_WAVE * self.wave_best + W_GATE * self.gate_best + W_DUAL * self.dual_best + self.credit

    def observe(self, event: str, *, waves: tuple[int, int] = (0, 1), gates: tuple[int, int] = (0, 1),
                suites: tuple[int, int] = (0, 1), mep_id: str | None = None) -> ProgressReceipt:
        self.turn += 1
        before = self.value
        if event not in ZERO_CREDIT:
            self.wave_best = max(self.wave_best, waves[0] / max(waves[1], 1))
            self.gate_best = max(self.gate_best, gates[0] / max(gates[1], 1))
            self.dual_best = max(self.dual_best, suites[0] / max(suites[1], 1))
            if mep_id:
                self.refutations.add(mep_id)
        receipt = ProgressReceipt(turn=self.turn, event=event, wave_best=round(self.wave_best, 6),
                                  gate_best=round(self.gate_best, 6), dual_best=round(self.dual_best, 6),
                                  refutation_credit=round(self.credit, 6), progress=round(self.value, 6),
                                  delta=round(self.value - before, 6))
        self.history.append(receipt)
        return receipt

    def window_delta(self, size: int) -> float:
        return sum(r.delta for r in self.history[-size:])
