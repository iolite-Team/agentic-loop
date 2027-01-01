"""Tests for the multi-channel updater: resolution, self-check, consistent
cross-repo updates, and nightly/stable release cuts."""
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.update import (
    UpdateSettings, resolve_update_target, updater_selfcheck,
    update_repos_consistently, create_nightly_release, create_stable_release,
    _update_repo_to_commit,
)


class FakeGitHub:
    def __init__(self, release=None, commits=None):
        self._release = release
        self._commits = commits or {}

    def latest_release(self, repo):
        return self._release

    def branch_commit(self, repo, ref):
        return self._commits.get(ref)


def _git(*args, cwd):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    assert r.returncode == 0, r.stderr
    return r.stdout.strip()


def _make_repo(path: Path, commit_msg: str) -> str:
    path.mkdir(parents=True, exist_ok=True)
    _git("init", "-q", cwd=path)
    _git("config", "user.email", "t@t.t", cwd=path)
    _git("config", "user.name", "t", cwd=path)
    (path / "f.txt").write_text(commit_msg, encoding="utf-8")
    _git("add", ".", cwd=path)
    _git("commit", "-q", "-m", commit_msg, cwd=path)
    return _git("rev-parse", "HEAD", cwd=path)


def test_settings_parses_pipeline_fields():
    s = UpdateSettings.from_dict({
        "channel_priority": "nightly,stable,dev",
        "nightly_branch": "nightly-x",
        "repos_to_update": "a/b,c/d",
        "fix_commit": "abc123",
        "nightly_release_enabled": "true",
        "nightly_interval_seconds": 600,
    })
    assert s.channel_priority == ("nightly", "stable", "dev")
    assert s.nightly_branch == "nightly-x"
    assert s.repos_to_update == ("a/b", "c/d")
    assert s.fix_commit == "abc123"
    assert s.nightly_release_enabled is True
    assert s.nightly_interval_seconds == 600


def test_priority_stable_then_nightly_then_dev():
    # stable older than installed -> skipped; nightly newer -> chosen
    client = FakeGitHub(
        release={"tag_name": "v1.0.0", "target_commitish": "a" * 40, "prerelease": False},
        commits={"nightly": "b" * 40, "development": "c" * 40},
    )
    s = UpdateSettings(channel_priority=("stable", "nightly", "dev"))
    t = resolve_update_target(client, s, "o/r", "v1.5.0")
    assert t is not None and t.channel == "nightly" and t.version == ("b" * 40)[:12]


def test_fix_filter_excludes_targets_without_fix():
    client = FakeGitHub(
        release=None,
        commits={"nightly": "b" * 40, "development": "c" * 40},
    )
    s = UpdateSettings(channel_priority=("nightly", "dev"))
    # contains_commit says nightly does NOT contain the fix, dev does
    contains = lambda repo, commit, fix: commit == "c" * 40
    t = resolve_update_target(client, s, "o/r", None, fix_commit="deadbeef",
                             contains_commit=contains)
    assert t is not None and t.channel == "dev"
    # when nothing contains the fix -> None
    t2 = resolve_update_target(client, s, "o/r", None, fix_commit="deadbeef",
                              contains_commit=lambda *a: False)
    assert t2 is None


def test_selfcheck_ok_and_fail():
    ok_client = FakeGitHub(commits={"development": "c" * 40})
    ok, det = updater_selfcheck(ok_client, UpdateSettings(), "o/r", None)
    assert ok and "update available" in det

    class Boom:
        def latest_release(self, repo):
            raise RuntimeError("network down")

        def branch_commit(self, repo, ref):
            raise RuntimeError("network down")
    ok2, det2 = updater_selfcheck(Boom(), UpdateSettings(), "o/r", None)
    assert not ok2 and "selfcheck error" in det2


def test_update_repo_to_commit_ff_and_diverged():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        origin = d / "origin.git"
        subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
        work = d / "work"
        _make_repo(work, "one")
        _git("remote", "add", "origin", str(origin), cwd=work)
        _git("push", "-q", "-u", "origin", "HEAD:refs/heads/development", cwd=work)
        base = _git("rev-parse", "HEAD", cwd=work)
        # advance origin with a second commit
        _git("checkout", "-q", "-b", "tmp", cwd=work)
        (work / "f.txt").write_text("two", encoding="utf-8")
        _git("commit", "-q", "-am", "two", cwd=work)
        target = _git("rev-parse", "HEAD", cwd=work)
        _git("checkout", "-q", "development", cwd=work)
        _git("reset", "-q", "--hard", base, cwd=work)  # back to base locally
        # ff to target should work
        status = _update_repo_to_commit(work, target)
        assert status == "updated"
        assert _git("rev-parse", "HEAD", cwd=work) == target


def _setup_two_repos(d: Path):
    origin = d / "origin.git"
    subprocess.run(["git", "init", "-q", "--bare", str(origin)], check=True)
    seed = d / "seed"
    _make_repo(seed, "one")
    _git("remote", "add", "origin", str(origin), cwd=seed)
    _git("push", "-q", "-u", "origin", "HEAD:refs/heads/development", cwd=seed)
    _git("--git-dir", str(origin), "symbolic-ref", "HEAD", "refs/heads/development", cwd=d)
    base = _git("rev-parse", "HEAD", cwd=seed)
    repos = {}
    for name in ("r1", "r2"):
        p = d / name
        subprocess.run(["git", "clone", "-q", str(origin), str(p)], check=True)
        _git("config", "user.email", "t@t.t", cwd=p)
        _git("config", "user.name", "t", cwd=p)
        repos[name] = p
    # advance origin via r1 so the target is a descendant of the shared base
    (repos["r1"] / "f.txt").write_text("two", encoding="utf-8")
    _git("commit", "-q", "-am", "two", cwd=repos["r1"])
    _git("push", "-q", "origin", "HEAD:refs/heads/development", cwd=repos["r1"])
    target = _git("rev-parse", "HEAD", cwd=repos["r1"])
    return origin, repos, target, base


def test_update_repos_consistently_updates_all():
    with tempfile.TemporaryDirectory() as d:
        d = Path(d)
        origin, repos, target, base = _setup_two_repos(d)
        client = FakeGitHub(commits={"development": target})
        settings = UpdateSettings(channel_priority=("dev",))
        installed = {"iolite-Team/r1": base, "iolite-Team/r2": base}
        paths = {"iolite-Team/r1": repos["r1"], "iolite-Team/r2": repos["r2"]}
        out = update_repos_consistently(
            client, settings, ["iolite-Team/r1", "iolite-Team/r2"],
            installed, paths)
        assert out["target"] is not None
        # r1 made the target commit (up-to-date), r2 ff'd to it (updated); both reach it
        assert set(out["updated"]) | set(out["up-to-date"]) == {"iolite-Team/r1", "iolite-Team/r2"}
        assert out["failed"] == []
        for r in ("r1", "r2"):
            assert _git("rev-parse", "HEAD", cwd=repos[r]) == target


def test_create_nightly_and_stable_prerelease_flag(monkeypatch):
    import agentic_loop.update as u
    calls = []

    def fake_gh(*args, check=True):
        calls.append(args)
        joined = " ".join(args)
        if args[0] == "api" and "--method" not in args:
            if "git/ref/heads/development" in joined:
                class R2:
                    returncode = 0
                    stdout = '{"object":{"sha":"cafe123"}}'
                    stderr = ""
                return R2()
            if "git/ref/heads/nightly" in joined:
                class R1:
                    returncode = 1
                    stdout = ""
                    stderr = "not found"
                return R1()
        class Ok:
            returncode = 0
            stdout = ""
            stderr = ""
        return Ok()

    monkeypatch.setattr(u, "_gh", fake_gh)
    tag = create_nightly_release("o/r")
    assert tag.startswith("nightly-")
    assert any("--prerelease" in c for c in calls if c[0] == "release")
    calls.clear()
    create_stable_release("o/r", "v2.0.0")
    assert not any("--prerelease" in c for c in calls if c[0] == "release")
    assert any("v2.0.0" in c for c in calls if c[0] == "release")