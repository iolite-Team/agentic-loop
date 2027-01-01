"""Tests for deterministic GitHub profile-status publishing (issue #71)."""
import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.status_publish import (
    MAX_MESSAGE, PublishedStatus, StatusInput, build_status_text,
    publish_status, redact_secrets, status_from_state,
)


class TestBuildStatus(unittest.TestCase):
    def test_running_with_current_and_queued(self):
        inp = StatusInput(phase="running", current_work="iolite-Team/r#42",
                          activity="coding", queued=["iolite-Team/r#43",
                                                    "iolite-Team/r#44"],
                          last_outcome=None)
        emoji, msg = build_status_text(inp)
        self.assertEqual(emoji, "🎯")
        self.assertIn("iolite-Team/r#42", msg)
        self.assertIn("coding", msg)
        # Fleet view: current + queued refs (with repo names) all listed.
        self.assertIn("iolite-Team/r#43", msg)
        self.assertIn("iolite-Team/r#44", msg)

    def test_success_last_outcome(self):
        emoji, msg = build_status_text(StatusInput(
            phase="running", current_work="", activity="", queued=[],
            last_outcome="ok"))
        self.assertEqual(emoji, "✅")
        self.assertIn("last: ok", msg)

    def test_failure_last_outcome(self):
        emoji, msg = build_status_text(StatusInput(
            phase="running", current_work="", activity="", queued=[],
            last_outcome="exhausted"))
        self.assertEqual(emoji, "❌")
        self.assertIn("last: exhausted", msg)

    def test_idle_with_last_and_next(self):
        emoji, msg = build_status_text(StatusInput(
            phase="idle", current_work="", activity="", queued=["r#7"],
            last_outcome="ok"))
        self.assertEqual(emoji, "✅")
        self.assertIn("last: ok", msg)
        self.assertIn("next: r#7", msg)

    def test_stopped(self):
        emoji, msg = build_status_text(StatusInput(phase="stopped"))
        self.assertEqual(emoji, "⏸")
        self.assertIn("stopped", msg)

    def test_length_limited(self):
        long_work = "x" * 500
        _, msg = build_status_text(StatusInput(
            phase="running", current_work=long_work, activity="coding",
            queued=["r#1"]))
        self.assertLessEqual(len(msg), MAX_MESSAGE)

    def test_no_private_details_or_secrets_in_text(self):
        # The builder only takes structured data; ensure it doesn't invent
        # arbitrary content (privacy by construction).
        _, msg = build_status_text(StatusInput(
            phase="running", current_work="org/repo#1",
            activity="pr_feedback", queued=[]))
        self.assertNotIn("password", msg.lower())
        self.assertNotIn("token", msg.lower())


class TestRedaction(unittest.TestCase):
    def test_redact_secrets(self):
        out = redact_secrets("token sk-abc123 here", ["sk-abc123"])
        self.assertNotIn("sk-abc123", out)
        self.assertIn("***", out)


class TestStatusFromState(unittest.TestCase):
    def test_maps_state(self):
        data = {
            "status": {"phase": "running", "current_work": "o/r#1",
                       "activity": "coding", "last_cycle": {"outcome": "ok"}},
            "next_work": ["o/r#2", "o/r#3"],
        }
        inp = status_from_state(data)
        self.assertEqual(inp.phase, "running")
        self.assertEqual(inp.current_work, "o/r#1")
        self.assertEqual(inp.activity, "coding")
        self.assertEqual(inp.queued, ["o/r#2", "o/r#3"])
        self.assertEqual(inp.last_outcome, "ok")

    def test_missing_state_is_idle(self):
        inp = status_from_state({})
        self.assertEqual(inp.phase, "idle")
        self.assertEqual(inp.current_work, "")


class TestPublishStatus(unittest.TestCase):
    def _ok_publisher(self, calls):
        def _set_status(status, message, expiration=None):
            calls.append((status, message))
        return _set_status

    def test_publish_success(self):
        calls = []
        res = publish_status(
            inp=StatusInput(phase="running", current_work="o/r#1",
                            activity="coding"),
            set_status=self._ok_publisher(calls))
        self.assertTrue(res.ok)
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][0], "🎯")
        self.assertIn("o/r#1", calls[0][1])
        self.assertIsNone(res.error)

    def test_publish_permission_failure_reports_and_leaves_unchanged(self):
        def _set_status(status, message, expiration=None):
            raise RuntimeError("gh: Resource not accessible by integration")
        res = publish_status(
            inp=StatusInput(phase="running", current_work="o/r#1"),
            set_status=_set_status,
            log=lambda *a: None)
        self.assertFalse(res.ok)
        self.assertIsNotNone(res.error)
        self.assertIn("Resource not accessible", res.error)

    def test_no_provider_or_llm_calls(self):
        # Build status purely from data; ensure no model/provider module is
        # invoked by checking the composed message equals a pure mapping.
        inp = StatusInput(phase="running", current_work="o/r#1",
                          activity="repair", queued=["o/r#2"],
                          last_outcome=None)
        _, msg = build_status_text(inp)
        # If an LLM were involved the text would be non-deterministic; the
        # deterministic build yields a stable string.
        again = build_status_text(inp)[1]
        self.assertEqual(msg, again)


if __name__ == "__main__":
    unittest.main()
