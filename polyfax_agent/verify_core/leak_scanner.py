"""Outbound hygiene: secrets, host paths and UNC paths, including source-escaped UNC literals."""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

from polyfax_agent.schemas.errors import SecurityError

# A secret's name may follow a prefix (`DEEPSEEK_API_KEY`, `client_secret`), so it is bounded by anything that is
# not a letter or digit rather than by `\b`, which treats the underscore as part of the word.
_SECRET_NAME = (r"(?:api[_-]?(?:key|token)|secret(?:(?:[_-]access)?[_-]?key)?|access[_-]?(?:key|token)"
                r"|web[_-]?token|auth[_-]?token|password|passwd|deepseek_api)")
# `.env` and shell assignments carry their value bare, so there the name must be upper case, start the line and
# have no space around `=`. Source code such as `password = input.password` does not look like that.
_ENV_NAME = (r"(?:(?:[A-Z][A-Z0-9_]*_)?(?:API_?KEY|API_TOKEN|SECRET(?:(?:_ACCESS)?_KEY)?|ACCESS_(?:KEY|TOKEN)"
             r"|AUTH_TOKEN|WEB_TOKEN|PASSWORD|PASSWD)|DEEPSEEK_API)")
# Values that name no secret: empty, a variable reference, or an obvious template.
_PLACEHOLDER = (r"""(?!""|''|["']?(?:\$|<|%|\.\.\.|\*\*\*|[xX]{3}|[Yy][Oo][Uu][Rr][_-]|[Cc][Hh][Aa][Nn][Gg][Ee]"""
                r"""|(?:[Tt]rue|[Ff]alse|[Nn]one|[Nn]ull)["']?(?![A-Za-z0-9_])))""")

SECRET_PATTERNS = (
    ("provider_key", r"\bsk-(?:proj-|ant-|svcacct-)?[A-Za-z0-9_-]{16,}"),
    ("aws_access_key", r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),
    ("github_token", r"\b(?:ghp|gho|ghu|ghs|ghr)_[A-Za-z0-9]{30,}\b|\bgithub_pat_[A-Za-z0-9_]{40,}"),
    ("slack_token", r"\bxox[abprs]-[A-Za-z0-9-]{10,}"),
    ("private_key_block", r"-----BEGIN (?:RSA |EC |OPENSSH |DSA |PGP )?PRIVATE KEY-----"),
    ("assigned_secret",
     r"(?i)(?<![A-Za-z0-9])" + _SECRET_NAME + r"\b\s*[:=]\s*[\"'][A-Za-z0-9+/_\-]{16,}[\"']"),
    ("env_secret",
     r"(?m)^[ \t]*(?:export[ \t]+)?" + _ENV_NAME + r"=" + _PLACEHOLDER
     + r"""(?:"[^"\r\n]+"|'[^'\r\n]+'|[^\s"'()\[\]{}#;]+(?=[\s#;]|$))"""),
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
