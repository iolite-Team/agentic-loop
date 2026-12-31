"""Offline tests for TUI status rendering and redaction."""
import sys
import unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _support import sample_status
from agentic_loop_tui.render import render_status

SECRET = "sk-abc123def"


class RenderTests(unittest.TestCase):
    def test_renders_status_fields(self):
        status = sample_status()
        text = render_status(status)
        for needle in ("Agentic Loop TUI", "Loop: idle", "Cycle: mode=daemon",
                       "Context: org=iolite-Team", "Provider health:", "Mutation:",
                       "Actions:", "action one", "Last cycle:"):
            self.assertIn(needle, text)

    def test_redacts_secret_values(self):
        status = sample_status()
        status["actions"] = [f"leak {SECRET}"]
        text = render_status(status, secrets=[SECRET])
        self.assertNotIn(SECRET, text)
        self.assertIn("***", text)

    def test_renders_stale_loop_state(self):
        status = sample_status()
        status["loop"] = dict(status["loop"], state="stale", phase="running", pid=99999999)
        text = render_status(status)
        self.assertIn("Loop: stale (recorded as running but the process is gone)", text)

    def test_render_control(self):
        from _support import sample_control
        from agentic_loop_tui.render import render_control
        text = render_control(sample_control())
        self.assertIn("work_mode=auto", text)


if __name__ == "__main__":
    unittest.main()
