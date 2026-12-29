"""Canonical Minimal Exclusion Predicates (tag 0x26) and the Rung-0 pre-filter.

The ledger only ever says what not to do. It blocks an exact repeat of a refuted unit body (modulo comments,
layout and local variable names) and sealed structural walls, and nothing else: a different repair is new.
"""

from __future__ import annotations

from polyfax_agent.schemas.certificates import MinimalExclusionPredicate
from polyfax_agent.storage.sealing import Tag, seal_jcs
from polyfax_agent.storage.state_db import StateDB
from polyfax_agent.verify_core.ast_guard import parse_body, walk

_BINDERS = {"let_declaration": "pattern", "assignment": "left", "variable_declarator": "name",
            "short_var_declaration": "left", "for_expression": "pattern", "for_statement": "left",
            "init_declarator": "declarator", "closure_parameters": None}


def normalized_ast_hash(language: str, body: str, imports: tuple[str, ...] = ()) -> str:
    """Structure plus tokens, with locally bound names numbered by first appearance, and the extra imports: a body
    refuted for a missing import is new once it names one."""
    root, source, _ = parse_body(language, body)

    def text(node) -> str:
        return source[node.start_byte:node.end_byte].decode("utf-8", "replace")

    bound: set[str] = set()
    for node in walk(root):
        if node.type in _BINDERS:
            field = _BINDERS[node.type]
            target = node.child_by_field_name(field) if field else node
            if target is not None:
                bound.update(text(n) for n in walk(target) if n.type == "identifier")
    names: dict[str, str] = {}
    tokens: list[str] = []
    for node in walk(root):
        if node.type.endswith("comment"):
            continue
        if node.child_count:
            tokens.append(node.type)
        elif node.type == "identifier" and text(node) in bound:
            tokens.append(names.setdefault(text(node), f"$v{len(names)}"))
        else:
            tokens.append(text(node))
    return seal_jcs(Tag.CERT_CANONICAL_MEP, [tokens, sorted(set(imports))] if imports else tokens)


class RefutationLedger:
    def __init__(self, db: StateDB, run_id: str):
        self.db, self.run_id = db, run_id

    def record(self, uid: str, ast_hash: str, dependency_hash: str, directive: str,
               structural_wall: str | None = None) -> tuple[MinimalExclusionPredicate, bool]:
        """Seal a predicate. The flag is True only the first time this predicate is seen."""
        mep_id = seal_jcs(Tag.CERT_CANONICAL_MEP, [uid, ast_hash, dependency_hash, structural_wall])
        predicate = MinimalExclusionPredicate(mep_id=mep_id, unit_uid=uid, normalized_ast_hash=ast_hash,
                                              dependency_hash=dependency_hash, structural_wall=structural_wall,
                                              directive=directive[:400])
        with self.db.connect() as db:
            seen = db.execute("SELECT 1 FROM refutation_ledger WHERE run_id=? AND mep_id=?",
                              (self.run_id, mep_id)).fetchone()
            if not seen:
                db.execute("INSERT INTO refutation_ledger VALUES (?,?,?,?,?,?,?)",
                           (self.run_id, mep_id, uid, ast_hash, dependency_hash, structural_wall,
                            predicate.directive))
        return predicate, not seen

    def blocks(self, uid: str, ast_hash: str, dependency_hash: str, structural_wall: str | None = None) -> bool:
        rows = self.db.query(
            "SELECT 1 FROM refutation_ledger WHERE run_id=? AND ((uid=? AND ast_hash=? AND dependency_hash=?) "
            "OR (structural_wall IS NOT NULL AND structural_wall=?))",
            (self.run_id, uid, ast_hash, dependency_hash, structural_wall))
        return bool(rows)

    def directives(self, uid: str, dependency_hash: str, limit: int = 3) -> list[str]:
        """Lessons learned against the same dependencies; one from a replaced contract would mislead."""
        rows = self.db.query(
            "SELECT directive FROM refutation_ledger WHERE run_id=? AND uid=? AND dependency_hash=? LIMIT ?",
            (self.run_id, uid, dependency_hash, limit))
        return [r["directive"] for r in rows]
