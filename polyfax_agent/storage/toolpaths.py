"""Where programs are looked for, and the environment a toolchain command may see.

A shell that never sourced `~/.cargo/env` still has its tools: PATH comes first, then the usual per-user and system
install directories, so those can fill a gap but never shadow what PATH already names.
"""

from __future__ import annotations

import os
import re
from pathlib import Path

SECRET_NAME = re.compile(r"(API|KEY|TOKEN|SECRET|PASSWORD|CREDENTIAL|AUTH|COOKIE|PROXY|SSH|AWS|GCP|AZURE)", re.I)
# Downloading needs these even though the pattern above matches them.
_NETWORK = frozenset({"HTTP_PROXY", "HTTPS_PROXY", "NO_PROXY", "ALL_PROXY", "http_proxy", "https_proxy", "no_proxy",
                      "all_proxy"})
GO_DIR = "/usr/local/go/bin"


def install_dirs() -> list[str]:
    """The standard install directories that exist on this machine."""
    home = Path.home()
    candidates = [home / ".cargo" / "bin", home / ".local" / "bin", Path(GO_DIR)]
    cargo_home = os.environ.get("CARGO_HOME")
    if cargo_home:
        candidates.insert(0, Path(cargo_home) / "bin")
    target = os.environ.get("CARGO_TARGET_DIR")
    if target:
        candidates.append(Path(target) / "release")
    return [str(path) for path in candidates if path.is_absolute() and path.is_dir()]


def search_path() -> str:
    """PATH, followed by the install directories it does not already name."""
    parts = os.environ.get("PATH", os.defpath).split(os.pathsep)
    return os.pathsep.join([*parts, *(d for d in dict.fromkeys(install_dirs()) if d not in parts)])


def install_env() -> dict[str, str]:
    """The environment of a build or install: everything needed to download and compile, no credentials."""
    env = {k: v for k, v in os.environ.items() if k in _NETWORK or not SECRET_NAME.search(k)}
    env["PATH"] = search_path()
    return env
