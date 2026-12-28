"""No domain vocabulary from the sister repositories leaks into the package."""

from pathlib import Path

PACKAGE = Path(__file__).resolve().parents[1] / "polyfax_agent"
BANNED = ("biofax", "metafax", "mathfax", "ecoli", "sbml", "redheffer", "tmm_affine")


def test_no_foreign_domain_strings():
    hits = []
    for path in PACKAGE.rglob("*.py"):
        text = path.read_text(encoding="utf-8").lower()
        hits += [f"{path.relative_to(PACKAGE)}: {word}" for word in BANNED if word in text]
    assert not hits, hits
