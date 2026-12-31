"""Entry point: python3 -m agentic_loop_tui [--loop-root ROOT]

Runs the standalone terminal UI (issue #38). A leading "tui" subcommand is
accepted so the documented command form also works:

    python3 -m agentic_loop_tui tui --loop-root <loop-root>
    python3 -m agentic_loop_tui --loop-root <loop-root>
"""
from __future__ import annotations

import sys

from .tui import main


def _argv(argv: list[str]) -> list[str]:
    if argv and argv[0] == "tui":
        return argv[1:]
    return argv


if __name__ == "__main__":
    raise SystemExit(main(_argv(sys.argv[1:])))
