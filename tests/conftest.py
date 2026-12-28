import sys
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
if str(REPO) not in sys.path:
    sys.path.insert(0, str(REPO))


def pytest_collection_modifyitems(config, items):
    """Tests marked live spend money, so they run only when selected with -m live."""
    expression = config.getoption("-m") or ""
    if "live" in expression and "not live" not in expression:
        return
    import pytest

    for item in items:
        if "live" in item.keywords:
            item.add_marker(pytest.mark.skip(reason="live test: select with -m live"))
