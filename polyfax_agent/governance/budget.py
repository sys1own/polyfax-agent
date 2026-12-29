"""Two-phase spend governance over a hash-chained SQLite ledger (tag 0x11).

A worst-case amount (no cache reuse, peak rates, full output) is reserved before a socket opens and settled
against real usage afterwards. A Protected Closing Reserve is fenced from ordinary roles, and the planner has
its own daily allowance that build budgets cannot borrow from.
"""

from __future__ import annotations

import importlib.resources
import json
import os
import uuid
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

from polyfax_agent.schemas.errors import BudgetExhausted, IntegrityError, PreflightError
from polyfax_agent.storage.sealing import Tag, seal_jcs
from polyfax_agent.storage.state_db import StateDB

PLANNER_DAILY_USD = 1.50
PLANNER_CAP_ENV = "POLYFAX_PLANNER_DAILY_CAP_USD"
RESERVE_FLOOR_USD = 0.04
RESERVE_FRACTION = 0.10
CLOSING_ROLES = frozenset({"role4_dual_critic"})
_CHAIN_FIELDS = ("ts", "day", "run_id", "plane", "role", "model", "kind", "hold_id", "usd", "prompt_tokens",
                 "cached_tokens", "completion_tokens")


@dataclass(frozen=True)
class Pricing:
    base_url: str
    models: dict[str, dict[str, float]]

    @classmethod
    def load(cls, path: str | Path | None = None) -> Pricing:
        try:
            text = Path(path).read_text(encoding="utf-8") if path else \
                importlib.resources.files("polyfax_agent").joinpath("pricing.json").read_text(encoding="utf-8")
            provider = json.loads(text)["providers"]["deepseek"]
            return cls(provider["base_url"], provider["models"])
        except (OSError, ValueError, KeyError) as exc:
            raise PreflightError(f"unusable pricing file: {exc}") from exc

    def cost(self, model: str, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> float:
        rate = self.models.get(model)
        if rate is None:
            raise PreflightError(f"no price for model {model!r}; refusing to spend")
        fresh = max(prompt_tokens - cached_tokens, 0)
        return (fresh * rate["input_usd_per_mtok"] + cached_tokens * rate["cached_input_usd_per_mtok"]
                + completion_tokens * rate["output_usd_per_mtok"]) / 1_000_000


def planner_daily_cap(explicit: float | None = None) -> float:
    """The planner's allowance per UTC day: an explicit value, else POLYFAX_PLANNER_DAILY_CAP_USD, else the
    default."""
    raw = explicit if explicit is not None else os.environ.get(PLANNER_CAP_ENV)
    if raw is None or raw == "":
        return PLANNER_DAILY_USD
    try:
        cap = float(raw)
    except ValueError as exc:
        raise PreflightError(f"the planner daily cap must be a number of USD, not {raw!r}") from exc
    if not 0 < cap <= 1000:
        raise PreflightError(f"the planner daily cap must be above 0 and at most 1000 USD, not {raw}")
    return cap


def closing_reserve(cap_usd: float) -> float:
    return max(RESERVE_FLOOR_USD, RESERVE_FRACTION * cap_usd)


@dataclass(frozen=True)
class Hold:
    hold_id: str
    role: str
    model: str
    usd: float


class BudgetGovernor:
    """One governor per (ledger, run, plane)."""

    def __init__(self, db: StateDB, run_id: str, plane: str, cap_usd: float, pricing: Pricing | None = None):
        if plane not in ("planner", "builder"):
            raise PreflightError(f"unknown plane {plane!r}")
        if not 0 <= cap_usd <= 1000:
            raise PreflightError(f"budget cap out of range: {cap_usd}")
        self.db, self.run_id, self.plane, self.cap_usd = db, run_id, plane, cap_usd
        self.pricing = pricing or Pricing.load()

    # ---- reading ---------------------------------------------------------------------------------------

    @staticmethod
    def _totals(rows: list[dict[str, Any]]) -> tuple[float, float]:
        """(settled, still held) over ledger rows."""
        closed = {r["hold_id"] for r in rows if r["kind"] != "HOLD"}
        settled = sum(r["usd"] for r in rows if r["kind"] == "SETTLE")
        held = sum(r["usd"] for r in rows if r["kind"] == "HOLD" and r["hold_id"] not in closed)
        return settled, held

    def _scope(self, db) -> list[dict[str, Any]]:
        if self.plane == "planner":
            sql, params = "SELECT * FROM billing_hash_chain WHERE plane='planner' AND day=?", (_today(),)
        else:
            sql, params = "SELECT * FROM billing_hash_chain WHERE plane='builder' AND run_id=?", (self.run_id,)
        return [dict(r) for r in db.execute(sql, params).fetchall()]

    def spent(self) -> float:
        with self.db.connect() as db:
            rows = [dict(r) for r in db.execute(
                "SELECT * FROM billing_hash_chain WHERE run_id=? AND plane=?",
                (self.run_id, self.plane)).fetchall()]
        return self._totals(rows)[0]

    def summary(self) -> tuple[float, float]:
        """(settled_usd, reserved_usd) over this governor's scope."""
        with self.db.connect() as db:
            settled, held = self._totals(self._scope(db))
        return round(settled, 8), round(held, 8)

    def available(self, role: str) -> float:
        with self.db.connect() as db:
            settled, held = self._totals(self._scope(db))
        return self._ceiling(role) - settled - held

    def _ceiling(self, role: str) -> float:
        if self.plane == "planner":
            return self.cap_usd or PLANNER_DAILY_USD
        return self.cap_usd if role in CLOSING_ROLES else self.cap_usd - closing_reserve(self.cap_usd)

    def affordable_output(self, role: str, model: str, prompt_tokens: int, wanted: int) -> int:
        """The largest output ceiling up to `wanted` whose worst case still fits what is left for `role`."""
        room = self.available(role) - self.pricing.cost(model, prompt_tokens, 0, 0)
        per_token = self.pricing.cost(model, 0, 0, 1_000_000) / 1_000_000
        return max(0, min(wanted, int(room / per_token))) if per_token > 0 else wanted

    # ---- writing ---------------------------------------------------------------------------------------

    def _append(self, db, **entry: Any) -> None:
        last = db.execute("SELECT entry_hash FROM billing_hash_chain ORDER BY seq DESC LIMIT 1").fetchone()
        previous = last["entry_hash"] if last else "0" * 64
        body = {name: entry[name] for name in _CHAIN_FIELDS}
        digest = seal_jcs(Tag.POLYFAX_BILLING_CHAIN_ENTRY, {**body, "prev_hash": previous})
        columns = (*_CHAIN_FIELDS, "prev_hash", "entry_hash")
        db.execute(f"INSERT INTO billing_hash_chain ({','.join(columns)}) VALUES ({','.join('?' * len(columns))})",
                   (*[body[n] for n in _CHAIN_FIELDS], previous, digest))

    def _entry(self, kind: str, hold: Hold, usd: float, prompt: int = 0, cached: int = 0,
               completion: int = 0) -> dict[str, Any]:
        return {"ts": datetime.now(UTC).isoformat(timespec="seconds"), "day": _today(),
                "run_id": self.run_id, "plane": self.plane, "role": hold.role, "model": hold.model, "kind": kind,
                "hold_id": hold.hold_id, "usd": round(usd, 10), "prompt_tokens": prompt, "cached_tokens": cached,
                "completion_tokens": completion}

    def reserve(self, role: str, model: str, prompt_tokens: int, max_tokens: int) -> Hold:
        """Atomically reserve the worst case, or raise BudgetExhausted without spending."""
        hold = Hold(uuid.uuid4().hex, role, model, self.pricing.cost(model, prompt_tokens, 0, max_tokens))
        with self.db.connect() as db:
            settled, held = self._totals(self._scope(db))
            if settled + held + hold.usd > self._ceiling(role) + 1e-12:
                raise BudgetExhausted(
                    f"{self.plane} budget: {role} needs {hold.usd:.5f} USD, spent {settled:.5f}, held "
                    f"{held:.5f}, ceiling {self._ceiling(role):.5f}")
            self._append(db, **self._entry("HOLD", hold, hold.usd))
        return hold

    def settle(self, hold: Hold, prompt_tokens: int, cached_tokens: int, completion_tokens: int) -> float:
        usd = self.pricing.cost(hold.model, prompt_tokens, cached_tokens, completion_tokens)
        with self.db.connect() as db:
            self._append(db, **self._entry("SETTLE", hold, usd, prompt_tokens, cached_tokens, completion_tokens))
        return usd

    def release(self, hold: Hold) -> None:
        with self.db.connect() as db:
            self._append(db, **self._entry("RELEASE", hold, 0.0))


def _today() -> str:
    return datetime.now(UTC).strftime("%Y-%m-%d")


def entry_digest(row: dict[str, Any]) -> str:
    """The hash one ledger entry must carry, given the hash before it."""
    return seal_jcs(Tag.POLYFAX_BILLING_CHAIN_ENTRY,
                    {**{name: row[name] for name in _CHAIN_FIELDS}, "prev_hash": row["prev_hash"]})


def verify_chain(db: StateDB) -> int:
    """Recompute every link. Returns the entry count."""
    previous = "0" * 64
    rows = db.query("SELECT * FROM billing_hash_chain ORDER BY seq")
    for row in rows:
        if row["prev_hash"] != previous or entry_digest(row) != row["entry_hash"]:
            raise IntegrityError(f"billing chain broken at seq {row['seq']}")
        previous = row["entry_hash"]
    return len(rows)


def ledger_rows(db: StateDB, run_id: str | None = None) -> list[dict[str, Any]]:
    where, params = ("WHERE kind='SETTLE' AND run_id=?", (run_id,)) if run_id else ("WHERE kind='SETTLE'", ())
    return db.query(f"SELECT * FROM billing_hash_chain {where} ORDER BY seq", params)
