"""Where the DeepSeek API key comes from. Keys are held in process memory; nothing here writes one anywhere.

Order of preference: a key entered in the workspace for this session, then the shell's `DEEPSEEK_API_KEY` or
`DEEPSEEK_API`, then a `.env` file. A `.env` key is never copied into `os.environ`, so no child process inherits it.
"""

from __future__ import annotations

import os
import re
from collections.abc import Iterable
from pathlib import Path

KEY_NAMES = ("DEEPSEEK_API_KEY", "DEEPSEEK_API")
MAX_KEY_CHARS = 512

_dotenv_key = ""


def usable(value: str) -> str:
    """The key without surrounding space, or "" when an HTTP header could not carry it."""
    key = (value or "").strip()
    return key if len(key) <= MAX_KEY_CHARS and all("!" <= c <= "~" for c in key) else ""


def parse_dotenv(text: str) -> str:
    """The DeepSeek key of a `.env` file, or "". Only the two key names are read; everything else is ignored."""
    found: dict[str, str] = {}
    for line in text.splitlines():
        name, equals, value = line.strip().removeprefix("export ").partition("=")
        name, value = name.strip(), value.strip()
        if not equals or name not in KEY_NAMES:
            continue
        if value[:1] in ("'", '"'):
            value = value[1:].partition(value[0])[0]
        else:
            value = value.partition(" #")[0]
        if usable(value):
            found[name] = usable(value)
    return next((found[name] for name in KEY_NAMES if name in found), "")


def load_dotenv(directories: Iterable[Path | str]) -> None:
    """Remember the key of the first `.env` in `directories` that has one. A missing or unreadable file is fine."""
    global _dotenv_key
    _dotenv_key = ""
    for directory in directories:
        try:
            path = Path(directory) / ".env"
            key = parse_dotenv(path.read_text(encoding="utf-8-sig")) if path.is_file() else ""
        except (OSError, UnicodeError):
            continue
        if key:
            _dotenv_key = key
            return


def process_key() -> tuple[str, str]:
    """(key, source) without a session key: source is "env", "dotenv" or "none"."""
    for name in KEY_NAMES:
        value = os.environ.get(name, "").strip()
        if value:
            return value, "env"
    return (_dotenv_key, "dotenv") if _dotenv_key else ("", "none")


def redact(text: str, *keys: str) -> str:
    """Error text reaches the chat, the logs and the project databases, so no key material may stay in it."""
    for key in keys:
        if key:
            text = text.replace(key, "[redacted]")
    return re.sub(r"(?:sk-|\*{3,})[A-Za-z0-9_*-]+", "[redacted]", text)


class KeyRing:
    """One server's view of the key: the session key when one is set, else the process key."""

    def __init__(self) -> None:
        self.session = ""

    def resolve(self) -> tuple[str, str]:
        return (self.session, "session") if self.session else process_key()

    def status(self) -> dict[str, object]:
        """What may be shown: whether there is a key and where it came from, never any part of it."""
        key, source = self.resolve()
        return {"configured": bool(key), "source": source}
