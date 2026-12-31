"""Offline tests for the `aloop` status CLI, status source, redaction,
registry validation, and version reporting (#51). No network, no keys.

Run: python3 -m unittest discover -s tests -v
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop import __version__
from agentic_loop.cli import main as cli_main
from agentic_loop.config import Settings, parse_activities_text
from agentic_loop.registry import load_registry_checked, validate_registry
from agentic_loop.state import State
from agentic_loop.status import collect_status, redact, render_status

REPO = Path(__file__).resolve().parent.parent


def make_settings(root: Path, env: dict | None = None, routes: dict | None = None):
    """Settings for a temp repo root, with the real activities.ini routes."""
    if routes is None:
        routes = parse_activities_text((REPO / "activities.ini").read_text(encoding="utf-8"))
    return Settings(repo_root=Path(root), env=env if env is not None else {}, activity_routes=routes)


def write_state(root: Path, payload) -> Path:
    path = Path(root) / "runtime" / "state.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def status_payload(**fields) -> dict:
    return {"status": fields}


class RegistryTests(unittest.TestCase):
    def test_real_registry_loads_and_validates(self):
        routes = parse_activities_text((REPO / "activities.ini").read_text(encoding="utf-8"))
        reg, problems = load_registry_checked(REPO, routes)
        self.assertIsNotNone(reg)
        self.assertEqual(problems, [])

    def test_validate_registry_flags_unknown_permission(self):
        routes = parse_activities_text((REPO / "activities.ini").read_text(encoding="utf-8"))
        reg, problems = load_registry_checked(REPO, routes)
        reg.permissions["loop"].append("org:secrets")
        problems = validate_registry(reg, routes)
        self.assertTrue(any("unknown permission" in p for p in problems), problems)

    def test_load_registry_checked_missing_file(self):
        reg, problems = load_registry_checked(Path("/nonexistent-repo-xyz"))
        self.assertIsNone(reg)
        self.assertTrue(any("not found" in p for p in problems), problems)


class StatusTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)
        self.settings = make_settings(self.root)

    def tearDown(self):
        self._tmp.cleanup()

    def test_missing_state_reported(self):
        status = collect_status(self.settings)
        self.assertFalse(status["state"]["available"])
        self.assertIn("missing", status["state"]["error"])
        text = render_status(status)
        self.assertIn("State:", text)
        self.assertIn("missing", text)
        # read-only: no state file is created
        self.assertFalse((self.root / "runtime" / "state.json").exists())

    def test_unreadable_state_reported(self):
        path = self.root / "runtime" / "state.json"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("{broken json", encoding="utf-8")
        status = collect_status(self.settings)
        self.assertFalse(status["state"]["available"])
        self.assertIn("unreadable", status["state"]["error"])

    def test_state_without_status_section_reported(self):
        write_state(self.root, {"issues": {}})
        status = collect_status(self.settings)
        self.assertFalse(status["state"]["available"])
        self.assertIn("no status section", status["state"]["error"])

    def test_running_status_with_work_and_last_cycle(self):
        now = time.time()
        payload = status_payload(
            pid=os.getpid(), version=__version__, phase="running",
            started_at=now, updated_at=now, current_work="iolite-Team/iolite#51",
            activity="coding", provider="opencode-openrouter",
            last_cycle={"finished_at": now - 10, "outcome": "ok",
                        "exhausted": False, "actions": ["a", "b"]})
        write_state(self.root, payload)
        status = collect_status(self.settings)
        self.assertTrue(status["loop"]["running"])
        self.assertEqual(status["loop"]["state"], "running")
        self.assertEqual(status["active"]["work"], "iolite-Team/iolite#51")
        self.assertEqual(status["active"]["provider"], "opencode-openrouter")
        self.assertEqual(status["active"]["agent"], "opencode")
        self.assertEqual(status["last_cycle"]["outcome"], "ok")
        self.assertIn("ok", render_status(status))

    def test_idle_status(self):
        now = time.time()
        payload = status_payload(
            phase="idle", finished_at=now, last_cycle={"outcome": "ok",
                                                       "exhausted": False,
                                                       "actions": []})
        write_state(self.root, payload)
        status = collect_status(self.settings)
        self.assertEqual(status["loop"]["state"], "idle")
        self.assertFalse(status["loop"]["running"])
        self.assertEqual(status["last_cycle"], {"outcome": "ok", "exhausted": False, "actions": []})

    def test_stale_running_status(self):
        payload = status_payload(pid=999999, phase="running")
        write_state(self.root, payload)
        status = collect_status(self.settings)
        self.assertFalse(status["loop"]["running"])
        self.assertEqual(status["loop"]["state"], "stale")

    def test_version_mismatch_note(self):
        payload = status_payload(pid=os.getpid(), phase="idle", version="0.0.1")
        write_state(self.root, payload)
        status = collect_status(self.settings)
        self.assertIsNotNone(status["version_note"])
        self.assertIn(__version__, status["version_note"])

    def test_secret_redaction(self):
        secret = "sekret-token-123"
        payload = status_payload(
            phase="idle", token=secret,
            last_cycle={"outcome": "ok", "token": secret})
        write_state(self.root, payload)
        status = collect_status(self.settings)
        text = render_status(status)
        self.assertNotIn(secret, text)
        self.assertNotIn("token", text)
        self.assertEqual(redact(f"a {secret} b", [secret]), "a *** b")

    def test_credentials_reported_by_name_only(self):
        status = collect_status(self.settings)
        self.assertIn("OPENCODE_API_KEY", status["credentials"])
        self.assertEqual(status["credentials"]["OPENCODE_API_KEY"], "missing")
        env = {"OPENCODE_API_KEY": "sekret-token-123"}
        status = collect_status(make_settings(self.root, env=env))
        self.assertEqual(status["credentials"]["OPENCODE_API_KEY"], "present")
        self.assertNotIn("sekret-token-123", render_status(status))

    def test_registry_agents_in_status(self):
        status = collect_status(make_settings(REPO))
        self.assertIn("loop", status["agents"])
        self.assertIn("opencode", status["agents"])
        self.assertEqual(sorted(status["agents"]["loop"]["actions"]),
                         ["comment_reply", "handoff", "issue_triage"])
        self.assertEqual(status["registry"]["problems"], [])


class StateStatusSourceTests(unittest.TestCase):
    def test_state_helpers_record_status(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            state = State(root / "runtime" / "state.json")
            state.cycle_started(__version__)
            self.assertEqual(state.data["status"]["phase"], "running")
            state.set_current(work="iolite-Team/iolite#51", activity="coding", provider="opencode-openrouter")
            state.finish_cycle(["a", "b"], outcome="ok")
            status = collect_status(make_settings(root))
            self.assertEqual(status["loop"]["state"], "idle")
            self.assertEqual(status["last_cycle"]["outcome"], "ok")
            self.assertIn("a", status["last_cycle"]["actions"])


class CliTests(unittest.TestCase):
    def setUp(self):
        self._tmp = tempfile.TemporaryDirectory()
        self.root = Path(self._tmp.name)

    def tearDown(self):
        self._tmp.cleanup()

    def test_version_command(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["version"], repo_root=self.root)
        self.assertEqual(rc, 0)
        self.assertEqual(buf.getvalue().strip(), __version__)

    def test_info_command_reports_version_and_no_state_write(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["info"], repo_root=self.root)
        self.assertEqual(rc, 0)
        out = buf.getvalue()
        self.assertIn(f"Agentic Loop {__version__}", out)
        self.assertIn("State:", out)
        # read-only: no state file created
        self.assertFalse((self.root / "runtime" / "state.json").exists())

    def test_info_redacts_secrets_from_env_and_state(self):
        secret = "sekret-token-123"
        root = self.root
        (root / "runtime").mkdir(exist_ok=True)
        (root / "runtime" / "state.json").write_text(json.dumps(
            {"status": {"phase": "idle",
                        "last_cycle": {"outcome": "ok", "actions": [secret]}}}))
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = cli_main(["info"], repo_root=root, env={"OPENCODE_API_KEY": secret})
        out = buf.getvalue()
        self.assertEqual(rc, 0)
        self.assertNotIn(secret, out)
        self.assertNotIn("sekret", out)

    def test_unknown_command(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
            rc = cli_main(["bogus"], repo_root=self.root)
        self.assertEqual(rc, 2)

    def test_aloop_shim_runs_version(self):
        result = subprocess.run([sys.executable, str(REPO / "aloop"), "version"],
                                capture_output=True, text=True)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.strip(), __version__)

    def test_install_sh_installs_aloop(self):
        text = (REPO / "install.sh").read_text(encoding="utf-8")
        self.assertIn('ln -sf "$REPO_DIR/aloop"', text)
        self.assertIn("AL_LOOP_BIN_DIR", text)


if __name__ == "__main__":
    unittest.main()
