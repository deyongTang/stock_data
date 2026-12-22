"""Temporary bootstrap for root-level REF-001 compatibility wrappers.

It lets legacy ``python script.py`` and ``import db`` usage locate the
``src`` package before the project has been installed.  New code must import
``astock.*`` directly.
"""

from __future__ import annotations

import sys
from pathlib import Path


def enable_src_package() -> None:
    src = Path(__file__).resolve().parents[1] / "src"
    if str(src) not in sys.path:
        sys.path.insert(0, str(src))
