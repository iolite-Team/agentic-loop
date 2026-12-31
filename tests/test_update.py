"""Offline tests for safe self-updates / channels (issue #78)."""
import json
import tempfile
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.update import (
    CHANNELS, AvailableUpdate, UpdateError, UpdateSettings,
    apply_update, fetch_update_info, normalize_interval,
    save_update_settings, load_update_settings,
)


class FakeGitHub:
    def __init__(self, release=None, commits=None):
        self._release = release
        self._commits = commits or {}

    def latest_release(self, repo):
        return self._release

    def branch_commit(self, repo, ref):
        return self._commits.get(ref)


class TestChannels(unittest.TestCase):
    def test_channel_refs(self):
        from agentic_loop.update import resolve_channel_ref
        self.assertEqual(resolve_channel_ref("nightly"), "nightly")
        self.assertEqual(resolve_channel_ref("dev"), "development")
        with self.assertRaises(UpdateError):
            resolve_channel_ref("stable")

    def test_unknown_channel_rejected_in_settings(self):
        s = UpdateSettings.from_dict({"channel": "bogus"})
        self.assertEqual(s.channel, "stable")

    def test_stable_uses_release(self):
        gh = FakeGitHub(release={"tag_name": "v1.2.0", "body": "notes",
                                "prerelease": False, "draft": False})
        s = UpdateSettings(channel="stable")
        up = fetch_update_info(gh, s, "org/repo", "v1.1.0")
        self.assertIsNotNone(up)
        self.assertEqual(up.channel, "stable")
        self.assertEqual(up.source, "release:v1.2.0")
        self.assertEqual(up.version, "v1.2.0")
        self.assertEqual(up.notes, "notes")

    def test_stable_up_to_date(self):
        gh = FakeGitHub(release={"tag_name": "v1.2.0"})
        s = UpdateSettings(channel="stable")
        self.assertIsNone(fetch_update_info(gh, s, "org/repo", "v1.2.0"))

    def test_stable_older_release_not_reported(self):
        gh = FakeGitHub(release={"tag_name": "v1.1.0"})
        s = UpdateSettings(channel="stable")
        self.assertIsNone(fetch_update_info(gh, s, "org/repo", "v1.2.0"))

    def test_nightly_tracks_branch(self):
        gh = FakeGitHub(commits={"nightly": "abc123def456789"})
        s = UpdateSettings(channel="nightly")
        up = fetch_update_info(gh, s, "org/repo", "old")
        self.assertEqual(up.channel, "nightly")
        self.assertEqual(up.source, "ref:nightly")
        self.assertEqual(up.commit, "abc123def456789")

    def test_dev_tracks_development(self):
        gh = FakeGitHub(commits={"development": "deadbeefcafe"})
        s = UpdateSettings(channel="dev")
        up = fetch_update_info(gh, s, "org/repo", None)
        self.assertEqual(up.source, "ref:development")

    def test_pinned_version_blocks_unpinned(self):
        gh = FakeGitHub(release={"tag_name": "v9.9.9"})
        s = UpdateSettings(channel="stable", pinned_version="v1.0.0")
        self.assertIsNone(fetch_update_info(gh, s, "org/repo", "v0.1.0"))

    def test_disabled_returns_none(self):
        gh = FakeGitHub(release={"tag_name": "v9.9.9"})
        s = UpdateSettings(enabled=False)
        self.assertIsNone(fetch_update_info(gh, s, "org/repo", None))

    def test_deferred_returns_none(self):
        import time
        gh = FakeGitHub(release={"tag_name": "v9.9.9"})
        s = UpdateSettings(defer_until=time.time() + 100)
        self.assertIsNone(fetch_update_info(gh, s, "org/repo", None))


class TestIntervalValidation(unittest.TestCase):
    def test_parse_minutes_hours(self):
        self.assertEqual(normalize_interval("30m"), 1800)
        self.assertEqual(normalize_interval("6h"), 21600)
        self.assertEqual(normalize_interval(900), 900)
        self.assertEqual(normalize_interval("90s"), 90)

    def test_rejects_invalid(self):
        for bad in ("0", "-5m", "abc", "", "1000h"):
            with self.assertRaises(ValueError):
                normalize_interval(bad)

    def test_rejects_too_frequent(self):
        with self.assertRaises(ValueError):
            normalize_interval("10s")


class TestSettingsPersistence(unittest.TestCase):
    def test_roundtrip(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        p = tmp / "update.json"
        s = UpdateSettings(channel="nightly", check_interval_seconds=3600,
                           enabled=False, pinned_version="v1.2.3")
        save_update_settings(p, s)
        loaded = load_update_settings(p)
        self.assertEqual(loaded.channel, "nightly")
        self.assertEqual(loaded.check_interval_seconds, 3600)
        self.assertFalse(loaded.enabled)
        self.assertEqual(loaded.pinned_version, "v1.2.3")

    def test_corrupt_returns_default(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        p = tmp / "update.json"
        p.write_text("{not json")
        self.assertEqual(load_update_settings(p).channel, "stable")


class TestApplyUpdateRollback(unittest.TestCase):
    def test_success_swaps_and_restarts(self):
        import shutil
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        repo = tmp / "install"
        repo.mkdir()
        (repo / "core.txt").write_text("old")
        (repo / "runtime").mkdir()
        (repo / "runtime" / "state.json").write_text("{}")
        backup = tmp / "backup"
        calls = {"health": 0, "restart": 0}

        def install_fn(u, staging):
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "core.txt").write_text("new")
            (staging / "newmodule.txt").write_text("newmod")

        def health_fn():
            calls["health"] += 1
            return True

        def restart_fn():
            calls["restart"] += 1

        upd = AvailableUpdate(channel="stable", source="release:v2",
                             version="v2", commit=None, notes=None)
        apply_update(repo=repo, backup=backup, update=upd,
                     install_fn=install_fn, health_fn=health_fn,
                     restart_fn=restart_fn)
        self.assertEqual((repo / "core.txt").read_text(), "new")
        self.assertEqual(calls, {"health": 1, "restart": 1})
        # runtime/ preserved (not overwritten) and new files installed
        self.assertTrue((repo / "runtime" / "state.json").exists())
        self.assertTrue((repo / "newmodule.txt").exists())

    def test_rolls_back_on_health_failure(self):
        import shutil
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        repo = tmp / "install"
        repo.mkdir()
        (repo / "core.txt").write_text("old")
        (repo / "runtime").mkdir()  # user state must survive the swap
        (repo / "runtime" / "state.json").write_text("{}")
        backup = tmp / "backup"

        def install_fn(u, staging):
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "core.txt").write_text("new")
            (staging / "newmodule.txt").write_text("newmod")

        def health_fn():
            return False

        upd = AvailableUpdate(channel="stable", source="release:v2",
                             version="v2", commit=None, notes=None)
        with self.assertRaises(UpdateError):
            apply_update(repo=repo, backup=backup, update=upd,
                         install_fn=install_fn, health_fn=health_fn,
                         restart_fn=lambda: None)
        self.assertEqual((repo / "core.txt").read_text(), "old")


if __name__ == "__main__":
    unittest.main()
