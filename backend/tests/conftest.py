"""Pytest configuration: add the backend/ root to sys.path.

Lets tests import top-level modules (`main`, `db`, ...) without having to
install the backend as a package.
"""

from __future__ import annotations

import sys
from pathlib import Path

_BACKEND_ROOT = Path(__file__).resolve().parent.parent
if str(_BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(_BACKEND_ROOT))
