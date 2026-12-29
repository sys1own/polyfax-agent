"""Deterministic synthesis-lane routing and backend registry.

Priority 1 VERBATIM_PINNED, priority 2 DETERMINISTIC_EMITTER, priority 3 LLM_BLU_NARROW. The lane follows
from the blueprint, never from a model's preference. Priority 1 applies to a body handed in unchanged; no build
hands one in, so every unit a build produces is routed to priority 2 or 3.
"""

from __future__ import annotations

from typing import Any

from polyfax_agent.emitters import cpp_lang, ffi, go_lang, logic, python_lang, rust_lang
from polyfax_agent.emitters.model import Unit, Workspace
from polyfax_agent.emitters.node_lang import NodeBackend

BACKENDS: dict[str, Any] = {
    "rust": rust_lang,
    "python": python_lang,
    "typescript": NodeBackend(True),
    "javascript": NodeBackend(False),
    "cpp20": cpp_lang,
    "go": go_lang,
}

RISKY_VERBATIM = ("unsafe", "SAFETY:", "INVARIANT:", "@verbatim", "__m128", "__m256", "asm!(")


def route(*, untouched: bool, body: str | None, emitter_kind: str) -> str:
    if untouched or (body is not None and (
            any(m in body for m in RISKY_VERBATIM) or (len(body.splitlines()) <= 5 and len(body.split()) <= 120))):
        return "VERBATIM_PINNED"
    if emitter_kind in logic.IMPLEMENTED:
        return "DETERMINISTIC_EMITTER"
    return "LLM_BLU_NARROW"


def render_unit(ws: Workspace, unit: Unit, body: str | None, imports: tuple[str, ...] = ()) -> tuple[str, str]:
    """One unit source file. `body=None` renders the trap sentinel."""
    backend = BACKENDS[unit.language]
    if body is None:
        body = backend.sentinel_body(unit)
    return backend.unit_file(ws, unit, body, imports)


def uses_ffi(ws: Workspace) -> bool:
    return any(u.emitter_kind == "FFI_PYO3_CBINDGEN_GLUE" for u in ws.units.values())


def workspace_files(ws: Workspace) -> dict[str, str]:
    """All generated support files (codecs, dispatchers, bridges); no unit files."""
    commands = {lang: BACKENDS[lang].run_argv() for lang in ws.languages}
    files: dict[str, str] = {}
    for language in ws.languages:
        files.update(BACKENDS[language].support_files(ws, commands))
    if "go" in ws.languages:
        files["go/pfxif.go"] = logic.GO_IF
    if uses_ffi(ws):
        files.update(ffi.glue_files(ws, files["rust/src/main.rs"]))
    return files
