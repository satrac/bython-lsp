#!/usr/bin/env python3
"""Run a Bython .by script as __main__ (used by debug launch configs).

Usage:
    python3 bython_run.py path/to/script.by [script args...]

The translator is line-preserving and compiles with the original .by path as
co_filename, so debuggers (debugpy) can bind breakpoints in .by files.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

PROJECT_DIR = Path(__file__).resolve().parent
if str(PROJECT_DIR) not in sys.path:
    sys.path.insert(0, str(PROJECT_DIR))

from bython_lsp.translate import install_hook, translate  # noqa: E402
from bython_lsp.workspace import read_source  # noqa: E402


def run_script(script_path: str, script_args: list[str] | None = None) -> None:
    full_path = os.path.abspath(script_path)
    if not os.path.isfile(full_path):
        raise FileNotFoundError(f"script not found: {full_path}")

    # Make workspace-relative imports work when launched by a debugger whose
    # cwd is the project root (or the caller's current directory).
    cwd = os.getcwd()
    if cwd not in sys.path:
        sys.path.insert(0, cwd)

    install_hook()
    source = read_source(full_path)
    code = compile(translate(source), full_path, "exec")

    old_argv = sys.argv[:]
    sys.argv = [full_path] + list(script_args or [])
    namespace = {
        "__name__": "__main__",
        "__file__": full_path,
        "__package__": None,
        "__cached__": None,
        "__spec__": None,
        "__builtins__": __builtins__,
        "__doc__": None,
    }
    try:
        exec(code, namespace)
    finally:
        sys.argv = old_argv


def main(argv: list[str] | None = None) -> int:
    args = list(sys.argv[1:] if argv is None else argv)
    if not args or args[0] in ("-h", "--help"):
        print(__doc__.strip())
        return 0 if args else 2
    try:
        run_script(args[0], args[1:])
    except FileNotFoundError as exc:
        print(f"bython_run.py: {exc}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
