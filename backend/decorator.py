"""Moved to ``sentinelmind/decorator.py`` so it can ship as a pip package.

This stub keeps ``from decorator import monitor`` working inside ``backend/``
without installing anything: it puts the repo root on the path and makes this
module *be* the package module, so state such as the subscriber list and guard
settings is shared, not copied.
"""

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sentinelmind import decorator as _impl  # noqa: E402

sys.modules[__name__] = _impl
