"""Offline tests for the TUI control validation and redaction."""
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop_tui import contract

FULL = {
    "work_mode": "auto",
    "repo": None,
    "issue": None,
    "goal": "",
    "work_spec": "",
    "read_only": {"edit_goal": True, "edit_work_spec": True, "change_target": True},
}


def payload(**over):
    base = dict(FULL)
    base.update(over)
    return base


class ControlValidationTests(unittest.TestCase):
    def test_validate_control_valid(self):
        c = contract.validate_control(payload(work_mode="targeted", repo="iolite", issue=7),
                                        org_repos=["iolite"])
        self.assertEqual(c["work_mode"], "targeted")
        self.assertEqual(c["repo"], "iolite")
        self.assertEqual(c["issue"], 7)

    def test_validate_control_rejects_unknown_key(self):
        with self.assertRaises(contract.ControlError):
            contract.validate_control(dict(FULL, foo=1))

    def test_validate_control_rejects_bad_work_mode(self):
        with self.assertRaises(contract.ControlError):
            contract.validate_control(payload(work_mode="sometimes"))

    def test_validate_control_rejects_unknown_repo(self):
        with self.assertRaises(contract.ControlError):
            contract.validate_control(payload(repo="nope"), org_repos=["iolite"])

    def test_validate_control_rejects_bad_issue(self):
        for bad in (0, -1, "abc", 1.5, True):
            with self.assertRaises(contract.ControlError):
                contract.validate_control(payload(issue=bad))

    def test_validate_control_rejects_oversize_goal(self):
        with self.assertRaises(contract.ControlError):
            contract.validate_control(payload(goal="x" * (contract.GOAL_MAX + 1)))

    def test_validate_control_rejects_bad_read_only(self):
        bad = payload()
        bad["read_only"] = {"edit_goal": True}
        with self.assertRaises(contract.ControlError):
            contract.validate_control(bad)
        bad = payload()
        bad["read_only"] = {"edit_goal": "yes", "edit_work_spec": True, "change_target": True}
        with self.assertRaises(contract.ControlError):
            contract.validate_control(bad)

    def test_redact(self):
        self.assertEqual(contract.redact("key sk-abc123 here", ["sk-abc123"]), "key *** here")
        self.assertFalse(contract.contains_secret("safe text", ["sk-abc123"]))

    def test_save_control_roundtrip(self):
        import json
        import tempfile
        from pathlib import Path
        c = contract.validate_control(FULL)
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "tui_control.json"
            contract.save_control(path, c)
            data = json.loads(path.read_text(encoding="utf-8"))
            self.assertEqual(data["work_mode"], "auto")


if __name__ == "__main__":
    unittest.main()
