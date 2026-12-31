"""Offline tests for safe self-updates / channels (issue #78)."""
import json
import tempfile
import time
import unittest
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.update import (
    CHANNELS, AvailableUpdate, UpdateError, UpdateSettings,
    apply_update, fetch_update_info, normalize_interval, verify_observed,
    save_update_settings, load_update_settings,
)
from agentic_loop.config import Settings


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

        def install_fn(u, staging, observed_digest=None, observed_commit=None):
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

        def install_fn(u, staging, observed_digest=None, observed_commit=None):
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


class TestVerificationFailure(unittest.TestCase):
    """Issue #78.2: no unverified install proceeds."""

    def _update(self, **kw):
        base = dict(channel="stable", source="release:v2", version="v2",
                    commit=None, notes=None)
        base.update(kw)
        return AvailableUpdate(**base)

    def test_mismatched_digest_aborts(self):
        u = self._update(expected_digest="sha256:aaaa")
        with self.assertRaises(UpdateError) as ctx:
            verify_observed(u, "sha256:bbbb", None)
        self.assertIn("digest mismatch", str(ctx.exception))

    def test_missing_digest_aborts(self):
        u = self._update(expected_digest="sha256:aaaa")
        with self.assertRaises(UpdateError) as ctx:
            verify_observed(u, None, None)
        self.assertIn("no artifact digest", str(ctx.exception))

    def test_commit_mismatch_aborts(self):
        u = self._update(expected_commit="aaaa1111bbbb2222")
        with self.assertRaises(UpdateError) as ctx:
            verify_observed(u, None, "cccc3333dddd4444")
        self.assertIn("commit mismatch", str(ctx.exception))

    def test_matching_digest_passes(self):
        u = self._update(expected_digest="sha256:AAAA")
        verify_observed(u, "sha256:aaaa", None)  # case-insensitive, ok

    def test_apply_update_verifies_before_install(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        repo = tmp / "install"
        repo.mkdir()
        (repo / "core.txt").write_text("old")
        backup = tmp / "backup"
        installed = {"n": 0}

        def install_fn(u, staging, od=None, oc=None):
            installed["n"] += 1
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "core.txt").write_text("new")

        u = self._update(expected_digest="sha256:aaaa")
        with self.assertRaises(UpdateError):
            apply_update(repo=repo, backup=backup, update=u,
                         install_fn=install_fn,
                         health_fn=lambda: True, restart_fn=lambda: None,
                         observed_digest="sha256:bbbb")
        self.assertEqual(installed["n"], 0)
        self.assertEqual((repo / "core.txt").read_text(), "old")

    def test_apply_update_installs_when_verified(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        repo = tmp / "install"
        repo.mkdir()
        (repo / "core.txt").write_text("old")
        (repo / "runtime").mkdir()
        (repo / "runtime" / "state.json").write_text("{}")
        backup = tmp / "backup"

        def install_fn(u, staging, od=None, oc=None):
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "core.txt").write_text("new")

        u = self._update(expected_digest="sha256:aaaa")
        apply_update(repo=repo, backup=backup, update=u,
                     install_fn=install_fn,
                     health_fn=lambda: True, restart_fn=lambda: None,
                     observed_digest="sha256:aaaa")
        self.assertEqual((repo / "core.txt").read_text(), "new")
        self.assertTrue((repo / "runtime" / "state.json").exists())


class TestDaemonTick(unittest.TestCase):
    """Issue #85 / #78.3: tick respects interval, defers on active cycle,
    applies+restarts, reports rollback/errors."""

    def _settings(self, **kw):
        base = dict(enabled=True, channel="stable",
                    check_interval_seconds=1800)
        base.update(kw)
        return UpdateSettings(**base)

    def test_defers_when_cycle_active(self):
        from agentic_loop.daemon_tick import run_update_tick
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        state = tmp / "state.json"
        state.write_text(json.dumps({"loop": {"state": "running",
                                             "updated_at": time.time()}}))
        called = {"apply": 0}
        upd = self._settings()

        def client(repo):
            return FakeGitHub(release={"tag_name": "v9.9.9"})

        def apply(**kw):
            called["apply"] += 1

        status = run_update_tick(
            settings=upd, state_path=state, installed_version="v0.1.0",
            client=client("org/repo"), repo_slug="org/repo", repo_path=tmp,
            apply=apply, health=lambda: True, restart=lambda: None)
        self.assertEqual(status, "deferred")
        self.assertEqual(called["apply"], 0)

    def test_applies_and_restarts_when_idle(self):
        from agentic_loop.daemon_tick import run_update_tick
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        state = tmp / "state.json"
        state.write_text(json.dumps({"loop": {"state": "idle",
                                             "updated_at": 0}}))
        calls = {"apply": 0, "restart": 0}
        upd = self._settings()

        def client(repo):
            return FakeGitHub(release={"tag_name": "v9.9.9", "digest": "sha256:ok"})

        def apply(**kw):
            calls["apply"] += 1

        status = run_update_tick(
            settings=upd, state_path=state, installed_version="v0.1.0",
            client=client("org/repo"), repo_slug="org/repo", repo_path=tmp,
            apply=apply, health=lambda: True,
            restart=lambda: calls.__setitem__("restart", 1))
        self.assertEqual(status, "updated")
        self.assertEqual(calls["apply"], 1)
        self.assertEqual(calls["restart"], 1)

    def test_disabled_returns_disabled(self):
        from agentic_loop.daemon_tick import run_update_tick
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        state = tmp / "state.json"
        state.write_text(json.dumps({"loop": {"state": "idle", "updated_at": 0}}))
        status = run_update_tick(
            settings=self._settings(enabled=False), state_path=state,
            installed_version=None, client=lambda r: FakeGitHub(release=None),
            repo_slug="org/repo", repo_path=tmp,
            apply=lambda **kw: None, health=lambda: True, restart=lambda: None)
        self.assertEqual(status, "disabled")

    def test_rolled_back_reported(self):
        from agentic_loop.daemon_tick import run_update_tick
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        state = tmp / "state.json"
        state.write_text(json.dumps({"loop": {"state": "idle", "updated_at": 0}}))
        upd = self._settings()

        def client(repo):
            return FakeGitHub(release={"tag_name": "v9.9.9"})

        def apply(**kw):
            raise UpdateError("verification failed: digest mismatch")

        status = run_update_tick(
            settings=upd, state_path=state, installed_version="v0.1.0",
            client=client("org/repo"), repo_slug="org/repo", repo_path=tmp,
            apply=apply, health=lambda: True, restart=lambda: None)
        self.assertEqual(status, "rolled-back")


class TestStartupHealthRollback(unittest.TestCase):
    """Issue #86 / #78.4: startup health check restores last known good."""

    def _health(self, tmp: Path):
        from agentic_loop.update import StartupHealth
        return StartupHealth(tmp / "update_state.json")

    def test_ok_when_no_pending_and_healthy(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        h = self._health(tmp)
        self.assertEqual(
            h.verify_or_rollback(installed_version="v1.0.0",
                                health=lambda: True,
                                restore=lambda v: None), "ok")
        self.assertEqual(h.last_good_version(), "v1.0.0")
        self.assertIsNone(h.pending_update())

    def test_pending_healthy_clears_pending(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        h = self._health(tmp)
        h.mark_pending({"version": "v2.0.0", "channel": "stable"})
        self.assertEqual(
            h.verify_or_rollback(installed_version="v2.0.0",
                                health=lambda: True,
                                restore=lambda v: None), "ok")
        self.assertIsNone(h.pending_update())
        self.assertEqual(h.last_good_version(), "v2.0.0")

    def test_pending_unhealthy_restores_last_good(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        h = self._health(tmp)
        h.mark_good("v1.0.0")
        h.mark_pending({"version": "v2.0.0", "channel": "stable"})
        restored = []
        outcome = h.verify_or_rollback(
            installed_version="v2.0.0",
            health=lambda: False,
            restore=lambda v: restored.append(v))
        self.assertEqual(outcome, "rolled-back")
        self.assertEqual(restored, ["v1.0.0"])
        self.assertIsNone(h.pending_update())
        self.assertEqual(h.last_good_version(), "v1.0.0")

    def test_rollback_failure_reported(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        h = self._health(tmp)
        h.mark_good("v1.0.0")
        h.mark_pending({"version": "v2.0.0"})
        outcome = h.verify_or_rollback(
            installed_version="v2.0.0",
            health=lambda: False,
            restore=lambda v: (_ for _ in ()).throw(RuntimeError("nope")))
        self.assertEqual(outcome, "rollback-failed")


class TestInterruptedUpdateJournal(unittest.TestCase):
    """Issue #87 / #78.5: interrupted updates are recoverable."""

    def _journal(self, tmp: Path):
        from agentic_loop.update import UpdateJournal
        return UpdateJournal(tmp / "update_state.json")

    def test_clean_when_no_journal(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        j = self._journal(tmp)
        self.assertEqual(j.recover(health=lambda: True, restore=lambda v: None),
                         "clean")

    def test_recovers_when_unhealthy(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        j = self._journal(tmp)
        j.begin({"version": "v2.0.0", "channel": "stable"}, previous_version="v1.0.0")
        restored = []
        outcome = j.recover(health=lambda: False,
                            restore=lambda v: restored.append(v))
        self.assertEqual(outcome, "recovered")
        self.assertEqual(restored, ["v1.0.0"])
        self.assertIsNone(j.pending())

    def test_none_needed_when_healthy_after_crash(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        j = self._journal(tmp)
        j.begin({"version": "v2.0.0", "channel": "stable"}, previous_version="v1.0.0")
        outcome = j.recover(health=lambda: True, restore=lambda v: None)
        self.assertEqual(outcome, "none-needed")
        self.assertIsNone(j.pending())

    def test_restore_failure_reported(self):
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        j = self._journal(tmp)
        j.begin({"version": "v2.0.0", "channel": "stable"}, previous_version="v1.0.0")
        outcome = j.recover(health=lambda: False,
                            restore=lambda v: (_ for _ in ()).throw(RuntimeError("x")))
        self.assertEqual(outcome, "restore-failed")
        self.assertIsNotNone(j.pending())

    def test_apply_update_writes_and_clears_journal(self):
        from agentic_loop.update import UpdateJournal, apply_update, AvailableUpdate
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        repo = tmp / "install"
        repo.mkdir()
        (repo / "core.txt").write_text("old")
        backup = tmp / "backup"
        j = UpdateJournal(tmp / "update_state.json")

        def install_fn(u, staging, od=None, oc=None):
            staging.mkdir(parents=True, exist_ok=True)
            (staging / "core.txt").write_text("new")

        u = AvailableUpdate(channel="stable", source="release:v2", version="v2",
                            commit=None, notes=None, expected_digest="sha256:ok")
        apply_update(repo=repo, backup=backup, update=u, install_fn=install_fn,
                     health_fn=lambda: True, restart_fn=lambda: None,
                     observed_digest="sha256:ok", journal=j)
        self.assertIsNone(j.pending())
        self.assertEqual((repo / "core.txt").read_text(), "new")


class TestRealInstallAndRestart(unittest.TestCase):
    """Issue #78.5/#86 wiring: real ref install via git + health/restart hooks."""

    def _repo_with_commit(self, tmp: Path, tag: str = "v9.9.9") -> Path:
        import subprocess
        src = tmp / "src"
        src.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=src, check=True)
        subprocess.run(["git", "config", "user.email", "t@t"], cwd=src, check=True)
        subprocess.run(["git", "config", "user.name", "t"], cwd=src, check=True)
        (src / "core.txt").write_text("old")
        subprocess.run(["git", "add", "-A"], cwd=src, check=True)
        subprocess.run(["git", "commit", "-qm", "old"], cwd=src, check=True)
        (src / "core.txt").write_text("new")
        subprocess.run(["git", "add", "-A"], cwd=src, check=True)
        subprocess.run(["git", "commit", "-qm", "new"], cwd=src, check=True)
        subprocess.run(["git", "tag", tag], cwd=src, check=True)
        # Local install fetches from the checkout itself (as if origin were the
        # remote); add a self-remote so git fetch works in tests.
        subprocess.run(["git", "remote", "add", "origin", str(src)], cwd=src,
                       check=False)
        # The dev channel tracks `development`; create it locally so the
        # self-remote has the branch to fetch.
        subprocess.run(["git", "branch", "-M", "development"], cwd=src,
                       check=False)
        return src

    def _install_hook(self, settings, log):
        from agentic_loop.main import _default_install
        return _default_install(settings, log)

    def test_install_ref_into_staging(self):
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src = self._repo_with_commit(tmp)
        settings = Settings(repo_root=src, env={}, home=tmp)
        install = self._install_hook(settings, lambda *a: None)
        staging = tmp / "staging"
        upd = AvailableUpdate(channel="dev", source="ref:development",
                             version="new", commit=self._head(src),
                             notes=None, expected_commit=self._head(src))
        install(upd, staging, observed_commit=upd.expected_commit)
        self.assertEqual((staging / "core.txt").read_text(), "new")

    def test_install_stable_tag(self):
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src = self._repo_with_commit(tmp, tag="v9.9.9")
        settings = Settings(repo_root=src, env={}, home=tmp)
        install = self._install_hook(settings, lambda *a: None)
        staging = tmp / "staging2"
        upd = AvailableUpdate(channel="stable", source="release:v9.9.9",
                             version="v9.9.9", commit=None, notes=None,
                             expected_commit=None)
        install(upd, staging)
        self.assertEqual((staging / "core.txt").read_text(), "new")

    def test_install_requires_verified_commit(self):
        import tempfile
        from pathlib import Path
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: __import__("shutil").rmtree(tmp, ignore_errors=True))
        src = self._repo_with_commit(tmp)
        settings = Settings(repo_root=src, env={}, home=tmp)
        install = self._install_hook(settings, lambda *a: None)
        staging = tmp / "staging3"
        upd = AvailableUpdate(channel="dev", source="ref:development",
                             version="new", commit=self._head(src),
                             notes=None, expected_commit="deadbeefdead")
        with self.assertRaises(UpdateError):
            install(upd, staging, observed_commit="cafebabe1234")

    def _head(self, repo: Path) -> str:
        import subprocess
        return subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                             capture_output=True, text=True).stdout.strip()


if __name__ == "__main__":
    unittest.main()
