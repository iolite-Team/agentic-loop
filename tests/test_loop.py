"""Offline tests for the agentic loop. No network, no API keys spent.

Run: python3 -m unittest discover -s tests -v
"""
import json
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.config import Settings, parse_activities_text, parse_env_text
from agentic_loop.prompts import parse_issue_draft
from agentic_loop.providers import (
    AgentResult, Provider, build_providers, classify_failure, extract_reply_text,
    providers_for_activity, resolve_crowllm_model, run_provider, scrub,
)
from agentic_loop.state import State
import agentic_loop.github as gh_mod
from agentic_loop.defer import (
    extract_agent_defer, parse_defer_command, parse_defer_duration, resolve_defer_until,
)
from agentic_loop.github import GhError, GitHub
from agentic_loop.messages import parse_messages_text, render_message
from agentic_loop.targeting import (
    TargetError, build_selection, parse_issue_arg, parse_repo_arg,
)
from agentic_loop.workflow import (
    Workflow, author_replied_since, branch_name, classify_feedback, detect_type,
    discover_test_command, is_stale_assignment, item_covered, next_milestone_title,
    parse_closes_refs, parse_roadmap_items, pick_milestone, priority_rank, score_issue,
)
import agentic_loop.workflow as workflow_mod


# ---------------------------------------------------------------------------
# Fakes
# ---------------------------------------------------------------------------

class FakeGitHub:
    def __init__(self, org="iolite-Team"):
        self.org = org
        self.repos = ["testrepo"]
        self.issues: dict[str, list[dict]] = {}
        self.milestones: dict[str, list[dict]] = {}
        self.prs: dict[str, list[dict]] = {}
        self.merged: dict[str, list[dict]] = {}
        self.reviews: dict[tuple, list[dict]] = {}
        self.comments: dict[tuple, list[dict]] = {}
        self.issue_comments_map: dict[tuple, list[dict]] = {}
        self.calls: list[tuple] = []
        self.next_pr = 100
        self.next_issue = 10

    def current_user(self):
        return "loop-bot"

    def org_repos(self):
        return list(self.repos)

    def repo_default_branch(self, repo):
        return "development"

    def latest_tag(self, repo):
        return ""

    def clone_repo(self, name, dest):
        dest.mkdir(parents=True, exist_ok=True)

    def list_open_issues(self, repo):
        return [dict(i) for i in self.issues.get(repo, [])]

    def list_open_milestones(self, repo):
        return list(self.milestones.get(repo, []))

    def create_milestone(self, repo, title, due_on):
        m = {"number": 77, "title": title, "due_on": due_on}
        self.milestones.setdefault(repo, []).append(m)
        self.calls.append(("create_milestone", repo, title))
        return m

    def set_issue_milestone(self, repo, number, milestone_number):
        self.calls.append(("set_milestone", repo, number, milestone_number))

    def assign_issue(self, repo, number, user):
        self.calls.append(("assign", repo, number, user))
        for i in self.issues.get(repo, []):
            if i["number"] == number:
                i["assignees"] = [user]

    def unassign_issue(self, repo, number):
        self.calls.append(("unassign", repo, number))
        for i in self.issues.get(repo, []):
            if i["number"] == number:
                i["assignees"] = []

    def ensure_label(self, repo, name, color="5319e7", description="Agentic loop"):
        self.calls.append(("ensure_label", repo, name))

    def _issue(self, repo, number):
        return next(i for i in self.issues[repo] if i["number"] == number)

    def add_labels(self, repo, number, labels):
        self.calls.append(("add_labels", repo, number, tuple(labels)))
        cur = self._issue(repo, number)["labels"]
        for l in labels:
            if l not in cur:
                cur.append(l)

    def remove_label(self, repo, number, label):
        self.calls.append(("remove_label", repo, number, label))
        cur = self._issue(repo, number)["labels"]
        if label in cur:
            cur.remove(label)

    def comment_issue(self, repo, number, body):
        self.calls.append(("comment_issue", repo, number, body))

    def comment_pr(self, repo, number, body):
        self.calls.append(("comment_pr", repo, number, body))
        self.comments.setdefault((repo, number), []).append(
            {"id": f"loop-{len(self.comments.get((repo, number), []))}", "author": "loop-bot", "body": body})

    def list_open_prs(self, repo):
        return list(self.prs.get(repo, []))

    def list_merged_prs(self, repo, per_page=50):
        return list(self.merged.get(repo, []))

    def issue_comments(self, repo, number):
        return list(self.issue_comments_map.get((repo, number), []))

    def close_issue(self, repo, number):
        self.calls.append(("close_issue", repo, number))

    def mark_pr_ready(self, repo, number):
        self.calls.append(("mark_pr_ready", repo, number))

    def create_issue(self, repo, title, body):
        self.next_issue += 1
        self.calls.append(("create_issue", repo, title, body))
        self.issues.setdefault(repo, []).append(
            make_issue(number=self.next_issue, title=title, body=body, labels=[]))
        return {"number": self.next_issue, "url": f"https://example.test/{repo}/issues/{self.next_issue}"}

    def pr_reviews(self, repo, number):
        return list(self.reviews.get((repo, number), []))

    def pr_comments(self, repo, number):
        return [c for c in self.comments.get((repo, number), []) if c["author"] != "loop-bot"]

    def create_pr(self, repo, title, body, head, base, draft=False, cwd=None, reviewers=None):
        self.next_pr += 1
        self.calls.append(("create_pr", repo, title, head, base, draft, tuple(reviewers or [])))
        return {"number": self.next_pr, "url": f"https://example.test/{repo}/pull/{self.next_pr}"}

    def request_reviewers(self, repo, number, teams):
        self.calls.append(("request_reviewers", repo, number, tuple(teams)))

    def merge_pr(self, repo, number, cwd=None, admin=False):
        self.calls.append(("merge_pr", repo, number, admin))

    def calls_of(self, kind):
        return [c for c in self.calls if c[0] == kind]


def make_issue(number=42, title="Add counter widget", body=None, labels=None, author="alice",
               assignees=None, updated_at="2026-01-01T00:00:00Z", created_at="2026-01-01T00:00:00Z"):
    body = body if body is not None else (
        "The counter widget should live in the ui module and persist its value.\n\n"
        "Acceptance criteria:\n- [ ] widget renders current count\n- [ ] button increments\n\n"
        "Context: see `src/ui.py` and related issue #7 for patterns."
    )
    return {"number": number, "title": title, "body": body, "author": author,
            "labels": labels or [], "assignees": assignees or [], "milestone": None,
            "created_at": created_at, "updated_at": updated_at, "html_url": ""}


def fake_agent(prompt, cwd):
    cwd = Path(cwd)
    if "tests FAIL" in prompt:  # repair run
        (cwd / "feature.txt").write_text("fixed\n")
    elif "left feedback that must be addressed" in prompt:  # PR feedback run
        (cwd / "feedback_fix.txt").write_text("addressed\n")
    else:  # initial coding run: write broken code + a real test expecting fixed
        (cwd / "feature.txt").write_text("broken\n")
        tests = cwd / "tests"
        tests.mkdir(exist_ok=True)
        (tests / "test_feature.py").write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class T(unittest.TestCase):\n"
            "    def test_feature(self):\n"
            "        self.assertEqual(Path('feature.txt').read_text(), 'fixed\\n')\n")
    return SimpleNamespace(ok=True, provider_name="fake-opencode", classification=None,
                           returncode=0, output_tail="fake agent ran")


def git(cwd, *args):
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def make_temp_repo(home: Path) -> Path:
    repo = home / "testrepo"
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "development")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.test")
    (repo / "README.md").write_text("seed\n")
    (repo / "Makefile").write_text("test:\n\tpython3 -m unittest discover -s tests -v\n")
    tests = repo / "tests"
    tests.mkdir()
    (tests / "test_seed.py").write_text("import unittest\nclass S(unittest.TestCase):\n    def test_ok(self):\n        self.assertTrue(True)\n")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "seed")
    return repo


# ---------------------------------------------------------------------------
# Unit tests
# ---------------------------------------------------------------------------

class TestConfigAndProviders(unittest.TestCase):
    def test_parse_env_text(self):
        env = parse_env_text('# c\nexport A=1\nB="two"\nC=\nA=last\nbadline\n')
        self.assertEqual(env, {"A": "last", "B": "two", "C": ""})

    def test_build_providers_filters_and_orders(self):
        env = {"OPENROUTER_API_KEY": "sk-or-x", "GROQ_API_KEY": "gsk-x",
               "GEMINI_API_KEY": "gem-x", "OPENCODE_API_KEY": "oc-x",
               "buildNvidia": "nvapi-x", "crowllm": "sk-crow-x"}
        settings = Settings(repo_root=Path("/tmp"), env=env)
        providers = build_providers(
            settings, env,
            which=lambda c: f"/fake/{c}",
            prober=lambda cli, path: "--standalone --auto",
            crowllm_fetcher=lambda base: [{"id": "some-model"}],
        )
        names = [p.name for p in providers]
        self.assertIn("opencode-nvidia", names)
        self.assertIn("opencode-google", names)
        # working providers first, dead-key providers last
        self.assertLess(names.index("opencode-nvidia"), names.index("opencode-google"))
        self.assertLess(names.index("opencode-google"), names.index("opencode-groq"))
        self.assertLess(names.index("opencode-groq"), names.index("opencode-openrouter"))
        by_name = {p.name: p for p in providers}
        self.assertEqual(by_name["opencode-nvidia"].inject_values["NVIDIA_API_KEY"], "nvapi-x")
        self.assertEqual(by_name["opencode-crowllm"].model, "crowllm/some-model")
        self.assertIsNotNone(by_name["opencode-groq"].custom)
        self.assertEqual(by_name["opencode-groq"].model, "gq/gpt-oss-120b")
        self.assertEqual(by_name["opencode-groq"].custom["models"]["gpt-oss-120b"]["id"],
                         "openai/gpt-oss-120b")
        self.assertTrue(by_name["opencode-openrouter"].supports_standalone)
        cmd = by_name["opencode-openrouter"].command("hi")
        self.assertIn("--standalone", cmd)
        self.assertIn("--auto", cmd)

    def test_resolve_crowllm_prefers_free(self):
        ids = ["claude-sonnet-4-6", "nemotron-3.5-super-vl-120b-a12b:free",
               "deepseek-v4-flash-0731:free"]
        self.assertEqual(
            resolve_crowllm_model("https://x/v1", fetcher=lambda b: ids),
            "nemotron-3.5-super-vl-120b-a12b:free")
        # no free shelf -> paid hints
        self.assertEqual(
            resolve_crowllm_model("https://x/v1",
                                  fetcher=lambda b: ["gpt-5", "claude-sonnet-4-6"]),
            "claude-sonnet-4-6")

    def test_kilo_gateway_needs_no_env_key(self):
        settings = Settings(repo_root=Path("/tmp"), env={})
        providers = build_providers(
            settings, {},
            which=lambda c: "/fake/kilo" if c == "kilo" else None,
            prober=lambda cli, path: "")
        self.assertEqual([p.name for p in providers], ["kilo-gateway"])
        self.assertEqual(providers[0].model, "kilo/~recursive/flint-latest:free")

    def test_build_providers_crowllm_free_model(self):
        env = {"crowllm": "sk-crow-x"}
        settings = Settings(repo_root=Path("/tmp"), env=env)
        providers = build_providers(
            settings, env,
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "--standalone",
            crowllm_fetcher=lambda b: [{"id": "claude-sonnet-4-6"},
                                        {"id": "nemotron-3.5-super-vl-120b-a12b:free"}])
        by_name = {p.name: p for p in providers}
        self.assertEqual(by_name["opencode-crowllm"].model,
                         "crowllm/nemotron-3.5-super-vl-120b-a12b:free")

    def test_build_providers_skips_missing_keys_and_clis(self):
        env = {"GROQ_API_KEY": "gsk-x"}
        settings = Settings(repo_root=Path("/tmp"), env=env)
        providers = build_providers(
            settings, env,
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "")
        self.assertEqual([p.name for p in providers], ["opencode-groq"])

    def test_classify_and_scrub(self):
        self.assertEqual(classify_failure("Error 429: rate limit exceeded"), "exhausted")
        self.assertEqual(classify_failure("insufficient credit balance"), "exhausted")
        self.assertEqual(classify_failure("Key limit exceeded (total limit). $0.00 of $0.00 used"),
                         "exhausted")
        self.assertEqual(classify_failure("Request too large ... tokens per minute (TPM): Limit 8000"),
                         "exhausted")
        self.assertEqual(classify_failure("Free usage limit reached"), "exhausted")
        self.assertEqual(classify_failure(
            'Error: Payment Required: {"message":"Add credits to continue, or switch to a free model",'
            '"balance":0},"error_type":"usage_limit_exceeded"'), "exhausted")
        self.assertEqual(classify_failure("401 Unauthorized: invalid api key"), "dead")
        self.assertEqual(classify_failure("Error: This API key is not valid."), "dead")
        self.assertEqual(classify_failure("Model unavailable: openrouter/auto"), "dead")
        self.assertEqual(classify_failure("You need to sign in to use this model"), "dead")
        self.assertIsNone(classify_failure("all tests passed"))
        self.assertEqual(scrub("key is sekret123 ok", ["sekret123"]), "key is *** ok")

    def test_write_custom_provider_config(self):
        from agentic_loop.providers import _write_custom_provider_config
        p = Provider(name="opencode-groq", cli="opencode", cli_path="/fake/opencode",
                     model="gq/gpt-oss-120b",
                     custom={"config_file": "opencode.json", "provider_key": "gq",
                             "npm": "@ai-sdk/openai-compatible", "name": "Groq",
                             "base_url": "https://api.groq.com/openai/v1",
                             "api_key_env": "GROQ_API_KEY",
                             "models": {"gpt-oss-120b": {"id": "openai/gpt-oss-120b"}}})
        with tempfile.TemporaryDirectory() as td:
            cwd = Path(td)
            cleanup = _write_custom_provider_config(cwd, p)
            cfg = json.loads((cwd / "opencode.json").read_text())
            self.assertIn("gq", cfg["provider"])
            self.assertEqual(cfg["provider"]["gq"]["options"]["apiKey"], "{env:GROQ_API_KEY}")
            self.assertEqual(cfg["provider"]["gq"]["models"]["gpt-oss-120b"]["id"],
                             "openai/gpt-oss-120b")
            # existing config is never overwritten; its cleanup is a no-op
            (cwd / "opencode.json").write_text("{}")
            cleanup2 = _write_custom_provider_config(cwd, p)
            self.assertEqual((cwd / "opencode.json").read_text(), "{}")
            cleanup2()
            self.assertEqual((cwd / "opencode.json").read_text(), "{}")
            cleanup()  # first cleanup removes the config file
            self.assertFalse((cwd / "opencode.json").exists())
        # no custom -> no file written
        p2 = Provider(name="x", cli="opencode", cli_path="/fake/opencode", model="m/x")
        with tempfile.TemporaryDirectory() as td:
            _write_custom_provider_config(Path(td), p2)
            self.assertFalse((Path(td) / "opencode.json").exists())

    def test_run_provider_exhaustion(self):
        p = Provider(name="opencode-x", cli="opencode", cli_path="/fake/opencode",
                     model="m/x", inject_values={"K": "sekret123"})
        res = run_provider(p, "hi", Path("/tmp"), {}, 60,
                           runner=lambda cmd, cwd, env, t: (1, "429 quota exceeded sekret123", ""))
        self.assertFalse(res.ok)
        self.assertEqual(res.classification, "exhausted")
        self.assertNotIn("sekret123", res.output_tail)


class TestPureHelpers(unittest.TestCase):
    def test_score_issue(self):
        good = make_issue()
        score, missing = score_issue(good)
        self.assertGreaterEqual(score, 4, missing)
        bad = make_issue(title="fix", body="fix it")
        score, missing = score_issue(bad)
        self.assertLess(score, 4)
        self.assertTrue(missing)

    def test_branch_and_type(self):
        self.assertEqual(detect_type(make_issue(labels=["bug"])), "fix")
        self.assertEqual(detect_type(make_issue(title="docs: update readme")), "docs")
        self.assertTrue(branch_name(make_issue()).startswith("feat/42-add-counter-widget"))

    def test_milestone_helpers(self):
        self.assertEqual(next_milestone_title(""), "v0.1.0")
        self.assertEqual(next_milestone_title("v1.2.3"), "v1.2.4")
        ms = [{"number": 3, "title": "b", "due_on": "2026-05-01T00:00:00Z"},
              {"number": 2, "title": "a", "due_on": "2026-01-01T00:00:00Z"}]
        self.assertEqual(pick_milestone(ms)["title"], "a")
        self.assertIsNone(pick_milestone([]))

    def test_discover_test_command(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            self.assertIsNone(discover_test_command(p))
            (p / "Makefile").write_text("test:\n\ttrue\n")
            self.assertEqual(discover_test_command(p), ["make", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package.json").write_text(json.dumps({"scripts": {"test": "vitest"}}))
            self.assertEqual(discover_test_command(p), ["npm", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "tests").mkdir()
            self.assertIn("unittest", " ".join(discover_test_command(p)))


class TestProviderRotation(unittest.TestCase):
    def _provider(self, name):
        return Provider(name=name, cli="opencode", cli_path="/fake/opencode", model="m/x")

    def test_rotation_marks_exhausted_and_succeeds_on_next(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "org"
            home.mkdir()
            settings = Settings(repo_root=Path(td), env={}, home=home, operator="loop-bot",
                                activity_routes={"coding": [("p1", ""), ("p2", "")]})
            state = State(Path(td) / "state.json")
            wf = Workflow(settings, FakeGitHub(), [self._provider("p1"), self._provider("p2")],
                          state, log=lambda *a: None)

            def fake_run(provider, prompt, cwd, env, timeout):
                if provider.name == "p1":
                    return AgentResult(False, "p1", 1, "exhausted", "429 rate limit")
                return AgentResult(True, "p2", 0, None, "done")

            with mock.patch.object(workflow_mod, "run_provider", side_effect=fake_run):
                res = wf._run_agent("prompt", home)
            self.assertEqual(res.provider_name, "p2")
            self.assertFalse(state.provider_available("p1"))

    def test_all_exhausted_raises(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "org"
            home.mkdir()
            settings = Settings(repo_root=Path(td), env={}, home=home, operator="loop-bot",
                                activity_routes={"coding": [("p1", "")]})
            wf = Workflow(settings, FakeGitHub(), [self._provider("p1")],
                          State(Path(td) / "state.json"), log=lambda *a: None)

            def fake_run(provider, prompt, cwd, env, timeout):
                return AgentResult(False, "p1", 1, "exhausted", "quota")

            with mock.patch.object(workflow_mod, "run_provider", side_effect=fake_run):
                with self.assertRaises(workflow_mod.AllProvidersExhausted):
                    wf._run_agent("prompt", home)


# ---------------------------------------------------------------------------
# Workflow integration tests (temp git repo, fake GitHub + agent)
# ---------------------------------------------------------------------------

class TestWorkflow(unittest.TestCase):
    def _setup(self, merge_mode="approved"):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [make_issue()]
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", merge_mode=merge_mode)
        state = State(Path(tmp) / "state.json")
        wf = Workflow(settings, gh, [], state, agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed: list[str] = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_insufficient_issue_pings_author_and_skips_agent(self):
        wf, gh, _repo, _s = self._setup()
        gh.issues["iolite-Team/testrepo"] = [make_issue(title="fix", body="fix it")]
        called = []
        wf.agent_runner = lambda prompt, cwd: called.append(prompt)
        result = wf.run_cycle()
        # Agent may only be invoked for cheap TEXT drafting (triage ping),
        # never for coding this issue.
        self.assertTrue(called, "triage draft should be attempted")
        self.assertTrue(all("TEXT ONLY" in p for p in called), called)
        self.assertFalse(any("TASK — implement" in p for p in called))
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertEqual(comments[0], "On it!")  # static on-it comment right after assigning
        self.assertTrue(any("@alice" in c and "needs-info" in c or "Missing" in c for c in comments), comments)
        labels = [c for c in gh.calls_of("add_labels")]
        self.assertTrue(any("agent:needs-info" in str(c) for c in labels))
        self.assertTrue(result["actions"])

    def test_coding_happy_path_repairs_then_opens_pr(self):
        wf, gh, repo_path, _s = self._setup()
        result = wf.run_cycle()
        # assign first, static "On it!" immediately after, milestone later
        kinds = [c[0] for c in gh.calls]
        self.assertLess(kinds.index("assign"), kinds.index("comment_issue"))
        first_comment = gh.calls_of("comment_issue")[0][3]
        self.assertEqual(first_comment, "On it!")
        self.assertLess(kinds.index("comment_issue"), kinds.index("set_milestone"))
        pr_calls = gh.calls_of("create_pr")
        self.assertEqual(len(pr_calls), 1, gh.calls)
        _kind, _repo, title, head, base, draft, _reviewers = pr_calls[0]
        self.assertFalse(draft)  # tests passed after repair -> ready PR
        self.assertIn("(#42)", title)
        self.assertEqual(base, "development")
        self.assertTrue(head.startswith("feat/42-"))
        # agent really wrote broken code, test failed, repair fixed it, all committed on branch
        log = subprocess.run(["git", "log", "--oneline", head], cwd=repo_path,
                             capture_output=True, text=True).stdout
        self.assertIn("(#42)", log)
        content = subprocess.run(["git", "show", f"{head}:feature.txt"], cwd=repo_path,
                                 capture_output=True, text=True).stdout
        self.assertEqual(content, "fixed\n")
        self.assertEqual(gh.calls_of("merge_pr"), [])  # approved mode: no self-merge
        self.assertTrue(any("PR opened" in c[3] for c in gh.calls_of("comment_issue")))
        self.assertFalse(result["exhausted"])

    def test_admin_bypass_merges_after_green_tests(self):
        wf, gh, _repo, _s = self._setup(merge_mode="admin-bypass")
        wf.run_cycle()
        self.assertEqual(len(gh.calls_of("merge_pr")), 1)

    def test_approved_pr_merges(self):
        wf, gh, repo_path, _s = self._setup()
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        (repo_path / "feature.txt").write_text("fixed\n")
        (repo_path / "tests" / "test_feature.py").write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class T(unittest.TestCase):\n"
            "    def test_feature(self):\n"
            "        self.assertEqual(Path('feature.txt').read_text(), 'fixed\\n')\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat: work")
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 101, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "", "issue_number": 101,
        }]
        gh.reviews[("iolite-Team/testrepo", 101)] = [
            {"id": "r1", "author": "maintainer", "state": "APPROVED", "body": "lgtm"}]
        gh.issues["iolite-Team/testrepo"] = []  # no new issue work; PR merge path only
        wf.state.data["prs"] = {"iolite-Team/testrepo#101": {"issue_number": 42, "branch": head}}
        wf.run_cycle()
        self.assertEqual(len(gh.calls_of("merge_pr")), 1)

    def test_feedback_triggers_agent_fix_and_reply(self):
        wf, gh, repo_path, _s = self._setup()
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        (repo_path / "feature.txt").write_text("fixed\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat: work")
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 102, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "", "issue_number": 102,
        }]
        gh.reviews[("iolite-Team/testrepo", 102)] = [
            {"id": "r9", "author": "maintainer", "state": "CHANGES_REQUESTED",
             "body": "please add the missing guard"}]
        gh.issues["iolite-Team/testrepo"] = []
        wf.state.data["prs"] = {"iolite-Team/testrepo#102": {"issue_number": 42, "branch": head}}
        wf.run_cycle()
        self.assertTrue((repo_path / "feedback_fix.txt").exists())
        replies = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any("Addressed feedback" in r for r in replies), replies)


class TestActivityRouting(unittest.TestCase):
    def test_parse_activities_text(self):
        routes = parse_activities_text(
            "; comment\n[coding]\nopencode-openrouter = custom/model\nkilo-groq\n"
            "[comment_reply]\nproviders = opencode-groq, kilo-groq\n")
        self.assertEqual(routes["coding"],
                         [("opencode-openrouter", "custom/model"), ("kilo-groq", "")])
        self.assertEqual(routes["comment_reply"],
                         [("opencode-groq", ""), ("kilo-groq", "")])

    def test_default_routes_keep_groq_out_of_code_activities(self):
        settings = Settings(repo_root=Path("/tmp"), env={})
        for act in ("coding", "repair", "pr_feedback"):
            toks = [t for t, _m in settings.activity_routes[act]]
            self.assertFalse(any("groq" in t for t in toks), f"{act} must not include groq: {toks}")
        self.assertEqual(settings.activity_routes["comment_reply"][0][0], "opencode-groq")
        self.assertEqual(settings.activity_routes["issue_triage"][0][0], "opencode-groq")

    def test_env_override_wins_over_ini(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "activities.ini").write_text("[coding]\nopencode-openrouter\n[comment_reply]\nopencode-groq\n")
            s = Settings.from_env(root, env={"LOOP_ACTIVITY_CODING": "opencode-groq"})
            self.assertEqual(s.activity_routes["coding"], [("opencode-groq", "")])
            self.assertEqual(s.activity_routes["comment_reply"], [("opencode-groq", "")])

    def test_providers_for_activity_alias_and_model_override(self):
        def prov(name, model="m/default"):
            return Provider(name=name, cli="opencode", cli_path="/fake/x", model=model)
        providers = [prov("opencode-openrouter"), prov("opencode-groq"),
                     prov("kilo-groq"), prov("opencode-google")]
        routes = {"coding": [("opencode-openrouter", "custom/model"), ("groq", "")],
                  "comment_reply": [("groq", "")]}
        coding = providers_for_activity("coding", providers, routes)
        self.assertEqual([p.name for p in coding],
                         ["opencode-openrouter", "opencode-groq", "kilo-groq"])
        self.assertEqual(coding[0].model, "custom/model")
        reply = providers_for_activity("comment_reply", providers, routes)
        self.assertEqual([p.name for p in reply], ["opencode-groq", "kilo-groq"])
        # unknown activity -> full chain fallback
        self.assertEqual(len(providers_for_activity("nope", providers, routes)), 4)

    def test_extract_reply_text(self):
        self.assertEqual(extract_reply_text("hello\nworld\n"), "hello\nworld")
        jsonl = ('{"type":"reasoning","part":{"text":"secret thought"}}\n'
                 '{"type":"text","part":{"text":"the answer"}}\n')
        self.assertEqual(extract_reply_text(jsonl), "the answer")
        self.assertEqual(extract_reply_text(""), "")

    def test_classify_feedback(self):
        self.assertEqual(classify_feedback(["Why did you choose this file?"], False), "text")
        self.assertEqual(classify_feedback(["Could you explain the naming choice?"], False), "text")
        self.assertEqual(classify_feedback(["Please fix the null check in parser"], False), "code")
        self.assertEqual(classify_feedback(["Why did you choose this file?"], True), "code")

    def test_parse_issue_draft(self):
        parsed = parse_issue_draft(
            "TITLE: Add lexer tokens\nBODY:\n## Goal\nTokenize .iol files.\n\n## Acceptance criteria\n- [ ] scanner\n")
        self.assertIsNotNone(parsed)
        self.assertEqual(parsed[0], "Add lexer tokens")
        self.assertIn("Acceptance", parsed[1])
        self.assertIsNone(parse_issue_draft("no markers here at all, just prose"))


class TestCommentReplyWorkflow(unittest.TestCase):
    def test_question_feedback_gets_text_reply_no_code(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 103, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "", "issue_number": 103,
        }]
        gh.reviews[("iolite-Team/testrepo", 103)] = [
            {"id": "r2", "author": "maintainer", "state": "COMMENTED",
             "body": "Why did you pick this file for the state logic?"}]
        settings = Settings(repo_root=Path(tmp), env={}, home=home, operator="loop-bot")
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"), log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)

        def runner(prompt, cwd):
            self.assertIn("TEXT-ONLY TASK", prompt)
            return SimpleNamespace(ok=True, provider_name="opencode-groq", classification=None,
                                   returncode=0, output_tail="",
                                   text="Because keeping state in one file makes the PR easier to review.")
        wf.agent_runner = runner
        result = wf.run_cycle()
        replies = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any("easier to review" in r for r in replies), replies)
        self.assertEqual(wf.pushed, [])
        self.assertEqual(gh.calls_of("merge_pr"), [])
        self.assertFalse((repo_path / "feedback_fix.txt").exists())
        self.assertTrue(any("comment_reply" in a for a in result["actions"]))


class TestPriorityStaleAndMessages(unittest.TestCase):
    def test_priority_rank(self):
        self.assertEqual(priority_rank(make_issue(labels=["priority: critical"])), 0)
        self.assertEqual(priority_rank(make_issue(labels=["priority: high"])), 1)
        self.assertEqual(priority_rank(make_issue(labels=["priority: medium"])), 2)
        self.assertEqual(priority_rank(make_issue(labels=["priority: low"])), 3)
        self.assertEqual(priority_rank(make_issue()), 4)

    def test_is_stale_assignment(self):
        from datetime import datetime, timezone
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        recent = make_issue(assignees=["bob"], updated_at="2026-01-19T00:00:00Z")
        old = make_issue(assignees=["bob"], updated_at="2026-01-05T00:00:00Z")
        free = make_issue(updated_at="2026-01-01T00:00:00Z")
        self.assertFalse(is_stale_assignment(recent, now, 7))
        self.assertTrue(is_stale_assignment(old, now, 7))
        self.assertFalse(is_stale_assignment(free, now, 7))

    def test_pick_order_priority_mine_and_stale_steal(self):
        from datetime import datetime, timezone
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        home.mkdir(parents=True)
        settings = Settings(repo_root=Path(tmp), env={}, home=home, operator="loop-bot")
        gh = FakeGitHub()
        repo = "iolite-Team/testrepo"
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        low_old = make_issue(number=1, labels=["priority: low"])
        high_new = make_issue(number=2, title="High priority thing", labels=["priority: high"],
                              created_at="2026-01-10T00:00:00Z", updated_at="2026-01-10T00:00:00Z")
        crit_recent_other = make_issue(number=3, title="Critical but taken", labels=["priority: critical"],
                                       assignees=["bob"], updated_at="2026-01-19T00:00:00Z")
        mine_low = make_issue(number=4, title="Mine low priority", labels=["priority: low"],
                              assignees=["loop-bot"])
        gh.issues[repo] = [low_old, high_new, crit_recent_other, mine_low]
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"), log=lambda *a: None)
        # mine first (resume), despite low priority
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 4)
        gh.issues[repo] = [low_old, high_new, crit_recent_other]
        # high beats low; critical skipped (assigned to bob 1 day ago, not stale)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)
        # critical untouched 15 days -> stale steal wins
        crit_recent_other["updated_at"] = "2026-01-05T00:00:00Z"
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 3)

    def test_messages_parse_and_render(self):
        msgs = parse_messages_text("[kickoff]\non_it = On it {issue}!\n")
        self.assertEqual(render_message(msgs, "kickoff", "on_it", "On it!",
                                        issue="#9", branch="feat/9-x"), "On it #9!")
        self.assertEqual(render_message(msgs, "kickoff", "on_it", "On it!",
                                        unknown="x"), "On it {issue}!")
        self.assertEqual(render_message({}, "kickoff", "on_it", "On it!"), "On it!")
        settings = Settings(repo_root=Path("/tmp"), env={})
        self.assertEqual(settings.messages[("kickoff", "on_it")], "On it!")
        self.assertEqual(settings.stale_assignee_days, 7)


class TestHousekeeping(unittest.TestCase):
    def _setup(self, **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", **overrides)
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_pure_helpers(self):
        self.assertEqual(parse_closes_refs("Closes #5\nfixes #7, resolves #9"), [5, 7, 9])
        self.assertEqual(parse_closes_refs("no refs here"), [])
        items = parse_roadmap_items("# Road\n\n## Phase 1\n\n- [ ] Lexer and parser\n"
                                    "- [x] done thing\n  * [ ] nested ignored? no, counts\n"
                                    "- [ ] short\n")
        self.assertIn("Lexer and parser", items)
        self.assertNotIn("done thing", items)
        self.assertTrue(item_covered("Lexer and parser now", ["feat: lexer and parser now"]))
        self.assertFalse(item_covered("Formatter", ["feat: lexer"]))
        self.assertTrue(author_replied_since(
            [{"author": "alice", "created_at": "2026-01-05T00:00:00Z"}], "alice",
            "2026-01-01T00:00:00Z"))
        self.assertFalse(author_replied_since(
            [{"author": "bob", "created_at": "2026-01-05T00:00:00Z"}], "alice",
            "2026-01-01T00:00:00Z"))

    def test_ensure_label_tolerates_already_exists(self):
        g = GitHub("org")
        ok = SimpleNamespace(returncode=1,
                             stdout='{"errors":[{"resource":"Label","code":"already_exists"}]}',
                             stderr="gh: Validation Failed (HTTP 422)")
        with mock.patch.object(gh_mod.subprocess, "run", return_value=ok):
            g.ensure_label("o/r", "priority: high")  # must not raise
        bad = SimpleNamespace(returncode=1, stdout="", stderr="gh: Not Found")
        with mock.patch.object(gh_mod.subprocess, "run", return_value=bad):
            with self.assertRaises(GhError):
                g.ensure_label("o/r", "x")

    def test_closes_merged_issue_refs(self):
        wf, gh, _repo, _s = self._setup()
        # needs-info + freshly pinged => un-pickable and not stale-closable,
        # so only the merged-ref path can close it.
        gh.issues["iolite-Team/testrepo"] = [
            make_issue(number=5, title="Old fixed thing", labels=["agent:needs-info"])]
        wf.state.record_issue("iolite-Team/testrepo#5",
                              needs_info_pinged="2099-01-01T00:00:00Z")
        gh.merged["iolite-Team/testrepo"] = [{
            "number": 9, "title": "feat: x (#5)", "body": "Implements it.\n\nCloses #5",
            "author": "loop-bot", "head_ref": "feat/9-x", "base_ref": "development",
            "html_url": "", "draft": False, "issue_number": 9}]
        result = wf.run_cycle()
        self.assertIn(("close_issue", "iolite-Team/testrepo", 5), gh.calls)
        closes = [c for c in gh.calls if c[0] == "close_issue"]
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("merged" in c.lower() for c in comments), comments)
        self.assertTrue(any("closed" in a for a in result["actions"]))

    def test_closes_stale_needs_info_but_not_recent(self):
        wf, gh, _repo, _s = self._setup()
        old = make_issue(number=6, title="Vague", body="short", labels=["agent:needs-info"])
        recent = make_issue(number=7, title="Also vague", body="short",
                            labels=["agent:needs-info"])
        gh.issues["iolite-Team/testrepo"] = [old, recent]
        wf.state.record_issue("iolite-Team/testrepo#6",
                              needs_info_pinged="2026-01-01T00:00:00Z")
        wf.state.record_issue("iolite-Team/testrepo#7",
                              needs_info_pinged="2099-01-01T00:00:00Z")
        wf.run_cycle()
        closed = {c[2] for c in gh.calls if c[0] == "close_issue"}
        self.assertIn(6, closed)
        self.assertNotIn(7, closed)

    def test_skips_housekeeping_when_issue_work_exists(self):
        wf, gh, _repo, _s = self._setup()
        gh.issues["iolite-Team/testrepo"] = [make_issue()]  # sufficient -> gets worked on
        gh.merged["iolite-Team/testrepo"] = [{
            "number": 9, "title": "x", "body": "Closes #42", "author": "loop-bot",
            "head_ref": "feat/9-x", "base_ref": "development", "html_url": "",
            "draft": False, "issue_number": 9}]
        wf.run_cycle()
        self.assertEqual(gh.calls_of("close_issue"), [])  # housekeeping skipped
        self.assertEqual(len(gh.calls_of("create_pr")), 1)

    def test_draft_pr_flipped_ready_when_tests_green(self):
        wf, gh, repo_path, _s = self._setup()
        wf.test_runner = lambda cmd, cwd: (True, "ok")
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        (repo_path / "x.txt").write_text("x\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat: x")
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 11, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "",
            "draft": True, "body": "", "issue_number": 42}]
        wf.run_cycle()
        self.assertIn(("mark_pr_ready", "iolite-Team/testrepo", 11), gh.calls)
        self.assertEqual(subprocess.run(["git", "rev-parse", "--abbrev-ref", "HEAD"],
                                        cwd=repo_path, capture_output=True,
                                        text=True).stdout.strip(), "development")

    def test_backlog_seeding_creates_issue(self):
        wf, gh, repo_path, settings = self._setup(backlog_repo="testrepo")
        docs = repo_path / "docs"
        docs.mkdir()
        (docs / "ROADMAP.md").write_text(
            "# Roadmap\n\n## Phase 1\n\n- [ ] Lexer and parser for the grammar\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "docs: roadmap")

        def drafter(prompt, cwd):
            self.assertIn("TEXT ONLY", prompt)
            return SimpleNamespace(ok=True, provider_name="opencode-groq",
                                   classification=None, returncode=0, output_tail="",
                                   text="TITLE: Implement the lexer and parser\n"
                                        "BODY:\n## Goal\nLexer.\n\n"
                                        "## Acceptance criteria\n- [ ] tokens\n")
        wf.agent_runner = drafter
        result = wf.run_cycle()
        creates = gh.calls_of("create_issue")
        self.assertEqual(len(creates), 1, gh.calls)
        self.assertIn("lexer", creates[0][2].lower())
        labels = [c for c in gh.calls if c[0] == "add_labels" and "agent:backlog" in str(c)]
        self.assertTrue(labels, gh.calls)
        self.assertTrue(any("backlog: created" in a for a in result["actions"]))


class TestDefer(unittest.TestCase):
    def _setup(self, **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", **overrides)
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_pure_parsing(self):
        self.assertEqual(parse_defer_command("/defer"), ("defer", None, ""))
        self.assertEqual(parse_defer_command("/defer 2h"), ("defer", 7200, "2h"))
        self.assertEqual(parse_defer_command("/defer 3d because reasons")[1], 259200)
        self.assertEqual(parse_defer_command("/defer 30m")[1], 1800)
        self.assertEqual(parse_defer_command("/defer 1w")[1], 604800)
        self.assertEqual(parse_defer_command("/defer until 2027-01-01"),
                         ("defer-date", "2027-01-01", "until 2027-01-01"))
        self.assertEqual(parse_defer_command("/undefer"), ("undefer", None, ""))
        self.assertEqual(parse_defer_command("/defer cancel"), ("undefer", None, ""))
        self.assertIsNone(parse_defer_command("please /defer later in a sentence"))
        self.assertEqual(parse_defer_command("context\n/defer 2h\nmore")[0], "defer")
        self.assertEqual(parse_defer_duration("2h"), 7200)
        self.assertIsNone(parse_defer_duration("tomorrow"))

    def test_resolve_defer_until(self):
        from datetime import datetime, timezone
        now = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
        self.assertEqual(resolve_defer_until("defer", 7200, now=now),
                         datetime(2026, 1, 1, 14, 0, tzinfo=timezone.utc))
        self.assertEqual(resolve_defer_until("defer", None, now=now, default_seconds=3600),
                         datetime(2026, 1, 1, 13, 0, tzinfo=timezone.utc))
        self.assertEqual(resolve_defer_until("defer-date", "2027-01-01", now=now),
                         datetime(2027, 1, 1, 12, 0, tzinfo=timezone.utc))

    def test_extract_agent_defer(self):
        self.assertEqual(extract_agent_defer("blah\nDEFER: 24h — needs Windows hardware\n"),
                         (86400, "needs Windows hardware"))
        self.assertEqual(extract_agent_defer("DEFER: no duration, just a reason"),
                         (None, "no duration, just a reason"))
        self.assertIsNone(extract_agent_defer("all tests passed"))

    def test_defer_command_skips_pick_and_confirms(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        wf.state.record_issue(f"{repo}#42", comment_cursor=500)
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "501", "author": "alice", "body": "/defer 2h", "created_at": "2026-01-02T00:00:00Z"}]
        result = wf.run_cycle()
        rec = wf.state.issue_record(f"{repo}#42")
        until = rec.get("deferred_until", "")
        self.assertTrue(until, rec)
        self.assertEqual(gh.calls_of("create_pr"), [])  # deferred -> no coding
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("Deferred until" in c for c in comments), comments)
        labels = [c for c in gh.calls if c[0] == "add_labels" and "agent:deferred" in str(c)]
        self.assertTrue(labels, gh.calls)
        self.assertTrue(any("deferred until" in a for a in result["actions"]))
        # re-running must not reprocess the same comment (cursor advanced)
        wf.run_cycle()
        confirms = [c for c in gh.calls_of("comment_issue") if "Deferred until" in c[3]]
        self.assertEqual(len(confirms), 1)

    def test_undefer_command_clears(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        wf.state.record_issue(f"{repo}#42", comment_cursor=501,
                              deferred_until="2099-01-01T00:00:00Z")
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "502", "author": "alice", "body": "/undefer", "created_at": "2026-01-02T00:00:00Z"}]
        wf.run_cycle()
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("deferred_until", ""), "")
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("Undeferred" in c for c in comments), comments)

    def test_pick_skips_deferred_and_resumes_when_expired(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        wf.state.record_issue(f"{repo}#42", deferred_until="2099-01-01T00:00:00Z")
        self.assertIsNone(wf._pick_issue(repo, "loop-bot"))
        wf.state.record_issue(f"{repo}#42", deferred_until="2020-01-01T00:00:00Z")
        picked = wf._pick_issue(repo, "loop-bot")
        self.assertIsNotNone(picked)
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("deferred_until", ""), "")

    def test_agent_defer_marker(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]

        def deferring_agent(prompt, cwd):
            return SimpleNamespace(ok=True, provider_name="opencode-crowllm",
                                   classification=None, returncode=0, output_tail="",
                                   text="I cannot test this here.\nDEFER: 2h — needs Windows hardware")
        wf.agent_runner = deferring_agent
        wf.run_cycle()
        rec = wf.state.issue_record(f"{repo}#42")
        self.assertTrue(rec.get("deferred_until", ""), rec)
        self.assertEqual(gh.calls_of("create_pr"), [])
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("Deferred by the agent" in c and "needs Windows hardware" in c
                            for c in comments), comments)

    def test_auto_defer_after_repeated_failures(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]

        def failing_agent(prompt, cwd):
            return SimpleNamespace(ok=False, provider_name="x", classification="error",
                                   returncode=1, output_tail="boom", text="")
        wf.agent_runner = failing_agent
        wf.run_cycle()  # failure 1
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("failures", 0), 1)
        self.assertFalse(wf.state.issue_record(f"{repo}#42").get("deferred_until", ""))
        # Clear the failed_until cooldown to simulate it expiring (the loop
        # would otherwise skip this issue for LOOP_FAILED_RETRY_SECONDS).
        wf.state.record_issue(f"{repo}#42", failed_until="")
        wf.run_cycle()  # failure 2
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("failures", 0), 2)
        wf.state.record_issue(f"{repo}#42", failed_until="")
        wf.run_cycle()  # failure 3 -> auto-defer
        rec = wf.state.issue_record(f"{repo}#42")
        self.assertTrue(rec.get("deferred_until", ""), rec)
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("Auto-deferred after 3 failed attempts" in c for c in comments), comments)
        # next cycle: deferred -> skipped, no fourth failure
        wf.run_cycle()
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("failures", 0), 3)


class TestMoveOn(unittest.TestCase):
    """If the picked issue can't be done, the loop moves to the next one."""

    def _setup(self, **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", **overrides)
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_failed_issue_moves_to_next_in_same_cycle(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Broken thing"),
                           make_issue(number=11, title="Good thing")]

        def smart_agent(prompt, cwd):
            if "#10" in prompt:
                return SimpleNamespace(ok=False, provider_name="x",
                                       classification="error", returncode=1,
                                       output_tail="boom", text="")
            return fake_agent(prompt, cwd)
        wf.agent_runner = smart_agent

        result = wf.run_cycle()
        # Issue 10 failed and issue 11 got worked in the SAME cycle.
        self.assertEqual(len(gh.calls_of("create_pr")), 1)
        rec10 = wf.state.issue_record(f"{repo}#10")
        rec11 = wf.state.issue_record(f"{repo}#11")
        self.assertEqual(rec10.get("failures", 0), 1)
        self.assertTrue(rec10.get("failed_until", ""), rec10)
        self.assertTrue(rec11.get("pr_opened", False), rec11)
        self.assertTrue(any("moving on to next issue" in a for a in result["actions"]),
                        result["actions"])
        self.assertTrue(any("PR #" in a for a in result["actions"]))

    def test_failed_issue_is_skipped_during_cooldown(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Broken thing")]

        def failing_agent(prompt, cwd):
            return SimpleNamespace(ok=False, provider_name="x",
                                   classification="error", returncode=1,
                                   output_tail="boom", text="")
        wf.agent_runner = failing_agent
        wf.run_cycle()
        # Cooldown active -> not pickable anymore.
        self.assertIsNone(wf._pick_issue(repo, "loop-bot"))
        # Cooldown expired -> pickable again.
        wf.state.record_issue(f"{repo}#10", failed_until="2020-01-01T00:00:00Z")
        self.assertIsNotNone(wf._pick_issue(repo, "loop-bot"))

    def test_attempts_cap_limits_failures_per_cycle(self):
        wf, gh, _repo, _s = self._setup(max_attempts_per_cycle=2)
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=n, title=f"Broken {n}") for n in (10, 11, 12)]

        def failing_agent(prompt, cwd):
            return SimpleNamespace(ok=False, provider_name="x",
                                   classification="error", returncode=1,
                                   output_tail="boom", text="")
        wf.agent_runner = failing_agent
        wf.run_cycle()
        attempted = [n for n in (10, 11, 12)
                     if wf.state.issue_record(f"{repo}#{n}").get("failed_until")]
        self.assertEqual(len(attempted), 2, attempted)  # cap respected
        self.assertFalse(wf.state.issue_record(f"{repo}#12").get("failed_until"))

    def test_worked_cap_still_one_pr_per_cycle(self):
        wf, gh, _repo, _s = self._setup()  # max_issues_per_cycle defaults to 1
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Good one"),
                           make_issue(number=11, title="Another good one")]
        wf.run_cycle()
        self.assertEqual(len(gh.calls_of("create_pr")), 1)
        self.assertFalse(wf.state.issue_record(f"{repo}#11").get("pr_opened"))

    def test_admin_bypass_merges_existing_unapproved_pr(self):
        wf, gh, repo_path, _s = self._setup(merge_mode="admin-bypass")
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        (repo_path / "feature.txt").write_text("x\n")
        (repo_path / "tests" / "test_feature.py").write_text(
            "import unittest\nfrom pathlib import Path\n"
            "class T(unittest.TestCase):\n"
            "    def test_feature(self):\n"
            "        self.assertTrue(Path('feature.txt').exists())\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat: x")
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 12, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "",
            "draft": False, "body": "", "issue_number": 42}]
        gh.issues["iolite-Team/testrepo"] = []
        wf.state.data["prs"] = {"iolite-Team/testrepo#12": {"issue_number": 42, "branch": head}}
        wf.run_cycle()
        merges = [c for c in gh.calls if c[0] == "merge_pr"]
        self.assertEqual(merges, [("merge_pr", "iolite-Team/testrepo", 12, True)])
        self.assertTrue(any("admin-bypass" in c[3] for c in gh.calls_of("comment_issue")))

    def test_admin_bypass_blocks_merge_when_tests_fail(self):
        wf, gh, repo_path, _s = self._setup(merge_mode="admin-bypass")
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        (repo_path / "tests" / "test_bad.py").write_text(
            "import unittest\nclass T(unittest.TestCase):\n    def test_fail(self):\n        self.fail('nope')\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat: x")
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 13, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "",
            "draft": False, "body": "", "issue_number": 42}]
        gh.issues["iolite-Team/testrepo"] = []
        wf.state.data["prs"] = {"iolite-Team/testrepo#13": {"issue_number": 42, "branch": head}}
        wf.run_cycle()
        self.assertEqual(gh.calls_of("merge_pr"), [])
        self.assertTrue(any("Not merging" in c[3] for c in gh.calls_of("comment_pr")))

    def test_agent_defer_also_moves_on(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Needs hardware"),
                           make_issue(number=11, title="Good thing")]

        def smart_agent(prompt, cwd):
            if "#10" in prompt:
                return SimpleNamespace(ok=True, provider_name="p", classification=None,
                                       returncode=0, output_tail="",
                                       text="DEFER: 24h — needs hardware")
            return fake_agent(prompt, cwd)
        wf.agent_runner = smart_agent

        result = wf.run_cycle()
        self.assertEqual(len(gh.calls_of("create_pr")), 1)  # issue 11 worked
        self.assertTrue(wf.state.issue_record(f"{repo}#10").get("deferred_until"))
        self.assertTrue(wf.state.issue_record(f"{repo}#11").get("pr_opened"))
        self.assertFalse(any("moving on" in a and "#10" in a for a in result["actions"]))


# ---------------------------------------------------------------------------
# Issue #9: repository / issue targeting controls
# ---------------------------------------------------------------------------

ORG = "iolite-Team"
ORG_REPOS = ["iolite", "agentic-loop", "website"]


class TestTargetParsing(unittest.TestCase):
    """Pure parsing/validation: names, full names, URLs, missing, cross-org."""

    def test_repo_bare_name(self):
        ref = parse_repo_arg("iolite")
        self.assertIsNone(ref.owner)
        self.assertEqual(ref.name, "iolite")

    def test_repo_owner_repo(self):
        ref = parse_repo_arg("iolite-Team/agentic-loop")
        self.assertEqual(ref.owner, "iolite-Team")
        self.assertEqual(ref.name, "agentic-loop")

    def test_repo_url_and_git_suffix(self):
        for text in ("https://github.com/iolite-Team/agentic-loop",
                     "https://github.com/iolite-Team/agentic-loop.git",
                     "github.com/iolite-Team/agentic-loop/"):
            ref = parse_repo_arg(text)
            self.assertEqual((ref.owner, ref.name), ("iolite-Team", "agentic-loop"), text)

    def test_dotted_bare_repo_is_not_a_url(self):
        ref = parse_repo_arg("my.repo")
        self.assertIsNone(ref.owner)
        self.assertEqual(ref.name, "my.repo")

    def test_issue_bare_numbers(self):
        self.assertEqual(parse_issue_arg("42").number, 42)
        self.assertEqual(parse_issue_arg("#42").number, 42)
        self.assertEqual(parse_issue_arg(42).number, 42)
        self.assertIsNone(parse_issue_arg("42").repo)

    def test_issue_owner_repo_hash(self):
        ref = parse_issue_arg("iolite-Team/agentic-loop#9")
        self.assertEqual((ref.owner, ref.repo, ref.number),
                         ("iolite-Team", "agentic-loop", 9))

    def test_issue_bare_repo_hash_defaults_owner(self):
        ref = parse_issue_arg("agentic-loop#9")
        self.assertIsNone(ref.owner)
        self.assertEqual(ref.repo, "agentic-loop")
        self.assertEqual(ref.number, 9)

    def test_issue_url(self):
        ref = parse_issue_arg(
            "https://github.com/iolite-Team/agentic-loop/issues/9?x=1#issuecomment-2")
        self.assertEqual((ref.owner, ref.repo, ref.number),
                         ("iolite-Team", "agentic-loop", 9))

    def test_issue_pr_url_is_rejected_as_out_of_scope(self):
        with self.assertRaises(TargetError):
            parse_issue_arg("https://github.com/iolite-Team/agentic-loop/pull/9")

    def test_issue_malformed(self):
        for bad in ("not-an-issue", "owner/repo#abc", "0", "-3"):
            with self.assertRaises(TargetError, msg=bad):
                parse_issue_arg(bad)

    def test_default_selection_is_org_wide(self):
        sel = build_selection(None, None, ORG, ORG_REPOS)
        self.assertIsNone(sel.pinned_name)
        self.assertIsNone(sel.issue_number)
        self.assertEqual(sel.names, ORG_REPOS)

    def test_selection_by_repo_name(self):
        sel = build_selection("iolite", None, ORG, ORG_REPOS)
        self.assertEqual(sel.names, ["iolite"])
        self.assertEqual(sel.pinned_repo, "iolite-Team/iolite")

    def test_selection_by_full_repo_name_canonicalizes_case(self):
        sel = build_selection("IOLITE-TEAM/Agentic-Loop", None, ORG, ORG_REPOS)
        self.assertEqual(sel.names, ["agentic-loop"])  # canonical casing from org list

    def test_selection_issue_url_pins_repo_and_number(self):
        sel = build_selection(
            None, "https://github.com/iolite-Team/agentic-loop/issues/9",
            ORG, ORG_REPOS)
        self.assertEqual(sel.names, ["agentic-loop"])
        self.assertEqual(sel.pinned_name, "agentic-loop")
        self.assertEqual(sel.issue_number, 9)
        self.assertEqual(sel.describe(), "iolite-Team/agentic-loop#9")

    def test_selection_owner_repo_hash(self):
        sel = build_selection(None, "iolite-Team/website#3", ORG, ORG_REPOS)
        self.assertEqual(sel.names, ["website"])
        self.assertEqual(sel.issue_number, 3)

    def test_bare_issue_number_searches_all_repos(self):
        sel = build_selection(None, "42", ORG, ORG_REPOS)
        self.assertIsNone(sel.pinned_name)
        self.assertEqual(sel.names, ORG_REPOS)
        self.assertEqual(sel.issue_number, 42)
        self.assertIn("all 3 repo(s)", sel.describe())

    def test_repo_plus_bare_issue_number(self):
        sel = build_selection("agentic-loop", "9", ORG, ORG_REPOS)
        self.assertEqual(sel.names, ["agentic-loop"])
        self.assertEqual(sel.issue_number, 9)

    def test_missing_repo_rejected(self):
        with self.assertRaises(TargetError) as ctx:
            build_selection("does-not-exist", None, ORG, ORG_REPOS)
        self.assertIn("not in organization", str(ctx.exception))
        self.assertIn("agentic-loop", str(ctx.exception))  # lists known repos

    def test_missing_repo_in_issue_ref_rejected(self):
        with self.assertRaises(TargetError):
            build_selection(None, "iolite-Team/nope#1", ORG, ORG_REPOS)

    def test_cross_org_repo_rejected(self):
        with self.assertRaises(TargetError) as ctx:
            build_selection("other-org/agentic-loop", None, ORG, ORG_REPOS)
        self.assertIn("outside LOOP_ORG", str(ctx.exception))

    def test_cross_org_issue_url_rejected(self):
        with self.assertRaises(TargetError):
            build_selection(None, "https://github.com/evil-corp/r/issues/1",
                            ORG, ORG_REPOS)

    def test_conflicting_repo_and_issue_rejected(self):
        with self.assertRaises(TargetError):
            build_selection("iolite", "agentic-loop#9", ORG, ORG_REPOS)

    def test_consistent_repo_and_full_issue_ref_accepted(self):
        sel = build_selection("agentic-loop", "iolite-Team/agentic-loop#9",
                              ORG, ORG_REPOS)
        self.assertEqual(sel.names, ["agentic-loop"])
        self.assertEqual(sel.issue_number, 9)

    def test_cli_parser_keeps_target_strings_and_documents_precedence(self):
        from agentic_loop.main import build_parser
        parser = build_parser()
        ns = parser.parse_args(["--repo", "iolite-Team/iolite",
                                "--issue", "https://github.com/o/r/issues/2",
                                "--dry-run"])
        self.assertEqual(ns.repo, "iolite-Team/iolite")
        self.assertEqual(ns.issue, "https://github.com/o/r/issues/2")
        self.assertTrue(ns.dry_run)
        help_text = parser.format_help()
        self.assertIn("OWNER/REPO#N", help_text)
        self.assertIn("precedence", help_text.lower())


class TestTargetEligibility(unittest.TestCase):
    """The forced-target gate evaluator reuses the loop's safeguards."""

    def _wf(self, gh=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        home.mkdir()
        settings = Settings(repo_root=Path(tmp), env={}, home=home, operator="loop-bot")
        gh = gh or FakeGitHub()
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      log=lambda *a: None)
        return wf, gh

    def _now(self):
        from datetime import datetime, timezone
        return datetime(2026, 1, 20, tzinfo=timezone.utc)

    def test_clean_issue_is_eligible(self):
        wf, gh = self._wf()
        issue = make_issue()
        gh.issues["iolite-Team/testrepo"] = [issue]
        elig = wf._evaluate_target("iolite-Team/testrepo", issue, "loop-bot", self._now())
        self.assertTrue(elig.eligible, elig.blockers)
        self.assertEqual([g.name for g in elig.gates],
                         ["assignee", "working label", "needs-info", "deferral",
                          "merge state", "sufficiency"])

    def test_foreign_active_assignee_blocks(self):
        wf, gh = self._wf()
        issue = make_issue(assignees=["bob"], updated_at="2026-01-19T00:00:00Z")
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertFalse(elig.eligible)
        self.assertTrue(any("assignee" in b for b in elig.blockers))

    def test_stale_foreign_assignment_allows_takeover(self):
        wf, _gh = self._wf()
        issue = make_issue(assignees=["bob"], updated_at="2026-01-01T00:00:00Z")
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(elig.eligible, elig.blockers)

    def test_foreign_working_label_blocks(self):
        wf, _gh = self._wf()
        issue = make_issue(labels=["agent:working"], assignees=["bob"],
                           updated_at="2026-01-19T00:00:00Z")
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("working label" in b for b in elig.blockers))

    def test_unanswered_needs_info_blocks(self):
        wf, gh = self._wf()
        issue = make_issue(labels=["agent:needs-info"])
        wf.state.record_issue("r#42", needs_info_pinged="2026-01-19T00:00:00Z")
        gh.issue_comments_map[("r", 42)] = []
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("needs-info" in b for b in elig.blockers))

    def test_answered_needs_info_does_not_block(self):
        wf, gh = self._wf()
        issue = make_issue(labels=["agent:needs-info"], author="alice")
        wf.state.record_issue("r#42", needs_info_pinged="2026-01-10T00:00:00Z")
        gh.issue_comments_map[("r", 42)] = [
            {"id": "1", "author": "alice", "body": "added details",
             "created_at": "2026-01-15T00:00:00Z"}]
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(elig.eligible, elig.blockers)

    def test_active_deferral_blocks(self):
        wf, _gh = self._wf()
        issue = make_issue()
        wf.state.record_issue("r#42", deferred_until="2026-02-01T00:00:00Z")
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("deferral" in b for b in elig.blockers))

    def test_deferred_label_blocks_without_local_state(self):
        wf, _gh = self._wf()  # recovery on a fresh runtime/state
        issue = make_issue(labels=["agent:deferred"])
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("deferral" in b for b in elig.blockers))

    def test_expired_deferral_does_not_block(self):
        wf, _gh = self._wf()
        issue = make_issue(labels=["agent:deferred"])
        wf.state.record_issue("r#42", deferred_until="2026-01-01T00:00:00Z")
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(elig.eligible, elig.blockers)

    def test_open_linked_pr_blocks_duplicate_work(self):
        wf, gh = self._wf()
        issue = make_issue()
        gh.prs["r"] = [{
            "number": 77, "title": "feat: x (#42)", "body": "Closes #42",
            "author": "loop-bot", "head_ref": "feat/42-x", "base_ref": "development",
            "draft": False, "html_url": "", "issue_number": 77}]
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("merge state" in b and "PR #77" in b for b in elig.blockers))

    def test_merged_linked_pr_blocks(self):
        wf, gh = self._wf()
        issue = make_issue()
        gh.merged["r"] = [{
            "number": 78, "title": "feat: x (#42)", "body": "Implements.\nCloses #42",
            "author": "loop-bot", "head_ref": "feat/42-x", "base_ref": "development",
            "draft": False, "html_url": "", "issue_number": 78}]
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("merge state" in b and "merged PR #78" in b
                            for b in elig.blockers))

    def test_state_tracked_pr_blocks(self):
        wf, _gh = self._wf()
        issue = make_issue()
        wf.state.record_issue("r#42", pr_opened=True, pr_number=99)
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        self.assertTrue(any("PR #99" in b for b in elig.blockers))

    def test_low_sufficiency_is_soft_gate_not_hard_block(self):
        wf, _gh = self._wf()
        issue = make_issue(title="fix", body="fix it")
        elig = wf._evaluate_target("r", issue, "loop-bot", self._now())
        suff = next(g for g in elig.gates if g.name == "sufficiency")
        self.assertFalse(suff.ok)
        self.assertFalse(suff.hard)
        self.assertTrue(elig.eligible)  # triage flow handles thin issues


class TestPinnedIssueCycle(unittest.TestCase):
    """End-to-end cycle behaviour with --repo/--issue selectors."""

    def _setup(self, merge_mode="approved"):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [make_issue()]
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", merge_mode=merge_mode)
        state = State(Path(tmp) / "state.json")
        wf = Workflow(settings, gh, [], state, agent_runner=fake_agent,
                      log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_dry_run_prints_resolved_target_and_checks_without_writes(self):
        wf, gh, _repo, _s = self._setup()
        result = wf.run_cycle(only_issue="42", dry_run=True)
        joined = "\n".join(result["actions"])
        self.assertIn("resolved target iolite-Team/testrepo#42", joined)
        self.assertIn("sufficiency", joined)
        self.assertIn("assignee", joined)
        self.assertIn("deferral", joined)
        self.assertIn("merge state", joined)
        self.assertIn("[dry-run] iolite-Team/testrepo#42", joined)
        # No GitHub mutation may happen in dry-run.
        self.assertEqual(gh.calls_of("assign"), [])
        self.assertEqual(gh.calls_of("comment_issue"), [])
        self.assertEqual(gh.calls_of("add_labels"), [])
        self.assertEqual(gh.calls_of("create_pr"), [])

    def test_forced_number_gets_worked(self):
        wf, gh, _repo, _s = self._setup()
        result = wf.run_cycle(only_issue="42")
        self.assertEqual(len(gh.calls_of("create_pr")), 1, gh.calls)
        # Bare number uniquely resolves to its repo and is shown up front.
        self.assertIn("target: iolite-Team/testrepo#42", result["actions"])
        self.assertTrue(any("resolved target iolite-Team/testrepo#42" in a
                            for a in result["actions"]))

    def test_ambiguous_bare_number_across_repos_rejected_before_sync(self):
        wf, gh, _repo, _s = self._setup()
        gh.repos = ["testrepo", "otherrepo"]
        gh.issues["iolite-Team/testrepo"] = [make_issue(number=7)]
        gh.issues["iolite-Team/otherrepo"] = [make_issue(number=7)]
        with mock.patch.object(workflow_mod, "sync_repos") as sync_mock:
            with self.assertRaises(TargetError) as ctx:
                wf.run_cycle(only_issue="7")
            sync_mock.assert_not_called()
        self.assertIn("ambiguous", str(ctx.exception).lower())
        self.assertIn("otherrepo", str(ctx.exception))
        self.assertEqual(gh.calls, [])

    def test_forced_issue_url_gets_worked(self):
        wf, gh, _repo, _s = self._setup()
        url = "https://github.com/iolite-Team/testrepo/issues/42"
        wf.run_cycle(only_issue=url)
        self.assertEqual(len(gh.calls_of("create_pr")), 1)

    def test_forced_full_repo_and_number_gets_worked(self):
        wf, gh, _repo, _s = self._setup()
        wf.run_cycle(only_repo="iolite-Team/testrepo", only_issue="42")
        self.assertEqual(len(gh.calls_of("create_pr")), 1)

    def test_forced_owner_repo_hash_gets_worked(self):
        wf, gh, _repo, _s = self._setup()
        wf.run_cycle(only_issue="iolite-Team/testrepo#42")
        self.assertEqual(len(gh.calls_of("create_pr")), 1)

    def test_forced_deferred_issue_is_blocked_without_mutation(self):
        wf, gh, _repo, _s = self._setup()
        wf.state.record_issue("iolite-Team/testrepo#42",
                              deferred_until="2099-01-01T00:00:00Z")
        result = wf.run_cycle(only_issue="42")
        joined = "\n".join(result["actions"])
        self.assertIn("NOT eligible", joined)
        self.assertIn("deferral", joined)
        self.assertEqual(gh.calls_of("create_pr"), [])
        self.assertEqual(gh.calls_of("assign"), [])
        self.assertEqual(gh.calls_of("comment_issue"), [])

    def test_forced_foreign_assignee_is_blocked(self):
        wf, gh, _repo, _s = self._setup()
        gh.issues["iolite-Team/testrepo"] = [
            make_issue(assignees=["bob"], updated_at="2099-01-01T00:00:00Z")]
        result = wf.run_cycle(only_issue="42")
        self.assertIn("NOT eligible", "\n".join(result["actions"]))
        self.assertEqual(gh.calls_of("assign"), [])
        self.assertEqual(gh.calls_of("create_pr"), [])

    def test_forced_needs_info_is_blocked(self):
        wf, gh, _repo, _s = self._setup()
        gh.issues["iolite-Team/testrepo"] = [
            make_issue(labels=["agent:needs-info"])]
        wf.state.record_issue("iolite-Team/testrepo#42",
                              needs_info_pinged="2099-01-01T00:00:00Z")
        result = wf.run_cycle(only_issue="42")
        self.assertIn("NOT eligible", "\n".join(result["actions"]))
        self.assertEqual(gh.calls_of("assign"), [])
        self.assertEqual(gh.calls_of("create_pr"), [])

    def test_forced_issue_with_open_pr_is_blocked(self):
        wf, gh, _repo, _s = self._setup()
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 55, "title": "feat: x (#42)", "body": "Closes #42",
            "author": "loop-bot", "head_ref": "feat/42-x", "base_ref": "development",
            "draft": False, "html_url": "", "issue_number": 55}]
        result = wf.run_cycle(only_issue="42")
        joined = "\n".join(result["actions"])
        self.assertIn("NOT eligible", joined)
        self.assertIn("merge state", joined)
        self.assertEqual(gh.calls_of("create_pr"), [])

    def test_forced_insufficient_issue_runs_triage_once_no_pr(self):
        wf, gh, _repo, _s = self._setup()
        gh.issues["iolite-Team/testrepo"] = [make_issue(title="fix", body="fix it")]
        prompts = []
        wf.agent_runner = lambda prompt, cwd: prompts.append(prompt)
        result = wf.run_cycle(only_issue="42")
        self.assertEqual(gh.calls_of("create_pr"), [])
        self.assertEqual(len(prompts), 1)  # no repeated triage spam in pinned mode
        self.assertTrue(all("TEXT ONLY" in p for p in prompts))
        labels = [c for c in gh.calls_of("add_labels")]
        self.assertTrue(any("agent:needs-info" in str(c) for c in labels), labels)
        self.assertTrue(any("insufficient detail" in a for a in result["actions"]))

    def test_missing_issue_raises_before_sync_or_writes(self):
        wf, gh, _repo, _s = self._setup()
        with mock.patch.object(workflow_mod, "sync_repos") as sync_mock:
            with self.assertRaises(TargetError):
                wf.run_cycle(only_issue="999")
            sync_mock.assert_not_called()
        self.assertEqual(gh.calls, [])  # no GitHub writes at all

    def test_cross_org_target_raises_before_sync(self):
        wf, gh, _repo, _s = self._setup()
        with mock.patch.object(workflow_mod, "sync_repos") as sync_mock:
            with self.assertRaises(TargetError):
                wf.run_cycle(only_issue="https://github.com/evil-corp/r/issues/1")
            sync_mock.assert_not_called()
        self.assertEqual(gh.calls, [])

    def test_missing_repo_raises_before_sync(self):
        wf, gh, _repo, _s = self._setup()
        with mock.patch.object(workflow_mod, "sync_repos") as sync_mock:
            with self.assertRaises(TargetError):
                wf.run_cycle(only_repo="ghost-repo")
            sync_mock.assert_not_called()


class TestMainTargetCli(unittest.TestCase):
    """main() maps bad targets to exit code 2 without loading the real .env."""

    def _patched_main(self, fake_gh):
        import agentic_loop.main as main_mod
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        settings = Settings(repo_root=Path(tmp), env={}, home=Path(tmp) / "home",
                            operator="loop-bot")
        patches = [
            mock.patch.object(main_mod.Settings, "from_env", return_value=settings),
            mock.patch.object(main_mod, "_setup_logging"),
            mock.patch.object(main_mod, "build_providers", return_value=[]),
            mock.patch.object(main_mod, "GitHub", return_value=fake_gh),
        ]
        for p in patches:
            p.start()
            self.addCleanup(p.stop)
        return main_mod

    def test_cross_org_target_exits_2(self):
        main_mod = self._patched_main(FakeGitHub())
        rc = main_mod.main(["--once", "--issue",
                            "https://github.com/evil-corp/r/issues/1"])
        self.assertEqual(rc, 2)

    def test_dry_run_valid_target_exits_0(self):
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [make_issue()]
        main_mod = self._patched_main(gh)
        rc = main_mod.main(["--dry-run", "--issue", "42"])
        self.assertEqual(rc, 0)
        self.assertEqual(gh.calls_of("create_pr"), [])  # dry-run made no PR


if __name__ == "__main__":
    unittest.main()
