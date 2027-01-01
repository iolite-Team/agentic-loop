"""Offline tests for the agentic loop. No network, no API keys spent.

Run: python3 -m unittest discover -s tests -v
"""
import json
import logging
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
import unittest
import contextlib
from contextlib import contextmanager
import dataclasses
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.config import Settings, parse_activities_text, parse_env_text
from agentic_loop.agent_settings import (
    Agent, AgentSettingsError, build_fleet, load_agent_settings,
    parse_agent_settings_text,
)
from agentic_loop.agent_runner import AgentRunner, run_agents
from agentic_loop.multi_agent import (WORK_TYPE_ACTIVITIES, build_agent_workflow,
                                     build_agents, ensure_repos_discovered,
                                     run_multi_agent, run_multi_agent_once)
from agentic_loop.prompts import (
    build_issue_cleanup_prompt,
    build_issue_tagging_prompt,
    build_possible_issues_prompt,
    parse_issue_draft,
)
from agentic_loop.main import earliest_provider_wake
from agentic_loop.providers import (
    AgentResult, Provider, build_providers, classify_failure, classify_provider_cooldown,
    extract_reply_text, providers_for_activity, resolve_crowllm_model, run_provider, scrub,
)
from agentic_loop.secrets import (
    REDACTED, RedactingLogFilter, classify_secret_path, format_findings,
    is_secret_env_key, redact_text, scan_diff, scan_text, secret_env_values,
)
from agentic_loop.state import State
import agentic_loop.github as gh_mod
from agentic_loop.defer import (
    extract_agent_defer, parse_defer_command, parse_defer_duration, resolve_defer_until,
)
from agentic_loop.github import GhError, GitHub
from agentic_loop.messages import parse_messages_text, render_message
from agentic_loop.handoff import (
    HandoffQueue, parse_handoff_cancel, parse_handoff_command, parse_handoff_reply,
)
from agentic_loop.targeting import (
    TargetError, build_selection, parse_issue_arg, parse_repo_arg,
)
from agentic_loop.workflow import (
    SecretDetected, Workflow, author_replied_since, branch_name, classify_feedback, detect_type,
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
        self.created_prs: list[dict] = []
        self.next_pr = 100
        self.next_issue = 10
        self.next_comment = 1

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
        cid = str(self.next_comment)
        self.next_comment += 1
        self.issue_comments_map.setdefault((repo, number), []).append(
            {"id": cid, "author": "loop-bot", "body": body})

    def comment_pr(self, repo, number, body):
        self.calls.append(("comment_pr", repo, number, body))
        self.comments.setdefault((repo, number), []).append(
            {"id": f"loop-{len(self.comments.get((repo, number), []))}", "author": "loop-bot", "body": body})

    def list_open_prs(self, repo):
        return list(self.prs.get(repo, []))

    def pull_request(self, repo, number):
        for p in self.prs.get(repo, []):
            if p.get("number") == number:
                return dict(p)
        return {}

    def list_merged_prs(self, repo, per_page=50):
        return list(self.merged.get(repo, []))

    def issue_comments(self, repo, number):
        return list(self.issue_comments_map.get((repo, number), []))

    def close_issue(self, repo, number):
        self.calls.append(("close_issue", repo, number))

    def mark_pr_ready(self, repo, number):
        self.calls.append(("mark_pr_ready", repo, number))

    def mark_pr_draft(self, repo, number):
        self.calls.append(("mark_pr_draft", repo, number))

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
        number = self.next_pr
        self.calls.append(("create_pr", repo, title, head, base, draft, tuple(reviewers or [])))
        self.created_prs.append({
            "number": number, "title": title, "body": body, "head": head,
            "base": base, "draft": draft, "reviewers": list(reviewers or []),
            "url": f"https://example.test/{repo}/pull/{number}"})
        return {"number": number, "url": f"https://example.test/{repo}/pull/{number}"}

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
    git(repo, "config", "commit.gpgsign", "false")
    git(repo, "config", "user.email", "tester@example.test")
    (repo / ".gitignore").write_text("__pycache__/\n*.pyc\n")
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
    def test_allow_issue_skip_env_parses(self):
        settings = Settings.from_env(Path("/tmp"), env={"LOOP_ALLOW_ISSUE_SKIP": "true"})
        self.assertTrue(settings.allow_issue_skip)
        settings = Settings.from_env(Path("/tmp"), env={})
        self.assertFalse(settings.allow_issue_skip)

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
        names = [p.name for p in providers]
        self.assertIn("opencode-groq", names)
        # Ollama needs no key, so it's built whenever opencode is installed.
        self.assertIn("opencode-ollama", names)

    def test_build_providers_ollama_no_key_needed(self):
        # Ollama needs no API key: built whenever opencode is installed.
        settings = Settings(repo_root=Path("/tmp"), env={})
        providers = build_providers(
            settings, {},
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "")
        by_name = {p.name: p for p in providers}
        self.assertIn("opencode-ollama", by_name)
        self.assertEqual(by_name["opencode-ollama"].model, "ollama/llama3.2")
        self.assertEqual(by_name["opencode-ollama"].inject_values, {})
        self.assertIsNone(by_name["opencode-ollama"].custom)

    def test_build_providers_ollama_injects_ollama_host(self):
        # OLLAMA_BASE_URL is injected as OLLAMA_HOST for the agent run.
        settings = Settings(repo_root=Path("/tmp"), env={"OLLAMA_BASE_URL": "http://ollama.local:11434"})
        providers = build_providers(
            settings, {"OLLAMA_BASE_URL": "http://ollama.local:11434"},
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "")
        by_name = {p.name: p for p in providers}
        self.assertIn("opencode-ollama", by_name)
        self.assertEqual(
            by_name["opencode-ollama"].inject_values,
            {"OLLAMA_HOST": "http://ollama.local:11434"})

    def test_build_providers_free_coding_providers(self):
        # The additional free-tier OpenAI-compatible coding providers are
        # built (with their custom opencode config) when their key is set.
        env = {"CEREBRAS_API_KEY": "csk-x", "SAMBANOVA_API_KEY": "sn-x",
               "TOGETHER_API_KEY": "tg-x", "HF_TOKEN": "hf-x",
               "MISTRAL_API_KEY": "ms-x", "DEEPSEEK_API_KEY": "ds-x",
               "FIREWORKS_API_KEY": "fw-x", "GITHUB_MODELS_TOKEN": "gh-x",
               "SILICONFLOW_API_KEY": "sf-x", "NOVITA_API_KEY": "nv-x",
               "CHUTES_API_KEY": "ch-x", "HYPERBOLIC_API_KEY": "hy-x"}
        settings = Settings(repo_root=Path("/tmp"), env=env)
        providers = build_providers(
            settings, env,
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "")
        by_name = {p.name: p for p in providers}
        self.assertEqual(by_name["opencode-cerebras"].model, "cerebras/qwen-3-32b")
        self.assertEqual(by_name["opencode-sambanova"].model, "sambanova/DeepSeek-V3.1")
        self.assertEqual(by_name["opencode-together"].model,
                         "together/Qwen2.5-Coder-32B-Instruct")
        self.assertEqual(by_name["opencode-huggingface"].model,
                         "hf/Qwen2.5-Coder-32B-Instruct")
        self.assertEqual(by_name["opencode-mistral"].model, "mistral/codestral-latest")
        self.assertEqual(by_name["opencode-deepseek"].model, "deepseek/deepseek-flash")
        self.assertEqual(by_name["opencode-fireworks"].model, "fireworks/deepseek-v3p1")
        self.assertEqual(by_name["opencode-githubmodels"].model, "ghmodels/gpt-4o-mini")
        self.assertEqual(by_name["opencode-siliconflow"].model,
                         "siliconflow/Qwen3-Coder-30B-A3B-Instruct")
        self.assertEqual(by_name["opencode-novita"].model, "novita/deepseek-v4.1-flash")
        self.assertEqual(by_name["opencode-chutes"].model, "chutes/Kimi-K2.7-Code")
        self.assertEqual(by_name["opencode-hyperbolic"].model,
                         "hyperbolic/deepseek-v4.1-flash")
        together = by_name["opencode-together"]
        self.assertEqual(together.custom["base_url"], "https://api.together.xyz/v1")
        self.assertEqual(together.custom["api_key_env"], "TOGETHER_API_KEY")
        self.assertEqual(together.custom["models"]["Qwen2.5-Coder-32B-Instruct"]["id"],
                         "Qwen/Qwen2.5-Coder-32B-Instruct")
        self.assertEqual(together.inject_values, {"TOGETHER_API_KEY": "tg-x"})

    def test_build_providers_skips_free_coding_providers_without_keys(self):
        settings = Settings(repo_root=Path("/tmp"), env={})
        providers = build_providers(
            settings, {},
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "")
        names = {p.name for p in providers}
        for name in ("opencode-cerebras", "opencode-sambanova", "opencode-together",
                     "opencode-huggingface", "opencode-mistral", "opencode-deepseek",
                     "opencode-fireworks", "opencode-githubmodels",
                     "opencode-siliconflow", "opencode-novita", "opencode-chutes",
                     "opencode-hyperbolic"):
            self.assertNotIn(name, names)

    def test_free_coding_model_overrides_parse_from_env(self):
        env = {"LOOP_MODEL_CEREBRAS": "cerebras/llama3.3-70b",
               "LOOP_MODEL_TOGETHER": "together/Qwen2.5-Coder-32B-Instruct",
               "LOOP_MODEL_GITHUB_MODELS": "ghmodels/gpt-4o"}
        settings = Settings.from_env(Path("/tmp"), env=env)
        self.assertEqual(settings.models["CEREBRAS"], "cerebras/llama3.3-70b")
        self.assertEqual(settings.models["TOGETHER"],
                         "together/Qwen2.5-Coder-32B-Instruct")
        self.assertEqual(settings.models["GITHUB_MODELS"], "ghmodels/gpt-4o")

    def test_build_providers_ollama_model_override(self):
        # LOOP_MODEL_OLLAMA overrides the default model.
        settings = Settings.from_env(
            Path("/tmp"), env={"LOOP_MODEL_OLLAMA": "ollama/qwen2.5:7b"})
        providers = build_providers(
            settings, {"LOOP_MODEL_OLLAMA": "ollama/qwen2.5:7b"},
            which=lambda c: "/fake/opencode" if c == "opencode" else None,
            prober=lambda cli, path: "")
        by_name = {p.name: p for p in providers}
        self.assertEqual(by_name["opencode-ollama"].model, "ollama/qwen2.5:7b")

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
        # Normal test-run output is not a provider quota/rate-limit signal,
        # even when a test count or test name happens to contain a keyword.
        self.assertIsNone(classify_failure(
            "test_rate_limit (tests.test_loop.T.test_rate_limit) ... ok\n"
            "Ran 429 tests in 0.429s\n\nOK"))
        self.assertIsNone(classify_failure(
            "Tests: 429 passed, 429 total\nTest Suites: 1 passed, 1 total"))
        self.assertIsNone(classify_failure(
            "tests/test_quota.py::test_rate_limit PASSED\n"
            "test rate limit handling ... ok\n"
            "billing tests passed"))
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

    def test_run_provider_success_not_misclassified_from_test_output(self):
        p = Provider(name="opencode-x", cli="opencode", cli_path="/fake/opencode",
                     model="m/x")
        res = run_provider(
            p, "hi", Path("/tmp"), {}, 60,
            runner=lambda cmd, cwd, env, t: (
                0, "Ran 429 tests in 1.2s\nOK\n"
                   "test_rate_limit_quota ... ok\nbilling check passed", ""))
        self.assertTrue(res.ok)
        self.assertIsNone(res.classification)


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

    def test_discover_test_command_nothing(self):
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(discover_test_command(Path(td)))

    def test_discover_test_command_makefile_wins(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "Makefile").write_text("test:\n\ttrue\n")
            (p / "pytest.ini").write_text("[pytest]\n")
            self.assertEqual(discover_test_command(p), ["make", "test"])

    def test_discover_test_command_pytest_config(self):
        for cfg, section in (
            ("pytest.ini", "[pytest]\n"),
            ("setup.cfg", "[tool:pytest]\n"),
            ("pyproject.toml", "[tool.pytest.ini_options]\n"),
        ):
            with tempfile.TemporaryDirectory() as td:
                p = Path(td)
                (p / "tests").mkdir()
                (p / "tests" / "test_sample.py").write_text("def test_x():\n    assert True\n")
                (p / cfg).write_text(section)
                self.assertEqual(discover_test_command(p),
                                 [sys.executable, "-m", "pytest", "-q"])

    def test_discover_test_command_pytest_outside_tests_dir(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "src").mkdir()
            (p / "src" / "test_foo.py").write_text("def test_x():\n    assert True\n")
            self.assertEqual(discover_test_command(p),
                             [sys.executable, "-m", "pytest", "-q"])

    def test_discover_test_command_pytest_suffix_pattern(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package").mkdir()
            (p / "package" / "foo_test.py").write_text("def test_x():\n    assert True\n")
            self.assertEqual(discover_test_command(p),
                             [sys.executable, "-m", "pytest", "-q"])

    def test_discover_test_command_unittest_tests_dir(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "tests").mkdir()
            self.assertIn("unittest", " ".join(discover_test_command(p)))

    def test_discover_test_command_js_package_manager(self):
        pkg = json.dumps({"scripts": {"test": "vitest"}})
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package.json").write_text(pkg)
            self.assertEqual(discover_test_command(p), ["npm", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package.json").write_text(pkg)
            (p / "pnpm-lock.yaml").write_text("lockfileVersion: 9\n")
            self.assertEqual(discover_test_command(p), ["pnpm", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package.json").write_text(pkg)
            (p / "yarn.lock").write_text("# yarn lockfile\n")
            self.assertEqual(discover_test_command(p), ["yarn", "test"])

    def test_discover_test_command_js_no_test_script(self):
        # No test script: must not fall back to guessing "npm test".
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package.json").write_text(json.dumps({"scripts": {}}))
            self.assertIsNone(discover_test_command(p))

    def test_discover_test_command_go_rust(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "go.mod").write_text("module example.com/x\n")
            self.assertEqual(discover_test_command(p), ["go", "test", "./..."])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "Cargo.toml").write_text('[package]\nname = "x"\nversion = "0.1.0"\n')
            self.assertEqual(discover_test_command(p), ["cargo", "test"])

    def test_discover_test_command_gradle_maven(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "build.gradle").write_text("plugins { id 'java' }\n")
            (p / "gradlew").write_text("#!/bin/sh\n")
            self.assertEqual(discover_test_command(p), ["./gradlew", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "settings.gradle.kts").write_text("rootProject.name = \"x\"\n")
            self.assertEqual(discover_test_command(p), ["gradle", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "pom.xml").write_text("<?xml version=\"1.0\"?><project/>\n")
            self.assertEqual(discover_test_command(p), ["mvn", "test"])

    def test_discover_test_command_dotnet(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "src").mkdir()
            (p / "src" / "app.csproj").write_text('<Project Sdk="Microsoft.NET.Sdk"/>\n')
            self.assertEqual(discover_test_command(p), ["dotnet", "test"])

    def test_discover_test_command_precedence(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "package.json").write_text(json.dumps({"scripts": {"test": "vitest"}}))
            (p / "go.mod").write_text("module example.com/x\n")
            # JavaScript test script wins over Go.
            self.assertEqual(discover_test_command(p), ["npm", "test"])
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "tests").mkdir()
            (p / "pom.xml").write_text("<?xml version=\"1.0\"?><project/>\n")
            # Maven project file wins over the unittest fallback.
            self.assertEqual(discover_test_command(p), ["mvn", "test"])

    def test_discover_test_command_run_tests_sh_fallback(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td)
            (p / "run_tests.sh").write_text("#!/bin/sh\ntrue\n")
            self.assertEqual(discover_test_command(p), ["./run_tests.sh"])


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

    def test_cooldowns_are_isolated_per_model_and_legacy_keys_still_work(self):
        with tempfile.TemporaryDirectory() as td:
            state = State(Path(td) / "state.json")
            now = time.time()
            state.mark_provider_exhausted("p1", 3600, "quota", model="m1")
            self.assertFalse(state.provider_available("p1", "m1"))
            self.assertTrue(state.provider_available("p1", "m2"))
            self.assertEqual(state.provider_cooldown_until("p1", "m2"), 0)

            # Legacy state.json provider-wide keys remain honoured, even when
            # a newer model-specific entry also exists.
            legacy = State(Path(td) / "legacy.json")
            legacy.data = {"providers": {
                "p1": {"exhausted_until": now + 600, "last_reason": "quota"}}}
            self.assertFalse(legacy.provider_available("p1"))
            self.assertFalse(legacy.provider_available("p1", "m1"))
            legacy.data["providers"]["p1::m1"] = {
                "exhausted_until": now - 10, "last_reason": "old"}
            self.assertFalse(legacy.provider_available("p1", "m1"))
            legacy.data["providers"]["p1"]["exhausted_until"] = now - 10
            self.assertTrue(legacy.provider_available("p1", "m1"))

    def test_rotation_between_models_on_same_provider(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "org"
            home.mkdir()
            settings = Settings(
                repo_root=Path(td), env={}, home=home, operator="loop-bot",
                activity_routes={"coding": [("p1", "m1"), ("p1", "m2")]})
            state = State(Path(td) / "state.json")
            p1a = Provider(name="p1", cli="opencode", cli_path="/fake/opencode",
                           model="m1")
            p1b = Provider(name="p1", cli="opencode", cli_path="/fake/opencode",
                           model="m2")
            wf = Workflow(settings, FakeGitHub(), [p1a, p1b], state,
                          log=lambda *a: None)
            called = []

            def fake_run(provider, prompt, cwd, env, timeout):
                called.append(provider.model)
                if provider.model == "m1":
                    return AgentResult(False, "p1", 1, "exhausted", "429 rate limit")
                return AgentResult(True, "p1", 0, None, "done")

            with mock.patch.object(workflow_mod, "run_provider", side_effect=fake_run):
                res = wf._run_agent("prompt", home)
            self.assertTrue(res.ok)
            self.assertEqual(called, ["m1", "m2"])
            self.assertFalse(state.provider_available("p1", "m1"))
            self.assertTrue(state.provider_available("p1", "m2"))

    def test_cooling_model_is_skipped_for_other_model_on_same_provider(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "org"
            home.mkdir()
            settings = Settings(
                repo_root=Path(td), env={}, home=home, operator="loop-bot",
                activity_routes={"coding": [("p1", "m1"), ("p1", "m2")]})
            state = State(Path(td) / "state.json")
            state.mark_provider_exhausted("p1", 3600, "quota", model="m1")
            p1a = Provider(name="p1", cli="opencode", cli_path="/fake/opencode",
                           model="m1")
            p1b = Provider(name="p1", cli="opencode", cli_path="/fake/opencode",
                           model="m2")
            wf = Workflow(settings, FakeGitHub(), [p1a, p1b], state,
                          log=lambda *a: None)
            called = []

            def fake_run(provider, prompt, cwd, env, timeout):
                called.append(provider.model)
                return AgentResult(True, "p1", 0, None, "done")

            with mock.patch.object(workflow_mod, "run_provider", side_effect=fake_run):
                res = wf._run_agent("prompt", home)
            self.assertTrue(res.ok)
            self.assertEqual(called, ["m2"])

    def test_all_configured_models_cooling_raises_without_running(self):
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "org"
            home.mkdir()
            settings = Settings(
                repo_root=Path(td), env={}, home=home, operator="loop-bot",
                activity_routes={"coding": [("p1", "m1"), ("p1", "m2")]})
            state = State(Path(td) / "state.json")
            state.mark_provider_exhausted("p1", 3600, "quota", model="m1")
            state.mark_provider_exhausted("p1", 3600, "quota", model="m2")
            p1a = Provider(name="p1", cli="opencode", cli_path="/fake/opencode",
                           model="m1")
            p1b = Provider(name="p1", cli="opencode", cli_path="/fake/opencode",
                           model="m2")
            wf = Workflow(settings, FakeGitHub(), [p1a, p1b], state,
                          log=lambda *a: None)
            with mock.patch.object(workflow_mod, "run_provider") as run:
                with self.assertRaises(workflow_mod.AllProvidersExhausted):
                    wf._run_agent("prompt", home)
            run.assert_not_called()

    def test_duplicate_provider_names_expand_all_configured_models(self):
        def prov(name, model):
            return Provider(name=name, cli="opencode", cli_path="/fake/x", model=model)
        providers = [prov("opencode-google", "gg/m1"),
                     prov("opencode-google", "gg/m2")]
        chain = providers_for_activity("coding", providers,
                                       {"coding": [("opencode-google", "")]})
        self.assertEqual([(p.name, p.model) for p in chain],
                         [("opencode-google", "gg/m1"),
                          ("opencode-google", "gg/m2")])


# ---------------------------------------------------------------------------
# Workflow integration tests (temp git repo, fake GitHub + agent)
# ---------------------------------------------------------------------------

class TestStateAtomicSave(unittest.TestCase):
    def test_save_unique_tmp_per_call(self):
        # Regression for #293: a shared state.json.tmp let concurrent saves
        # collide and raise FileNotFoundError on rename; each save must use a
        # distinct tmp so the atomic replace can't fail on a missing tmp.
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "state.json"
            st = State(p)
            st.data["n"] = 1
            seen = []
            orig = Path.write_text
            def spy(self, *a, **k):
                if ".tmp" in self.name:
                    seen.append(self.name)
                return orig(self, *a, **k)
            with mock.patch.object(Path, "write_text", spy):
                st.save()
                st.data["n"] = 2
                st.save()
            self.assertEqual(len(seen), 2)
            self.assertNotEqual(seen[0], seen[1])
            self.assertNotIn("state.json.tmp", seen)
            self.assertEqual(State(p).data["n"], 2)
            self.assertFalse((p.parent / "state.json.tmp").exists())


class TestWorkflow(unittest.TestCase):
    def _setup(self, merge_mode="approved", **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [make_issue()]
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", merge_mode=merge_mode, **overrides)
        state = State(Path(tmp) / "state.json")
        wf = Workflow(settings, gh, [], state, agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed: list[str] = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_insufficient_issue_pings_author_and_skips_agent(self):
        # Gate is opt-in: with LOOP_MIN_ISSUE_SCORE set, thin issues get pinged.
        wf, gh, _repo, _s = self._setup(min_issue_score=99)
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

    def test_gate_off_by_default_attempts_thin_issue(self):
        wf, gh, _repo, _s = self._setup()  # min_issue_score defaults to 0
        gh.issues["iolite-Team/testrepo"] = [make_issue(title="fix", body="fix it")]
        seen = []

        def capture(prompt, cwd):
            seen.append(prompt)
            return fake_agent(prompt, cwd)
        wf.agent_runner = capture
        wf.run_cycle()
        self.assertTrue(any("TASK — implement" in p for p in seen),
                        "thin issue must be attempted with the gate off")
        self.assertEqual(len(gh.calls_of("create_pr")), 1)
        ni = [c for c in gh.calls if c[0] == "add_labels" and "agent:needs-info" in str(c)]
        self.assertEqual(ni, [])

    def test_no_changes_is_silent_retry_not_needs_info(self):
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)

        def idle_agent(prompt, cwd):
            return SimpleNamespace(ok=True, provider_name="p", classification=None,
                                   returncode=0, output_tail="", text="looked around")
        wf.agent_runner = idle_agent
        result = wf.run_cycle()
        rec = wf.state.issue_record("iolite-Team/testrepo#42")
        self.assertEqual(rec.get("failures", 0), 1)
        self.assertTrue(rec.get("failed_until", ""), rec)
        self.assertEqual(gh.calls_of("create_pr"), [])
        ni = [c for c in gh.calls if c[0] == "add_labels" and "agent:needs-info" in str(c)]
        self.assertEqual(ni, [])  # no needs-info label ping
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertFalse(any("no changes" in c for c in comments), comments)
        self.assertTrue(any("moving on" in a for a in result["actions"]))

    def test_run_cycle_releases_worktree_on_early_exit(self):
        # Issue #68: a run_cycle that allocates a per-agent worktree must
        # release it (worktree + scratch branch) on every exit path,
        # including the silent no-changes early return, so allocations
        # do not leak and the task_key is freed for retries.
        from agentic_loop.worktree_alloc import (AllocationRegistry, RELEASED)
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = tmp / "org"
        make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [make_issue(title="fix", body="fix it")]
        alloc_path = tmp / "worktree_allocations.json"
        settings = Settings(repo_root=tmp, env={}, home=home, operator="loop-bot",
                            allow_issue_skip=True, worktree_allocation=True,
                            worktree_allocations=alloc_path)
        state = State(tmp / "state.json")
        wf = Workflow(settings, gh, [], state, log=lambda *a: None)
        def idle_agent(prompt, cwd):
            return SimpleNamespace(ok=True, provider_name="p", classification=None,
                                   returncode=0, output_tail="", text="looked around")
        wf.agent_runner = idle_agent
        wf.run_cycle()
        reg = AllocationRegistry.load(alloc_path)
        self.assertTrue(reg.allocations,
                        "expected a worktree allocation to have been created")
        for a in reg.allocations.values():
            self.assertEqual(a.state, RELEASED,
                             f"allocation not released: {a.agent_id}/{a.task_key}")
            self.assertFalse(Path(a.worktree_path).exists(),
                             f"worktree dir still present after run_cycle: {a.worktree_path}")

    def test_force_retry_after_no_changes_produces_output(self):
        # First agent reply changes nothing; the loop force-reprompts with
        # an escalating "write files now" prompt and the run then works.
        wf, gh, _repo, _s = self._setup()
        calls = []

        def seq_agent(prompt, cwd):
            calls.append(prompt)
            if len(calls) == 1:
                return SimpleNamespace(ok=True, provider_name="p", classification=None,
                                       returncode=0, output_tail="", text="plan only, no edits")
            return fake_agent(prompt, cwd)
        wf.agent_runner = seq_agent
        wf.run_cycle()
        self.assertGreaterEqual(len(calls), 2)
        self.assertTrue(any("FORCE RETRY" in c for c in calls[1:]), calls)
        self.assertEqual(len(gh.calls_of("create_pr")), 1)
        rec = wf.state.issue_record("iolite-Team/testrepo#42")
        self.assertTrue(rec.get("pr_opened"), rec)

    def test_force_retry_after_defer_produces_output(self):
        # A DEFER-only first reply is not accepted when nothing changed:
        # force-retry first, honour DEFER only after retries are exhausted.
        wf, gh, _repo, _s = self._setup()
        calls = []

        def seq_agent(prompt, cwd):
            calls.append(prompt)
            if len(calls) == 1:
                return SimpleNamespace(ok=True, provider_name="p", classification=None,
                                       returncode=0, output_tail="",
                                       text="Cannot do this.\nDEFER: 24h — needs hardware")
            return fake_agent(prompt, cwd)
        wf.agent_runner = seq_agent
        wf.run_cycle()
        self.assertEqual(len(gh.calls_of("create_pr")), 1)
        rec = wf.state.issue_record("iolite-Team/testrepo#42")
        self.assertTrue(rec.get("pr_opened"), rec)
        self.assertFalse(rec.get("deferred_until", ""), rec)

    def test_no_changes_auto_defers_after_max_failures(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"

        def idle_agent(prompt, cwd):
            return SimpleNamespace(ok=True, provider_name="p", classification=None,
                                   returncode=0, output_tail="", text="looked around")
        wf.agent_runner = idle_agent
        for _ in range(3):
            wf.run_cycle()
            wf.state.record_issue(f"{repo}#42", failed_until="")  # cooldown expired
        rec = wf.state.issue_record(f"{repo}#42")
        self.assertTrue(rec.get("deferred_until", ""), rec)
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("Auto-deferred after 3 failed attempts" in c for c in comments),
                        comments)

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
        # successfully addressed feedback is marked seen once and not retried
        self.assertIn("review-r9", wf.state.seen_comments("iolite-Team/testrepo#102"))

    def test_failed_feedback_not_marked_seen_is_retried(self):
        wf, gh, repo_path, _s = self._setup()
        head = "feat/42-add-counter-widget"
        git(repo_path, "checkout", "-b", head)
        (repo_path / "feature.txt").write_text("fixed\n")
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat: work")
        gh.prs["iolite-Team/testrepo"] = [{
            "number": 104, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": head, "base_ref": "development", "html_url": "", "issue_number": 104,
        }]
        gh.reviews[("iolite-Team/testrepo", 104)] = [
            {"id": "r10", "author": "maintainer", "state": "CHANGES_REQUESTED",
             "body": "please add the missing guard"}]
        gh.issues["iolite-Team/testrepo"] = []
        wf.state.data["prs"] = {"iolite-Team/testrepo#104": {"issue_number": 42, "branch": head}}
        wf.pushed: list[str] = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)

        def failing_agent(prompt, cwd):
            return SimpleNamespace(ok=False, provider_name="fake-opencode",
                                   classification=None, returncode=1, output_tail="agent exploded",
                                   text="")
        wf.agent_runner = failing_agent
        wf.run_cycle()
        key = "iolite-Team/testrepo#104"
        # agent failure: feedback must NOT be marked seen -> retried on a later cycle
        self.assertNotIn("review-r10", wf.state.seen_comments(key))
        replies = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any("couldn't get a passing fix" in r for r in replies), replies)
        # no fix was pushed
        self.assertEqual(wf.pushed, [])

    def test_seed_commit_isolated_from_global_signing(self):
        # With global commit.gpgsign=true, the temp repo's seed commit must
        # still be created without relying on host GPG signing configuration.
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp)
        previous_home = os.environ.get("HOME")
        os.environ["HOME"] = str(home)
        try:
            git(home, "config", "--global", "commit.gpgsign", "true")
            git(home, "config", "--global", "user.name", "Global Tester")
            git(home, "config", "--global", "user.email", "[EMAIL_4]")
            repo = make_temp_repo(home)
        finally:
            if previous_home is None:
                os.environ.pop("HOME", None)
            else:
                os.environ["HOME"] = previous_home
        self.assertEqual(
            subprocess.run(["git", "config", "commit.gpgsign"], cwd=repo,
                           capture_output=True, text=True).stdout.strip(),
            "false",
        )
        log = subprocess.run(["git", "log", "--oneline"], cwd=repo,
                             capture_output=True, text=True).stdout
        self.assertIn("seed", log)


    def test_run_cycle_records_idle_status(self):
        # A real cycle leaves a machine-readable "status" section:
        # phase idle + the last cycle's outcome/actions.
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        wf.run_cycle()
        status = wf.state.data.get("status")
        self.assertIsNotNone(status)
        self.assertEqual(status["phase"], "idle")
        self.assertEqual(status["current_work"], "")
        self.assertEqual(status["last_cycle"]["outcome"], "ok")
        self.assertTrue(status["last_cycle"]["actions"])

    def test_dry_run_records_no_status(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        wf.run_cycle(dry_run=True)
        self.assertNotIn("status", wf.state.data)


class TestIssueToPRLifecycle(unittest.TestCase):
    """Issue #6: the deterministic issue -> fresh branch -> commit -> test
    evidence -> PR/draft -> feedback -> approval -> merge/blocked contract."""

    REPO = "iolite-Team/testrepo"
    HEAD = "feat/42-add-counter-widget"
    EVIDENCE = "EXACT-FAILURE-EVIDENCE-4242: AssertionError: expected 'fixed' but was 'broken'"

    def _setup(self, merge_mode="approved", tests_ok=True, test_output="",
               agent=None):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues[self.REPO] = [make_issue()]
        settings = Settings(
            repo_root=Path(tmp), env={}, home=home, operator="loop-bot",
            merge_mode=merge_mode, max_attempts_per_cycle=1,
            max_repair_attempts=0, force_retries=0,
            housekeeping=False, backlog=False)
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      agent_runner=agent or self._coding_agent,
                      log=lambda *a: None)
        # Deterministic, offline test gate; the temp repo's Makefile still
        # makes the discovered command `make test`.
        wf.test_runner = lambda cmd, cwd: (tests_ok, test_output)
        wf.pushed: list[str] = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    @staticmethod
    def _coding_agent(prompt, cwd):
        # A .py change (not a docs-only .md/.txt change) so the test gate is
        # enforced for both the green and red outcomes.
        Path(cwd, "feature.py").write_text("VALUE = 'implemented'\n")
        return SimpleNamespace(ok=True, provider_name="fake-opencode",
                               classification=None, returncode=0,
                               output_tail="", text="done")

    @staticmethod
    def _git_out(repo, *args):
        return subprocess.run(["git", *args], cwd=repo, capture_output=True,
                              text=True, check=True).stdout.strip()

    def _seed_pr_branch(self, repo_path, head=HEAD, content="before\n"):
        git(repo_path, "checkout", "-b", head)
        (repo_path / "feature.txt").write_text(content)
        git(repo_path, "add", "-A")
        git(repo_path, "commit", "-m", "feat(ui): initial work (#42)")

    def _pr_dict(self, number, head=HEAD, draft=False, body=""):
        return {"number": number, "title": "feat(ui): counter (#42)",
                "author": "loop-bot", "head_ref": head, "base_ref": "development",
                "html_url": f"https://example.test/{self.REPO}/pull/{number}",
                "draft": draft, "body": body, "issue_number": number}

    def _track_pr(self, wf, number, head=HEAD):
        wf.state.data.setdefault("prs", {})[f"{self.REPO}#{number}"] = {
            "issue_number": 42, "branch": head}

    # -- outcome 1: issue-only (no PR) -------------------------------------
    def test_issue_only_agent_failure_comments_state_no_pr_no_default_commit(self):
        def dead_agent(prompt, cwd):
            return SimpleNamespace(ok=False, provider_name="fake-opencode",
                                   classification="error", returncode=1,
                                   output_tail="boom", text="")
        wf, gh, repo, _s = self._setup(agent=dead_agent)
        seed = self._git_out(repo, "rev-parse", "development")
        result = wf.run_cycle()
        # No code result -> no branch push, no PR.
        self.assertEqual(gh.calls_of("create_pr"), [])
        self.assertEqual(wf.pushed, [])
        # The loop still cut/checked-out the issue branch, never committed to
        # the default branch, and left an actionable comment + failure state.
        self.assertEqual(self._git_out(repo, "rev-parse", "development"), seed)
        self.assertEqual(self._git_out(repo, "rev-parse", "--abbrev-ref", "HEAD"),
                         self.HEAD)
        self.assertEqual(self._git_out(repo, "log", "--oneline", "development..HEAD"), "")
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("Agent run failed" in c for c in comments), comments)
        rec = wf.state.issue_record(f"{self.REPO}#42")
        self.assertEqual(rec.get("failures"), 1)
        self.assertTrue(rec.get("failed_until"))
        self.assertFalse(result["exhausted"])

    # -- outcome 2: draft (red tests) ---------------------------------------
    def test_draft_outcome_red_tests_opens_draft_with_exact_evidence(self):
        wf, gh, repo, _s = self._setup(tests_ok=False, test_output=self.EVIDENCE)
        seed = self._git_out(repo, "rev-parse", "development")
        wf.run_cycle()
        prs = gh.calls_of("create_pr")
        self.assertEqual(len(prs), 1, gh.calls)
        _kind, _r, title, head, base, draft, _reviewers = prs[0]
        self.assertTrue(draft)
        self.assertEqual(base, "development")
        self.assertEqual(head, self.HEAD)
        self.assertIn("(#42)", title)
        body = gh.created_prs[0]["body"]
        self.assertIn("Closes #42", body)
        self.assertIn("🤖 Agent: fake-opencode · Operator: @loop-bot", body)
        self.assertIn("make test", body)
        self.assertIn("FAIL", body)
        self.assertIn(self.EVIDENCE, body)  # exact evidence retained
        self.assertIn("Draft", body)
        self.assertIn("tests are failing", body)  # blocker retained
        # Commit lives on the feature branch only; development is untouched.
        self.assertEqual(self._git_out(repo, "rev-parse", "development"), seed)
        self.assertIn("(#42)", self._git_out(repo, "log", "--format=%s", head))
        self.assertEqual(wf.pushed, [head])
        rec = wf.state.issue_record(f"{self.REPO}#42")
        self.assertTrue(rec.get("pr_opened"))
        self.assertEqual(rec.get("pr_number"), gh.created_prs[0]["number"])
        self.assertIn("agent:needs-info",
                      [c for c in gh.calls_of("add_labels")][-1][3])

    # -- outcome 3: ready (green tests) -------------------------------------
    def test_ready_outcome_green_opens_normal_pr_with_contract_body(self):
        wf, gh, repo, _s = self._setup(tests_ok=True, test_output="all green")
        seed = self._git_out(repo, "rev-parse", "development")
        wf.run_cycle()
        prs = gh.calls_of("create_pr")
        self.assertEqual(len(prs), 1)
        _kind, _r, title, head, base, draft, _rev = prs[0]
        self.assertFalse(draft)  # green -> normal (ready) PR
        self.assertEqual(base, "development")
        body = gh.created_prs[0]["body"]
        self.assertTrue(body.startswith("Closes #42"))
        self.assertIn("🤖 Agent: fake-opencode · Operator: @loop-bot", body)
        self.assertIn("## Test evidence", body)
        self.assertIn("**PASS**", body)
        self.assertIn("all green", body)
        # No self-merge in the default approved mode.
        self.assertEqual(gh.calls_of("merge_pr"), [])
        self.assertEqual(self._git_out(repo, "rev-parse", "development"), seed)
        self.assertIn("(#42)", self._git_out(repo, "log", "--format=%s", head))
        self.assertTrue(any("review requested" in c[3]
                            for c in gh.calls_of("comment_pr")))

    # -- outcome 4: approved -> merge only after gates ----------------------
    def test_approved_green_pr_merges_in_approved_mode(self):
        wf, gh, repo, _s = self._setup(tests_ok=True, test_output="green")
        self._seed_pr_branch(repo)
        gh.prs[self.REPO] = [self._pr_dict(201)]
        gh.reviews[(self.REPO, 201)] = [
            {"id": "r1", "author": "maintainer", "state": "APPROVED", "body": "lgtm"}]
        gh.issues[self.REPO] = []
        self._track_pr(wf, 201)
        wf.run_cycle()
        self.assertEqual(gh.calls_of("merge_pr"),
                         [("merge_pr", self.REPO, 201, False)])  # not admin
        self.assertTrue(any("merged (squash)" in c[3]
                            for c in gh.calls_of("comment_issue")))
        rec = wf.state.issue_record(f"{self.REPO}#42")
        self.assertEqual(rec.get("merged_pr"), 201)
        self.assertFalse(rec.get("merge_failed"))

    def test_approved_pr_with_red_tests_is_kept_draft_and_not_merged(self):
        wf, gh, repo, _s = self._setup(tests_ok=False, test_output=self.EVIDENCE)
        self._seed_pr_branch(repo)
        gh.prs[self.REPO] = [self._pr_dict(202, draft=False)]
        gh.reviews[(self.REPO, 202)] = [
            {"id": "r2", "author": "maintainer", "state": "APPROVED", "body": "lgtm"}]
        gh.issues[self.REPO] = []
        self._track_pr(wf, 202)
        wf.run_cycle()
        self.assertEqual(gh.calls_of("merge_pr"), [])
        self.assertIn(("mark_pr_draft", self.REPO, 202), gh.calls)
        pr_comments = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any("Not merging" in c and self.EVIDENCE in c
                            for c in pr_comments), pr_comments)
        self.assertEqual(
            wf.state.issue_record(f"{self.REPO}#42").get("merge_blocked"), "tests")

    def test_stale_approval_after_changes_requested_does_not_merge(self):
        # An earlier APPROVED followed by CHANGES_REQUESTED is not a green gate.
        wf, gh, repo, _s = self._setup(tests_ok=True)
        self._seed_pr_branch(repo)
        gh.prs[self.REPO] = [self._pr_dict(203)]
        gh.reviews[(self.REPO, 203)] = [
            {"id": "r3", "author": "maintainer", "state": "APPROVED", "body": "ok"},
            {"id": "r4", "author": "maintainer", "state": "CHANGES_REQUESTED",
             "body": "please rework"}]
        gh.issues[self.REPO] = []
        self._track_pr(wf, 203)
        wf.run_cycle()
        self.assertEqual(gh.calls_of("merge_pr"), [])

    # -- outcome 5: merge failure -> comment + state, no silent abandon ----
    def test_merge_failure_comments_and_records_state(self):
        wf, gh, repo, _s = self._setup(tests_ok=True, test_output="green")
        self._seed_pr_branch(repo)
        gh.prs[self.REPO] = [self._pr_dict(204)]
        gh.reviews[(self.REPO, 204)] = [
            {"id": "r5", "author": "maintainer", "state": "APPROVED", "body": "lgtm"}]
        gh.issues[self.REPO] = []
        self._track_pr(wf, 204)

        def failing_merge(*a, **k):
            raise GhError("gh pr merge failed: conflict")
        gh.merge_pr = failing_merge
        result = wf.run_cycle()  # must not raise
        self.assertEqual(len(gh.calls_of("merge_pr")), 0)  # fake replaced; call attempted
        pr_comments = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any("Merge failed" in c and "conflict" in c
                            and "maintainer" in c for c in pr_comments), pr_comments)
        rec = wf.state.issue_record(f"{self.REPO}#42")
        self.assertTrue(rec.get("merge_failed"))
        self.assertIn("conflict", rec.get("merge_error", ""))
        self.assertNotIn("merged_pr", rec)
        self.assertTrue(any("merge failed" in a for a in result["actions"]))

    # -- PR feedback stays on the same PR branch ---------------------------
    def test_green_feedback_fix_pushes_same_branch_and_marks_draft_ready(self):
        wf, gh, repo, _s = self._setup(tests_ok=True, test_output="feedback green")
        self._seed_pr_branch(repo, content="before\n")
        gh.prs[self.REPO] = [self._pr_dict(301, draft=True)]
        gh.reviews[(self.REPO, 301)] = [
            {"id": "r7", "author": "maintainer", "state": "CHANGES_REQUESTED",
             "body": "please add the guard"}]
        gh.issues[self.REPO] = []
        self._track_pr(wf, 301)
        wf.run_cycle()
        # No new PR; the fix is committed and pushed to the existing head.
        self.assertEqual(gh.calls_of("create_pr"), [])
        self.assertEqual(wf.pushed, [self.HEAD])
        self.assertIn(("mark_pr_ready", self.REPO, 301), gh.calls)
        replies = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any("Addressed feedback" in c for c in replies), replies)
        self.assertIn("review-r7", wf.state.seen_comments(f"{self.REPO}#301"))
        # The feedback commit really landed on the PR branch.
        self.assertIn("address PR feedback",
                      self._git_out(repo, "log", "--format=%s", self.HEAD))

    def test_red_feedback_fix_preserves_draft_with_evidence_and_retries(self):
        wf, gh, repo, _s = self._setup(tests_ok=False, test_output=self.EVIDENCE)
        self._seed_pr_branch(repo, content="before\n")
        gh.prs[self.REPO] = [self._pr_dict(302, draft=False)]
        gh.reviews[(self.REPO, 302)] = [
            {"id": "r8", "author": "maintainer", "state": "CHANGES_REQUESTED",
             "body": "guard missing"}]
        gh.issues[self.REPO] = []
        self._track_pr(wf, 302)
        wf.run_cycle()
        self.assertEqual(gh.calls_of("create_pr"), [])
        self.assertEqual(wf.pushed, [self.HEAD])  # red repair preserved on PR branch
        self.assertIn(("mark_pr_draft", self.REPO, 302), gh.calls)
        replies = [c[3] for c in gh.calls_of("comment_pr")]
        self.assertTrue(any(self.EVIDENCE in c and "draft" in c.lower()
                            for c in replies), replies)
        # Not marked seen -> the same feedback is retried next cycle.
        self.assertNotIn("review-r8", wf.state.seen_comments(f"{self.REPO}#302"))

    # -- later cycles: existing PR is reused, never duplicated --------------
    def test_existing_pr_is_reused_across_cycles_without_duplicate(self):
        wf, gh, _repo, _s = self._setup(tests_ok=True)
        issue = gh.issues[self.REPO][0]
        head = branch_name(issue)
        gh.prs[self.REPO] = [self._pr_dict(401, head=head, body="Closes #42")]
        first = wf.run_cycle()
        second = wf.run_cycle()  # later cycle: same issue + same open PR
        self.assertEqual(gh.calls_of("create_pr"), [])
        self.assertEqual(wf.pushed, [])
        rec = wf.state.issue_record(f"{self.REPO}#42")
        self.assertTrue(rec.get("pr_opened"))
        self.assertEqual(rec.get("pr_number"), 401)
        for result in (first, second):
            self.assertTrue(any("existing PR #401" in a for a in result["actions"]),
                            result["actions"])

    # -- branch safety / remote tracking ------------------------------------
    def test_assert_coding_branch_refuses_default_branch(self):
        wf, _gh, repo, _s = self._setup()
        with self.assertRaises(workflow_mod.WorkflowError):
            wf._assert_coding_branch(repo, self.HEAD, "development")
        git(repo, "checkout", "-b", self.HEAD)
        wf._assert_coding_branch(repo, self.HEAD, "development")  # no raise

    def test_checkout_tracks_existing_remote_pr_branch(self):
        wf, _gh, repo, _s = self._setup()
        # Build a PR branch with a commit, expose it as a remote-tracking ref
        # (as `git fetch origin` would), then drop the local branch.
        git(repo, "checkout", "-b", self.HEAD)
        (repo / "pr_work.txt").write_text("from-pr\n")
        git(repo, "add", "-A")
        git(repo, "commit", "-m", "feat(ui): pr work (#42)")
        pr_sha = self._git_out(repo, "rev-parse", "HEAD")
        git(repo, "update-ref", f"refs/remotes/origin/{self.HEAD}", pr_sha)
        git(repo, "checkout", "development")
        git(repo, "branch", "-D", self.HEAD)
        wf._checkout_branch(repo, self.HEAD, "development")
        self.assertEqual(self._git_out(repo, "rev-parse", "--abbrev-ref", "HEAD"),
                         self.HEAD)
        self.assertEqual(self._git_out(repo, "rev-parse", "HEAD"), pr_sha)
        self.assertTrue((repo / "pr_work.txt").exists())

    # -- PR creation failure leaves comment + state -------------------------
    def test_pr_creation_failure_comments_and_records_state(self):
        wf, gh, _repo, _s = self._setup(tests_ok=True)
        attempts = []

        def failing_create(*a, **k):
            attempts.append(1)
            raise GhError("gh pr create failed: HTTP 500")
        gh.create_pr = failing_create
        wf.run_cycle()
        self.assertEqual(len(attempts), 1)
        self.assertEqual(wf.pushed, [self.HEAD])  # code was pushed first
        comments = [c[3] for c in gh.calls_of("comment_issue")]
        self.assertTrue(any("pull-request creation" in c and "HTTP 500" in c
                            for c in comments), comments)
        rec = wf.state.issue_record(f"{self.REPO}#42")
        self.assertEqual(rec.get("lifecycle_blocked"), "pull-request creation")
        self.assertIn("HTTP 500", rec.get("lifecycle_error", ""))

class TestMaintenancePrompts(unittest.TestCase):
    def test_possible_issues_prompt_requires_duplicate_check_and_safe_scope(self):
        prompt = build_possible_issues_prompt("agentic-loop")
        self.assertIn("Do not invent work", prompt)
        self.assertIn("avoid duplicates", prompt.lower())
        self.assertIn("Never expose `.env` values or secrets", prompt)

    def test_issue_tagging_prompt_contains_current_issues_and_milestones(self):
        prompt = build_issue_tagging_prompt(
            "agentic-loop",
            [{"number": 42, "title": "Add cleanup prompt", "labels": ["enhancement"], "milestone": None}],
            [{"title": "v1.1.0"}],
            ["bug", "enhancement", "priority: high", "documentation"],
        )
        self.assertIn("#42: Add cleanup prompt", prompt)
        self.assertIn("v1.1.0", prompt)
        self.assertIn("priority: high", prompt)
        self.assertIn("Add only existing labels", prompt)

    def test_issue_cleanup_prompt_is_conservative(self):
        prompt = build_issue_cleanup_prompt("agentic-loop")
        self.assertIn("conservative", prompt.lower())
        self.assertIn("Do not close issues", prompt)
        self.assertIn("Never commit or push secrets", prompt)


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

    def test_explicit_env_mapping_is_hermetic_against_process_environment(self):
        # The loop daemon exports LOOP_ACTIVITY_* into the test process. An
        # explicitly injected env mapping must stay authoritative so tests do
        # not depend on ambient variables (regression for from_env overlay).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "activities.ini").write_text(
                "[coding]\nopencode-openrouter\n[comment_reply]\nopencode-groq\n")
            polluted = {
                "LOOP_ACTIVITY_CODING": "opencode-opencode",
                "LOOP_ACTIVITY_COMMENT_REPLY": "opencode-opencode",
            }
            with mock.patch.dict(os.environ, polluted, clear=False):
                s = Settings.from_env(root, env={"LOOP_ACTIVITY_CODING": "opencode-groq"})
            self.assertEqual(s.activity_routes["coding"], [("opencode-groq", "")])
            # Keys absent from the injected mapping still come from the ini.
            self.assertEqual(s.activity_routes["comment_reply"], [("opencode-groq", "")])

    def test_default_routes_include_ollama_in_text_activities(self):
        settings = Settings(repo_root=Path("/tmp"), env={})
        self.assertEqual(
            settings.activity_routes["comment_reply"][2][0], "opencode-ollama")
        self.assertEqual(
            settings.activity_routes["issue_triage"][2][0], "opencode-ollama")
        self.assertEqual(
            settings.activity_routes["issue_creation"][3][0], "opencode-ollama")
        # Ollama is not in strong-model (coding/repair/pr_feedback) routes.
        for act in ("coding", "repair", "pr_feedback"):
            toks = [t for t, _m in settings.activity_routes[act]]
            self.assertFalse(any("ollama" in t for t in toks), f"{act} must not include ollama: {toks}")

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
        self.assertEqual(settings.handoff_timeout_seconds, 86400)
        root = Path(tempfile.mkdtemp())
        (root / ".env").write_text("LOOP_HANDOFF_TIMEOUT_SECONDS=3600\n")
        env_settings = Settings.from_env(root)
        self.assertEqual(env_settings.handoff_timeout_seconds, 3600)


class TestIssuePreferencePolicy(unittest.TestCase):
    """Issue-routing preference/exclusion policy (issue #22)."""

    def _setup(self, **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        home.mkdir(parents=True)
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", **overrides)
        gh = FakeGitHub()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = []
        logs: list[str] = []
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      log=lambda *a: logs.append(" ".join(map(str, a))))
        return wf, gh, repo, logs

    def _issue(self, number: int, labels: list[str], created_at: str) -> dict:
        return make_issue(number=number, labels=labels,
                          created_at=created_at, updated_at=created_at)

    def test_empty_policy_preserves_priority_order(self):
        # No preference policy: critical > high > medium > low > none,
        # then oldest — exactly as before.
        wf, gh, repo, _logs = self._setup()
        low_old = self._issue(1, ["priority: low"], "2026-01-01T00:00:00Z")
        high_new = self._issue(2, ["priority: high"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [low_old, high_new]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_preferred_labels_sort_ahead_of_priority(self):
        # A preferred (low-priority) issue beats a non-preferred critical one:
        # the preferred policy explicitly overrides the priority order.
        wf, gh, repo, _logs = self._setup(label_preferred=["bug"])
        low_pref = self._issue(1, ["priority: low", "bug"], "2026-01-01T00:00:00Z")
        crit = self._issue(2, ["priority: critical"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [low_pref, crit]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 1)

    def test_preferred_label_order_matters(self):
        # Ordered preferences: the first listed matching label wins.
        wf, gh, repo, _logs = self._setup(label_preferred=["bug", "enhancement"])
        enh = self._issue(1, ["priority: low", "enhancement"], "2026-01-01T00:00:00Z")
        bug = self._issue(2, ["priority: low", "bug"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [enh, bug]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_excluded_labels_are_ineligible(self):
        # An excluded ("least-preferred") label makes the issue ineligible even
        # though it has the highest priority.
        wf, gh, repo, _logs = self._setup(allow_issue_skip=True, label_least_preferred=["stale"])
        crit_excluded = self._issue(1, ["priority: critical", "stale"], "2026-01-01T00:00:00Z")
        low_ok = self._issue(2, ["priority: low"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [crit_excluded, low_ok]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_all_excluded_returns_none(self):
        wf, gh, repo, _logs = self._setup(allow_issue_skip=True, label_least_preferred=["stale"])
        gh.issues[repo] = [self._issue(1, ["priority: critical", "stale"],
                                       "2026-01-01T00:00:00Z")]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertIsNone(wf._pick_issue(repo, "loop-bot", now=now))

    def test_excluded_issue_skipped_even_when_loop_assigned(self):
        # Excluded labels override resume-my-own: a loop-assigned but excluded
        # issue is not forced; the loop falls to an eligible issue instead.
        wf, gh, repo, _logs = self._setup(allow_issue_skip=True, label_least_preferred=["stale"])
        mine_excluded = self._issue(1, ["priority: low", "stale"], "2026-01-01T00:00:00Z")
        mine_excluded["assignees"] = ["loop-bot"]
        other_ok = self._issue(2, ["priority: high"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [mine_excluded, other_ok]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_tie_breaking_picks_oldest_eligible(self):
        # Same priority and no preferred match -> oldest created_at wins.
        wf, gh, repo, _logs = self._setup()
        newer = self._issue(1, ["priority: medium"], "2026-01-10T00:00:00Z")
        older = self._issue(2, ["priority: medium"], "2026-01-05T00:00:00Z")
        gh.issues[repo] = [newer, older]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_fallback_when_no_issue_matches_preferred(self):
        # Preferred policy set but nothing matches -> fall back to the normal
        # priority/date ordering, never forcing a stale or disallowed assignee.
        wf, gh, repo, _logs = self._setup(label_preferred=["bug"])
        low_old = self._issue(1, ["priority: low"], "2026-01-01T00:00:00Z")
        high_new = self._issue(2, ["priority: high"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [low_old, high_new]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_dry_run_reports_policy_and_ranking_reason(self):
        wf, gh, repo, logs = self._setup(label_preferred=["bug"],
                                          label_least_preferred=["stale"])
        low_pref = self._issue(1, ["priority: low", "bug"], "2026-01-01T00:00:00Z")
        crit = self._issue(2, ["priority: critical"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [low_pref, crit]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        picked = wf._pick_issue(repo, "loop-bot", now=now, dry_run=True)
        self.assertIsNotNone(picked)
        self.assertEqual(picked["number"], 1)
        text = "\n".join(logs)
        self.assertIn("issue-pick policy", text)
        self.assertIn("preferred=bug", text)
        self.assertIn("excluded=stale", text)
        self.assertIn("preferred: bug", text)
        self.assertIn("priority=low", text)

    def test_issue_linked_by_open_pr_body_is_skipped(self):
        # An issue already referenced by an open PR ("Closes #N" in the PR
        # body, from any loop instance) is not re-picked when the
        # issue-skip policy is on — the PR-feedback path owns it instead.
        wf, gh, repo, _logs = self._setup(allow_issue_skip=True)
        linked = self._issue(1, ["priority: critical"], "2026-01-01T00:00:00Z")
        free = self._issue(2, ["priority: low"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [linked, free]
        gh.prs[repo] = [{"number": 90, "body": "Closes #1", "head_ref": "fix/90-other"}]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_issue_linked_by_open_pr_branch_is_skipped(self):
        # A <type>/<N>-... head branch links the same issue even when the
        # PR body carries no Closes ref.
        wf, gh, repo, _logs = self._setup(allow_issue_skip=True)
        linked = self._issue(1, ["priority: critical"], "2026-01-01T00:00:00Z")
        free = self._issue(2, ["priority: low"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [linked, free]
        gh.prs[repo] = [{"number": 91, "body": "", "head_ref": "feat/1-counter-ui"}]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 2)

    def test_pr_linked_issue_not_skipped_when_skip_policy_off(self):
        # Default behaviour is unchanged: with LOOP_ALLOW_ISSUE_SKIP off,
        # a PR-linked issue remains pickable on its normal ranking.
        wf, gh, repo, _logs = self._setup()
        linked = self._issue(1, ["priority: critical"], "2026-01-01T00:00:00Z")
        free = self._issue(2, ["priority: low"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [linked, free]
        gh.prs[repo] = [{"number": 90, "body": "Closes #1", "head_ref": "fix/1-x"}]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 1)

    def test_all_pr_linked_issues_returns_none(self):
        wf, gh, repo, _logs = self._setup(allow_issue_skip=True)
        gh.issues[repo] = [self._issue(1, ["priority: critical"], "2026-01-01T00:00:00Z")]
        gh.prs[repo] = [{"number": 90, "body": "fixes #1", "head_ref": "fix/90-other"}]
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertIsNone(wf._pick_issue(repo, "loop-bot", now=now))

    def test_pr_enrichment_failure_fails_open(self):
        # PR enrichment must never break picking: if listing open PRs
        # fails, the issue is still picked (and the failure is logged).
        wf, gh, repo, logs = self._setup(allow_issue_skip=True)
        linked = self._issue(1, ["priority: critical"], "2026-01-01T00:00:00Z")
        free = self._issue(2, ["priority: low"], "2026-01-10T00:00:00Z")
        gh.issues[repo] = [linked, free]

        def boom(_repo):
            raise RuntimeError("boom")

        gh.list_open_prs = boom
        now = datetime(2026, 1, 20, tzinfo=timezone.utc)
        self.assertEqual(wf._pick_issue(repo, "loop-bot", now=now)["number"], 1)
        self.assertIn("PR-link enrichment failed", "\n".join(logs))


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

    def test_item_covered_duplicates_and_rephrasing(self):
        dup = "Benchmark counter, todo, and form programs with token counts"
        self.assertTrue(item_covered(dup, [dup]))                       # exact
        self.assertTrue(item_covered(dup, [dup.replace(",", " ")]))      # punctuation-only diff
        self.assertTrue(item_covered(dup, ["benchmark counter todo and form programs with token counts here"]))  # reworded tail
        self.assertFalse(item_covered("Add retry logic to client", ["Add caching layer to server"]))

    def test_seed_backlog_no_duplicate_when_exists(self):
        wf, gh, repo_path, _s = self._setup()
        repo = f"{wf.s.org}/{wf.s.backlog_repo}"
        roadmap = wf.s.home / wf.s.backlog_repo / "docs" / "ROADMAP.md"
        roadmap.parent.mkdir(parents=True, exist_ok=True)
        roadmap.write_text("- [ ] Benchmark counter, todo, and form programs with token counts\n")
        gh.issues.setdefault(repo, []).append(
            make_issue(number=169, title="Benchmark counter, todo, and form programs with token counts"))
        wf.draft_issue = lambda prompt, repo_name: (
            "Benchmark counter, todo, and form programs with token counts", "body")
        wf._seed_backlog(dry=False)
        self.assertEqual([c for c in gh.calls if c[0] == "create_issue"], [])

    def test_seed_backlog_self_heal_closes_new_duplicate(self):
        wf, gh, repo_path, _s = self._setup()
        repo = f"{wf.s.org}/{wf.s.backlog_repo}"
        roadmap = wf.s.home / wf.s.backlog_repo / "docs" / "ROADMAP.md"
        roadmap.parent.mkdir(parents=True, exist_ok=True)
        roadmap.write_text("- [ ] Benchmark counter, todo, and form programs with token counts\n")
        gh.next_issue = 169  # the created seed will be #170
        dup_title = "Benchmark counter, todo, and form programs with token counts"
        created = {"v": False}
        orig_create = gh.create_issue
        def create_and_flag(*a, **k):
            created["v"] = True
            return orig_create(*a, **k)
        gh.create_issue = create_and_flag
        def listing(r):
            # pre-create: no duplicate visible; post-create: a concurrent lower-numbered #169 exists
            return [make_issue(number=169, title=dup_title)] if created["v"] else []
        gh.list_open_issues = listing
        wf.draft_issue = lambda prompt, repo_name: (dup_title, "body")
        wf._seed_backlog(dry=False)
        closes = [c for c in gh.calls if c[0] == "close_issue"]
        self.assertIn(("close_issue", repo, 170), gh.calls, f"expected #170 closed as duplicate, got {closes}")

    def test_branch_ahead_detects_prior_commits(self):
        wf, gh, repo_path, _s = self._setup()
        def git(*a):
            subprocess.run(["git", *a], cwd=repo_path, check=True, capture_output=True)
        git("checkout", "-b", "feat/1-x")
        (repo_path / "f.txt").write_text("x")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", "work")
        self.assertTrue(wf._branch_ahead(repo_path, "feat/1-x", "development"))
        self.assertFalse(wf._branch_ahead(repo_path, "development", "development"))

    def test_no_progress_guard_blocks_when_branch_ahead(self):
        wf, gh, repo_path, _s = self._setup()
        # Disable worktrees so agent_cwd == cwd (the temp repo) and the guard
        # exercises the branch-ahead path directly.
        wf.s.worktree_allocation = False
        wf._alloc_path = None
        wf._worktree_enabled = False
        from agentic_loop.workflow import branch_name
        repo = "iolite-Team/testrepo"
        issue = make_issue(number=77, title="Add thing", body="x" * 300)
        gh.issues[repo] = [issue]
        base = wf.gh.repo_default_branch(repo) or "development"
        branch = branch_name(issue)
        def git(*a):
            subprocess.run(["git", *a], cwd=repo_path, check=True, capture_output=True)
        git("checkout", "-b", branch)
        (repo_path / "f.txt").write_text("x")
        git("add", "-A")
        git("-c", "user.name=t", "-c", "user.email=t@e", "commit", "-m", "prior work")
        # Agent runs but produces no changes; the branch already has prior commits.
        wf._agent_and_test = lambda *a, **k: {
            "agent_ok": True, "changed": False, "provider": "p",
            "test_cmd": None, "tests_ok": None, "agent_text": "", "output": {}}
        action, kind = wf._process_issue(repo, "testrepo", issue, "loop-bot", dry=False)
        self.assertEqual(kind, "blocked")
        self.assertIn("no new changes", action)
        # Not a failure: no issue-closing / failure cooldown from this path.
        self.assertFalse([c for c in gh.calls if c[0] == "close_issue"])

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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        wf.state.record_issue(f"{repo}#42", deferred_until="2099-01-01T00:00:00Z")
        self.assertIsNone(wf._pick_issue(repo, "loop-bot"))
        wf.state.record_issue(f"{repo}#42", deferred_until="2020-01-01T00:00:00Z")
        picked = wf._pick_issue(repo, "loop-bot")
        self.assertIsNotNone(picked)
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("deferred_until", ""), "")

    def test_agent_defer_marker(self):
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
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


# ---------------------------------------------------------------------------
# Agent-to-agent handoffs (issue #10)
# ---------------------------------------------------------------------------

class TestHandoffParsing(unittest.TestCase):
    def test_agent_issue_operator_and_cross_repo_targets(self):
        self.assertEqual(
            parse_handoff_command("/handoff @alice help with parser (iolite-core#17)"),
            {"target": "alice", "target_type": "agent",
             "what": "help with parser (iolite-core#17)", "raw": "@alice"})
        self.assertEqual(parse_handoff_command("/handoff @alice: go fix it")["target"], "alice")
        self.assertEqual(
            parse_handoff_command("/handoff #17 need the spec"),
            {"target": "#17", "target_type": "issue", "what": "need the spec", "raw": "#17"})
        self.assertEqual(
            parse_handoff_command("/handoff iolite-Team/iolite-core#42 review this")["target"],
            "iolite-Team/iolite-core#42")
        self.assertEqual(parse_handoff_command("/handoff Operator approve the design")["target"],
                         "operator")
        self.assertEqual(parse_handoff_command("/handoff Operator approve the design")["target_type"],
                         "operator")

    def test_invalid_inputs_return_none(self):
        self.assertIsNone(parse_handoff_command("can you handoff this to alice?"))
        self.assertIsNone(parse_handoff_command("/handoff"))
        self.assertIsNone(parse_handoff_command("/handoff @"))
        self.assertIsNone(parse_handoff_command(""))

    def test_reply_and_cancel_parsing(self):
        self.assertEqual(
            parse_handoff_reply("/handoff-reply h-9 done, here it is"),
            ("h-9", "done, here it is"))
        self.assertEqual(parse_handoff_reply("/handoff-reply h-9"), ("h-9", ""))
        self.assertIsNone(parse_handoff_reply("/handoff h-9"))
        self.assertIsNone(parse_handoff_reply(""))
        self.assertEqual(parse_handoff_cancel("/handoff-cancel h-9"), "h-9")
        self.assertIsNone(parse_handoff_cancel("/handoff h-9"))


class TestHandoffQueue(unittest.TestCase):
    def _state(self):
        return State(Path(tempfile.mkdtemp()) / "state.json")

    def test_create_persists_queued_record(self):
        state = self._state()
        q = HandoffQueue(state)
        rec = q.create("iolite-Team/testrepo#42", "alice", "agent", "help", "bob", now=100.0)
        self.assertEqual(rec["status"], "queued")
        self.assertEqual(rec["source"], "iolite-Team/testrepo#42")
        self.assertEqual(rec["target"], "alice")
        self.assertEqual(rec["target_type"], "agent")
        self.assertEqual(rec["requester"], "bob")
        self.assertEqual(rec["what"], "help")
        self.assertIsNone(rec["delivered_at"])
        self.assertIsNone(rec["replied_at"])
        state2 = State(state.path)
        self.assertEqual(len(state2.data["handoffs"]), 1)

    def test_dedup_returns_existing_open_record(self):
        state = self._state()
        q = HandoffQueue(state)
        first = q.create("r#1", "@a", "agent", "help", "bob")
        second = q.create("r#1", "@a", "agent", "help", "bob")
        self.assertIs(second, first)
        self.assertEqual(len(state.data["handoffs"]), 1)

    def test_terminal_records_are_not_deduped(self):
        state = self._state()
        q = HandoffQueue(state)
        rec = q.create("r#1", "@a", "agent", "help", "bob")
        q.cancel(rec["id"])
        again = q.create("r#1", "@a", "agent", "help", "bob")
        self.assertIsNot(again, rec)
        self.assertEqual(again["status"], "queued")
        self.assertEqual(len(state.data["handoffs"]), 2)

    def test_deliver_and_mark_done(self):
        state = self._state()
        q = HandoffQueue(state)
        rec = q.create("r#1", "#2", "issue", "x", "bob")
        q.deliver(rec["id"], comment_id="c7")
        rec = q.by_id(rec["id"])
        self.assertEqual(rec["status"], "delivered")
        self.assertIn("c7", rec["notified_comment_ids"])
        q.mark_done(rec["id"], "thanks")
        rec = q.by_id(rec["id"])
        self.assertEqual(rec["status"], "done")
        self.assertEqual(rec["reply"], "thanks")
        q.mark_done(rec["id"], "nope")  # idempotent
        self.assertEqual(q.by_id(rec["id"])["reply"], "thanks")

    def test_cancel(self):
        state = self._state()
        q = HandoffQueue(state)
        rec = q.create("r#1", "@a", "agent", "x", "bob")
        q.cancel(rec["id"])
        self.assertEqual(q.by_id(rec["id"])["status"], "cancelled")
        self.assertEqual(q.by_id(rec["id"])["reply"], "cancelled")

    def test_expire_stale(self):
        state = self._state()
        q = HandoffQueue(state)
        rec = q.create("r#1", "@a", "agent", "x", "bob", now=100.0)
        self.assertEqual(q.expire_stale(3600, now=1000.0), [])
        self.assertEqual(q.by_id(rec["id"])["status"], "queued")
        timed_out = q.expire_stale(3600, now=100 + 3600 + 1)
        self.assertEqual(len(timed_out), 1)
        self.assertEqual(q.by_id(rec["id"])["status"], "timed_out")
        state2 = State(state.path)
        self.assertEqual(state2.data["handoffs"][0]["status"], "timed_out")

    def test_ids_unique_within_same_millisecond(self):
        state = self._state()
        q = HandoffQueue(state)
        a = q.create("r#1", "alice", "agent", "one", "bob", now=100.0)
        b = q.create("r#1", "carol", "agent", "two", "bob", now=100.0)
        self.assertNotEqual(a["id"], b["id"])
        self.assertEqual(len({h["id"] for h in q.handoffs()}), 2)

    def test_terminal_states_do_not_overwrite_each_other(self):
        state = self._state()
        q = HandoffQueue(state)
        rec = q.create("r#1", "alice", "agent", "x", "bob")
        q.cancel(rec["id"])
        q.mark_done(rec["id"], "late reply")
        self.assertEqual(q.by_id(rec["id"])["status"], "cancelled")
        self.assertEqual(q.by_id(rec["id"])["reply"], "cancelled")
        rec2 = q.create("r#1", "carol", "agent", "y", "bob")
        q.mark_done(rec2["id"], "done")
        q.cancel(rec2["id"])
        self.assertEqual(q.by_id(rec2["id"])["status"], "done")
        self.assertEqual(q.by_id(rec2["id"])["reply"], "done")


class TestHandoffWorkflow(unittest.TestCase):
    def _setup(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [
            make_issue(number=42, title="Source issue", body="source body"),
            make_issue(number=11, title="Target issue", body="target body"),
            make_issue(number=9, title="Bob's issue", assignees=["bob"],
                       labels=["agent:working"],
                       updated_at="2026-01-05T00:00:00Z"),
        ]
        settings = Settings(repo_root=Path(tmp), env={}, home=home, operator="loop-bot")
        state = State(Path(tmp) / "state.json")
        wf = Workflow(settings, gh, [], state, agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh

    def _init_cursor(self, wf, repo, number):
        wf.gh.issue_comments_map.setdefault((repo, number), [])
        wf.state.record_issue(f"{repo}#{number}", handoff_comment_cursor=0)

    def test_first_sight_does_not_replay_existing_handoff(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "alice",
             "body": "/handoff #11 need the spec",
             "created_at": "2026-01-01T00:00:00Z"}]
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        # first sight starts the cursor at now: history is not replayed
        self.assertEqual(wf.queue.by_source(f"{repo}#42"), [])
        self.assertEqual(wf.state.issue_record(f"{repo}#42").get("handoff_comment_cursor"), 1)
        self.assertEqual(
            [c for c in gh.calls_of("comment_issue") if "Handoff queued" in c[3]], [])

    def test_handoff_command_queues_and_acks(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "alice",
             "body": "/handoff @bob help with parser (iolite-core#17)",
             "created_at": "2026-01-01T00:00:00Z"}]
        self._init_cursor(wf, repo, 42)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        recs = wf.queue.by_source(f"{repo}#42")
        self.assertEqual(len(recs), 1)
        rec = recs[0]
        self.assertEqual(rec["status"], "queued")
        self.assertEqual(rec["target"], "bob")
        self.assertEqual(rec["target_type"], "agent")
        self.assertEqual(rec["requester"], "alice")
        self.assertIn("iolite-core#17", rec["what"])
        acks = [c for c in gh.calls_of("comment_issue") if c[2] == 42 and "Handoff queued" in c[3]]
        self.assertEqual(len(acks), 1)
        self.assertIn("@bob", acks[0][3])
        self.assertIn("iolite-core#17", acks[0][3])
        self.assertIn("queued", acks[0][3])
        # cursor advanced: re-scan posts nothing new
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        acks_after = [c for c in gh.calls_of("comment_issue") if c[2] == 42
                      and "Handoff queued" in c[3]]
        self.assertEqual(len(acks_after), 1)

    def test_duplicate_handoff_no_duplicate_record_or_ack(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        body = "/handoff @bob help with parser (iolite-core#17)"
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "alice", "body": body, "created_at": "2026-01-01T00:00:00Z"},
            {"id": "2", "author": "alice", "body": body, "created_at": "2026-01-01T00:01:00Z"},
        ]
        self._init_cursor(wf, repo, 42)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(len(wf.queue.by_source(f"{repo}#42")), 1)
        acks = [c for c in gh.calls_of("comment_issue") if c[2] == 42 and "Handoff queued" in c[3]]
        self.assertEqual(len(acks), 1, acks)

    def test_delivery_posts_notification_on_target_thread(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "#11", "issue", "need the parser spec", "alice")
        wf._deliver_handoffs(["iolite-Team/testrepo"], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        notifs = [c for c in gh.calls_of("comment_issue") if c[2] == 11
                  and "Handoff" in c[3] and "awaiting your reply" in c[3]]
        self.assertEqual(len(notifs), 1)
        self.assertIn("need the parser spec", notifs[0][3])
        self.assertIn("alice asks", notifs[0][3])
        # delivered -> not redelivered
        wf._deliver_handoffs(["iolite-Team/testrepo"], "loop-bot", dry=False)
        notifs_again = [c for c in gh.calls_of("comment_issue") if c[2] == 11
                        and "Handoff" in c[3] and "awaiting your reply" in c[3]]
        self.assertEqual(len(notifs_again), 1)

    def test_delivery_to_agent_with_active_issue(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "bob", "agent", "look at the parser", "alice")
        wf._deliver_handoffs(["iolite-Team/testrepo"], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        notifs = [c for c in gh.calls_of("comment_issue") if c[2] == 9
                  and "Handoff" in c[3]]
        self.assertEqual(len(notifs), 1)
        self.assertIn("@bob", notifs[0][3])
        self.assertIn("delivered on @bob", notifs[0][3])

    def test_delivery_to_agent_without_active_issue_stays_queued(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        wf.queue.create(f"{repo}#42", "carol", "agent", "help", "alice")
        wf._deliver_handoffs(["iolite-Team/testrepo"], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_source(f"{repo}#42")[0]["status"], "queued")
        self.assertEqual(
            [c for c in gh.calls_of("comment_issue") if "awaiting your reply" in c[3]], [])

    def test_reply_posted_back_on_source(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "bob", "agent", "look at the parser", "alice")
        wf._deliver_handoffs(["iolite-Team/testrepo"], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        # bob replies on the target thread (#9) after tracking started there
        self._init_cursor(wf, repo, 9)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)  # init cursors
        gh.issue_comments_map[(repo, 9)] = [
            {"id": "5", "author": "bob",
             "body": "/handoff-reply %s done deal" % rec["id"],
             "created_at": "2026-01-06T00:00:00Z"}]
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "done")
        self.assertEqual(wf.queue.by_id(rec["id"])["reply"], "done deal")
        replies = [c for c in gh.calls_of("comment_issue") if c[2] == 42
                   and "is done" in c[3] and "done deal" in c[3]]
        self.assertEqual(len(replies), 1)
        self.assertIn("@bob", replies[0][3])

    def test_cancel(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "bob", "agent", "look at the parser", "alice")
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "alice",
             "body": "/handoff-cancel %s" % rec["id"],
             "created_at": "2026-01-01T00:00:00Z"}]
        self._init_cursor(wf, repo, 42)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "cancelled")
        cancels = [c for c in gh.calls_of("comment_issue") if c[2] == 42 and "cancelled" in c[3]]
        self.assertEqual(len(cancels), 1)

    def test_timeout_expires_old_handoff(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        wf.queue.create(f"{repo}#42", "#11", "issue", "need spec", "alice", now=100.0)
        wf._expire_handoffs("loop-bot", dry=False)
        recs = wf.queue.by_source(f"{repo}#42")
        self.assertEqual(recs[0]["status"], "timed_out")
        notes = [c for c in gh.calls_of("comment_issue") if c[2] == 42 and "timed out" in c[3]]
        self.assertEqual(len(notes), 1)
        # still persisted, not lost
        self.assertEqual(len(wf.queue.handoffs()), 1)

    def test_handoff_not_lost_on_provider_exhaustion(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "alice", "body": "/handoff #11 need help",
             "created_at": "2026-01-01T00:00:00Z"}]
        self._init_cursor(wf, repo, 42)

        def dying_agent(prompt, cwd):
            raise workflow_mod.AllProvidersExhausted(["p1"])
        wf.agent_runner = dying_agent
        result = wf.run_cycle()
        self.assertTrue(result["exhausted"])
        recs = wf.queue.by_source(f"{repo}#42")
        self.assertTrue(recs, "handoff record must survive provider exhaustion")
        self.assertIn(recs[0]["status"], ("queued", "delivered"))
        notifs = [c for c in gh.calls_of("comment_issue") if c[2] == 11
                  and "Handoff" in c[3] and "awaiting your reply" in c[3]]
        self.assertEqual(len(notifs), 1)
        # the failed issue itself is not failure-recorded this cycle (the
        # exhaustion aborts the cycle before the failure bookkeeping), but
        # the handoff was neither lost nor skipped.

    def test_pr_thread_can_queue_and_receive_reply(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        gh.prs[repo] = [{
            "number": 55, "title": "feat: parser (#42)", "author": "loop-bot",
            "head_ref": "feat/42-parser", "base_ref": "development",
            "html_url": "", "issue_number": 55}]
        gh.issue_comments_map[(repo, 55)] = [
            {"id": "1", "author": "alice", "body": "/handoff #11 review this PR",
             "created_at": "2026-01-01T00:00:00Z"}]
        wf.state.record_issue(f"{repo}#55", handoff_comment_cursor=0)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        recs = wf.queue.by_source(f"{repo}#55")
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["source_type"], "pr")
        acks = [c for c in gh.calls_of("comment_issue") if c[2] == 55
                and "Handoff queued" in c[3]]
        self.assertEqual(len(acks), 1)
        rec = recs[0]
        wf._deliver_handoffs([repo], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        gh.issue_comments_map[(repo, 55)].append(
            {"id": "2", "author": "alice",
             "body": "/handoff-reply %s reviewed, looks good" % rec["id"]})
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "done")
        done = [c for c in gh.calls_of("comment_issue") if c[2] == 55
                and "looks good" in c[3]]
        self.assertEqual(len(done), 1)

    def test_delivery_failure_retried_next_cycle(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "#11", "issue", "need help", "alice")
        original = gh.comment_issue

        def flaky(repo_, number, body):
            raise RuntimeError("secondary rate limit")
        gh.comment_issue = flaky
        actions = wf._deliver_handoffs([repo], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "queued")
        self.assertTrue(any("failed" in a for a in actions), actions)
        gh.comment_issue = original
        wf._deliver_handoffs([repo], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        notifs = [c for c in gh.calls_of("comment_issue") if c[2] == 11
                  and "awaiting your reply" in c[3]]
        self.assertEqual(len(notifs), 1)

    def test_cancel_from_target_thread_posts_on_source(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "bob", "agent", "look", "alice")
        wf._deliver_handoffs([repo], "loop-bot", dry=False)
        self._init_cursor(wf, repo, 9)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        gh.issue_comments_map[(repo, 9)].append(
            {"id": "5", "author": "bob",
             "body": "/handoff-cancel %s" % rec["id"]})
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "cancelled")
        cancels = [c for c in gh.calls_of("comment_issue") if "cancelled" in c[3]]
        self.assertEqual(len(cancels), 1)
        self.assertEqual(cancels[0][2], 42)
        self.assertIn("cancelled by @bob", cancels[0][3])

    def test_reply_ignored_after_cancel_and_from_unrelated_user(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "bob", "agent", "look", "alice")
        wf._deliver_handoffs([repo], "loop-bot", dry=False)
        # unrelated user cannot answer bob's handoff
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "carol", "body": "/handoff-reply %s hi" % rec["id"]}]
        wf.state.record_issue(f"{repo}#42", handoff_comment_cursor=0)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        # requester can cancel; a later reply must not overwrite cancellation
        gh.issue_comments_map[(repo, 42)].append(
            {"id": "2", "author": "alice", "body": "/handoff-cancel %s" % rec["id"]})
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "cancelled")
        gh.issue_comments_map[(repo, 42)].append(
            {"id": "3", "author": "alice", "body": "/handoff-reply %s too late" % rec["id"]})
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "cancelled")
        self.assertFalse(any("too late" in c[3] for c in gh.calls_of("comment_issue")))

    def test_issue_target_reply_from_any_commenter(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "#11", "issue", "need spec", "alice")
        wf._deliver_handoffs([repo], "loop-bot", dry=False)
        gh.issue_comments_map[(repo, 11)] = [
            {"id": "1", "author": "dave",
             "body": "/handoff-reply %s here is the spec" % rec["id"]}]
        wf.state.record_issue(f"{repo}#11", handoff_comment_cursor=0)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "done")
        self.assertTrue(any("here is the spec" in c[3]
                            for c in gh.calls_of("comment_issue") if c[2] == 42))

    def test_operator_target_reply_from_any_commenter(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "operator", "operator", "approve the design", "alice")
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "human",
             "body": "/handoff-reply %s looks good" % rec["id"]}]
        wf.state.record_issue(f"{repo}#42", handoff_comment_cursor=0)
        wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "done")
        self.assertEqual(wf.queue.by_id(rec["id"])["reply"], "looks good")
        done = [c for c in gh.calls_of("comment_issue") if c[2] == 42
                and "is done" in c[3] and "looks good" in c[3]]
        self.assertEqual(len(done), 1)

    def test_cross_repo_target_outside_known_repos_stays_queued(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        rec = wf.queue.create(f"{repo}#42", "iolite-Team/other#7", "issue", "need help", "alice")
        actions = wf._deliver_handoffs([repo], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "queued")
        self.assertEqual([c for c in gh.calls_of("comment_issue")
                          if "awaiting your reply" in c[3]], [])
        self.assertEqual(actions, [])

    def test_handoff_to_pr_number_targets_pr_thread(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        gh.prs[repo] = [{
            "number": 55, "title": "feat: parser (#42)", "author": "loop-bot",
            "head_ref": "feat/42-parser", "base_ref": "development",
            "html_url": "", "issue_number": 55}]
        rec = wf.queue.create(f"{repo}#42", "#55", "issue", "review this", "alice")
        wf._deliver_handoffs([repo], "loop-bot", dry=False)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "delivered")
        notifs = [c for c in gh.calls_of("comment_issue") if c[2] == 55
                  and "awaiting your reply" in c[3]]
        self.assertEqual(len(notifs), 1)
        self.assertIn("review this", notifs[0][3])

    def test_dry_run_writes_nothing(self):
        wf, gh = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "1", "author": "alice", "body": "/handoff #11 need help",
             "created_at": "2026-01-01T00:00:00Z"}]
        self._init_cursor(wf, repo, 42)
        actions = wf._scan_handoffs_repo(repo, "testrepo", "loop-bot", dry=True)
        self.assertEqual(len(wf.queue.by_source(f"{repo}#42")), 0)
        self.assertEqual(gh.calls_of("comment_issue"), [])
        self.assertTrue(any("would handoff" in a for a in actions), actions)
        rec = wf.queue.create(f"{repo}#42", "#11", "issue", "x", "alice")
        deliv = wf._deliver_handoffs(["iolite-Team/testrepo"], "loop-bot", dry=True)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "queued")
        self.assertEqual(gh.calls_of("comment_issue"), [])
        self.assertTrue(any("would deliver" in a for a in deliv), deliv)
        # dry-run reply/cancel preview without mutating state or posting
        wf._handle_handoff_reply(f"{repo}#42", (rec["id"], "done"), "alice",
                                 "loop-bot", dry=True)
        wf._handle_handoff_cancel(f"{repo}#42", rec["id"], "alice",
                                  "loop-bot", dry=True)
        self.assertEqual(wf.queue.by_id(rec["id"])["status"], "queued")
        self.assertEqual(gh.calls_of("comment_issue"), [])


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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True, max_attempts_per_cycle=2)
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

    def test_admin_bypass_merge_failure_is_reported_not_raised(self):
        # A conflicting/unmergeable PR must not kill the cycle: merge_pr
        # raising GhError becomes a reported action, and issue work proceeds.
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
        gh.issues["iolite-Team/testrepo"] = [make_issue(number=43, title="Other work")]
        wf.state.data["prs"] = {"iolite-Team/testrepo#12": {"issue_number": 42, "branch": head}}

        def failing_merge(*a, **kw):
            raise GhError("merge conflict")
        gh.merge_pr = failing_merge
        result = wf.run_cycle()  # must not raise
        self.assertTrue(any("merge failed" in a for a in result["actions"]), result["actions"])
        self.assertEqual(len(gh.calls_of("create_pr")), 1)  # issue #43 still worked

    def test_run_cycle_survives_handle_pr_crash(self):
        # Even an unexpected _handle_pr exception is isolated per-PR.
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Good thing")]
        gh.prs[repo] = [{
            "number": 12, "title": "feat: x (#42)", "author": "loop-bot",
            "head_ref": "feat/42-add-counter-widget", "base_ref": "development",
            "html_url": "", "draft": False, "body": "", "issue_number": 42}]

        def boom(*a, **kw):
            raise RuntimeError("kaboom")
        wf._handle_pr = boom
        result = wf.run_cycle()
        self.assertTrue(any("PR handling failed" in a for a in result["actions"]),
                        result["actions"])
        self.assertEqual(len(gh.calls_of("create_pr")), 1)

    def test_run_cycle_survives_process_issue_crash(self):
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Good thing")]

        def boom(*a, **kw):
            raise RuntimeError("kaboom")
        wf._process_issue = boom
        result = wf.run_cycle()
        self.assertTrue(any("processing failed" in a for a in result["actions"]),
                        result["actions"])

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
        wf, gh, _repo, _s = self._setup(allow_issue_skip=True)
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


class TestGitHubPagination(unittest.TestCase):
    """Offline pagination tests for the GitHub REST helpers. No network, no keys."""

    @contextmanager
    def _fake_run(self, stdout: str = "", by_path: dict[str, str] | None = None):
        """Patch subprocess.run to return the given stdout; yield (mock, call log).

        ``by_path`` maps a path substring to the stdout returned for matching
        calls; calls matching no substring fall back to ``stdout``. This lets a
        single fake serve different responses for different endpoints (e.g.
        conversation comments vs. inline review comments).
        """
        calls: list[list[str]] = []

        def fake_run(args, cwd=None, input=None, **kwargs):
            calls.append(list(args))
            text = " ".join(args)
            out = stdout
            if by_path:
                for sub, resp in by_path.items():
                    if sub in text:
                        out = resp
                        break
            return SimpleNamespace(returncode=0, stdout=out, stderr="")

        with mock.patch.object(gh_mod.subprocess, "run", side_effect=fake_run) as m:
            yield m, calls

    def _issue(self, number: int, created_at: str) -> dict:
        return {
            "number": number, "title": f"issue {number}",
            "body": "", "user": {"login": "alice"},
            "labels": [], "assignees": [], "milestone": None,
            "created_at": created_at, "updated_at": created_at, "html_url": "",
        }

    def test_api_list_first_page_only(self):
        g = gh_mod.GitHub("org")
        page = [self._issue(1, "2026-01-01T00:00:00Z")]
        with self._fake_run(json.dumps(page)) as (_p, calls):
            items = g._api_list("repos/org/repo/issues?state=open&per_page=100")
        self.assertEqual(items, page)
        self.assertIn("--paginate", calls[0])

    def test_api_list_multi_page_concatenated(self):
        g = gh_mod.GitHub("org")
        p1 = [self._issue(1, "2026-01-01T00:00:00Z")]
        p2 = [self._issue(2, "2026-01-02T00:00:00Z"),
              self._issue(3, "2026-01-03T00:00:00Z")]
        with self._fake_run(json.dumps(p1) + json.dumps(p2)) as (_p, calls):
            items = g._api_list("repos/org/repo/issues?state=open&per_page=100")
        self.assertEqual([it["number"] for it in items], [1, 2, 3])
        self.assertIn("--paginate", calls[0])

    def test_api_list_multi_page_newline_separated(self):
        g = gh_mod.GitHub("org")
        stdout = (json.dumps([self._issue(1, "2026-01-01T00:00:00Z")]) + "\n"
                  + json.dumps([self._issue(2, "2026-01-02T00:00:00Z")]))
        with self._fake_run(stdout):
            items = g._api_list("repos/org/repo/issues?state=open&per_page=100")
        self.assertEqual([it["number"] for it in items], [1, 2])

    def test_api_list_empty_result(self):
        g = gh_mod.GitHub("org")
        with self._fake_run("[]"):
            self.assertEqual(g._api_list("repos/org/repo/issues?state=open&per_page=100"), [])
        with self._fake_run(""):
            self.assertEqual(g._api_list("repos/org/repo/issues?state=open&per_page=100"), [])

    def test_api_list_single_object_page(self):
        g = gh_mod.GitHub("org")
        with self._fake_run(json.dumps({"number": 9})):
            items = g._api_list("repos/org/repo/issues?state=open&per_page=100")
        self.assertEqual(items, [{"number": 9}])

    def _gh_issue(self, number, created_at, title="t", labels=None, assignees=None,
                  author="alice", milestone=None):
        return {
            "number": number, "title": title, "body": "",
            "labels": [{"name": l} for l in (labels or [])],
            "assignees": [{"login": a} for a in (assignees or [])],
            "createdAt": created_at, "updatedAt": created_at,
            "url": f"https://example.com/{number}",
            "author": {"login": author},
            "milestone": {"title": milestone} if milestone else None,
        }

    def test_list_open_issues_uses_gh_issue_list_maps_and_sorts(self):
        # Regression: list_open_issues must use the reliable `gh issue list`
        # (the REST /issues endpoint can return an empty list and stall the
        # fleet). Feeds the gh issue list --json shape, maps to the loop shape,
        # sorts by created_at, and defensively drops any PR entry.
        g = gh_mod.GitHub("org")
        raw = [
            self._gh_issue(10, "2026-01-02T00:00:00Z", title="newer",
                           labels=["agent:working"], assignees=["bob"]),
            self._gh_issue(11, "2026-01-01T00:00:00Z", title="older",
                           author="carol", milestone="v1"),
            dict(self._gh_issue(12, "2026-01-03T00:00:00Z"), pull_request={}),
        ]
        with self._fake_run(json.dumps(raw)) as (_p, calls):
            issues = g.list_open_issues("org/repo")
        self.assertEqual([it["number"] for it in issues], [11, 10])
        self.assertEqual(issues[0]["author"], "carol")
        self.assertEqual(issues[0]["labels"], [])
        self.assertEqual(issues[0]["assignees"], [])
        self.assertEqual(issues[0]["milestone"], "v1")
        self.assertEqual(issues[0]["html_url"], "https://example.com/11")
        self.assertEqual(issues[1]["labels"], ["agent:working"])
        self.assertEqual(issues[1]["assignees"], ["bob"])
        joined = " ".join(" ".join(c) for c in calls)
        self.assertIn("issue", " ".join(calls[0]))
        self.assertNotIn("repos/org/repo/issues?state=open", joined)

    def test_list_open_milestones_multi_page(self):
        g = gh_mod.GitHub("org")
        p1 = [{"number": 1, "title": "m1", "due_on": "2026-02-01T00:00:00Z"}]
        p2 = [{"number": 2, "title": "m2", "due_on": "2026-03-01T00:00:00Z"}]
        with self._fake_run(json.dumps(p1) + json.dumps(p2)):
            ms = g.list_open_milestones("org/repo")
        self.assertEqual([m["number"] for m in ms], [1, 2])

    def test_list_open_prs_multi_page(self):
        g = gh_mod.GitHub("org")
        p1 = [{"number": 20, "title": "pr 20", "user": {"login": "alice"},
               "head": {"ref": "feature/20"}, "base": {"ref": "development"},
               "html_url": "", "draft": False, "merged_at": None}]
        p2 = [{"number": 21, "title": "pr 21", "user": {"login": "bob"},
               "head": {"ref": "feature/21"}, "base": {"ref": "development"},
               "html_url": "", "draft": True, "merged_at": None}]
        with self._fake_run(json.dumps(p1) + json.dumps(p2)):
            prs = g.list_open_prs("org/repo")
        self.assertEqual([p["number"] for p in prs], [20, 21])
        self.assertEqual(prs[0]["draft"], False)
        self.assertEqual(prs[1]["draft"], True)

    def test_list_merged_prs_multi_page(self):
        g = gh_mod.GitHub("org")
        p1 = [{"number": 30, "title": "pr 30", "merged_at": "2026-01-01T00:00:00Z"}]
        p2 = [{"number": 31, "title": "pr 31", "merged_at": "2026-01-02T00:00:00Z"},
              {"number": 32, "title": "pr 32", "merged_at": None}]  # not merged -> filtered
        with self._fake_run(json.dumps(p1) + json.dumps(p2)):
            merged = g.list_merged_prs("org/repo")
        self.assertEqual([p["number"] for p in merged], [30, 31])

    def test_issue_comments_multi_page(self):
        g = gh_mod.GitHub("org")
        p1 = [{"id": 100, "user": {"login": "alice"}, "body": "c1",
               "created_at": "2026-01-01T00:00:00Z"}]
        p2 = [{"id": 101, "user": {"login": "bob"}, "body": "c2",
               "created_at": "2026-01-02T00:00:00Z"}]
        with self._fake_run(json.dumps(p1) + json.dumps(p2)):
            comments = g.issue_comments("org/repo", 7)
        self.assertEqual([c["id"] for c in comments], ["100", "101"])
        self.assertEqual([c["body"] for c in comments], ["c1", "c2"])

    def test_pr_reviews_multi_page(self):
        g = gh_mod.GitHub("org")
        p1 = [{"id": 200, "user": {"login": "alice"}, "state": "APPROVED",
               "body": "lgtm"}]
        p2 = [{"id": 201, "user": {"login": "bob"}, "state": "CHANGES_REQUESTED",
               "body": "fix this"}]
        with self._fake_run(json.dumps(p1) + json.dumps(p2)):
            reviews = g.pr_reviews("org/repo", 7)
        self.assertEqual([r["id"] for r in reviews], ["200", "201"])
        self.assertEqual([r["state"] for r in reviews], ["APPROVED", "CHANGES_REQUESTED"])

    def test_pr_comments_conversation_and_inline_multi_page(self):
        g = gh_mod.GitHub("org")
        convo = [{"id": 300, "user": {"login": "alice"}, "body": "convo c"}]
        inline = [{"id": 301, "user": {"login": "bob"}, "body": "inline c"}]
        with self._fake_run(
            "",
            by_path={
                "/issues/": json.dumps(convo),
                "/pulls/": json.dumps(inline),
            },
        ) as (_p, calls):
            comments = g.pr_comments("org/repo", 7)
        self.assertEqual([c["id"] for c in comments], ["issue-300", "review-301"])
        self.assertEqual([c["body"] for c in comments], ["convo c", "inline c"])
        self.assertEqual(len(calls), 2)  # conversation endpoint + inline endpoint

    def test_org_repos_dedup_preserves_order(self):
        g = gh_mod.GitHub("org")
        # --jq ".[].name" emits one name per line; simulate duplicates across pages.
        out = "alpha\nbeta\nalpha\ngamma\nbeta\n"
        with self._fake_run(out) as (_p, calls):
            names = g.org_repos()
        self.assertEqual(names, ["alpha", "beta", "gamma"])
        self.assertIn("--paginate", calls[0])

    def test_org_repos_empty(self):
        g = gh_mod.GitHub("org")
        with self._fake_run(""):
            self.assertEqual(g.org_repos(), [])

    def test_list_open_prs_tolerates_pulls_endpoint_404(self):
        # Some repos 404 every pulls REST call while issues/GraphQL work
        # (observed on iolite-Team/iolite); that must read as "no PRs",
        # not crash the cycle before issue picking.
        g = gh_mod.GitHub("org")
        err = GhError("command failed (1): gh api --paginate ...",
                      output='{"message":"Not Found","status":"404"}\ngh: Not Found (HTTP 404)')
        with mock.patch.object(gh_mod, "_run", side_effect=err):
            self.assertEqual(g.list_open_prs("org/repo"), [])
            self.assertEqual(g.list_merged_prs("org/repo"), [])

    def test_list_open_prs_propagates_non_404_errors(self):
        g = gh_mod.GitHub("org")
        err = GhError("command failed (1)", output="HTTP 500 Internal Server Error")
        with mock.patch.object(gh_mod, "_run", side_effect=err):
            with self.assertRaises(GhError):
                g.list_open_prs("org/repo")


class TestOnItDedupe(unittest.TestCase):
    def test_no_duplicate_on_it_when_github_already_has_it(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        # State is fresh (no on_it_commented), but GitHub already shows the
        # on-it comment (e.g. posted by another instance).
        gh.issue_comments_map[(repo, 42)] = [
            {"id": "900", "author": "loop-bot", "body": "On it!",
             "created_at": "2026-01-01T00:00:00Z"}]
        settings = Settings(repo_root=Path(tmp), env={}, home=home, operator="loop-bot")
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        wf.run_cycle()
        on_it_comments = [c for c in gh.calls_of("comment_issue") if c[3] == "On it!"]
        self.assertEqual(len(on_it_comments), 0, on_it_comments)
        self.assertTrue(wf.state.issue_record(f"{repo}#42").get("on_it_commented"))
        # Work still proceeded (PR opened), proving only the comment was deduped.
        self.assertEqual(len(gh.calls_of("create_pr")), 1)

    def test_on_it_posted_when_not_present(self):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue()]
        gh.issue_comments_map[(repo, 42)] = []  # nothing posted yet
        settings = Settings(repo_root=Path(tmp), env={}, home=home, operator="loop-bot")
        wf = Workflow(settings, gh, [], State(Path(tmp) / "state.json"),
                      agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        wf.run_cycle()
        on_it_comments = [c for c in gh.calls_of("comment_issue") if c[3] == "On it!"]
        self.assertEqual(len(on_it_comments), 1)


class TestSmartCooldowns(unittest.TestCase):
    def test_classify_transient_retrydelay(self):
        # Google's real error: retryDelay 58s -> minutes, not an hour.
        cd = classify_provider_cooldown(
            'google.rpc.RetryInfo "retryDelay": "58s"', default=3600)
        self.assertLessEqual(cd, 300)
        self.assertGreaterEqual(cd, 60)

    def test_classify_try_again(self):
        self.assertEqual(
            classify_provider_cooldown("please try again in 2 minutes", 3600), 240)

    def test_classify_tpm(self):
        self.assertEqual(
            classify_provider_cooldown("Request too large ... tokens per minute (TPM): Limit 8000",
                                       3600), 300)

    def test_classify_daily(self):
        self.assertEqual(
            classify_provider_cooldown("Error: Free usage limit reached (daily)", 3600),
            6 * 3600)

    def test_classify_unknown_keeps_default(self):
        self.assertEqual(classify_provider_cooldown("quota exceeded", 3600), 3600)

    def test_earliest_provider_wake(self):
        import time as _t
        now = _t.time()

        class S:
            data = {"providers": {
                "a": {"exhausted_until": now + 120},
                "b": {"exhausted_until": now + 3600},
                "c": {"exhausted_until": now - 10},  # expired
            }}
        wake = earliest_provider_wake(S(), 3600)
        self.assertLessEqual(wake, 180)   # wakes for provider 'a' soon
        self.assertGreaterEqual(wake, 60)

        class Empty:
            data = {}
        self.assertEqual(earliest_provider_wake(Empty(), 900), 900)

        class PerModel:
            data = {"providers": {
                "p::m1": {"exhausted_until": now + 120},
                "p::m2": {"exhausted_until": now + 3600},
                "q::m1": {"exhausted_until": now - 5},
            }}
        wake = earliest_provider_wake(PerModel(), 3600)
        self.assertLessEqual(wake, 180)
        self.assertGreaterEqual(wake, 60)


class TestRepoScopedSync(unittest.TestCase):
    """--repo must scope sync (and every cycle mutation) to one repository."""

    def _setup(self, create_checkout=True):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        home.mkdir(parents=True)
        repo_path = None
        if create_checkout:
            repo_path = make_temp_repo(home)  # home/testrepo, no origin remote
        gh = FakeGitHub()
        gh.repos = ["testrepo", "other-repo"]
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", housekeeping=False, backlog=False)
        state = State(Path(tmp) / "state.json")
        wf = Workflow(settings, gh, [], state, log=lambda *a: None)
        return wf, gh, repo_path, home

    def test_dry_run_syncs_only_named_repo(self):
        wf, gh, _repo_path, _home = self._setup()
        result = wf.run_cycle(only_repo="testrepo", dry_run=True)
        syncs = [a for a in result["actions"] if a.startswith("sync ")]
        self.assertEqual(syncs, ["sync iolite-Team/testrepo (pull) [dry-run]"])
        self.assertFalse(any("other-repo" in a for a in result["actions"]),
                         f"unrelated repo must not be synced: {result['actions']}")

    def test_dry_run_without_repo_syncs_every_org_repo(self):
        wf, gh, _repo_path, _home = self._setup()
        result = wf.run_cycle(dry_run=True)
        syncs = [a for a in result["actions"] if a.startswith("sync ")]
        self.assertEqual(
            syncs,
            ["sync iolite-Team/testrepo (pull) [dry-run]",
             "sync iolite-Team/other-repo (clone) [dry-run]"],
            f"org-wide sync must be unchanged without --repo: {result['actions']}")

    def test_real_run_clones_only_named_repo(self):
        wf, gh, _repo_path, home = self._setup(create_checkout=False)
        wf.run_cycle(only_repo="testrepo", dry_run=False)
        self.assertTrue((home / "testrepo").exists(),
                        "named repo should be cloned")
        self.assertFalse((home / "other-repo").exists(),
                         "unrelated org repo must not be cloned or updated")


# ---------------------------------------------------------------------------
    def test_empty_reject(self):
        for bad in ("", "   ", "/", "#", "#42"):
            with self.assertRaises(TargetError):
                parse_repo_arg(bad)


class TestCycleStatus(unittest.TestCase):
    def _setup(self, **overrides):
        tmp = tempfile.mkdtemp()
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        home = Path(tmp) / "org"
        repo_path = make_temp_repo(home)
        gh = FakeGitHub()
        gh.issues["iolite-Team/testrepo"] = [make_issue()]
        settings = Settings(repo_root=Path(tmp), env={}, home=home,
                            operator="loop-bot", **overrides)
        state = State(Path(tmp) / "state.json")
        wf = Workflow(settings, gh, [], state, agent_runner=fake_agent, log=lambda *a: None)
        wf.pushed = []
        wf.push_branch = lambda cwd, branch: wf.pushed.append(branch)
        return wf, gh, repo_path, settings

    def test_empty_cycle_reports_noop(self):
        wf, gh, _repo, _s = self._setup(housekeeping=False, backlog=False)
        gh.repos = []
        result = wf.run_cycle()
        self.assertEqual(result["status"], "noop")
        self.assertEqual(result["actions"], [])
        self.assertIsNone(result["issue"])
        self.assertIsNone(result["pr"])
        self.assertIsNone(result["provider"])
        self.assertIsNone(result["test"])
        self.assertEqual(result["mutations"], [])
        self.assertFalse(result["exhausted"])
        self.assertEqual(result["mode"], "cycle")
        self.assertIsNone(result["repository"])
        self.assertEqual(result["issues"], [])
        self.assertEqual(result["prs"], [])
        self.assertGreaterEqual(result["elapsed_seconds"], 0)
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_successful_cycle_serialization(self):
        wf, gh, _repo, _s = self._setup()
        gh.issues["iolite-Team/testrepo"] = [make_issue(number=7, title="Serialization")]
        result = wf.run_cycle()
        self.assertIn(result["status"], ("success", "noop", "blocked", "exhausted", "error"))
        self.assertEqual(json.loads(json.dumps(result)), result)

    def test_dry_run_reports_noop_without_writes(self):
        wf, gh, _repo, _s = self._setup(housekeeping=False, backlog=False)
        gh.repos = []
        result = wf.run_cycle(dry_run=True)
        self.assertEqual(result["status"], "noop")
        self.assertEqual(result["actions"], [])
        self.assertEqual(result["mutations"], [])

    def test_exhausted_providers_keep_queue(self):
        from agentic_loop.workflow import AllProvidersExhausted
        wf, gh, _repo, _s = self._setup()
        repo = "iolite-Team/testrepo"
        gh.issues[repo] = [make_issue(number=10, title="Queued")]

        def boom(*a, **kw):
            raise AllProvidersExhausted(["x"])
        wf._process_issue = boom
        wf.state.set_next_work([f"{repo}#10"])
        result = wf.run_cycle()
        self.assertTrue(result["exhausted"])
        self.assertEqual(wf.state.next_work(), [f"{repo}#10"])


class TestAgentSettings(unittest.TestCase):
    def test_parse_minimal_agent(self):
        text = "[agents]\n[coder]\nwork_type = work\n"
        f = parse_agent_settings_text(text)
        self.assertEqual(len(f.agents), 1)
        a = f.agents[0]
        self.assertEqual(a.name, "coder")
        self.assertEqual(a.work_types, ("work",))
        self.assertEqual(a.max_runs, 0)
        self.assertEqual(a.timeout_seconds, None)
        self.assertTrue(a.enabled)
        self.assertEqual(a.concurrency, 1)

    def test_parse_all_fields(self):
        text = """
[agents]
[coder]
work_type = work,pr_checker
models = work=opencode,kilo;pr_checker=kilo
timeout_seconds = 1200
max_runs = 7
interval_seconds = 30
enabled = false
concurrency = 2
"""
        f = parse_agent_settings_text(text)
        a = f.agents[0]
        self.assertEqual(a.work_types, ("work", "pr_checker"))
        self.assertEqual(a.models, {"work": "opencode,kilo", "pr_checker": "kilo"})
        self.assertEqual(a.timeout_seconds, 1200)
        self.assertEqual(a.max_runs, 7)
        self.assertEqual(a.interval_seconds, 30)
        self.assertFalse(a.enabled)
        self.assertEqual(a.concurrency, 2)
        self.assertEqual(a.primary_work_type, "work")

    def test_parse_unknown_work_type_rejected(self):
        with self.assertRaises(AgentSettingsError):
            parse_agent_settings_text("[agents]\n[x]\nwork_type = hacker\n")

    def test_parse_bad_models_work_type_rejected(self):
        with self.assertRaises(AgentSettingsError):
            parse_agent_settings_text("[agents]\n[x]\nwork_type = work\nmodels = nope=opencode\n")

    def test_parse_bad_int_rejected(self):
        with self.assertRaises(AgentSettingsError):
            parse_agent_settings_text("[agents]\n[x]\nwork_type = work\nmax_runs = soon\n")

    def test_parse_concurrency_below_one_rejected(self):
        with self.assertRaises(AgentSettingsError):
            parse_agent_settings_text("[agents]\n[x]\nwork_type = work\nconcurrency = 0\n")

    def test_parse_no_agents_rejected(self):
        with self.assertRaises(AgentSettingsError):
            parse_agent_settings_text("[agents]\n")

    def test_load_from_file(self):
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "agent_settings.ini"
            p.write_text("[agents]\n[a]\nwork_type = work\nmax_runs = 3\n", encoding="utf-8")
            f = load_agent_settings(p)
            self.assertEqual(f.agents[0].name, "a")
            self.assertEqual(f.agents[0].max_runs, 3)


class TestAgentRunner(unittest.TestCase):
    def test_runs_each_agent_once_when_max_runs_one(self):
        agents = [Agent(name="a", work_types=("work",), max_runs=1),
                  Agent(name="b", work_types=("work",), max_runs=1)]
        calls = []

        def work_fn(agent):
            calls.append(agent.name)
            return 1

        result = run_agents(agents, work_fn)
        self.assertEqual(sorted(calls), ["a", "b"])
        self.assertEqual(result.runs["a"].runs, 1)
        self.assertEqual(result.runs["b"].runs, 1)
        self.assertTrue(result.runs["a"].ok and result.runs["b"].ok)

    def test_max_runs_limit_respected(self):
        agent = Agent(name="a", work_types=("work",), max_runs=3)
        calls = []

        def work_fn(agent):
            calls.append(agent.name)
            return 1

        result = run_agents([agent], work_fn)
        self.assertEqual(len(calls), 3)
        self.assertEqual(result.runs["a"].runs, 3)

    def test_max_runs_zero_runs_until_stopped(self):
        agent = Agent(name="a", work_types=("work",), max_runs=0, interval_seconds=0)
        stop = threading.Event()
        calls = {"n": 0}

        def work_fn(agent):
            calls["n"] += 1
            if calls["n"] >= 5:
                stop.set()

        result = run_agents([agent], work_fn, stop_event=stop)
        self.assertEqual(calls["n"], 5)
        self.assertTrue(result.runs["a"].stopped)

    def test_agent_failure_does_not_stop_others(self):
        agents = [Agent(name="bad", work_types=("work",), max_runs=2),
                  Agent(name="good", work_types=("work",), max_runs=1)]
        calls = []

        def work_fn(agent):
            calls.append(agent.name)
            if agent.name == "bad" and len(calls) == 1:
                raise RuntimeError("boom")

        result = run_agents(agents, work_fn)
        self.assertIn("boom", result.runs["bad"].errors)
        self.assertFalse(result.runs["bad"].ok)
        self.assertTrue(result.runs["good"].ok)
        self.assertEqual(result.runs["good"].runs, 1)

    def test_disabled_agents_skipped(self):
        agents = [Agent(name="off", work_types=("work",), enabled=False, max_runs=1),
                  Agent(name="on", work_types=("work",), max_runs=1)]
        calls = []

        def work_fn(agent):
            calls.append(agent.name)

        run_agents(agents, work_fn)
        self.assertEqual(calls, ["on"])

    def test_max_workers_bounds_threads(self):
        agents = [Agent(name=f"a{i}", work_types=("work",), max_runs=1)
                  for i in range(10)]
        running = [0]
        peak = [0]
        lock = threading.Lock()

        def work_fn(agent):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            time.sleep(0.02)
            with lock:
                running[0] -= 1

        run_agents(agents, work_fn, max_workers=3)
        self.assertLessEqual(peak[0], 3)


class TestAgentSettingsWiring(unittest.TestCase):
    def test_settings_loads_agent_file_when_enabled(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "agent_settings.ini").write_text(
                "[agents]\n[coder]\nwork_type = work\nmax_runs = 4\n", encoding="utf-8")
            s = Settings.from_env(root, env={"LOOP_MULTI_AGENT": "1"})
            self.assertTrue(s.multi_agent)
            self.assertIsNotNone(s.agent_settings)
            self.assertEqual(s.agent_settings.agents[0].max_runs, 4)

    def test_settings_explicit_file_enables(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            cfg = root / "custom.ini"
            cfg.write_text("[agents]\n[a]\nwork_type = worker\nmax_runs = 2\n", encoding="utf-8")
            s = Settings.from_env(root, env={"LOOP_AGENT_SETTINGS_FILE": "custom.ini"})
            self.assertTrue(s.multi_agent)
            self.assertEqual(s.agent_settings.agents[0].name, "a")
            self.assertEqual(s.agent_settings.agents[0].max_runs, 2)

    def test_settings_default_file_auto_enables(self):
        # Issue #103 follow-up: multi-agent is ON by default when the
        # settings file exists (no opt-in flag needed).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "agent_settings.ini").write_text(
                "[agents]\n[coder]\nwork_type = work\n", encoding="utf-8")
            s = Settings.from_env(root, env={})
            self.assertTrue(s.multi_agent)
            self.assertIsNotNone(s.agent_settings)
            self.assertEqual([a.name for a in s.agent_settings.agents], ["coder"])

    def test_settings_disabled_multi_agent(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "agent_settings.ini").write_text(
                "[agents]\n[coder]\nwork_type = work\n", encoding="utf-8")
            s = Settings.from_env(root, env={"LOOP_MULTI_AGENT": "0"})
            self.assertFalse(s.multi_agent)
            self.assertIsNone(s.agent_settings)

    def test_settings_missing_file_single_cycle(self):
        with tempfile.TemporaryDirectory() as td:
            s = Settings.from_env(Path(td), env={})
            self.assertFalse(s.multi_agent)
            self.assertIsNone(s.agent_settings)

    def test_settings_invalid_file_falls_back(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "agent_settings.ini").write_text(
                "[agents]\n[x]\nwork_type = bogus\n", encoding="utf-8")
            # Default: on when the file exists; invalid -> single cycle fallback.
            s = Settings.from_env(root, env={})
            self.assertFalse(s.multi_agent)
            self.assertIsNone(s.agent_settings)
            self.assertIsNotNone(s.agent_settings_error)

    def test_feed_work_types_env(self):
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / "agent_settings.ini").write_text(
                "[work_types]\nworker = 2\n", encoding="utf-8")
            s = Settings.from_env(Path(td), env={
                "LOOP_MULTI_AGENT": "1", "LOOP_FEED_WORK_TYPES": "worker,work"})
            self.assertEqual(s.feed_work_types, ("worker", "work"))
            # an unknown work type in the override is ignored (falls back)
            s2 = Settings.from_env(Path(td), env={
                "LOOP_MULTI_AGENT": "1", "LOOP_FEED_WORK_TYPES": "bogus"})
            self.assertEqual(s2.feed_work_types, ("worker",))

    def test_build_agents_expands_counts(self):
        with tempfile.TemporaryDirectory() as td:
            s = Settings.from_env(Path(td), env={"LOOP_MULTI_AGENT": "1"})
            s.agent_settings = parse_agent_settings_text(
                "[work_types]\nworker = 2\n")
            fleet = build_agents(s)
            names = sorted(a.name for a in fleet)
            self.assertIn("worker-1", names)
            self.assertIn("worker-2", names)
            # defaults filled for the other work types
            self.assertIn("work-1", names)
            self.assertEqual(len([a for a in fleet if a.work_types == ("worker",)]), 2)

    def test_triage_work_type_valid_and_mapped(self):
        with tempfile.TemporaryDirectory() as td:
            s = Settings.from_env(Path(td), env={"LOOP_MULTI_AGENT": "1"})
            agent = Agent(name="t", work_types=("triage",))
            wf = build_agent_workflow(s, FakeGitHub(), [], State(Path(td) / "state.json"),
                                     agent, log=lambda *a: None)
            # triage drives issue_triage + issue_creation
            self.assertIn("issue_triage", wf.s.activity_routes)
            self.assertIn("issue_creation", wf.s.activity_routes)
            # non-triage activities keep their base routes
            self.assertEqual(wf.s.activity_routes["coding"], s.activity_routes["coding"])

    def test_models_provider_model_override_applied(self):
        with tempfile.TemporaryDirectory() as td:
            s = Settings.from_env(Path(td), env={"LOOP_MULTI_AGENT": "1"})
            agent = Agent(name="a", work_types=("work",),
                          models={"work": "opencode-nvidia=nvidia/nvidia/nemotron-x"})
            wf = build_agent_workflow(s, FakeGitHub(), [], State(Path(td) / "state.json"),
                                     agent, log=lambda *a: None)
            self.assertEqual(wf.s.activity_routes["coding"],
                             [("opencode-nvidia", "nvidia/nvidia/nemotron-x")])

    def test_default_fleet_file_five_agents(self):
        # The shipped default agent_settings.ini defines 5 named agents.
        here = Path(__file__).resolve().parent.parent
        s = Settings.from_env(here, env={})
        self.assertTrue(s.multi_agent)
        fleet = build_agents(s)
        self.assertEqual(sorted(a.name for a in fleet),
                         ["future-1", "future-2", "issues", "logfix", "review", "testing"])
        logfix = [a for a in fleet if a.name == "logfix"][0]
        self.assertEqual(logfix.work_types, ("logfix",))
        self.assertEqual(logfix.interval_seconds, 1800)  # periodic log scan
        testing = [a for a in fleet if a.name == "testing"][0]
        self.assertEqual(testing.interval_seconds, 14400)  # every 4h
        issues = [a for a in fleet if a.name == "issues"][0]
        self.assertEqual(issues.work_types, ("triage",))
        # model override is a real provider=model entry
        self.assertEqual(issues.models["triage"],
                         "opencode-nvidia=nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b")


class TestAgentWorkflowWiring(unittest.TestCase):
    def _settings(self, tmp):
        return Settings.from_env(Path(tmp), env={"LOOP_MULTI_AGENT": "1",
                                                "LOOP_AGENT_TIMEOUT_SECONDS": "1234"})

    def test_work_type_activities_mapping(self):
        self.assertIn("coding", WORK_TYPE_ACTIVITIES["work"])
        self.assertIn("pr_feedback", WORK_TYPE_ACTIVITIES["pr_checker"])

    def test_build_agent_workflow_applies_models_and_timeout(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._settings(td)
            agent = Agent(name="a", work_types=("work",),
                          models={"work": "opencode,kilo"},
                          timeout_seconds=777)
            wf = build_agent_workflow(s, FakeGitHub(), [], State(Path(td) / "state.json"),
                                     agent, log=lambda *a: None)
            # coding/repair overridden by the agent chain; timeout applied.
            self.assertEqual(wf.s.activity_routes["coding"],
                             [("opencode", ""), ("kilo", "")])
            self.assertEqual(wf.s.agent_timeout_seconds, 777)
            # Non-work activities keep the base routes.
            self.assertEqual(wf.s.activity_routes["comment_reply"],
                             s.activity_routes["comment_reply"])

    def test_build_agent_workflow_without_models_keeps_routes(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._settings(td)
            agent = Agent(name="a", work_types=("work",), timeout_seconds=None)
            wf = build_agent_workflow(s, FakeGitHub(), [], State(Path(td) / "state.json"),
                                     agent, log=lambda *a: None)
            self.assertEqual(wf.s.activity_routes, s.activity_routes)
            self.assertEqual(wf.s.agent_timeout_seconds, s.agent_timeout_seconds)

    def test_run_multi_agent_runs_each_agent_until_max_runs(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._settings(td)
            s.agent_settings = parse_agent_settings_text(
                "[agents]\n[a]\nwork_type = work\nmax_runs = 2\n"
                "[b]\nwork_type = work\nmax_runs = 1\n")
            cycles = []

            class FakeWF:
                def __init__(self, agent):
                    self.agent = agent

                def run_cycle(self):
                    cycles.append(self.agent.name)
                    return {"actions": [self.agent.name], "exhausted": False}

            import agentic_loop.multi_agent as ma
            original = ma.build_agent_workflow
            ma.build_agent_workflow = lambda settings, gh, providers, state, agent, log: FakeWF(agent)
            try:
                result = run_multi_agent(s, FakeGitHub(), [], State(Path(td) / "state.json"),
                                        log=lambda *a: None)
            finally:
                ma.build_agent_workflow = original
            self.assertEqual(sorted(cycles), ["a", "a", "b"])
            self.assertTrue(all(r.ok for r in result.runs.values()))
            self.assertEqual(result.runs["a"].runs, 2)
            self.assertEqual(result.runs["b"].runs, 1)

    def test_run_multi_agent_once_caps_each_agent_to_one_run(self):
        with tempfile.TemporaryDirectory() as td:
            s = self._settings(td)
            s.agent_settings = parse_agent_settings_text(
                "[agents]\n[a]\nwork_type = work\nmax_runs = 5\n"
                "[b]\nwork_type = work\nmax_runs = 5\n")
            cycles = []

            class FakeWF:
                def __init__(self, agent):
                    self.agent = agent

                def run_cycle(self):
                    cycles.append(self.agent.name)
                    return {"actions": [], "exhausted": False}

            import agentic_loop.multi_agent as ma
            original = ma.build_agent_workflow
            ma.build_agent_workflow = lambda settings, gh, providers, state, agent, log: FakeWF(agent)
            try:
                result = run_multi_agent_once(
                    s, FakeGitHub(), [], State(Path(td) / "state.json"),
                    log=lambda *a: None)
            finally:
                ma.build_agent_workflow = original
            self.assertEqual(sorted(cycles), ["a", "b"])
            self.assertEqual(result.runs["a"].runs, 1)
            self.assertEqual(result.runs["b"].runs, 1)


class TestWorkTypeCounts(unittest.TestCase):
    def test_fleet_expands_counts(self):
        sf = parse_agent_settings_text(
            "[agents]\n[x]\nwork_type = work\n"
            "[work_types]\nconversation = 2\nworker = 3\n")
        fleet = build_fleet(sf)
        names = sorted(a.name for a in fleet)
        # explicit x plus conversation=2, worker=3, and defaults for the
        # remaining work types (1 each, worker already overridden to 3)
        self.assertEqual(names, ["conversation-1", "conversation-2",
                                "pr_checker-1", "triage-1", "work-1",
                                "work_checker-1",
                                "worker-1", "worker-2", "worker-3", "x"])
        workers = [a for a in fleet if a.work_types == ("worker",)]
        self.assertEqual(len(workers), 3)

    def test_fleet_default_counts_when_missing(self):
        sf = parse_agent_settings_text("[work_types]\nwork = 2\n")
        fleet = build_fleet(sf)
        # work=2 plus defaults filled for the other work types
        self.assertEqual(sorted(a.name for a in fleet),
                         ["conversation-1", "pr_checker-1", "triage-1",
                          "work-1", "work-2",
                          "work_checker-1", "worker-1", "worker-2", "worker-3"])

    def test_fleet_no_counts_returns_explicit_only(self):
        sf = parse_agent_settings_text("[agents]\n[a]\nwork_type = work\n")
        self.assertEqual([a.name for a in build_fleet(sf)], ["a"])

    def test_fleet_skips_name_collisions(self):
        sf = parse_agent_settings_text(
            "[agents]\n[agents.work-1]\nwork_type = work\n"
            "[work_types]\nwork = 3\n")
        fleet = build_fleet(sf)
        self.assertEqual([a.name for a in fleet if a.work_types == ("work",)],
                         ["work-1", "work-2", "work-3"])


class TestWorkerOnlyFeed(unittest.TestCase):
    def _wf(self, tmp, work_type, feed=("worker",)):
        s = Settings.from_env(Path(tmp), env={"LOOP_MULTI_AGENT": "1"})
        s = dataclasses.replace(s, agent_work_type=work_type,
                               feed_work_types=feed)
        from agentic_loop.workflow import Workflow
        return Workflow(s, FakeGitHub(), [], State(Path(tmp) / "state.json"),
                       log=lambda *a: None)

    def test_non_worker_does_not_publish_feed(self):
        with tempfile.TemporaryDirectory() as td:
            wf = self._wf(td, "conversation")
            self.assertFalse(wf._feed_allowed())
            wf._status_update(activity="comment_reply", provider="opencode-x",
                              current_work="o/r#1")
            st = wf.state.data.get("status", {})
            self.assertNotIn("activity", st)
            self.assertNotIn("provider", st)
            self.assertNotIn("current_work", st)

    def test_worker_publishes_feed(self):
        with tempfile.TemporaryDirectory() as td:
            wf = self._wf(td, "worker")
            self.assertTrue(wf._feed_allowed())
            wf._status_update(activity="coding", provider="opencode-x",
                              current_work="o/r#1")
            st = wf.state.data.get("status", {})
            self.assertEqual(st.get("activity"), "coding")
            self.assertEqual(st.get("provider"), "opencode-x")
            self.assertEqual(st.get("current_work"), "o/r#1")

    def test_cycle_started_not_clear_for_non_worker(self):
        with tempfile.TemporaryDirectory() as td:
            wf = self._wf(td, "work_checker")
            # seed a feed entry
            wf.state.set_current(work="o/r#1", activity="coding",
                                provider="opencode-x")
            wf._status_cycle_started(dry_run=False)
            st = wf.state.data.get("status", {})
            # feed preserved (not cleared by the non-worker agent)
            self.assertEqual(st.get("activity"), "coding")
            self.assertEqual(st.get("current_work"), "o/r#1")


class TestRepoDiscoveryStartup(unittest.TestCase):
    def test_ensure_repos_discovered_runs_script(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            script = root / "discover.py"
            script.write_text(
                "import sys, os\nos.makedirs(sys.argv[2], exist_ok=True)\n"
                "open(sys.argv[2] + '/called.txt', 'w').write('x')\n"
                "print('discovered')\n",
                encoding="utf-8")
            s = Settings.from_env(root, env={"LOOP_MULTI_AGENT": "1"})
            s = _replace_settings(s, repo_root=root,
                                 repo_discovery_script="discover.py",
                                 home=root / "home")
            actions = ensure_repos_discovered(s, None, lambda m: None)
            self.assertTrue((root / "home" / "called.txt").exists())
            self.assertTrue(actions)

    def test_ensure_repos_discovered_falls_back_to_sync(self):
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            s = Settings.from_env(root, env={"LOOP_MULTI_AGENT": "1"})
            s = _replace_settings(s, repo_root=root,
                                 repo_discovery_script="missing.sh",
                                 home=root / "home")
            # no gh client -> sync_repos would fail; ensure it doesn't raise
            actions = ensure_repos_discovered(s, None, lambda m: None)
            self.assertIsInstance(actions, list)

    def test_sync_repos_skips_empty_repo(self):
        # An empty repo (no commits, unborn HEAD) must be skipped, not raise
        # on checkout — otherwise one empty repo in the org kills every cycle.
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            empty = root / "empty-repo"
            empty.mkdir()
            subprocess.run(["git", "init", "-b", "main", str(empty)],
                           check=True, capture_output=True)
            # Give it an origin so it passes the "git checkout with origin"
            # gate and reaches the empty-repo check; no commits means the
            # HEAD is unborn, like a fresh clone of an empty repo.
            subprocess.run(["git", "-C", str(empty), "remote", "add",
                            "origin", "https://example.com/org/empty-repo.git"],
                           check=True, capture_output=True)
            # No commits: HEAD is unborn, like a fresh clone of an empty repo.

            class StubClient:
                def org_repos(self):
                    return ["empty-repo"]

                def repo_default_branch(self, repo):
                    return "main"

            actions = gh_mod.sync_repos(root, "org", StubClient(), False,
                                       lambda m: None)
            self.assertEqual(actions, ["skip org/empty-repo (empty repository)"])

    def test_sync_repos_skips_non_fast_forwardable_repo(self):
        # A repo whose local branch is ahead/diverged (or lacks an upstream)
        # must be skipped with a logged note, not raise — one such repo must
        # not fail the whole cycle (issue workers never idle/blocked on sync).
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            bare = root / "origin.git"
            subprocess.run(["git", "init", "--bare", "-b", "main", str(bare)],
                           check=True, capture_output=True)
            repo = root / "diverged-repo"
            subprocess.run(["git", "init", "-b", "main", str(repo)],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config",
                            "user.email", "t@example.com"],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "config",
                            "user.name", "t"], check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "remote", "add", "origin",
                            str(bare)], check=True, capture_output=True)
            (repo / "f.txt").write_text("one")
            subprocess.run(["git", "-C", str(repo), "add", "."],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "commit", "-m", "one"],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(repo), "push", "-u", "origin", "main"],
                           check=True, capture_output=True)
            # Diverge: origin gets a commit the local branch lacks and the
            # local branch gets one origin lacks, so `merge --ff-only
            # origin/main` must fail -> skip, not raise (cycle continues).
            divert = root / "divert"
            subprocess.run(["git", "clone", str(bare), str(divert)],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(divert), "config",
                            "user.email", "t@example.com"],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(divert), "config",
                            "user.name", "t"], check=True, capture_output=True)
            (divert / "r.txt").write_text("remote")
            subprocess.run(["git", "-C", str(divert), "add", "."],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(divert), "commit", "-m", "remote"],
                           check=True, capture_output=True)
            subprocess.run(["git", "-C", str(divert), "push", "origin", "main"],
                           check=True, capture_output=True)
            (repo / "f.txt").write_text("two")
            subprocess.run(["git", "-C", str(repo), "commit", "-am", "two"],
                           check=True, capture_output=True)

            class StubClient:
                def org_repos(self):
                    return ["diverged-repo"]

                def repo_default_branch(self, repo):
                    return "main"

            actions = gh_mod.sync_repos(root, "org", StubClient(), False,
                                       lambda m: None)
            # Self-recovering sync (#109) recovers a diverged checkout by
            # resetting it to origin instead of stalling the cycle. Either way
            # the repo must be handled and the cycle must continue.
            self.assertTrue(
                any(a.startswith("recovered org/diverged-repo")
                    or a.startswith("skip org/diverged-repo")
                    for a in actions),
                actions,
            )
            self.assertEqual(
                subprocess.run(["git", "-C", str(repo), "rev-parse", "HEAD"],
                               capture_output=True, text=True).stdout.strip(),
                subprocess.run(["git", "-C", str(bare), "rev-parse", "main"],
                               capture_output=True, text=True).stdout.strip(),
            )


def _replace_settings(settings, **fields):
    return dataclasses.replace(settings, **fields)


if __name__ == "__main__":
    unittest.main()


def test_next_work_sync_preserves_external_queue(tmp_path):
    # The daemon holds next_work in memory and otherwise never re-reads the file;
    # saves must not clobber externally-queued items nor resurrect drained ones.
    from agentic_loop.state import State
    p = tmp_path / "state.json"
    p.write_text(json.dumps({"next_work": ["o/r#1", "o/r#2"]}))
    st = State(p)
    st._sync_nw_on_save = True
    # stale in-memory ([]), save must NOT clobber the disk queue
    st.data["next_work"] = []
    st.save()
    assert State(p).next_work() == ["o/r#1", "o/r#2"]
    # external addition preserved on save
    p.write_text(json.dumps({"next_work": ["o/r#1", "o/r#2", "o/r#3"]}))
    st.data["next_work"] = []
    st.save()
    assert State(p).next_work() == ["o/r#1", "o/r#2", "o/r#3"]
    # draining one removes it but keeps the rest (incl external)
    assert st.pop_next_work() == "o/r#1"
    assert State(p).next_work() == ["o/r#2", "o/r#3"]
    # reload picks up disk
    st.data["next_work"] = []
    assert st.reload_next_work() == ["o/r#2", "o/r#3"]
