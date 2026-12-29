"""PTY shells for the embedded terminal, adapted from invar-agent's terminal/manager.py.

A shell here runs as the user who started the server. Removing credentials from its environment stops them from
being echoed or inherited by accident; it is not isolation, and the README says so.
"""

from __future__ import annotations

import os
import queue
import re
import selectors
import shutil
import signal
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path

from polyfax_agent.storage.toolpaths import search_path

POSIX = os.name == "posix"
if POSIX:
    import fcntl
    import pty
    import termios

MAX_SESSIONS = 4
IDLE_SECONDS = 30 * 60
_CHUNK = 65536
_SECRET_NAME = re.compile(r"API|KEY|TOKEN|SECRET|PASSWORD|PASSWD|CREDENTIAL|COOKIE|AUTH", re.IGNORECASE)
# Named explicitly so that the guarantee does not depend on the pattern above.
_ALWAYS_SCRUBBED = ("DEEPSEEK_API_KEY", "DEEPSEEK_API", "OPENAI_API_KEY", "ANTHROPIC_API_KEY")
# Acquires the pseudo-terminal as the controlling terminal, then becomes the shell.
_LAUNCHER = ("import fcntl,os,sys,termios; fcntl.ioctl(0, termios.TIOCSCTTY, 0); "
             "os.execv(sys.argv[1], sys.argv[1:])")


def scrubbed_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in _ALWAYS_SCRUBBED and not _SECRET_NAME.search(k)}
    here = str(Path(sys.executable).parent)
    env["PATH"] = here + os.pathsep + search_path()
    env.update(TERM="xterm-256color", PS1="\\[\\e[38;5;80m\\]polyfax\\[\\e[0m\\]:\\[\\e[38;5;141m\\]\\W\\[\\e[0m\\]$ ")
    env.pop("PROMPT_COMMAND", None)
    return env


def _winsize(rows: int, cols: int) -> bytes:
    return struct.pack("HHHH", max(1, min(rows, 500)), max(1, min(cols, 500)), 0, 0)


class TerminalSession:
    """One shell. Output is queued by a reader thread; None on the queue means the shell has gone."""

    def __init__(self, cwd: Path, cols: int = 100, rows: int = 12):
        self.cwd = Path(cwd)
        self.output: queue.Queue[bytes | None] = queue.Queue(maxsize=2048)
        self.touched = time.monotonic()
        self.closed = False
        self._stop = threading.Event()
        self._master = -1
        if POSIX:
            self._process = self._spawn_pty(cols, rows)
            reader = self._read_pty
        else:
            self._process = self._spawn_pipe()
            reader = self._read_pipe
        self._reader = threading.Thread(target=reader, name=f"polyfax-terminal-{self._process.pid}", daemon=True)
        self._reader.start()

    def _spawn_pty(self, cols: int, rows: int) -> subprocess.Popen:
        master, slave = pty.openpty()
        fcntl.ioctl(slave, termios.TIOCSWINSZ, _winsize(rows, cols))
        bash = shutil.which("bash")
        shell = [bash, "--noprofile", "--norc", "-i"] if bash else ["/bin/sh", "-i"]
        try:
            process = subprocess.Popen([sys.executable, "-I", "-c", _LAUNCHER, *shell], stdin=slave, stdout=slave,
                                       stderr=slave, cwd=self.cwd, env=scrubbed_env(), start_new_session=True,
                                       close_fds=True)
        finally:
            os.close(slave)
        self._master = master
        return process

    def _spawn_pipe(self) -> subprocess.Popen:
        shell = os.environ.get("COMSPEC") or "cmd.exe"
        return subprocess.Popen([shell], stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                                cwd=self.cwd, env=scrubbed_env(), bufsize=0,
                                creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))

    def _put(self, item: bytes | None) -> None:
        while not self._stop.is_set():
            try:
                self.output.put(item, timeout=0.2)
                return
            except queue.Full:
                continue

    def _read_pty(self) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(self._master, selectors.EVENT_READ)
            while not self._stop.is_set():
                if not selector.select(timeout=0.2):
                    if self._process.poll() is not None:
                        break
                    continue
                try:
                    chunk = os.read(self._master, _CHUNK)
                except OSError:  # EIO once the child closes the terminal
                    break
                if not chunk:
                    break
                self._put(chunk)
        self._put(None)

    def _read_pipe(self) -> None:
        while not self._stop.is_set():
            chunk = self._process.stdout.read(4096)
            if not chunk:
                break
            self._put(chunk)
        self._put(None)

    def read(self, timeout: float = 0.5) -> bytes | None:
        """The next chunk, b"" when nothing arrived in time, or None at the end."""
        try:
            return self.output.get(timeout=timeout)
        except queue.Empty:
            return None if self.closed else b""

    def write(self, data: str) -> None:
        if self.closed or not data:
            return
        self.touched = time.monotonic()
        try:
            if POSIX:
                payload = data.encode()
                while payload:
                    payload = payload[os.write(self._master, payload):]
            else:
                self._process.stdin.write(data.replace("\r", "\r\n").encode())
                self._process.stdin.flush()
        except OSError:
            self.close()

    def resize(self, cols: int, rows: int) -> None:
        if POSIX and not self.closed:
            fcntl.ioctl(self._master, termios.TIOCSWINSZ, _winsize(rows, cols))

    def _signal(self, sig: int) -> None:
        try:
            if POSIX:
                os.killpg(self._process.pid, sig)
            else:
                self._process.terminate()
        except (ProcessLookupError, PermissionError):
            pass

    def close(self) -> None:
        if self.closed:
            return
        self.closed = True
        self._signal(signal.SIGHUP if POSIX else signal.SIGTERM)
        try:
            self._process.wait(timeout=1.0)
        except subprocess.TimeoutExpired:
            self._signal(signal.SIGKILL if POSIX else signal.SIGTERM)
            self._process.wait(timeout=5.0)
        self._stop.set()
        self._reader.join(timeout=2.0)
        if self._master >= 0:
            os.close(self._master)
            self._master = -1


class TerminalManager:
    def __init__(self, root: Path):
        self.root = Path(root).resolve()
        self._sessions: set[TerminalSession] = set()
        self._lock = threading.Lock()

    def open(self, cwd: Path | None = None, cols: int = 100, rows: int = 12) -> TerminalSession | None:
        """A new shell inside the projects directory, or None when the session cap is reached."""
        where = Path(cwd or self.root).resolve()
        if not where.is_relative_to(self.root) or not where.is_dir():
            where = self.root
        with self._lock:
            for session in [s for s in self._sessions
                            if s.closed or time.monotonic() - s.touched > IDLE_SECONDS]:
                session.close()
                self._sessions.discard(session)
            if len(self._sessions) >= MAX_SESSIONS:
                return None
            session = TerminalSession(where, cols, rows)
            self._sessions.add(session)
        return session

    def release(self, session: TerminalSession) -> None:
        session.close()
        with self._lock:
            self._sessions.discard(session)

    def close_all(self) -> None:
        with self._lock:
            sessions, self._sessions = list(self._sessions), set()
        for session in sessions:
            session.close()
