"""Outbound hygiene: secrets, host paths and UNC paths, including source-escaped UNC literals."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from polyfax_agent.schemas.errors import SecurityError

SECRET_PATTERNS = (
    ("provider_key", r"\bsk-(?:proj-|ant-|svcacct-)?[A-Za-z0-9_-]{16,}"),
    ("aws_access_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("github_token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}"),
    ("slack_token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    ("private_key_block", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    ("assigned_secret",
     r"(?i)\b(?:api[_-]?key|secret|password|passwd|access[_-]?token)\b\s*[:=]\s*[\"'][A-Za-z0-9+/_\-]{16,}[\"']"),
)
PATH_PATTERNS = (
    ("posix_home_path", r"(?<![A-Za-z0-9_])/(?:home|Users)/[A-Za-z0-9._-]+/"),
    ("windows_home_path", r"(?i)\b[A-Z]:\\{1,2}Users\\{1,2}[A-Za-z0-9._ -]+"),
    ("unc_path", r"\\{2,4}[A-Za-z0-9._-]+\\{1,2}[A-Za-z0-9$._-]+"),
)
_COMPILED = [(kind, "SECRET_LEAK", re.compile(p)) for kind, p in SECRET_PATTERNS] + \
    [(kind, "HOST_OR_UNC_PATH_LEAK", re.compile(p)) for kind, p in PATH_PATTERNS]


@dataclass(frozen=True)
class Finding:
    kind: str
    violation: str
    path: str
    line: int


def scan_text(text: str, path: str = "<memory>") -> list[Finding]:
    return [Finding(kind, violation, path, text.count("\n", 0, match.start()) + 1)
            for kind, violation, pattern in _COMPILED for match in pattern.finditer(text)]


def scan_files(files: dict[str, str]) -> list[Finding]:
    return [f for path, text in sorted(files.items()) for f in scan_text(text, path)]


def scan_tree(root: Path, skip_dirs: frozenset[str] = frozenset({".git", "target", "bin", "__pycache__"})
              ) -> list[Finding]:
    found: list[Finding] = []
    for path in sorted(root.rglob("*")):
        relative = path.relative_to(root)
        if path.is_file() and not path.is_symlink() and not skip_dirs.intersection(relative.parts):
            found += scan_text(path.read_bytes().decode("utf-8", "replace"), relative.as_posix())
    return found


def require_clean(findings: list[Finding]) -> None:
    if findings:
        first = findings[0]
        raise SecurityError(
            f"{first.violation}: {first.kind} at {first.path}:{first.line}"
            + (f" (+{len(findings) - 1} more)" if len(findings) > 1 else ""))
