# (C) 2026 GoodData Corporation
"""Entry point of the `gd-a2a` command."""

from __future__ import annotations

import argparse
from collections.abc import Sequence

from gooddata_a2a_client._version import __version__


def build_parser() -> argparse.ArgumentParser:
    """Build the `gd-a2a` argument parser.

    Returns:
        The parser with every subcommand registered.
    """
    parser = argparse.ArgumentParser(
        prog="gd-a2a",
        description="Set up and check GoodData's A2A agent for your orchestrator.",
    )
    parser.add_argument("--version", action="version", version=f"%(prog)s {__version__}")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """Run the `gd-a2a` command.

    Args:
        argv: Arguments without the program name; `sys.argv[1:]` when None.

    Returns:
        The process exit code.
    """
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0
