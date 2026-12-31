"""Offline tests for the loop's TUI status/control contract (#38).
No network, no keys.

Run: python3 -m unittest discover -s tests -v
"""
import json
import os
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.config import Settings, parse_activities_text
from agentic_loop import tui as tui_mod
from agentic_loop.secrets import REDACTED

REPO = Path(__file__).resolve().parent.parent
ROUTES = parse_activities_text((REPO / "activities.ini").read_text(encoding="utf-8"))


def make_settings(root: Path, env: dict | None = None) -> Settings:
    return Settings(repo_root=Path(root), env=env if env is not None else {},
                    activity_routes=ROUTES)


def payload_full(**over) -> dict:
    base = {
        "work_mode": "auto",
        "repo": None,
        "issue": None,
        "goal": "",
        "work_spec": "",
        "read_only": {"edit_goal": True, "edit_work_spec": True, "change_target": True},
    }
    base.update(over)
    return base


class ControlValidationTests(unittest.TestCase):
    def test_default_control(self):
        c = tui_mod.default_control()
        self.assertEqual(c["work_mode"], "auto")
        self.assertEqual(sorted(c),
                         ["goal", "issue", "read_only", "repo", "update", "work_mode", "work_spec"])

    def test_parse_control_valid(self):
        c = tui_mod.parse_control(payload_full(work_mode="targeted", repo="iolite", issue=38),
                                   org_repos=["iolite"])
        self.assertEqual(c["work_mode"], "targeted")
        self.assertEqual(c["repo"], "iolite")
        self.assertEqual(c["issue"], 38)

    def test_parse_control_issue_pins_repo(self):
        c = tui_mod.parse_control(payload_full(issue="iolite#7"), org_repos=["iolite"])
        self.assertEqual(c["issue"], 7)
        self.assertEqual(c["repo"], "iolite")

    def test_parse_control_rejects_unknown_key(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(dict(payload_full(), foo=1), org_repos=["iolite"])

    def test_parse_control_rejects_missing_key(self):
        bad = payload_full()
        del bad["goal"]
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(bad, org_repos=["iolite"])

    def test_parse_control_rejects_bad_work_mode(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(payload_full(work_mode="sometimes"), org_repos=["iolite"])

    def test_parse_control_rejects_unknown_repo(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(payload_full(repo="nope"), org_repos=["iolite"])

    def test_parse_control_rejects_cross_org_repo(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(payload_full(repo="other/repo"), org_repos=["iolite"])

    def test_parse_control_rejects_invalid_issue(self):
        for bad in (0, -1, "abc", "x#y"):
            with self.assertRaises(tui_mod.TuiControlError):
                tui_mod.parse_control(payload_full(issue=bad), org_repos=["iolite"])

    def test_parse_control_rejects_oversize_goal(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(payload_full(goal="x" * (tui_mod.GOAL_MAX + 1)),
                                   org_repos=["iolite"])

    def test_parse_control_rejects_secret_in_goal(self):
        env = {"GROQ_API_KEY": "sk-abc123def"}
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(payload_full(goal="leak sk-abc123def"),
                                   org_repos=["iolite"], env=env)

    def test_parse_control_rejects_bad_read_only(self):
        bad = payload_full()
        bad["read_only"] = {"edit_goal": True}
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(bad, org_repos=["iolite"])
        bad2 = payload_full()
        bad2["read_only"] = {"edit_goal": "yes", "edit_work_spec": True, "change_target": True}
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(bad2, org_repos=["iolite"])


class UpdateControlTests(unittest.TestCase):
    """Issue #88 / #78.6: TUI can change channel/interval and persist them."""

    def _base(self, **over):
        from test_tui_contract import payload_full  # noqa: F401  (same module)
        return payload_full(**over)

    def test_parse_update_channel_interval(self):
        c = tui_mod.parse_control(
            self._base(update={"channel": "nightly", "interval": "6h"}))
        self.assertEqual(c["update"]["channel"], "nightly")
        self.assertEqual(c["update"]["check_interval_seconds"], 21600)

    def test_parse_update_enabled_pin(self):
        c = tui_mod.parse_control(
            self._base(update={"enabled": False, "pin": "v1.2.3"}))
        self.assertEqual(c["update"]["enabled"], False)
        self.assertEqual(c["update"]["pinned_version"], "v1.2.3")

    def test_parse_update_rejects_bad_channel(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(self._base(update={"channel": "bogus"}))

    def test_parse_update_rejects_too_frequent(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(self._base(update={"interval": "10s"}))

    def test_parse_update_rejects_unknown_key(self):
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.parse_control(self._base(update={"bogus": 1}))

    def test_save_control_roundtrips_update(self):
        import json
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        c = tui_mod.parse_control(
            self._base(update={"channel": "dev", "interval": "30m"}))
        path = tmp / "control.json"
        tui_mod.save_control(path, c)
        loaded = tui_mod.load_control(path)
        self.assertEqual(loaded["update"]["channel"], "dev")
        self.assertEqual(loaded["update"]["interval"], "30m")


class ControlFileTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_control_returns_default(self):
        self.assertEqual(tui_mod.load_control(self.root / "runtime" / "tui_control.json")["work_mode"], "auto")

    def test_save_and_load_roundtrip(self):
        path = self.root / "runtime" / "tui_control.json"
        c = tui_mod.parse_control(payload_full(work_mode="targeted", repo="iolite", issue=5),
                                   org_repos=["iolite"])
        tui_mod.save_control(path, c)
        loaded = tui_mod.load_control(path)
        self.assertEqual(loaded["work_mode"], "targeted")
        self.assertEqual(loaded["repo"], "iolite")
        self.assertEqual(loaded["issue"], 5)

    def test_load_control_invalid_json_raises(self):
        path = self.root / "runtime" / "tui_control.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.load_control(path)

    def test_load_control_safe(self):
        path = self.root / "runtime" / "tui_control.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken", encoding="utf-8")
        control, err = tui_mod.load_control_safe(path)
        self.assertIsNone(control)
        self.assertIn("unreadable", err)

    def test_apply_control_invalid_not_written(self):
        path = self.root / "runtime" / "tui_control.json"
        with self.assertRaises(tui_mod.TuiControlError):
            tui_mod.apply_control(payload_full(work_mode="nope"), org_repos=["iolite"])
        self.assertFalse(path.exists())


class StatusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = make_settings(self.root, env={"GROQ_API_KEY": "sk-abc123def"})

    def tearDown(self):
        self._tmp.cleanup()

    def write_state(self, payload) -> None:
        path = self.root / "runtime" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(payload), encoding="utf-8")

    def test_missing_state(self):
        status = tui_mod.collect_status(self.settings)
        self.assertIsNone(status["loop"]["state"])
        self.assertIsNone(status["cycle"]["mode"])
        self.assertIn("health", status["provider"])
        self.assertTrue(status["provider"]["health"])
        self.assertEqual(status["state"], {"exhausted": False, "blocked": False, "idle": False})

    def test_stale_loop_state(self):
        # phase == "running" with a dead pid => "stale", never "running".
        self.write_state({
            "status": {
                "phase": "running", "pid": 99999999, "version": "0.1.0",
                "started_at": time.time() - 500, "updated_at": time.time(),
                "current_work": "", "activity": "", "provider": "",
            },
        })
        status = tui_mod.collect_status(self.settings)
        self.assertEqual(status["loop"]["state"], "stale")
        self.assertEqual(status["loop"]["pid"], 99999999)

    def test_running_status_redacts_actions(self):
        now = time.time()
        self.write_state({
            "status": {
                "phase": "running", "pid": os.getpid(), "version": "0.1.0",
                "started_at": now - 5, "updated_at": now,
                "current_work": "iolite-Team/iolite#38",
                "activity": "coding", "provider": "opencode-openrouter",
                "last_cycle": {"finished_at": now, "outcome": "ok",
                               "exhausted": False,
                               "actions": ["did thing with sk-abc123def"]},
            },
            "providers": {"opencode-openrouter": {"exhausted_until": now + 9999,
                                                   "last_reason": "quota", "updated_at": now}},
        })
        status = tui_mod.collect_status(self.settings, cycle_mode="daemon")
        self.assertEqual(status["context"]["repo"], "iolite")
        self.assertEqual(status["context"]["issue"], 38)
        self.assertEqual(status["provider"]["selected"], "opencode-openrouter")
        self.assertIn("cooling_down", status["provider"]["cooldown"]["opencode-openrouter"]["state"])
        self.assertNotIn("sk-abc123def", status["actions"][0])
        self.assertIn("***", status["actions"][0])
        self.assertEqual(status["cycle"]["mode"], "daemon")
        self.assertAlmostEqual(status["cycle"]["elapsed_seconds"], 5, places=0)
        self.assertFalse(status["state"]["exhausted"])
        self.assertFalse(status["state"]["blocked"])
        self.assertFalse(status["state"]["idle"])

    def test_cooldown_reasons_are_redacted(self):
        now = time.time()
        self.write_state({
            "status": {"phase": "idle"},
            "providers": {"opencode-openrouter": {
                "exhausted_until": now + 9999,
                "last_reason": "ratelimit sk-abc123def exceeded",
                "updated_at": now}},
        })
        status = tui_mod.collect_status(self.settings)
        reason = status["provider"]["cooldown"]["opencode-openrouter"]["reason"]
        self.assertNotIn("sk-abc123def", reason)
        self.assertIn("***", reason)

    def test_write_snapshot(self):
        path = self.root / "runtime" / "tui_control.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        tui_mod.save_control(path, tui_mod.parse_control(payload_full(), org_repos=["iolite"]))
        status, control = tui_mod.write_snapshot(self.settings, cycle_mode="once")
        status_path = self.root / "runtime" / "tui_status.json"
        self.assertTrue(status_path.exists())
        data = json.loads(status_path.read_text(encoding="utf-8"))
        self.assertIn("cycle", data)
        self.assertIn("provider", data)
        self.assertEqual(control["work_mode"], "auto")
        # control file untouched (still the one we wrote)
        self.assertEqual(tui_mod.load_control(path)["work_mode"], "auto")

    def test_resolve_pending_target(self):
        self.assertEqual(tui_mod.resolve_pending_target(self.settings), (None, None))
        path = self.root / "runtime" / "tui_control.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        c = tui_mod.parse_control(payload_full(work_mode="targeted", repo="iolite", issue=7),
                                   org_repos=["iolite"])
        tui_mod.save_control(path, c)
        self.assertEqual(tui_mod.resolve_pending_target(self.settings), ("iolite", 7))


if __name__ == "__main__":
    unittest.main()
