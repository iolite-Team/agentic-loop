"""TUI client: read the loop's redacted status/control files.

Missing or stale loop state is reported, never guessed: when the
status file is missing/unreadable the TUI shows an error and does
not invent loop state.
"""
from __future__ import annotations

import json
import os
from pathlib import Path


def load_json(path) -> object:
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def load_status(path):
    data = load_json(path)
    if isinstance(data, dict):
        return data
    return None


def load_control(path):
    data = load_json(path)
    if isinstance(data, dict):
        return data
    return None


def fetch_snapshot(loop_root=None, status_name="tui_status.json",
                   control_name="tui_control.json"):
    """Read the status and control snapshot files.

    Returns (status, control, error). status/control are None when the
    files are missing; error is a string when something is wrong.
    """
    root = Path(loop_root) if loop_root else None
    status_path = root / "runtime" / status_name if root else Path(status_name)
    control_path = root / "runtime" / control_name if root else Path(control_name)
    status = load_status(status_path)
    control = load_control(control_path)
    error = None
    if status is None:
        error = f"missing or unreadable status file: {status_path}"
    if control is None:
        error = error or f"missing control file: {control_path}"
    return status, control, error


def loop_root_candidates():
    """Where the TUI looks for the loop: $LOOP_ROOT, then the default
    checkout directory (~/iolite-Team/agentic-loop)."""
    env = os.environ.get("LOOP_ROOT", "").strip()
    if env:
        return [Path(env)]
    home = Path.home() / "iolite-Team"
    return [home / "agentic-loop"]


def default_loop_root() -> Path | None:
    for cand in loop_root_candidates():
        if (cand / "runtime" / "tui_status.json").exists():
            return cand
    for cand in loop_root_candidates():
        if cand.is_dir():
            return cand
    return None
