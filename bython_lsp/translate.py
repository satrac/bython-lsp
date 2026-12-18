"""Locate and expose the Bython brace-to-Python translator.

Prefers the installed ``bython-runtime`` package (``bython_runtime``), then
falls back to a sibling checkout (``../bython-runtime/src``) or the legacy
``../bython-runtime-sample/brace_import.py``. ``BYTHON_RUNTIME_DIR`` may point
at either a project root or its ``src`` directory.
"""

from __future__ import annotations

import os
import sys
from collections.abc import Callable
from pathlib import Path

_cache: Callable[[str], str] | None = None
_install: Callable[[], None] | None = None


def _load() -> None:
    global _cache, _install
    if _cache is not None:
        return

    try:
        import bython_runtime

        _cache = bython_runtime.translate
        _install = bython_runtime.install
        return
    except ImportError:
        pass

    root = Path(__file__).resolve().parents[2]
    candidates: list[Path] = []
    env_dir = os.environ.get("BYTHON_RUNTIME_DIR")
    if env_dir:
        env_path = Path(env_dir).expanduser()
        candidates.extend([env_path, env_path / "src"])
    candidates.extend(
        [
            root / "bython-runtime" / "src",
            root / "bython-runtime",
            root / "bython-runtime-sample",
        ]
    )
    for candidate in candidates:
        if (
            (candidate / "bython_runtime" / "__init__.py").is_file()
            or (candidate / "brace_import.py").is_file()
        ):
            if str(candidate) not in sys.path:
                sys.path.insert(0, str(candidate))

    try:
        import bython_runtime

        _cache = bython_runtime.translate
        _install = bython_runtime.install
        return
    except ImportError:
        pass

    import brace_import

    _cache = brace_import.translate
    _install = brace_import.install


def get_translate() -> Callable[[str], str]:
    _load()
    assert _cache is not None
    return _cache


def install_hook() -> None:
    _load()
    if _install is not None:
        _install()


def translate(source: str) -> str:
    return get_translate()(source)
