"""Outer competing search: a CVT-MAP-Elites archive with Pareto niches, a PUCT selector, a primal-dual belief
meter and a three-tier stall detector. All of it only steers; none of it certifies anything."""

from __future__ import annotations

import math
import random
from dataclasses import dataclass
from functools import cache

from polyfax_agent.governance.progress import ProgressTracker

NICHES = 16
ELITES_PER_NICHE = 3
BETA_DEFAULT, BETA_PIVOT = 0.25, 0.50
Descriptor = tuple[float, float, float, float]  # coupling, bridge mechanism, emitter coverage, control flow


@cache
def centroids(k: int = NICHES, seed: int = 16) -> tuple[Descriptor, ...]:
    """Deterministic Lloyd relaxation over the unit 4-cube."""
    rng = random.Random(seed)
    points = [tuple(rng.random() for _ in range(4)) for _ in range(800)]
    centers = points[:k]
    for _ in range(12):
        groups: list[list] = [[] for _ in range(k)]
        for point in points:
            groups[min(range(k), key=lambda i: math.dist(point, centers[i]))].append(point)
        centers = [tuple(sum(axis) / len(g) for axis in zip(*g, strict=True)) if g else centers[i]
                   for i, g in enumerate(groups)]
    return tuple(centers)


@dataclass(frozen=True)
class Elite:
    node_id: str
    gate_closure: float
    boundary_surface: float
    edit_loc: int

    @property
    def objectives(self) -> tuple[float, float, float]:
        return (self.gate_closure, -self.boundary_surface, -self.edit_loc)

    def dominates(self, other: Elite) -> bool:
        pairs = list(zip(self.objectives, other.objectives, strict=True))
        return all(a >= b for a, b in pairs) and any(a > b for a, b in pairs)


class MomeArchive:
    def __init__(self) -> None:
        self.cells: dict[int, list[Elite]] = {}
        self.visits: dict[int, int] = {}

    def niche(self, descriptor: Descriptor) -> int:
        centers = centroids()
        return min(range(len(centers)), key=lambda i: math.dist(descriptor, centers[i]))

    def add(self, descriptor: Descriptor, elite: Elite) -> bool:
        cell = self.niche(descriptor)
        self.visits[cell] = self.visits.get(cell, 0) + 1
        front = self.cells.setdefault(cell, [])
        if any(e.dominates(elite) or e.node_id == elite.node_id for e in front):
            return False
        front[:] = [e for e in front if not elite.dominates(e)] + [elite]
        front.sort(key=lambda e: e.objectives, reverse=True)
        del front[ELITES_PER_NICHE:]
        return elite in front

    def select(self, *, pivoting: bool) -> int:
        """PUCT with an information-gain bonus for under-sampled niches."""
        beta = BETA_PIVOT if pivoting else BETA_DEFAULT
        total = 1 + sum(self.visits.values())

        def score(cell: int) -> float:
            front = self.cells.get(cell, [])
            value = max((e.gate_closure for e in front), default=0.0)
            visits = self.visits.get(cell, 0)
            return value + beta * math.sqrt(total) / (1 + visits)

        return max(range(NICHES), key=lambda c: (score(c), -c))


class BeliefMeter:
    """Discounted estimate that the specification itself is infeasible. Steering only."""

    def __init__(self, discount: float = 0.9):
        self.discount, self.failures, self.successes = discount, 1.0, 1.0
        self.observed = False  # until then the estimate is only the prior

    def observe(self, structural_failure: bool) -> float:
        self.observed = True
        self.failures = self.failures * self.discount + (1.0 if structural_failure else 0.0)
        self.successes = self.successes * self.discount + (0.0 if structural_failure else 1.0)
        return self.p_impossible

    @property
    def p_impossible(self) -> float:
        return min(0.95, max(0.05, self.failures / (self.failures + self.successes)))


class StallDetector:
    """Tier 1: a local patch path is exhausted. Tier 2: the architecture collapsed. Tier 3: global exhaustion."""

    def __init__(self) -> None:
        self.fingerprints: list[str] = []
        self.rung0_streak = 0
        self.modes: list[str] = []
        self.dual_audit_done = False

    def assess(self, mode: str, tracker: ProgressTracker, *, fingerprint: str | None = None,
               rung0_blocked: bool = False) -> int:
        self.modes.append(mode)
        self.rung0_streak = self.rung0_streak + 1 if rung0_blocked else 0
        repeated = False
        if fingerprint:
            repeated = bool(self.fingerprints) and self.fingerprints[-1] == fingerprint
            self.fingerprints.append(fingerprint)
        if len(self.modes) >= 8 and tracker.window_delta(8) < 0.01 and self.dual_audit_done \
                and len(set(self.modes[-8:])) >= 2:
            return 3
        if self.rung0_streak >= 2 or (len(self.modes) >= 5 and tracker.window_delta(5) < 0.02):
            return 2
        return 1 if repeated else 0

    def new_epoch(self) -> None:
        self.fingerprints.clear()
        self.rung0_streak = 0
        self.modes.clear()
