"""Offline test for the python3 -m agentic_loop_tui entry point (#38)."""
import subprocess
import sys
import unittest
from pathlib import Path

TUI_DIR = Path(__file__).resolve().parent.parent


class MainEntryTests(unittest.TestCase):
    def test_module_entry_help_exits_zero(self):
        r = subprocess.run([sys.executable, "-m", "agentic_loop_tui", "--help"],
                           cwd=TUI_DIR, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("usage: agentic-loop-tui", r.stdout)
        self.assertIn("--loop-root", r.stdout)

    def test_module_entry_tui_subcommand_help(self):
        r = subprocess.run([sys.executable, "-m", "agentic_loop_tui", "tui", "--help"],
                           cwd=TUI_DIR, capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)
        self.assertIn("usage: agentic-loop-tui", r.stdout)
        self.assertIn("--loop-root", r.stdout)


if __name__ == "__main__":
    unittest.main()
