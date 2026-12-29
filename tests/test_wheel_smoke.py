"""A non-editable wheel install must work outside the source tree. Set POLYFAX_WHEEL_SMOKE_DIR to keep it.

Nothing is downloaded: the wheel is built by the running interpreter's setuptools, cargo works offline, and pip is
given no index. An environment that lacks a build prerequisite skips, saying which one."""

from __future__ import annotations

import importlib.util
import os
import shutil
import subprocess
import sys
from importlib import metadata
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parents[1]

PROBE = """
import json
import polyfax_agent
from polyfax_agent.governance.budget import Pricing
from polyfax_agent.storage import sealing
from polyfax_agent.verify_core import frozen
print(json.dumps({"package": polyfax_agent.__file__, "engine": sealing.ir_binary(),
                  "jcs": sealing.canonical_jcs({"b": 1, "a": 2}), "base_url": Pricing.load().base_url,
                  "core": frozen.verify_lock()}))
"""


def _missing_prerequisite() -> str:
    if not shutil.which("cargo"):
        return "needs cargo to build the engine"
    for module in ("pip", "ensurepip"):
        if importlib.util.find_spec(module) is None:
            return f"needs {module} to build and install the wheel"
    try:
        major = int(metadata.version("setuptools").split(".")[0])
    except metadata.PackageNotFoundError:
        major = 0
    if major < 77:
        return "needs setuptools>=77 to build the wheel without isolation (pip install -e '.[dev]')"
    return ""


@pytest.mark.skipif(bool(_missing_prerequisite()), reason=_missing_prerequisite())
def test_installed_wheel_finds_its_pricing_engine_and_core_lock(tmp_path):
    import json

    work = Path(os.environ.get("POLYFAX_WHEEL_SMOKE_DIR") or tmp_path / "wheel_smoke")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    source = work / "source"
    shutil.copytree(ROOT, source, ignore=shutil.ignore_patterns(
        ".git", "target", "build", "dist", "*.egg-info", "__pycache__", ".pytest_cache", ".ruff_cache", "_bin"))
    # An external CARGO_TARGET_DIR is honoured: the engine is built there and the source tree gets no target/.
    external = work / "ext_target"
    offline = {**os.environ, "PIP_NO_INDEX": "1", "PIP_DISABLE_PIP_VERSION_CHECK": "1", "CARGO_NET_OFFLINE": "true"}
    subprocess.run([sys.executable, "-m", "pip", "wheel", "--no-deps", "--no-build-isolation", "--quiet",
                    "-w", str(work / "dist"), str(source)], check=True, capture_output=True, text=True,
                   env={**offline, "CARGO_TARGET_DIR": str(external)})
    assert (external / "release" / "polyfax-ir").is_file() and not (source / "target").exists()
    wheel = next((work / "dist").glob("polyfax_agent-*.whl"))
    subprocess.run([sys.executable, "-m", "venv", str(work / "venv")], check=True)
    python = work / "venv" / "bin" / "python"
    site = Path(subprocess.run([str(python), "-c", "import sysconfig; print(sysconfig.get_paths()['purelib'])"],
                               check=True, capture_output=True, text=True).stdout.strip())
    # Third-party dependencies come from the running environment; polyfax itself only from the wheel.
    hosts = [entry for entry in sys.path if Path(entry).name in ("site-packages", "dist-packages")]
    (site / "host_dependencies.pth").write_text("".join(f"{entry}\n" for entry in hosts))
    # --ignore-installed: a copy of polyfax in the running environment must not stand in for the wheel.
    subprocess.run([str(python), "-m", "pip", "install", "--no-deps", "--ignore-installed", "--quiet", str(wheel)],
                   check=True,
                   capture_output=True, text=True, env=offline)
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "POLYFAX_IR_BIN")}
    probe = subprocess.run([str(python), "-c", PROBE], cwd=work, env=env, check=True, capture_output=True, text=True)
    found = json.loads(probe.stdout)
    assert found["package"].startswith(str(work / "venv"))
    assert found["engine"].startswith(str(work / "venv")) and found["engine"].endswith("polyfax-ir")
    assert found["jcs"] == '{"a":2,"b":1}' and found["base_url"].startswith("https://")
    listed = subprocess.run([str(work / "venv" / "bin" / "polyfax"), "capabilities"], cwd=work, env=env, check=True,
                            capture_output=True, text=True)
    assert json.loads(listed.stdout)["frozen_core_root_0x19"] == found["core"]
