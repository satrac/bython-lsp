"""Locate and expose the Bython brace-to-Python translator.

The runtime sample project owns the canonical translator in brace_import.py.
The LSP proxy reuses it so syntax/translation behavior stays identical.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

_cache = None


def get_translate():
    global _cache
    if _cache is not None:
        return _cache
    try:
        from brace_import import translate  # type: ignore

        _cache = translate
        return _cache
    except ImportError:
        pass

    root = Path(__file__).resolve().parents[2]
    runtime_dir = Path(
        os.environ.get("BYTHON_RUNTIME_DIR", str(root / "bython-runtime-sample"))
    )
    if runtime_dir.exists():
        sys.path.insert(0, str(runtime_dir))
    from brace_import import translate  # type: ignore

    _cache = translate
    return _cache


def translate(source: str) -> str:
    return get_translate()(source)
