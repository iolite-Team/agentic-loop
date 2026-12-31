"""Standalone terminal UI for the Agentic Loop (issue #38).

This package is the ``agentic-loop-tui`` repository content: a
dependency-free (stdlib only) terminal UI that reads the loop's
redacted JSON status/control files. It never imports loop code.
"""
from . import contract, render, status as status_mod, tui

__all__ = ["contract", "render", "status", "tui"]
