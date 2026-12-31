"""Layer 1 process sandbox.

Backends, strongest first: bubblewrap >= 0.12.0, then HOST_SCRUBBED_RLIMIT.
HOST_SCRUBBED_RLIMIT is not a filesystem isolation boundary: it scrubs the environment, gives the child a
private HOME and TMPDIR, applies POSIX rlimits, kills the whole process group on timeout, on cancel and after
every call, and, where the kernel allows it, removes the network with `unshare --net`. The chosen backend is stamped
into certificates.
A dedicated gVisor launcher and a Windows Job Object backend are not implemented; this module is POSIX only.
"""

from __future__ import annotations

import os
import re
import resource
import selectors
import shutil
import signal
import subprocess
import tempfile
import time
from collections import deque
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from functools import cache
from pathlib import Path

from polyfax_agent.schemas.errors import CallCancelled, SecurityError, ToolchainFault
from polyfax_agent.storage.toolpaths import SECRET_NAME, search_path

SENTINEL_EXIT = 0xFE
ALLOWED_PROGRAMS = frozenset({
    "cargo", "rustc", "python", "python3", "node", "tsc", "g++", "clang++", "cmake", "go", "git",
    "context-builder", "context-bundler", "polyfax-native", "cargo-mutants", "mutmut",
})
SHELL_META = re.compile(r"[;|&`<>\n\r]|\$\(")
BWRAP_FLOOR = (0, 12, 0)
POLL_SECONDS = 0.1  # how soon a cancel is noticed
TERM_GRACE_SECONDS = 0.1  # between SIGTERM and SIGKILL
LINGER_SECONDS = 0.5  # for output still coming after the program ended: a child of its own may hold the pipe
STDOUT_KEPT, STDERR_KEPT = 1_600_000, 400_000  # the last bytes of a build log; more is read and dropped


@dataclass(frozen=True)
class SandboxResult:
    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    timed_out: bool = False
    raw_stdout: bytes = b""  # undecoded: a wire reply is decoded strictly, a build log is not
    flooded: bool = False  # killed for writing more than the caller's output limit

    @property
    def ok(self) -> bool:
        return self.returncode == 0 and not self.timed_out

    @property
    def sentinel_reached(self) -> bool:
        return self.returncode == SENTINEL_EXIT


@cache
def _bwrap_path() -> str | None:
    path = shutil.which("bwrap")
    if not path:
        return None
    out = subprocess.run([path, "--version"], capture_output=True, text=True).stdout
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", out)
    if match and tuple(int(x) for x in match.groups()) >= BWRAP_FLOOR:
        return path
    return None


@cache
def _netns_prefix() -> tuple[str, ...]:
    unshare = shutil.which("unshare")
    if not unshare:
        return ()
    probe = subprocess.run([unshare, "--net", "--", "true"], capture_output=True)
    return (unshare, "--net", "--") if probe.returncode == 0 else ()


def detect_backend() -> tuple[str, str]:
    """Return (backend, network_isolation)."""
    if _bwrap_path():
        return "BWRAP", "netns"
    return "HOST_SCRUBBED_RLIMIT", "netns" if _netns_prefix() else "none"


def detect_rustup_home() -> str | None:
    candidates = [os.environ.get("RUSTUP_HOME"), "/opt/rustup", str(Path.home() / ".rustup")]
    for candidate in candidates:
        if candidate and (Path(candidate) / "toolchains").is_dir():
            return candidate
    return None


def build_scrubbed_env(home: Path, extra: dict[str, str] | None = None) -> dict[str, str]:
    """A from-scratch allowlisted environment. Nothing secret-shaped survives, whatever `extra` says."""
    env = {
        "PATH": search_path(),
        "HOME": str(home),
        "TMPDIR": str(home / "tmp"),
        "LANG": "C.UTF-8",
        "PYTHONHASHSEED": "0",
        "PYTHONDONTWRITEBYTECODE": "1",
        "CARGO_HOME": str(home / "cargo"),
        "CARGO_NET_OFFLINE": "true",
        "CARGO_TERM_COLOR": "never",
        "GOCACHE": str(home / "gocache"),
        "GOPATH": str(home / "gopath"),
        "GOPROXY": "off",
        "GOTOOLCHAIN": "local",
        "GOFLAGS": "-mod=mod",
    }
    rustup = detect_rustup_home()
    if rustup:
        env["RUSTUP_HOME"] = rustup
    for key, value in (extra or {}).items():
        env[key] = value
    return {k: v for k, v in env.items() if not SECRET_NAME.search(k)}


def check_argv(argv: Sequence[str]) -> None:
    if not argv:
        raise SecurityError("empty argv")
    program = Path(argv[0]).name
    if program not in ALLOWED_PROGRAMS and not re.fullmatch(r"python3\.\d+", program) \
            and not program.startswith("pfx_"):
        raise SecurityError(f"program not allowlisted: {program}")
    for arg in argv:
        if SHELL_META.search(arg):
            raise SecurityError(f"shell metacharacter in argv element: {arg[:60]!r}")


def strip_vcs(root: Path) -> None:
    """Remove version-control directories from a build tree."""
    for current, dirs, files in os.walk(root):
        for name in list(dirs):
            if name in (".git", ".hg", ".svn"):
                shutil.rmtree(Path(current) / name)
                dirs.remove(name)
        if ".git" in files:
            (Path(current) / ".git").unlink()


class _Capture:
    """One output pipe, in bounded memory. With `head`, the first bytes are kept and the rest only counted;
    otherwise the last ones are."""

    def __init__(self, keep: int, head: bool = False):
        self.keep, self.head = keep, head
        self.chunks: deque[bytes] = deque()
        self.held = self.total = 0

    def add(self, chunk: bytes) -> None:
        self.total += len(chunk)
        if self.head:
            chunk = chunk[: self.keep - self.held]
        if not chunk:
            return
        self.chunks.append(chunk)
        self.held += len(chunk)
        while not self.head and self.held - len(self.chunks[0]) >= self.keep:
            self.held -= len(self.chunks.popleft())

    def bytes(self) -> bytes:
        joined = b"".join(self.chunks)
        return joined[: self.keep] if self.head else joined[-self.keep:]


def _signal_group(process: subprocess.Popen, number: int) -> None:
    try:
        os.killpg(process.pid, number)
    except (ProcessLookupError, PermissionError):
        pass  # nothing of the group is left


def _end_group(process: subprocess.Popen) -> None:
    """Leave no descendant behind: ask a running group to end, then kill whatever is still there."""
    if process.poll() is None:
        _signal_group(process, signal.SIGTERM)
        try:
            process.wait(TERM_GRACE_SECONDS)
        except subprocess.TimeoutExpired:
            pass
    _signal_group(process, signal.SIGKILL)
    process.wait()


def _pump(process: subprocess.Popen, data: bytes, limit: float, cancelled: Callable[[], bool],
          out: _Capture, err: _Capture, flood: int | None) -> str:
    """Feed stdin and drain both pipes until the program ends. Returns "", "timeout" or "flood"."""
    pipes = {process.stdout: out, process.stderr: err}
    deadline = time.monotonic() + limit
    sent, gone = 0, None
    with selectors.DefaultSelector() as selector:
        for pipe in pipes:
            os.set_blocking(pipe.fileno(), False)
            selector.register(pipe, selectors.EVENT_READ)
        if data:
            os.set_blocking(process.stdin.fileno(), False)
            selector.register(process.stdin, selectors.EVENT_WRITE)
        else:
            process.stdin.close()
        while selector.get_map() or process.poll() is None:
            if cancelled():
                raise CallCancelled("the operator stopped the run during a build or test step")
            now = time.monotonic()
            if process.poll() is not None:
                gone = now if gone is None else gone
                if now - gone > LINGER_SECONDS:
                    return ""
            elif now >= deadline:
                return "timeout"
            if not selector.get_map():  # both pipes closed, the program still running
                time.sleep(min(POLL_SECONDS, max(0.0, deadline - now)))
                continue
            for key, _ in selector.select(max(0.0, min(POLL_SECONDS, deadline - now))):
                pipe = key.fileobj
                if pipe is process.stdin:
                    try:
                        sent += os.write(pipe.fileno(), data[sent:sent + 65536])
                    except BlockingIOError:
                        continue
                    except OSError:  # the program stopped reading
                        sent = len(data)
                    if sent >= len(data):
                        selector.unregister(pipe)
                        pipe.close()
                    continue
                chunk = os.read(pipe.fileno(), 65536)
                if not chunk:
                    selector.unregister(pipe)
                    continue
                pipes[pipe].add(chunk)
                if flood is not None and out.total > flood:
                    return "flood"
    return ""


def _drain(pipe, capture: _Capture) -> None:
    """What a killed program had already written and nobody had read yet."""
    os.set_blocking(pipe.fileno(), False)
    for _ in range(64):  # bounded: something outside the group could still be writing
        try:
            chunk = os.read(pipe.fileno(), 65536)
        except OSError:
            return
        if not chunk:
            return
        capture.add(chunk)


class Sandbox:
    """Runs allowlisted argv vectors inside one private scratch HOME, shared by one run."""

    def __init__(self, scratch: Path | None = None, *, timeout: float = 180.0,
                 cancelled: Callable[[], bool] | None = None):
        self.cancelled = cancelled or (lambda: False)
        self._owned = scratch is None
        self.scratch = Path(scratch or tempfile.mkdtemp(prefix="polyfax_sbx_"))
        for sub in ("tmp", "cargo", "gocache", "gopath"):
            (self.scratch / sub).mkdir(parents=True, exist_ok=True)
        self.timeout = timeout
        self.backend, self.network_isolation = detect_backend()

    def close(self) -> None:
        if self._owned:
            shutil.rmtree(self.scratch, ignore_errors=True)

    def _wrap(self, argv: list[str], cwd: Path, writable: Sequence[Path]) -> list[str]:
        if self.backend == "BWRAP":
            wrapped = [str(_bwrap_path()), "--ro-bind", "/", "/", "--dev", "/dev", "--proc", "/proc",
                       "--unshare-net", "--unshare-pid", "--die-with-parent", "--tmpfs", "/tmp"]
            for path in (self.scratch, cwd, *writable):
                wrapped += ["--bind", str(path), str(path)]
            return [*wrapped, "--chdir", str(cwd), "--", *argv]
        return [*_netns_prefix(), *argv]

    def run(self, argv: Sequence[str], cwd: Path, *, stdin: str | None = None, timeout: float | None = None,
            env: dict[str, str] | None = None, writable: Sequence[Path] = (),
            output_limit: int | None = None) -> SandboxResult:
        """With `output_limit`, standard output is kept from its start and a program that writes more is killed."""
        check_argv(argv)
        if self.cancelled():
            raise CallCancelled("the operator stopped the run before a build or test step")
        if os.path.isabs(argv[0]):
            program = argv[0]
        elif os.sep in argv[0]:
            program = os.path.join(cwd, argv[0])
        else:
            program = shutil.which(argv[0], path=search_path())
        if not program or not os.path.exists(program):
            raise ToolchainFault(f"missing binary: {argv[0]}", "MISSING_BINARY", tuple(argv))
        limit = timeout or self.timeout
        cpu = int(limit) + 5

        def limits() -> None:
            resource.setrlimit(resource.RLIMIT_CPU, (cpu, cpu))
            resource.setrlimit(resource.RLIMIT_FSIZE, (1 << 30, 1 << 30))
            resource.setrlimit(resource.RLIMIT_CORE, (0, 0))

        command = self._wrap([program, *argv[1:]], cwd, writable)
        process = subprocess.Popen(
            command, cwd=cwd, env=build_scrubbed_env(self.scratch, env), stdin=subprocess.PIPE,
            stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, preexec_fn=limits,
        )
        out = _Capture(output_limit or STDOUT_KEPT, head=output_limit is not None)
        err = _Capture(STDERR_KEPT)
        try:
            ended = _pump(process, (stdin or "").encode("utf-8", "replace"), limit, self.cancelled, out, err,
                          output_limit)
            _end_group(process)
            _drain(process.stdout, out)
            _drain(process.stderr, err)
        finally:
            _end_group(process)
            for pipe in (process.stdin, process.stdout, process.stderr):
                try:
                    pipe.close()
                except OSError:
                    pass
        raw = out.bytes()
        return SandboxResult(tuple(argv), process.returncode, _log_text(raw)[-400_000:],
                             _log_text(err.bytes())[-100_000:], ended == "timeout",
                             raw if output_limit else raw[-400_000:], ended == "flood")


def _log_text(data: bytes) -> str:
    """Program output as text for logs: bad bytes are replaced and line ends are "\n"."""
    return data.decode("utf-8", "replace").replace("\r\n", "\n").replace("\r", "\n")


TOOLCHAIN_PATTERNS = (
    ("rustup could not choose a version", "SANDBOX_INIT_FAIL"),
    ("linker `cc` not found", "LINKER_SYSTEM_LIB"),
    ("error: linking with", "LINKER_SYSTEM_LIB"),
    ("no matching package named", "OFFLINE_CACHE_MISS"),
    ("attempting to make an http request, but --offline", "OFFLINE_CACHE_MISS"),
    ("missing go.sum entry", "OFFLINE_CACHE_MISS"),
    ("toolchain not available", "MISSING_BINARY"),
    ("is not installed for the toolchain", "MISSING_BINARY"),
    ("no space left on device", "SANDBOX_INIT_FAIL"),
)


def classify_toolchain_fault(result: SandboxResult) -> str | None:
    """Fault subclass when a failure is the environment's fault, never the generated code's."""
    if result.timed_out:
        return "WALL_CLOCK_EXCEEDED"
    text = result.stderr.lower()
    for needle, subclass in TOOLCHAIN_PATTERNS:
        if needle in text:
            return subclass
    return None
