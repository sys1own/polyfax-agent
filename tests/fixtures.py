"""Repository fixtures shared by offline and live tests."""

from __future__ import annotations

from pathlib import Path


def write_tree(root: Path, files: dict[str, str]) -> Path:
    for name, content in files.items():
        path = root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8")
    return root


LEDGER_10_FILES = {
    "Cargo.toml": '[package]\nname = "ledger"\nversion = "0.1.0"\nedition = "2021"\n\n[dependencies]\n',
    "README.md": "# ledger\n",
    "src/lib.rs": "pub mod audit;\npub mod quota;\n",
    "src/quota.rs": "pub fn allows(used: i64, amount: i64, limit: i64) -> bool {\n"
                    "    amount > 0 && used + amount <= limit\n}\n",
    "src/audit.rs": 'pub fn line(user: &str, amount: i64) -> String {\n    format!("{user}:{amount}")\n}\n',
    "tests/legacy_quota.rs": "use ledger::quota::allows;\n\n#[test]\nfn within_limit() {\n"
                             "    assert!(allows(1, 2, 10));\n}\n\n#[test]\nfn over_limit() {\n"
                             "    assert!(!allows(9, 2, 10));\n}\n",
    "app/__init__.py": "",
    "app/report.py": 'def summary(used: int, limit: int) -> str:\n    return f"{used}/{limit}"\n',
    "app/cli.py": "from app.report import summary\n\n\ndef main() -> None:\n    print(summary(1, 10))\n",
    "tests/test_report.py": "from app.report import summary\n\n\ndef test_summary():\n"
                            '    assert summary(3, 10) == "3/10"\n',
}
