"""SQLite WAL state for builder runs and planner sessions."""

from __future__ import annotations

import json
import sqlite3
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from polyfax_agent.schemas.errors import IntegrityError
from polyfax_agent.storage.sealing import Tag, seal_jcs

_CHECKPOINT_FIELDS = ("run_id", "status", "blueprint_digest", "completed_wave_ids", "verified_uids",
                      "wave_root_0x0e", "budget_cap_usd", "payload")


# The checkpoint status of a build that died outside the orchestrator's own verdicts; its payload holds the error.
RUN_FAILED = "RUN_FAILED"


def checkpoint_digest(row: dict[str, Any]) -> str:
    """Domain-separated commitment over every column of a checkpoint. It is unkeyed: it exposes an edit to the
    database, and a sealed run also records it in the manifest."""
    return seal_jcs(Tag.POLYFAX_RUN_CHECKPOINT, {name: row[name] for name in _CHECKPOINT_FIELDS})


SCHEMA = """
CREATE TABLE IF NOT EXISTS run_checkpoints (
  run_id TEXT PRIMARY KEY, status TEXT NOT NULL, blueprint_digest TEXT NOT NULL,
  completed_wave_ids TEXT NOT NULL, verified_uids TEXT NOT NULL, wave_root_0x0e TEXT NOT NULL,
  budget_cap_usd REAL NOT NULL, payload TEXT NOT NULL, checkpoint_digest TEXT);
CREATE TABLE IF NOT EXISTS wave_states (
  run_id TEXT, wave_id INTEGER, uid TEXT, spec_digest TEXT, body TEXT, imports TEXT,
  PRIMARY KEY (run_id, uid));
CREATE TABLE IF NOT EXISTS mome_cvt_cells (
  run_id TEXT, cell INTEGER, node_id TEXT, objectives TEXT, PRIMARY KEY (run_id, cell, node_id));
CREATE TABLE IF NOT EXISTS refutation_ledger (
  run_id TEXT, mep_id TEXT, uid TEXT, ast_hash TEXT, dependency_hash TEXT, structural_wall TEXT,
  directive TEXT, PRIMARY KEY (run_id, mep_id));
CREATE TABLE IF NOT EXISTS dual_witness_pool (
  run_id TEXT, digest TEXT, uid TEXT, payload TEXT, PRIMARY KEY (run_id, digest));
CREATE TABLE IF NOT EXISTS epoch_state (run_id TEXT PRIMARY KEY, epoch INTEGER, prefix_blake3 TEXT);
CREATE TABLE IF NOT EXISTS billing_hash_chain (
  seq INTEGER PRIMARY KEY AUTOINCREMENT, ts TEXT, day TEXT, run_id TEXT, plane TEXT, role TEXT, model TEXT,
  kind TEXT, hold_id TEXT, usd REAL, prompt_tokens INTEGER, cached_tokens INTEGER, completion_tokens INTEGER,
  prev_hash TEXT, entry_hash TEXT);
CREATE TABLE IF NOT EXISTS planner_sessions (session_id TEXT PRIMARY KEY, state TEXT, payload TEXT);
"""


class StateDB:
    def __init__(self, path: Path | str):
        self.path = Path(path)
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # The journal mode cannot change inside a transaction, so it is set on its own connection.
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        try:
            db.execute("PRAGMA journal_mode=WAL")
            db.executescript(SCHEMA)
            columns = {row[1] for row in db.execute("PRAGMA table_info(run_checkpoints)")}
            if "checkpoint_digest" not in columns:
                try:
                    db.execute("ALTER TABLE run_checkpoints ADD COLUMN checkpoint_digest TEXT")
                except sqlite3.OperationalError as exc:  # another process added it first
                    if "duplicate column" not in str(exc):
                        raise
        finally:
            db.close()

    @contextmanager
    def connect(self):
        db = sqlite3.connect(self.path, timeout=30, isolation_level=None)
        db.row_factory = sqlite3.Row
        try:
            db.execute("BEGIN IMMEDIATE")
            try:
                yield db
            except BaseException:
                if db.in_transaction:
                    db.execute("ROLLBACK")
                raise
            if db.in_transaction:
                db.execute("COMMIT")
        finally:
            db.close()

    def execute(self, sql: str, params: tuple = ()) -> None:
        with self.connect() as db:
            db.execute(sql, params)

    def query(self, sql: str, params: tuple = ()) -> list[dict[str, Any]]:
        with self.connect() as db:
            return [dict(row) for row in db.execute(sql, params).fetchall()]

    def save_checkpoint(self, run_id: str, *, status: str, blueprint_digest: str, completed_waves: list[int],
                        verified_uids: list[str], wave_root: str, budget_cap_usd: float,
                        payload: dict[str, Any]) -> None:
        row = {"run_id": run_id, "status": status, "blueprint_digest": blueprint_digest,
               "completed_wave_ids": list(completed_waves), "verified_uids": list(verified_uids),
               "wave_root_0x0e": wave_root, "budget_cap_usd": float(budget_cap_usd), "payload": payload}
        self.execute(
            f"INSERT OR REPLACE INTO run_checkpoints ({','.join(_CHECKPOINT_FIELDS)},checkpoint_digest) "
            "VALUES (?,?,?,?,?,?,?,?,?)",
            (run_id, status, blueprint_digest, json.dumps(row["completed_wave_ids"]),
             json.dumps(row["verified_uids"]), wave_root, row["budget_cap_usd"], json.dumps(payload),
             checkpoint_digest(row)),
        )

    def load_checkpoint(self, run_id: str, *, legacy_ok: bool = False) -> dict[str, Any] | None:
        """The row, checked against its digest. A row with no digest was written before checkpoints were sealed:
        `legacy_ok` lets it be displayed, and nothing else may rely on it."""
        rows = self.query("SELECT * FROM run_checkpoints WHERE run_id=?", (run_id,))
        if not rows:
            return None
        row = rows[0]
        try:
            for key in ("completed_wave_ids", "verified_uids", "payload"):
                row[key] = json.loads(row[key])
            stored = row["checkpoint_digest"]
            intact = legacy_ok if stored is None else stored == checkpoint_digest(row)
        except (ValueError, TypeError) as exc:
            raise IntegrityError(f"run checkpoint for {run_id} is unreadable: {exc}") from exc
        if not intact:
            if row["checkpoint_digest"] is None:
                raise IntegrityError(f"run checkpoint for {run_id} carries no seal: an earlier version wrote it, "
                                     "so it cannot be resumed; start a new build")
            raise IntegrityError(f"run checkpoint for {run_id} does not match its digest")
        return row

    def save_session(self, session_id: str, state: str, payload: dict[str, Any]) -> None:
        self.execute("INSERT OR REPLACE INTO planner_sessions VALUES (?,?,?)",
                     (session_id, state, json.dumps(payload)))

    def load_session(self, session_id: str) -> tuple[str, dict[str, Any]] | None:
        rows = self.query("SELECT * FROM planner_sessions WHERE session_id=?", (session_id,))
        return (rows[0]["state"], json.loads(rows[0]["payload"])) if rows else None
