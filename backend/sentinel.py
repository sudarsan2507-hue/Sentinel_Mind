"""Moved to ``sentinelmind/client.py`` so it can ship as a pip package.

Stub so ``import sentinel`` keeps working inside ``backend/``; see the note in
``backend/decorator.py``.
"""

import sys
from pathlib import Path

_ROOT = str(Path(__file__).resolve().parent.parent)
if _ROOT not in sys.path:
    sys.path.insert(0, _ROOT)

from sentinelmind import client as _impl  # noqa: E402

sys.modules[__name__] = _impl
