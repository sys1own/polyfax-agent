"""Public GitHub repositories as planner context: strict URLs, a throwaway shallow clone, a size-scaled budget.

Only `https://github.com/<owner>/<repo>` is accepted. git receives an argv vector, never a shell, and an
environment built from nothing: no credentials, no user configuration, no prompts. The clone needs the network,
so it cannot run inside the Layer 1 sandbox; everything that reads the cloned files does.
"""

from __future__ import annotations

import os
import re
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

from polyfax_agent.schemas.errors import VaultError
from polyfax_agent.storage.toolpaths import search_path

CLONE_TIMEOUT_SECONDS = 60.0
MAX_REPO_BYTES = 250 * 1024 * 1024
MAX_SOURCE_FILE_BYTES = 512 * 1024
PRESETS = {"compact": 0.65, "auto": 1.0, "detailed": 1.35}
BUDGET_FLOOR = 1200
BUDGET_CEILING = 40_000

_URL = re.compile(r"https://github\.com/([A-Za-z0-9._-]+)/([A-Za-z0-9._-]+?)(?:\.git)?(?:/tree/([^?#]+?))?/?")
_REF = re.compile(r"[A-Za-z0-9_][A-Za-z0-9._/+-]{0,199}")
_SKIP_DIRS = frozenset({".git", "node_modules", "target", ".venv", "venv", "__pycache__", "dist", "build",
                        "vendor", "third_party"})
_SOURCE_SUFFIXES = frozenset(
    ".py .pyi .rs .go .js .mjs .cjs .ts .tsx .jsx .c .cc .cpp .cxx .h .hpp .java .kt .rb .php .swift .cs .scala "
    ".sh .sql .proto .lua .zig .ex .exs .ml .hs .vue .svelte .html .css .scss .md .rst .txt .toml .yaml .yml "
    ".json .cmake .gradle".split())
_SOURCE_NAMES = frozenset({"README", "Makefile", "Dockerfile"})
_LOCK_FILES = frozenset({"package-lock.json", "pnpm-lock.yaml", "go.sum"})
# The environment git may inherit: how to find programs, and how this host reaches the network.
_PASSED_ENV = ("PATH", "HTTPS_PROXY", "https_proxy", "NO_PROXY", "no_proxy", "SSL_CERT_FILE", "SSL_CERT_DIR",
               "GIT_SSL_CAINFO", "CURL_CA_BUNDLE")
# (raw tokens from, raw tokens to, budget from, budget to); the first tier has its own formula.
_TIERS = (
    ("small", 12_000, 50_000, 4_000, 8_000),
    ("medium", 50_000, 200_000, 8_000, 16_000),
    ("large", 200_000, 800_000, 16_000, 24_000),
    ("very_large", 800_000, 3_200_000, 24_000, 32_000),
)


@dataclass(frozen=True)
class GitHubRepo:
    owner: str
    name: str
    ref: str | None = None

    @property
    def owner_repo(self) -> str:
        return f"{self.owner}/{self.name}"

    @property
    def web_url(self) -> str:
        return f"https://github.com/{self.owner}/{self.name}"

    @property
    def clone_url(self) -> str:
        return f"{self.web_url}.git"


@dataclass(frozen=True)
class BundleBudget:
    tier: str
    tokens: int


def _bad_url(message: str) -> VaultError:
    return VaultError(400, "GITHUB_URL_INVALID", message)


def _check_ref(ref: str) -> str:
    if not _REF.fullmatch(ref) or ".." in ref or "//" in ref or ref.endswith(("/", ".", ".lock")) or "/." in ref:
        raise _bad_url("that branch or tag name is not allowed")
    return ref


def parse_github_url(url: str, branch: str | None = None) -> GitHubRepo:
    """Fail closed on anything that is not a public github.com HTTPS repository address."""
    text = (url or "").strip()
    match = _URL.fullmatch(text) if len(text) <= 400 else None
    if not match:
        raise _bad_url("enter a public repository address like https://github.com/owner/repo "
                       "(optionally followed by /tree/branch)")
    owner, name, ref = match.groups()
    if any(part.startswith(("-", ".")) and part != ".github" for part in (owner, name)):
        raise _bad_url("that owner or repository name is not allowed")
    branch = (branch or "").strip() or None
    if ref and branch and ref != branch:
        raise _bad_url("the address and the branch field name different branches")
    ref = branch or ref
    return GitHubRepo(owner, name, _check_ref(ref) if ref else None)


def clone_env(home: Path) -> dict[str, str]:
    env = {key: os.environ[key] for key in _PASSED_ENV if os.environ.get(key)}
    env.update({"HOME": str(home), "XDG_CONFIG_HOME": str(home), "LANG": "C.UTF-8", "GIT_TERMINAL_PROMPT": "0",
                "GIT_CONFIG_NOSYSTEM": "1", "GIT_CONFIG_GLOBAL": os.devnull, "PATH": search_path()})
    return env


def clone_argv(source: GitHubRepo, dest: Path) -> list[str]:
    argv = ["git", "clone", "--quiet", "--depth", "1", "--single-branch", "--no-tags", "--no-recurse-submodules"]
    for setting in ("core.symlinks=false", "core.fsmonitor=false", f"core.hooksPath={os.devnull}",
                    "credential.helper=", "protocol.allow=never", "protocol.https.allow=always"):
        argv += ["--config", setting]
    if source.ref:
        argv += ["--branch", source.ref]
    return [*argv, "--", source.clone_url, str(dest)]


def tree_bytes(root: Path, skip_git: bool = True) -> int:
    total = 0
    for current, dirs, files in os.walk(root):
        if skip_git and ".git" in dirs:
            dirs.remove(".git")
        for name in files:
            try:
                total += os.lstat(os.path.join(current, name)).st_size
            except OSError:
                continue  # git renames temporary files while it works
    return total


def _git(argv: list[str], env: dict[str, str], cwd: Path, dest: Path, timeout: float,
         max_bytes: int) -> tuple[int, str, str]:
    """Run git in its own process group; stop the group on timeout or when the download outgrows the cap."""
    process = subprocess.Popen(argv, cwd=cwd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                               stderr=subprocess.PIPE, text=True, errors="replace", start_new_session=True)
    deadline = time.monotonic() + timeout
    while True:
        try:
            out, err = process.communicate(timeout=0.5)
            return process.returncode, out, err
        except subprocess.TimeoutExpired:
            late = time.monotonic() > deadline
            # The packed history of a shallow clone sits beside the checkout, hence twice the cap.
            huge = tree_bytes(dest, skip_git=False) > 2 * max_bytes
            if late or huge:
                os.killpg(process.pid, signal.SIGKILL)
                process.communicate()
                if huge:
                    raise _too_large(max_bytes) from None
                raise VaultError(422, "GITHUB_CLONE_TIMEOUT",
                                 f"cloning took longer than {timeout:.0f} seconds") from None


def _too_large(max_bytes: int) -> VaultError:
    return VaultError(422, "REPO_TOO_LARGE", f"the repository is larger than {max_bytes // (1024 * 1024)} MB")


def shallow_clone(source: GitHubRepo, work: Path, *, timeout: float = CLONE_TIMEOUT_SECONDS,
                  max_bytes: int = MAX_REPO_BYTES) -> tuple[Path, str, str]:
    """Clone into `work/src/<name>`, so maps carry the repository's name. Returns (checkout, commit sha, ref)."""
    if not shutil.which("git", path=search_path()):
        raise VaultError(503, "GIT_NOT_FOUND", "git is not installed on this computer")
    home, dest = work / "home", work / "src" / source.name
    home.mkdir(exist_ok=True)
    dest.parent.mkdir(exist_ok=True)
    env = clone_env(home)
    code, _, err = _git(clone_argv(source, dest), env, work, dest, timeout, max_bytes)
    if code != 0:
        wanted = f" at {source.ref}" if source.ref else ""
        reason = "it may be private, missing, or the branch does not exist"
        if "could not resolve host" in err.lower() or "failed to connect" in err.lower():
            reason = "this computer could not reach github.com"
        raise VaultError(422, "GITHUB_REPO_UNAVAILABLE", f"could not clone {source.owner_repo}{wanted}: {reason}")
    if tree_bytes(dest) > max_bytes:
        raise _too_large(max_bytes)

    def ask(*args: str) -> str:
        code, out, _ = _git(["git", "-C", str(dest), "rev-parse", *args], env, work, dest, timeout, max_bytes)
        return out.strip() if code == 0 else ""

    sha = ask("HEAD")
    if not sha:
        raise VaultError(422, "GITHUB_REPO_UNAVAILABLE", f"{source.owner_repo} has no commits to bundle")
    branch = source.ref or ask("--abbrev-ref", "HEAD")
    return dest, sha, branch


def measure_repository(root: Path) -> dict[str, int]:
    """Size of the readable source and documentation: no binaries, lockfiles, vendored or generated trees."""
    files = total = 0
    for current, dirs, names in os.walk(root):
        dirs[:] = sorted(d for d in dirs if d not in _SKIP_DIRS)
        for name in sorted(names):
            path = Path(current) / name
            if (path.suffix.lower() not in _SOURCE_SUFFIXES and name not in _SOURCE_NAMES) or name in _LOCK_FILES \
                    or name.endswith((".min.js", ".min.css")) or path.is_symlink():
                continue
            size = path.stat().st_size
            if size > MAX_SOURCE_FILE_BYTES:
                continue
            with path.open("rb") as handle:
                if b"\0" in handle.read(8192):
                    continue
            files += 1
            total += size
    return {"source_file_count": files, "source_bytes": total, "estimated_raw_tokens": max(1, total // 4)}


def compute_scaled_bundle_budget(estimated_raw_tokens: int, source_file_count: int = 0, unit_count: int = 0,
                                 preset: str = "auto") -> BundleBudget:
    """The token budget for a repository of this size.

    The curve depends on the raw token estimate alone, so for one preset a bigger repository never gets a
    smaller budget; file and unit counts are recorded beside the result but do not move it.
    """
    if preset not in PRESETS:
        raise VaultError(400, "VAULT_PRESET_INVALID", f"preset must be one of {', '.join(PRESETS)}")
    raw = max(0, int(estimated_raw_tokens))
    if raw < 12_000:
        tier = "tiny"
        base = max(BUDGET_FLOOR, min(min(4_000, max(1_500, round(raw * 0.45))), raw))
    else:
        tier, low, high, from_budget, to_budget = next((t for t in _TIERS if raw < t[2]), _TIERS[-1])
        base = from_budget + (min(raw, high) - low) * (to_budget - from_budget) // (high - low)
    tokens = min(BUDGET_CEILING, max(BUDGET_FLOOR, round(base * PRESETS[preset])))
    return BundleBudget(tier, tokens)
