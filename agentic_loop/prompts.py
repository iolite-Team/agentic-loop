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
- Default to ACTION. The issue may be brief, vague, or missing details — that is NOT a reason to stop. Choose the most standard, most plausible interpretation, implement it, and list your assumptions at the end of your final message (they go into the PR body for review).
- Never ask for more detail — nobody can answer you. If something is unspecified, assume the simplest reasonable thing and proceed. Only make NO changes if the issue gives literally no implementable direction (not even a clear title); in that case state in one sentence what single detail would unblock it.
- DEFER is a LAST RESORT for environment-impossible work only — needs hardware, an OS, credentials, or dependencies that don't exist here. Never defer because something is ambiguous, hard, or unfamiliar. Format: `DEFER: 24h — needs Windows hardware to test`. The loop retries after that time.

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


def build_conflict_prompt(repo: str, pr: dict, base_ref: str, files: list[str]) -> str:
    joined = "\n".join(f"- {f}" for f in files)
    return f"""You are an autonomous coding agent in repo {repo}, branch `{pr['head_ref']}`, PR #{pr['number']}: {pr['title']}.

This PR branch is conflicted against `{base_ref}` because other work merged while it was open. The loop has already merged `origin/{base_ref}` into your branch; the merge stopped with conflicts in:

{joined}

Resolve every conflict so the result preserves the intent of BOTH sides (the PR's changes and the newer `{base_ref}` changes). Read each conflicted hunk in context, including the linked issue #{pr.get('issue_number', '?')} if needed. Remove all conflict markers. Make the smallest changes that produce one coherent result — do not drop either side's work unless the code proves it obsolete. Update/add tests where the resolution changes behavior, and run the repo's test command until it passes.

Do not git commit, merge, or push (the loop finishes the merge commit and pushes). Never touch `.env` or secrets. In your final message, summarize per file how you resolved it."""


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


def build_comment_reply_prompt(repo: str, pr: dict, feedback: list[str]) -> str:
    joined = "\n\n".join(f"- {f.strip()[:2000]}" for f in feedback)
    return f"""You are the agentic loop replying to comments on PR #{pr['number']} ("{pr['title']}") in repo {repo}.

TEXT-ONLY TASK: answer the comment(s) below. Do NOT edit any files, do NOT run commands that change anything — your reply text is the entire output.

Comments:
{joined}

Write a helpful, concise reply in GitHub markdown (max ~1200 chars): answer the question directly, reference specifics from the PR/issue context if you mention any, and if the comment needs a human decision say exactly what decision is needed. Do not claim you changed code. Do not mention being an AI model beyond signing off as the agentic loop if natural."""


def build_triage_comment_prompt(repo: str, issue: dict, missing: list[str], author: str) -> str:
    bullets = "\n".join(f"- {m}" for m in missing)
    return f"""Write a short GitHub comment (TEXT ONLY, no file edits) to @{author} about issue #{issue['number']} ("{issue['title']}") in repo {repo}, which the agentic loop cannot start on yet.

It must:
- start with @{author}
- politely say the loop needs more detail before coding
- list exactly these missing pieces:
{bullets}
- ask them to update the issue with an acceptance-criteria checklist, remove the `agent:needs-info` label or comment that it is ready, and say the loop re-checks every cycle

Max ~900 chars, friendly, no filler. Output ONLY the comment text."""


def build_issue_draft_prompt(repo_name: str, rough_text: str) -> str:
    return f"""Turn the rough task note below into a well-formed GitHub issue for repo `{repo_name}` in the iolite-Team org. TEXT ONLY — output in exactly this format and nothing else:

TITLE: <one-line imperative title, max 80 chars>
BODY:
<markdown body with: ## Goal (1-2 sentences), ## Acceptance criteria (- [ ] checklist, concrete, testable), ## Context (only facts given in the note; write "none given" rather than inventing), ## Out of scope (only if the note implies it, else omit)

Rough note:
---
{rough_text.strip()[:4000]}
---"""


def build_possible_issues_prompt(repo_name: str) -> str:
    """Build a prompt that asks the agent to find possible issues before opening them."""
    return f"""Inspect repo `{repo_name}` in the iolite-Team org and identify concrete, actionable issues that are not already open.

Rules:
- Do not invent work merely to create issues.
- Review the code, tests, CI, README, issue templates, and open issues first.
- Open an issue only when the evidence is clear and the change is actionable.
- Avoid duplicates: if an existing open issue covers a problem, leave it alone or attach a focused comment.
- Use one issue per problem. Include goal, acceptance criteria, context, and out-of-scope sections.
- Do not change repository files or create branches. GitHub issue mutations are allowed only after the checks above pass.
- Prefer bug, enhancement, documentation, or chore labels that already exist in the repository.
- Never expose `.env` values or secrets.

For each candidate, report whether you would open it, skip it as a duplicate, or need a human decision."""


def build_issue_tagging_prompt(repo_name: str, open_issues: list[dict],
                               open_milestones: list[dict],
                               available_labels: list[str]) -> str:
    """Build a text-only triage plan for labels and milestone assignments."""
    issues = "\n".join(
        f"- #{i.get('number')}: {i.get('title','')} "
        f"[labels: {', '.join(i.get('labels', []) or ['none'])}; "
        f"milestone: {i.get('milestone') or 'none'}]"
        for i in open_issues
    ) or "(none)"
    milestones = ", ".join(str(m.get("title", "")) for m in open_milestones if m.get("title")) or "(none)"
    labels = ", ".join(available_labels) or "(none)"
    return f"""Triage all open issues in repo `{repo_name}` in the iolite-Team org.

Available labels: {labels}
Open milestones: {milestones}

Open issues:
{issues}

Return a concise, deterministic plan with one line per issue:
`#NN -> labels: label-a, label-b -> milestone: title-or-none -> reason: ...`

Rules:
- Add only existing labels.
- Preserve unrelated existing labels unless clearly stale.
- Ensure bug reports have a bug/fix label, feature requests an enhancement/feature label, and docs work a docs label.
- Assign at most one priority label.
- Assign milestone only when the issue clearly belongs to an existing milestone or matches the current release.
- Do not close, assign people, or invent a milestone.
- Do not edit files; output only the triage plan."""


def build_issue_cleanup_prompt(repo_name: str) -> str:
    """Build a conservative repository-cleanup prompt."""
    return f"""Perform a conservative cleanup review of repo `{repo_name}` in the iolite-Team org.

Focus on:
- duplicate or superseded open issues;
- stale `agent:needs-info`, `agent:working`, and `agent:deferred` labels;
- issues closed by merged PRs but still left open;
- stale branches and draft PRs that are no longer actionable;
- broken or redundant documentation;
- test gaps and small, safe maintenance tasks.

Rules:
- Inspect evidence before recommending or making a mutation.
- Do not close issues or merge, delete, or rewrite content unless the linked evidence is definitive.
- Prefer comments that explain why an item is stale over destructive cleanup.
- Do not delete branches, close PRs, or close issues without a concrete linked reason.
- Do not add duplicate issues for cleanup findings; open a new issue only for a real, scoped gap.
- Keep changes small and separate; never mix cleanup into an unrelated implementation.
- Never commit or push secrets, and never mutate `.env`.

Return: actions taken, actions skipped and why, and follow-up issues opened."""


def parse_issue_draft(text: str) -> tuple[str, str] | None:
    """Parse TITLE:/BODY: agent output into (title, body)."""
    if not text or "TITLE:" not in text:
        return None
    title = ""
    body_lines: list[str] = []
    in_body = False
    for line in text.splitlines():
        s = line.strip()
        if not in_body and s.upper().startswith("TITLE:"):
            title = s[6:].strip().strip("*_`\"'")
            continue
        if s.upper().startswith("BODY:"):
            in_body = True
            rest = s[5:].strip()
            if rest:
                body_lines.append(rest)
            continue
        if in_body:
            body_lines.append(line)
    body = "\n".join(body_lines).strip()
    if not title or len(title) > 120 or len(body) < 20:
        return None
    return title, body
