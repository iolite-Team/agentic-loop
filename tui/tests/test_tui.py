"""Offline tests for the TUI Terminal key handling."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from _support import make_loop_root
from agentic_loop_tui import tui as tui_mod
from agentic_loop_tui.status import load_control


class TerminalTests(unittest.TestCase):
    def make_term(self, root, answers=()):
        term = tui_mod.Terminal(loop_root=root, answers=list(answers))
        term.refresh()
        return term

    def test_refresh_loads_snapshot(self):
        root = make_loop_root()
        term = self.make_term(root)
        self.assertIsNotNone(term.status)
        self.assertIsNotNone(term.control)
        self.assertEqual(term.control["work_mode"], "auto")

    def test_edit_goal(self):
        root = make_loop_root()
        term = self.make_term(root, answers=["new goal text"])
        self.assertFalse(term.handle_key("g"))
        self.assertEqual(term.control["goal"], "new goal text")
        loaded = load_control(root / "runtime" / "tui_control.json")
        self.assertEqual(loaded["goal"], "new goal text")

    def test_invalid_work_mode_not_applied(self):
        root = make_loop_root()
        term = self.make_term(root, answers=["sometimes"])
        self.assertFalse(term.handle_key("m"))
        self.assertIsNotNone(term.error)
        self.assertEqual(term.control["work_mode"], "auto")

    def test_set_target(self):
        root = make_loop_root()
        term = self.make_term(root, answers=["iolite", "38"])
        self.assertFalse(term.handle_key("t"))
        self.assertEqual(term.control["repo"], "iolite")
        self.assertEqual(term.control["issue"], 38)

    def test_unknown_repo_rejected(self):
        root = make_loop_root()
        term = self.make_term(root, answers=["nope", ""])
        self.assertFalse(term.handle_key("t"))
        self.assertIsNotNone(term.error)
        self.assertIsNone(term.control["repo"])

    def test_read_only_refusal(self):
        root = make_loop_root()
        term = self.make_term(root)
        term.control["read_only"]["edit_goal"] = False
        self.assertFalse(term.handle_key("g"))
        self.assertIn("refused", term.error)
        self.assertEqual(term.control["goal"], "")

    def test_show_last_cycle(self):
        import io
        from contextlib import redirect_stdout
        from _support import make_loop_root
        root = make_loop_root()
        (root / "runtime" / "logs").mkdir(parents=True)
        (root / "runtime" / "logs" / "agentic-loop.log").write_text(
            "line1\nline2\n", encoding="utf-8")
        term = self.make_term(root)
        buf = io.StringIO()
        with redirect_stdout(buf):
            term.show_last_cycle()
        out = buf.getvalue()
        self.assertIn("Last cycle: outcome=ok", out)
        self.assertIn("Loop log tail", out)

    def test_quit(self):
        root = make_loop_root()
        term = self.make_term(root)
        self.assertTrue(term.handle_key("q"))


if __name__ == "__main__":
    unittest.main()
