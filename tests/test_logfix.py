"""Tests for the log-fixing agent (work_type "logfix")."""
import json as _json
import subprocess
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.workflow import Workflow, _log_signature


class _R:
    def __init__(self, o="", rc=0):
        self.stdout = o
        self.stderr = ""
        self.returncode = rc


def _patch_gh(monkeypatch, gh):
    """Redirect the ad-hoc `gh issue view` / `gh api branches` calls to the fake."""
    real = subprocess.run
    def fake(args, *a, **k):
        if args[:2] == ["gh", "issue", "view"]:
            num = int(args[2])
            m = next((i for i in gh.issues if i["number"] == num), None)
            return _R(_json.dumps({"state": m["state"] if m else "OPEN"}))
        if args[:2] == ["gh", "api"] and "branches" in " ".join(args):
            return _R("[]")
        if args[:2] == ["gh", "pr", "list"]:
            return _R("[]")
        return real(args, *a, **k)
    monkeypatch.setattr(subprocess, "run", fake)


class FakeGh:
    def __init__(self):
        self.issues = []
        self._n = 0
        self.prs = []

    def org_repos(self):
        return ["agentic-loop", "iolite"]

    def list_open_issues(self, repo):
        return [i for i in self.issues if i.get("state", "OPEN") == "OPEN"]

    def create_issue(self, repo, title, body):
        self._n += 1
        it = {"number": self._n, "title": title, "body": body, "state": "OPEN"}
        self.issues.append(it)
        return it

    def list_open_prs(self, repo):
        return list(self.prs)


class FakeState:
    def __init__(self):
        self.data = {}

    def save(self):
        pass


class FakeSettings:
    org = "iolite-Team"
    home = "/tmp"
    operator = "loop-bot"
    repo_root = None


class FakeSelf(Workflow):
    """Bypass Workflow.__init__; provide the attrs the logfix methods use."""
    def __init__(self):
        self.gh = FakeGh()
        self.state = FakeState()
        self.s = FakeSettings()
        self.actions = []

    def log(self, msg, *a):
        self.actions.append(msg % a if a else msg)


def _write_log(tmp: Path, lines):
    p = tmp / "agentic-loop.log"
    p.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return p


def test_log_signature_normalizes_volatile_fields():
    a = _log_signature("2027-01-01 12:00:00 ERROR db failed 42 at /x/y/z.py")
    b = _log_signature("2027-01-02 03:04:05 ERROR db failed 99 at /q/w/e.py")
    assert a == b
    assert "<ts>" in a and "<x>" in a


def test_scan_extracts_errors_dedupes_and_filters_noise():
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        p = _write_log(tmp, [
            "2027-01-01 12:00:00 INFO starting",
            "2027-01-01 12:00:01 ERROR boom failed 1 /a/b.py",
            "2027-01-01 12:00:02 ERROR boom failed 2 /c/d.py",
            "2027-01-01 12:00:03 skip agentic-loop#118: failed recently, retry after x",
            "2027-01-01 12:00:04 recovered iolite: stashed dirty worktree",
            "2027-01-01 12:00:05 Traceback (most recent call last): something broke 7",
        ])
        fake = FakeSelf()
        errs = fake._scan_log_errors([p])
        boom = [e for e in errs if "boom failed" in e["signature"]]
        assert len(boom) == 1 and boom[0]["count"] == 2
        assert not any("stashed dirty worktree" in e["signature"] for e in errs)
        assert not any("failed recently" in e["signature"] for e in errs)
        assert any("traceback" in e["signature"] for e in errs)
        assert all(e["repo"].endswith("agentic-loop") for e in errs)


def test_ensure_issue_creates_then_dedupes(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        fake = FakeSelf()
        _patch_gh(monkeypatch, fake.gh)
        err = {"signature": "error boom failed <x> at <x>", "repo": "iolite-Team/agentic-loop",
               "count": 3, "excerpt": "ERROR boom failed", "first_seen": "2027-01-01T12:00:00Z"}
        issue1, created1 = fake._ensure_log_issue(err["repo"], err, "loop-bot", False)
        assert created1 and issue1 is not None
        before = len(fake.gh.issues)
        issue2, created2 = fake._ensure_log_issue(err["repo"], err, "loop-bot", False)
        assert created2 is False and issue2 is None
        assert len(fake.gh.issues) == before == 1
        assert err["signature"] in fake.state.data["log_errors"]


def test_ensure_issue_recreates_when_closed(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        fake = FakeSelf()
        _patch_gh(monkeypatch, fake.gh)
        err = {"signature": "error boom failed <x> at <x>", "repo": "iolite-Team/agentic-loop",
               "count": 1, "excerpt": "ERROR boom", "first_seen": "2027-01-01T00:00:00Z"}
        issue, created = fake._ensure_log_issue(err["repo"], err, "loop-bot", False)
        assert created
        fake.gh.issues[0]["state"] = "CLOSED"
        issue2, created2 = fake._ensure_log_issue(err["repo"], err, "loop-bot", False)
        assert created2 and issue2["number"] != issue["number"]


def test_issue_has_pr_or_branch(monkeypatch):
    with tempfile.TemporaryDirectory() as d:
        fake = FakeSelf()
        _patch_gh(monkeypatch, fake.gh)
        assert fake._issue_has_pr_or_branch("iolite-Team/agentic-loop", 42) is False
        fake.gh.prs = [{"number": 7, "headRefName": "agent/x/iolite-team-agentic-loop-42",
                        "title": "fix thing", "body": ""}]
        assert fake._issue_has_pr_or_branch("iolite-Team/agentic-loop", 42) is True


def test_run_logfix_cycle_dry_run_no_selffix(monkeypatch):
    import agentic_loop.workflow as wf
    monkeypatch.setattr(wf, "sync_repos", lambda *a, **k: [])
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "runtime" / "logs").mkdir(parents=True)
        _write_log(tmp / "runtime" / "logs", [
            "2027-01-01 12:00:01 ERROR boom failed 1 /a/b.py",
            "2027-01-01 12:00:02 ERROR boom failed 2 /c/d.py",
        ])
        fake = FakeSelf()
        fake.s.repo_root = str(tmp)
        res = fake._run_logfix_cycle(True)  # dry run: no self-fix, no creates
        assert res["exhausted"] is False
        assert fake.gh._n == 0  # dry run creates nothing
        assert not any("self-fixed" in a for a in res["actions"])

def test_scan_log_errors_excludes_profile_status_noise(monkeypatch):
    import agentic_loop.workflow as wf
    monkeypatch.setattr(wf, "sync_repos", lambda *a, **k: [])
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        log = tmp / "agentic-loop.log"
        log.write_text(
            "2027-01-01 12:00:00 INFO profile status publish failed (leaving status unchanged): command failed (1): gh api --method POST\n"
            "2027-01-01 12:00:01 INFO profile status not updated: command failed (1): gh api --method POST\n"
            "2027-01-01 12:00:02 ERROR real boom failed 1 /a/b.py\n",
        )
        fake = FakeSelf()
        errs = fake._scan_log_errors([str(log)])
        sigs = [e["signature"] for e in errs]
        assert not any("profile status" in s for s in sigs)
        assert any("real boom" in s for s in sigs)


def test_selffix_uses_current_user_when_operator_empty(monkeypatch):
    import agentic_loop.workflow as wf
    monkeypatch.setattr(wf, "sync_repos", lambda *a, **k: [])
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "runtime" / "logs").mkdir(parents=True)
        _write_log(tmp / "runtime" / "logs", [
            "2027-01-01 12:00:02 ERROR boom failed 1 /a/b.py",
        ])
        fake = FakeSelf()
        fake.s.repo_root = str(tmp)
        fake.s.operator = ""  # empty -> must fall back to current_user
        fake.gh.current_user = lambda: "valid-bot"
        seen = []
        monkeypatch.setattr(
            wf.Workflow, "_process_issue",
            lambda self, repo, name, issue, me, dry: (seen.append(me), ("act", "kind"))[1])
        res = fake._run_logfix_cycle(False)  # real: creates + self-fixes
        assert seen and seen[0] == "valid-bot", seen
        assert any("self-fixed" in a for a in res["actions"])


def test_selffix_refetches_full_issue_before_processing(monkeypatch):
    # Regression: GitHub.create_issue returns a minimal dict (number/url, no
    # title). The self-fix must re-fetch the full issue before _process_issue,
    # which indexes issue["title"]; otherwise it dies with KeyError('title').
    import agentic_loop.workflow as wf
    monkeypatch.setattr(wf, "sync_repos", lambda *a, **k: [])
    with tempfile.TemporaryDirectory() as d:
        tmp = Path(d)
        (tmp / "runtime" / "logs").mkdir(parents=True)
        _write_log(tmp / "runtime" / "logs", [
            "2027-01-01 12:00:02 ERROR boom failed 1 /a/b.py",
        ])
        fake = FakeSelf()
        fake.s.repo_root = str(tmp)
        real_create = fake.gh.create_issue

        def minimal_create(repo, title, body):
            it = real_create(repo, title, body)
            return {"number": it["number"], "url": f"https://example/{it['number']}"}

        fake.gh.create_issue = minimal_create
        seen = {}

        def fake_process(self, repo, name, issue, me, dry):
            # mimic _process_issue's direct title access
            seen["title"] = issue["title"]
            seen["number"] = issue["number"]
            return ("act", "kind")

        monkeypatch.setattr(wf.Workflow, "_process_issue", fake_process)
        res = fake._run_logfix_cycle(False)
        assert seen, "self-fix should have processed the created issue"
        assert seen["title"] == fake.gh.issues[0]["title"], seen
        assert seen["number"] == fake.gh.issues[0]["number"], seen
        assert any("self-fixed" in a for a in res["actions"]), res["actions"]
