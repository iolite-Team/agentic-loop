"""Offline tests for the TUI status/control file client."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop_tui import status as tui_status
from _support import make_loop_root


class FetchSnapshotTests(unittest.TestCase):
    def test_loads_files(self):
        root = make_loop_root()
        status, control, err = tui_status.fetch_snapshot(root)
        self.assertIsNone(err)
        self.assertIsNotNone(status)
        self.assertIsNotNone(control)
        self.assertEqual(control["work_mode"], "auto")

    def test_missing_files(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            status, control, err = tui_status.fetch_snapshot(Path(tmp))
            self.assertIsNone(status)
            self.assertIsNone(control)
            self.assertIn("missing", err)

    def test_invalid_status_file(self):
        import json
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "runtime").mkdir()
            (root / "runtime" / "tui_status.json").write_text("{broken", encoding="utf-8")
            status, control, err = tui_status.fetch_snapshot(root)
            self.assertIsNone(status)
            self.assertIn("missing or unreadable", err)


if __name__ == "__main__":
    unittest.main()
