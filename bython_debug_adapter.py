#!/usr/bin/env python3
"""Launch debugpy's DAP adapter, falling back to VS Code's bundled debugpy.

Used by the VS Code Bython debug adapter descriptor and nvim-dap. If the
active Python has debugpy installed, it is used directly. Otherwise we locate
the debugpy bundled with the ms-python.debugpy VS Code extension and run it
with PYTHONPATH set for both the adapter and its debuggee launcher.
"""

from __future__ import annotations

import glob
import os
import sys


def _has_debugpy() -> bool:
    try:
        import debugpy  # noqa: F401
    except Exception:
        return False
    return True


def _bundled_lib_candidates() -> list[str]:
    patterns = [
        "~/.vscode/extensions/ms-python.debugpy-*/bundled/libs",
        "~/.vscode-insiders/extensions/ms-python.debugpy-*/bundled/libs",
        "~/.cursor/extensions/ms-python.debugpy-*/bundled/libs",
        "~/.vscode-server/extensions/ms-python.debugpy-*/bundled/libs",
    ]
    candidates: list[str] = []
    for pattern in patterns:
        matches = glob.glob(os.path.expanduser(pattern))
        candidates.extend(sorted(matches, reverse=True))
    return candidates


def main() -> None:
    if _has_debugpy():
        os.execv(
            sys.executable, [sys.executable, "-m", "debugpy.adapter", *sys.argv[1:]]
        )

    for libdir in _bundled_lib_candidates():
        if not os.path.isdir(os.path.join(libdir, "debugpy")):
            continue
        env = os.environ.copy()
        existing = env.get("PYTHONPATH")
        env["PYTHONPATH"] = libdir if not existing else libdir + os.pathsep + existing
        os.execve(
            sys.executable,
            [sys.executable, "-m", "debugpy.adapter", *sys.argv[1:]],
            env,
        )

    print(
        "bython_debug_adapter.py: debugpy not found; install debugpy or the "
        "ms-python.debugpy VS Code extension",
        file=sys.stderr,
    )
    raise SystemExit(1)


if __name__ == "__main__":
    main()
