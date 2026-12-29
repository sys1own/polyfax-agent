"""The one comparator of an expected wire value and an observed one.

Floats agree within a relative tolerance only. An absolute floor would call every pair of values below it equal,
so `1e-20` would pass where `0.0` or `-3e-12` was asked for. `abs_tol` is for a caller that knows a result is
the difference of larger terms; nothing turns it on by default.
"""

from __future__ import annotations

import math
from typing import Any

REL_TOL = 1e-11


def values_equal(a: Any, b: Any, rel_tol: float = REL_TOL, abs_tol: float = 0.0) -> bool:
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, float) or isinstance(b, float):
        return isinstance(a, (int, float)) and isinstance(b, (int, float)) and \
            math.isfinite(a) and math.isfinite(b) and \
            math.isclose(a, b, rel_tol=rel_tol, abs_tol=abs_tol)
    if isinstance(a, dict):
        return isinstance(b, dict) and a.keys() == b.keys() and \
            all(values_equal(a[k], b[k], rel_tol, abs_tol) for k in a)
    if isinstance(a, list):
        return isinstance(b, list) and len(a) == len(b) and \
            all(values_equal(x, y, rel_tol, abs_tol) for x, y in zip(a, b, strict=True))
    return type(a) is type(b) and a == b
