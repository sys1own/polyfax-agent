"""The six layers import downward only, the builder never sees the planner, and nothing evaluates text."""

import ast
from pathlib import Path

import pytest

PACKAGE = Path(__file__).resolve().parents[1] / "polyfax_agent"
LAYER = {
    "schemas": 0, "storage": 0,
    "sandbox": 1, "toolchain": 1,
    "verify_core": 2, "overlay": 2, "emitters": 2, "contracts": 2, "consistency": 2,
    "governance": 3,
    "control": 4, "planner": 4,
    "docs_writer": 5, "export": 5, "cli": 5, "service": 5, "web": 5,
}
SOURCES = sorted(p for p in PACKAGE.rglob("*.py") if "__pycache__" not in p.parts)


def _unit(path: Path) -> str:
    relative = path.relative_to(PACKAGE)
    return relative.parts[0] if len(relative.parts) > 1 else relative.stem


def _imported_units(path: Path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        names = []
        if isinstance(node, ast.Import):
            names = [a.name for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path}: relative imports are not used in this package"
            if node.module == "polyfax_agent":
                names = [f"polyfax_agent.{a.name}" for a in node.names]
            else:
                names = [node.module or ""]
        for name in names:
            parts = name.split(".")
            if parts[0] == "polyfax_agent" and len(parts) > 1:
                yield parts[1], node.lineno


def test_every_unit_has_a_layer():
    units = {_unit(p) for p in SOURCES} - {"__init__"}
    assert units <= set(LAYER), units - set(LAYER)


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(PACKAGE)))
def test_imports_never_point_upward(path):
    own = LAYER.get(_unit(path))
    if own is None:
        return
    for target, line in _imported_units(path):
        if target in LAYER:
            assert LAYER[target] <= own, f"{path.name}:{line} layer {own} imports layer {LAYER[target]} ({target})"


def test_builder_plane_never_imports_the_planner():
    for path in SOURCES:
        if _unit(path) in {"verify_core", "overlay", "emitters", "control", "governance", "sandbox"}:
            assert "planner" not in {t for t, _ in _imported_units(path)}, path


def test_layer_five_never_imports_the_sandbox_or_toolchain_directly():
    for path in SOURCES:
        if _unit(path) in {"docs_writer", "export", "cli", "service", "web"}:
            assert not {"sandbox", "toolchain"} & {t for t, _ in _imported_units(path)}, path


def test_the_web_server_reaches_only_services_and_schemas():
    for path in SOURCES:
        if _unit(path) == "web":
            assert {t for t, _ in _imported_units(path)} <= {"service", "schemas", "web"}, path


@pytest.mark.parametrize("path", SOURCES, ids=lambda p: str(p.relative_to(PACKAGE)))
def test_no_dynamic_evaluation(path):
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if not isinstance(node, ast.Call):
            continue
        function = node.func
        if isinstance(function, ast.Name):
            assert function.id not in {"eval", "exec", "sympify"}, f"{path}:{node.lineno}"
        elif isinstance(function, ast.Attribute):
            assert function.attr not in {"eval", "exec", "sympify"}, f"{path}:{node.lineno}"


def test_commitments_never_use_python_key_sorting():
    for path in SOURCES:
        assert "sort_keys" not in path.read_text(encoding="utf-8"), path
