"""Shared fixtures for the TUI tests."""
import json
import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop_tui import contract


def sample_status() -> dict:
    return {
        "version": "0.1.0",
        "loop": {"state": "idle", "phase": "idle", "pid": None, "started_at": 1000.0,
                 "updated_at": 2000.0, "finished_at": 1500.0, "current_work": "",
                 "activity": "", "provider": ""},
        "cycle": {"mode": "daemon", "started_at": 1000.0, "ended_at": 1500.0,
                  "elapsed_seconds": 500.0},
        "context": {"org": "iolite-Team", "repos": ["iolite"], "repo": None, "issue": None},
        "provider": {"selected": None,
                      "health": {"opencode-openrouter": {"cli": "missing", "key": "missing",
                                                          "available": False}},
                      "cooldown": {}},
        "test": {"result": None, "command": None},
        "mutation": {"state": "idle"},
        "state": {"exhausted": False, "blocked": False, "idle": True},
        "actions": ["action one"],
        "last_cycle": {"finished_at": 1500.0, "outcome": "ok", "exhausted": False,
                       "actions": ["last action"]},
    }


def sample_control() -> dict:
    return contract.default_control()


def make_loop_root(status=None, control=None) -> Path:
    root = Path(tempfile.mkdtemp())
    (root / "runtime").mkdir(parents=True)
    (root / "runtime" / "tui_status.json").write_text(
        json.dumps(status if status is not None else sample_status()), encoding="utf-8")
    (root / "runtime" / "tui_control.json").write_text(
        json.dumps(control if control is not None else sample_control()), encoding="utf-8")
    return root
