"""Command-line interface for the replenish package.

Full subcommands (`prepare-data`, `backtest`, `forecast`, `replenish`) are wired up
in Steps 4 and 5.
"""

from __future__ import annotations

import argparse
import sys

from replenish import __version__


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="replenish",
        description="Sales forecasting and replenishment recommendation CLI.",
    )
    parser.add_argument(
        "--version",
        action="version",
        version=f"tupperware-replenish {__version__}",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    parser.parse_args(argv)
    parser.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())
