"""CLI entry point for the Bython LSP proxy."""

from __future__ import annotations

import argparse
import sys

from . import __version__
from .proxy import run_proxy


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="bython-lsp",
        description="LSP proxy that lets basedpyright analyze Bython .by files.",
    )
    parser.add_argument(
        "--stdio",
        action="store_true",
        help="communicate over stdin/stdout (default)",
    )
    parser.add_argument(
        "--basedpyright",
        metavar="PATH",
        default=None,
        help="path to basedpyright-langserver",
    )
    parser.add_argument(
        "--log-file",
        metavar="PATH",
        default=None,
        help="write proxy diagnostics to this file",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"%(prog)s {__version__}",
    )
    args = parser.parse_args(argv)
    return run_proxy(
        basedpyright=args.basedpyright,
        log_file=args.log_file,
    )


if __name__ == "__main__":
    raise SystemExit(main())
