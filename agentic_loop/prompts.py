"""Prompt and comment builders for the loop. Pure functions, unit-tested."""
from __future__ import annotations


def _issue_ref(repo: str, issue: dict) -> str:
    return f"{repo}#{issue['number']}: {issue['title']}"


def build_coding_prompt(repo: str, issue: dict, branch: str, default_branch: str,
                          test_command: str | None, milestone_title: str) -> str:
    body = (issue.get("body") or "").strip() or "(no body — work from the title; keep scope minimal)"
    test_line = (
        f"Run the tests with: {test_command} — and keep running them until they pass."
        if test_command else
        "THIS REPO HAS NO TEST HARNESS YET: create a minimal one (tests/ with the "
        "repo's standard runner, e.g. python -m unittest/pytest, npm test, make test) "
        "with tests covering your change, and make it pass."
    )
    return f"""You are an autonomous coding agent working in the git repository checked out in the current directory (repo: {repo}).

TASK — implement GitHub issue {_issue_ref(repo, issue)} (milestone: {milestone_title}):
---
{body}
---

RULES (from CONTRIBUTING.md — follow exactly):
- You are already on branch `{branch}`, based on `{default_branch}`. Never commit to {default_branch}; only work on this branch.
- Write and update TESTS for your change in the same commit(s) as the code. {test_line}
- Keep the diff as small as possible: one issue, no unrelated reformatting, no new dependencies without a compelling reason.
- Never read, print, copy, or commit `.env` files or any API keys. Do not touch files outside this repo.
- Do NOT git commit, git push, or open pull requests yourself — the loop commits, pushes, and opens the PR after verifying change and tests.
- If the issue is impossible as stated, make NO changes and explain why in your final message.

Reuse existing patterns in the codebase. When done, summarize: what you changed, which tests you added, and the exact test command + result."""


def build_repair_prompt(repo: str, issue: dict, branch: str, test_command: str,
                        failure_output: str) -> str:
    tail = failure_output.strip()[-3000:]
    return f"""You previously implemented {_issue_ref(repo, issue)} on branch `{branch}` in this repo ({repo}), but the tests FAIL.

Fix the code (and your tests only if a test itself is wrong — say so) so the test command passes:
  {test_command}

Failure output (tail):
---
{tail}
---

Rules: smallest fix, no unrelated changes, never touch `.env`/secrets, do not git commit/push (the loop does that). Re-run the tests yourself and report the exact command and result."""


def build_feedback_prompt(repo: str, pr: dict, feedback: list[str]) -> str:
    joined = "\n\n".join(f"- {f.strip()[:2000]}" for f in feedback)
    return f"""You are an autonomous coding agent in repo {repo}, branch `{pr['head_ref']}`, PR #{pr['number']}: {pr['title']}.

Reviewers / the issue thread left feedback that must be addressed:
{joined}

Read the linked issue #{pr.get('issue_number', '?')} context in the repo if needed (CONTRIBUTING.md, specs). Make the smallest changes that fully address every point. Update/add tests, run the repo's test command until it passes. Do not git commit or push (the loop does). Never touch `.env` or secrets. In your final message, summarize per feedback point what you changed."""


def needs_info_comment(author: str, missing: list[str], repo: str, number: int) -> str:
    bullets = "\n".join(f"- {m}" for m in missing)
    return f"""@{author} 🤖 Agentic loop here — I looked at this issue but it doesn't contain enough detail to code safely, so I'm not starting yet.

Missing:
{bullets}

Please update the issue (acceptance criteria as a checklist help most), then remove the `agent:needs-info` label or comment that it's ready — the loop re-checks picked-up issues every cycle and will assign itself and start work. Details: {repo} CONTRIBUTING.md §3."""


def kickoff_comment(branch: str, milestone_title: str, test_command: str | None, issue_number: int) -> str:
    test = f"Test gate: `{test_command}` must pass before any PR/merge." if test_command \
        else "Test gate: a test harness + passing tests are required before any PR/merge (none exists yet — the agent must bootstrap one)."
    return (f"🤖 Agentic loop picking this up: assigned myself, added to milestone "
            f"`{milestone_title}`, branching `{branch}` off `development`.\n{test}\n"
            f"I'll open a PR with `Closes #{issue_number}` once tests pass.")
