"""The agentic loop cycle.

sync all org repos → handle feedback on loop PRs → pick an issue from
any repo → milestone → assign self → sufficiency check (ping author if
too vague) → agent codes (+ writes tests) → tests must pass → commit,
push, PR → merge gate (approved, or explicit admin-bypass mode).

GitHub and the agent runner are injected, so the whole cycle is
unit-testable offline with fakes.
"""
from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import prompts
from .config import Settings
from .defer import extract_agent_defer, parse_defer_command, resolve_defer_until
from .messages import render_message
from .github import GitHub, sync_repos
from .providers import Provider, extract_reply_text, providers_for_activity, run_provider
from .state import State
from .targeting import Selection, TargetError, build_selection

BRANCH_TYPES = ("feat", "fix", "docs", "chore", "agent", "refactor")


class WorkflowError(RuntimeError):
    pass


@dataclass
class Gate:
    """One eligibility check for a manually targeted issue (#9)."""

    name: str
    ok: bool
    detail: str
    hard: bool = True  # hard gates block processing; soft gates only advise


@dataclass
class TargetEligibility:
    gates: list[Gate] = field(default_factory=list)

    @property
    def blockers(self) -> list[str]:
        return [f"{g.name} — {g.detail}" for g in self.gates if not g.ok and g.hard]

    @property
    def eligible(self) -> bool:
        return not self.blockers


class AllProvidersExhausted(RuntimeError):
    def __init__(self, tried: list[str]):
        super().__init__(f"all agent providers exhausted: {', '.join(tried) or 'none available'}")
        self.tried = tried


# --------------------------------------------------------------------------
# Pure helpers (unit-tested)
# --------------------------------------------------------------------------

def slugify(title: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    slug = slug[:max_len].rstrip("-")
    return slug or "task"


def detect_type(issue: dict) -> str:
    labels = {str(l).lower() for l in issue.get("labels", [])}
    if labels & {"bug", "fix"}:
        return "fix"
    if labels & {"documentation", "docs"}:
        return "docs"
    if labels & {"chore"}:
        return "chore"
    if labels & {"enhancement", "feature", "feat"}:
        return "feat"
    m = re.match(r"\s*\[?(feat|fix|docs|chore|agent|refactor)\s*(?:\]|:)", issue.get("title", ""), re.I)
    if m:
        t = m.group(1).lower()
        return "fix" if t == "bug" else t
    if re.match(r"\s*\[?(bug|fix)\b", issue.get("title", ""), re.I):
        return "fix"
    return "feat"


def branch_name(issue: dict) -> str:
    return f"{detect_type(issue)}/{issue['number']}-{slugify(issue.get('title', 'task'))}"


def clean_title(title: str, max_len: int = 60) -> str:
    t = re.sub(r"^\s*\[?(feat|fix|bug|docs|chore|agent|refactor)\s*(?:\]|:)\s*", "", title, flags=re.I)
    t = re.sub(r"\s+", " ", t).strip().rstrip(".")
    return t[:max_len].strip() or "task"


def score_issue(issue: dict) -> tuple[int, list[str]]:
    """Rate how codable an issue is. Returns (score, missing-detail list)."""
    body = (issue.get("body") or "").strip()
    title = issue.get("title", "")
    low = body.lower()
    score = 0
    missing: list[str] = []
    if len(body) >= 200:
        score += 2
    elif len(body) >= 80:
        score += 1
    else:
        missing.append(f"issue body is only {len(body)} chars — add context (what, where, why)")
    if "- [ ]" in body or "- [x]" in body:
        score += 3
    else:
        missing.append("no acceptance-criteria checklist (`- [ ]` items)")
    if "acceptance" in low or "criteria" in low or "expected" in low:
        score += 1
    if re.search(r"https?://|#\d+|`[^`]+`|\b[\w./-]+\.(py|ts|js|md|rs|go|json|toml)\b", body):
        score += 1
    else:
        missing.append("no links, file references, or related issues for context")
    if len(title) >= 15:
        score += 1
    else:
        missing.append("title is too vague — say what should exist")
    if re.search(r"\b(tbd|todo|lorem|placeholder|asdf)\b", low):
        score -= 3
        missing.append("body contains TBD/placeholder text instead of detail")
    is_bug = detect_type(issue) == "fix"
    if is_bug:
        if ("repro" in low or "steps" in low) and "expected" in low:
            score += 2
        else:
            missing.append("bug report lacks reproduction steps / expected behaviour")
    return score, missing


def pick_milestone(milestones: list[dict]) -> dict | None:
    if not milestones:
        return None
    return sorted(milestones, key=lambda m: (m.get("due_on") is None, m.get("due_on") or "", m["number"]))[0]


def next_milestone_title(latest_tag: str) -> str:
    m = re.search(r"(\d+)\.(\d+)\.(\d+)", latest_tag or "")
    if m:
        return f"v{int(m.group(1))}.{int(m.group(2))}.{int(m.group(3)) + 1}"
    return "v0.1.0"


def milestone_due_iso(today: date) -> str:
    return f"{(today + timedelta(days=14)).isoformat()}T23:59:59Z"


def discover_test_command(path: Path) -> list[str] | None:
    makefile = path / "Makefile"
    if makefile.exists() and re.search(r"^test\s*:", makefile.read_text(errors="replace"), re.M):
        return ["make", "test"]
    pkg = path / "package.json"
    if pkg.exists():
        try:
            scripts = json.loads(pkg.read_text(errors="replace")).get("scripts", {})
        except ValueError:
            scripts = {}
        if isinstance(scripts, dict) and scripts.get("test"):
            return ["npm", "test"]
    if (path / "go.mod").exists():
        return ["go", "test", "./..."]
    if (path / "Cargo.toml").exists():
        return ["cargo", "test"]
    if any((path / n).exists() for n in ("pytest.ini", "pyproject.toml", "setup.cfg")) and \
            (path / "tests").exists():
        return [sys.executable, "-m", "pytest", "-q"]
    if (path / "tests").is_dir():
        return [sys.executable, "-m", "unittest", "discover", "-s", "tests", "-v"]
    if (path / "run_tests.sh").exists():
        return ["./run_tests.sh"]
    return None


def test_command_str(cmd: list[str] | None) -> str | None:
    return shlex.join(cmd) if cmd else None


def only_docs_changed(paths: list[str]) -> bool:
    if not paths:
        return False
    doc_suffixes = (".md", ".rst", ".txt")
    for p in paths:
        if p.startswith("docs/") or p.endswith(doc_suffixes) or Path(p).name == "LICENSE":
            continue
        return False
    return True


def scope_for_paths(paths: list[str]) -> str:
    for p in paths:
        part = Path(p).parts[0] if Path(p).parts else ""
        if part in ("docs", "tests"):
            return part
        if part == ".github":
            return "workflow"
        if re.fullmatch(r"[a-z][a-z0-9-]{1,19}", part or ""):
            return part
    return "core"


PRIORITY_LABELS = [
    ("priority: critical", "b60205"),
    ("priority: high", "d93f0b"),
    ("priority: medium", "fbca04"),
    ("priority: low", "0e8a16"),
]


def priority_rank(issue: dict) -> int:
    """0=critical ... 3=low, 4=no priority label. Lower is picked first."""
    labels = {str(l).lower() for l in issue.get("labels", [])}
    for i, (name, _color) in enumerate(PRIORITY_LABELS):
        if name in labels:
            return i
    return len(PRIORITY_LABELS)


def _parse_dt(value) -> datetime | None:
    if not value:
        return None
    try:
        return datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    except ValueError:
        return None


def is_stale_assignment(issue: dict, now: datetime, days: int) -> bool:
    """True if assigned to someone and untouched for `days` (steal-able)."""
    if not issue.get("assignees"):
        return False
    upd = _parse_dt(issue.get("updated_at") or issue.get("created_at"))
    if upd is None:
        return False
    if upd.tzinfo is None:
        upd = upd.replace(tzinfo=timezone.utc)
    return (now - upd).total_seconds() >= days * 86400


def ensure_priority_labels(gh, repo: str) -> None:
    for name, color in PRIORITY_LABELS:
        gh.ensure_label(repo, name, color, "Agentic loop priority routing")


_CLOSES_RE = re.compile(r"\b(?:closes|fixes|resolves|resolved)\s+#(\d+)", re.IGNORECASE)


def parse_closes_refs(body: str) -> list[int]:
    return [int(m) for m in _CLOSES_RE.findall(body or "")]


_ROADMAP_ITEM_RE = re.compile(r"^\s*[-*]\s+\[\s\]\s+(.+)$")


def parse_roadmap_items(text: str) -> list[str]:
    """Unchecked `- [ ] item` lines from a ROADMAP.md, in order."""
    items: list[str] = []
    for line in (text or "").splitlines():
        m = _ROADMAP_ITEM_RE.match(line)
        if m:
            item = m.group(1).strip()
            if len(item) >= 8:
                items.append(item)
    return items


def item_covered(item: str, open_titles: list[str]) -> bool:
    """True if an open issue title already covers this backlog item."""
    key = re.sub(r"[^a-z0-9 ]", "", item.lower())
    key = re.sub(r"\s+", " ", key).strip()
    probe = key[:48]
    for title in open_titles:
        t = re.sub(r"[^a-z0-9 ]", "", title.lower())
        t = re.sub(r"\s+", " ", t).strip()
        if probe and (probe in t or t[:48] in key):
            return True
    return False


def author_replied_since(issue_comments: list[dict], author: str, since_iso: str) -> bool:
    if not author or not since_iso:
        return False
    for c in issue_comments:
        if c.get("author") != author:
            continue
        created = c.get("created_at") or ""
        if created > since_iso:
            return True
    return False


_CODE_RE = re.compile(
    r"\b(fix|add|remove|delete|change|implement|update|refactor|rename|move|replace|"
    r"should|must|needs?\s+to|please|required?|broke|broken|bug|error|fail\w*)\b",
    re.IGNORECASE,
)


def classify_feedback(feedback: list[str], has_changes_requested: bool) -> str:
    """Route PR feedback: 'code' (needs strong model) vs 'text' (cheap reply)."""
    if has_changes_requested:
        return "code"
    return "code" if _CODE_RE.search("\n".join(feedback)) else "text"


# --------------------------------------------------------------------------
# Workflow
# --------------------------------------------------------------------------

class Workflow:
    def __init__(self, settings: Settings, gh: GitHub, providers: list[Provider],
                 state: State, agent_runner=None, test_runner=None, log=print):
        self.s = settings
        self.gh = gh
        self.providers = providers
        self.state = state
        self.agent_runner = agent_runner  # callable(prompt, cwd) -> result w/ .ok/.provider_name
        self.test_runner = test_runner    # callable(cmd, cwd) -> (ok, output)
        self.log = log

    # -- git helpers -----------------------------------------------------------
    def _git(self, cwd: Path, *args: str, check: bool = True) -> str:
        r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
        out = (r.stdout or "") + (r.stderr or "")
        if check and r.returncode != 0:
            raise WorkflowError(f"git {' '.join(args[:3])} failed in {cwd}: {out.strip()[-500:]}")
        return r.stdout or ""

    def _changed_paths(self, cwd: Path) -> list[str]:
        out = self._git(cwd, "status", "--porcelain")
        paths = []
        for line in out.splitlines():
            p = line[3:].strip().strip('"')
            if " -> " in p:
                p = p.split(" -> ")[-1]
            if p:
                paths.append(p)
        return paths

    def _checkout_branch(self, cwd: Path, branch: str, base: str) -> None:
        self._git(cwd, "fetch", "origin", check=False)
        exists = self._git(cwd, "rev-parse", "--verify", f"refs/heads/{branch}", check=False)
        if exists.strip():
            self._git(cwd, "checkout", branch)
            # Test what is actually on the remote branch, not a stale local
            # copy: PR/issue branches get updated after creation (fix pushes,
            # review feedback), and the local checkout may lag behind.
            self._git(cwd, "pull", "--ff-only", "origin", branch, check=False)
        else:
            if self._git(cwd, "rev-parse", "--verify", f"origin/{base}", check=False).strip():
                self._git(cwd, "checkout", "-b", branch, f"origin/{base}")
            else:
                self._git(cwd, "checkout", "-b", branch)

    def _commit_all(self, cwd: Path, message: str) -> str | None:
        # Drop a leftover loop-generated CrowLLM provider config (untracked
        # opencode.json containing our crowllm provider) before committing.
        cfg = cwd / "opencode.json"
        if cfg.exists() and not self._git(cwd, "ls-files", "--", "opencode.json", check=False).strip():
            try:
                if '"crowllm"' in cfg.read_text(encoding="utf-8", errors="replace"):
                    cfg.unlink()
            except OSError:
                pass
        changed = self._changed_paths(cwd)
        for p in changed:
            if Path(p).name == ".env" or (p.endswith(".env") and not p.endswith(".env.example")):
                raise WorkflowError(f"refusing to commit env file: {p}")
        if not changed:
            return None
        self._git(cwd, "add", "-A")
        staged = self._git(cwd, "diff", "--cached", "--name-only")
        if ".env" in [ln.strip() for ln in staged.splitlines()]:
            self._git(cwd, "reset", check=False)
            raise WorkflowError("refusing to commit .env")
        self._git(cwd, "commit", "-m", message)
        return self._git(cwd, "rev-parse", "--short", "HEAD").strip()

    def push_branch(self, cwd: Path, branch: str) -> None:
        self._git(cwd, "push", "-u", "origin", branch)

    # -- agent execution -----------------------------------------------------------
    def _run_agent(self, prompt: str, cwd: Path, activity: str = "coding"):
        if self.agent_runner is not None:
            return self.agent_runner(prompt, cwd)
        base_env = dict(os.environ)
        base_env.update(self.s.env)
        chain = providers_for_activity(activity, self.providers, self.s.activity_routes)
        self.log(f"activity {activity}: chain {[p.name for p in chain]}")
        tried: list[str] = []
        last = None
        for p in chain:
            if not self.state.provider_available(p.name):
                self.log(f"provider {p.name}: in cooldown, skipping")
                continue
            self.log(f"agent run via {p.name} (model {p.model}) in {cwd}")
            res = run_provider(p, prompt, cwd, base_env, self.s.agent_timeout_seconds)
            last = res
            if res.ok:
                return res
            tried.append(p.name)
            if res.classification in ("exhausted", "dead"):
                self.state.mark_provider_exhausted(
                    p.name, self.s.provider_cooldown_seconds,
                    f"{res.classification}: {res.output_tail[-160:]}")
                self.log(f"provider {p.name} {res.classification} — rotating to next")
            else:
                self.log(f"provider {p.name} failed ({res.classification}), trying next")
        raise AllProvidersExhausted(tried or [p.name for p in chain])

    def _run_text_agent(self, prompt: str, cwd: Path, activity: str) -> str | None:
        """Run a TEXT-ONLY activity; returns reply text or None.

        Refuses to run on a dirty tree and discards any edits the agent
        might nevertheless make — text activities must never change code.
        """
        if not cwd.exists():
            return None
        try:
            dirty = self._git(cwd, "status", "--porcelain", check=False).strip()
        except Exception:
            dirty = "?"
        if dirty:
            self.log(f"text activity {activity}: worktree dirty, skipping")
            return None
        try:
            res = self._run_agent(prompt, cwd, activity)
        except AllProvidersExhausted:
            self.log(f"text activity {activity}: all providers exhausted")
            return None
        if res is None or not getattr(res, "ok", False):
            return None
        text = (getattr(res, "text", "") or extract_reply_text(getattr(res, "output_tail", "") or "")).strip()
        if self._changed_paths(cwd):
            self.log(f"text activity {activity}: agent edited files — discarding")
            self._git(cwd, "checkout", "--", ".", check=False)
            self._git(cwd, "clean", "-fd", check=False)
            return None
        return text or None

    def _run_tests(self, cmd: list[str] | None, cwd: Path) -> tuple[bool | None, str]:
        if cmd is None:
            return None, "no test command discovered"
        if self.test_runner is not None:
            return self.test_runner(cmd, cwd)
        try:
            r = subprocess.run(cmd, cwd=cwd, timeout=self.s.test_timeout_seconds,
                               capture_output=True, text=True)
            return r.returncode == 0, ((r.stdout or "") + (r.stderr or ""))[-3000:]
        except subprocess.TimeoutExpired:
            return False, "[loop] test command timed out"

    def _agent_and_test(self, cwd: Path, prompt: str, repair_context: dict,
                        activity: str = "coding") -> dict:
        """Run agent, then tests, with repair attempts. Returns outcome dict."""
        res = self._run_agent(prompt, cwd, activity)
        if not res.ok:
            return {"agent_ok": False, "provider": res.provider_name,
                    "classification": getattr(res, "classification", None),
                    "tests_ok": None, "test_cmd": None, "test_output": res.output_tail,
                    "agent_text": getattr(res, "text", "") or "",
                    "changed": self._changed_paths(cwd)}
        # Agent asked to defer — no changes to test, skip the test phase.
        if extract_agent_defer(getattr(res, "text", "") or ""):
            return {"agent_ok": True, "provider": res.provider_name, "classification": None,
                    "tests_ok": None, "test_cmd": None, "test_output": "",
                    "agent_text": getattr(res, "text", "") or "",
                    "changed": self._changed_paths(cwd)}
        tests_ok: bool | None = None
        test_output = ""
        cmd = discover_test_command(cwd)
        for attempt in range(self.s.max_repair_attempts + 1):
            tests_ok, test_output = self._run_tests(cmd, cwd)
            if tests_ok is not False:
                break
            if attempt >= self.s.max_repair_attempts:
                break
            self.log(f"tests failed (attempt {attempt + 1}); asking agent to repair")
            repair = prompts.build_repair_prompt(
                repair_context["repo"], repair_context["issue"], repair_context["branch"],
                test_command_str(cmd) or "?", test_output)
            res2 = self._run_agent(repair, cwd, "repair")
            if not res2.ok:
                return {"agent_ok": False, "provider": res2.provider_name,
                        "classification": getattr(res2, "classification", None),
                        "tests_ok": False, "test_cmd": cmd,
                        "test_output": test_output + "\n[repair agent failed]",
                        "changed": self._changed_paths(cwd)}
            res = res2
        return {"agent_ok": True, "provider": res.provider_name, "classification": None,
                "tests_ok": tests_ok, "test_cmd": cmd, "test_output": test_output,
                "agent_text": getattr(res, "text", "") or "",
                "changed": self._changed_paths(cwd)}

    # -- target resolution (#9) -------------------------------------------------------
    def resolve_selection(self, only_repo: str | None,
                          only_issue: "str | int | None") -> Selection:
        """Parse/validate the manual selectors against the live org repo list."""
        return build_selection(only_repo, only_issue, self.s.org, self.gh.org_repos())

    def _find_open_issue_matches(self, names: list[str], number: int
                                 ) -> list[tuple[str, str, dict]]:
        """All open issues with this number across the given bare repo names."""
        matches: list[tuple[str, str, dict]] = []
        for name in names:
            full = f"{self.s.org}/{name}"
            for issue in self.gh.list_open_issues(full):
                if issue["number"] == number:
                    matches.append((full, name, issue))
        return matches

    def _find_open_issue(self, names: list[str], number: int
                         ) -> tuple[str, str, dict] | None:
        """Locate an open issue by number across the given bare repo names."""
        matches = self._find_open_issue_matches(names, number)
        return matches[0] if matches else None

    # -- main cycle ------------------------------------------------------------------
    def run_cycle(self, only_repo: str | None = None,
                  only_issue: "str | int | None" = None,
                  dry_run: bool = False) -> dict:
        actions: list[str] = []
        me = self.s.operator
        if not me:
            try:
                me = self.gh.current_user()
            except Exception:
                me = "loop-bot"
        # Resolve and validate manual targeting BEFORE sync or any mutation:
        # malformed, cross-org, unknown-repo, or missing-issue targets abort.
        selection = self.resolve_selection(only_repo, only_issue)
        names = selection.names
        manual_target = bool(selection.repo_arg or selection.issue_arg)
        if selection.issue_number is not None:
            matches = self._find_open_issue_matches(names, selection.issue_number)
            if not matches:
                raise TargetError(
                    f"issue #{selection.issue_number} not found among OPEN issues in "
                    f"{selection.scope_text()} — check the number/repo (it may be closed)")
            if selection.pinned_name is None and len(matches) > 1:
                candidates = ", ".join(f"{full}#{selection.issue_number}"
                                        for full, _n, _i in matches)
                raise TargetError(
                    f"issue #{selection.issue_number} is ambiguous — open issues with "
                    f"that number exist in several repos: {candidates}. Re-run with "
                    "--repo NAME or an OWNER/REPO#N / issue URL to pick one")
            if selection.pinned_name is None:
                # Bare number matched exactly one repo: focus the whole cycle on it.
                _full, resolved_name, _issue = matches[0]
                selection.pinned_name = resolved_name
                selection.names = [resolved_name]
                names = selection.names
        if manual_target:
            actions.append(f"target: {selection.describe()}")
        actions += sync_repos(self.s.home, self.s.org, self.gh, dry_run, self.log)
        pr_actioned = False
        try:
            for name in names:
                full = f"{self.s.org}/{name}"
                for pr in self.gh.list_open_prs(full):
                    if pr["author"] != me:
                        continue
                    if not any(pr["head_ref"].startswith(f"{t}/") for t in BRANCH_TYPES):
                        continue
                    act = self._handle_pr(full, name, pr, me, dry_run)
                    if act:
                        actions.append(act)
                        pr_actioned = True
            # Honor /defer and /undefer commands before picking work.
            for name in names:
                actions += self._process_defer_commands(f"{self.s.org}/{name}", me, dry_run)
            now = datetime.now(timezone.utc)
            if selection.issue_number is not None:
                # Explicit issue target: evaluate the SAME safeguards as normal
                # selection (labels, assignment, deferral, merge state,
                # sufficiency) and process it at most once — never fall back to
                # priority picking another issue.
                actions += self._run_pinned_issue(selection, me, now, dry_run)
                return {"actions": actions, "exhausted": False, "me": me}
            # Pick issues and work them. If one can't be done right now
            # (agent failure, no changes, deferred, needs-info), record why
            # and MOVE ON to the next issue instead of ending the cycle —
            # capped by LOOP_MAX_ATTEMPTS_PER_CYCLE. `max_issues_per_cycle`
            # still caps how many issues may reach a PR in one cycle.
            worked = 0
            attempts = 0
            attempted: set[str] = set()
            while attempts < self.s.max_attempts_per_cycle:
                picked = None
                for name in names:
                    issue = self._pick_issue(f"{self.s.org}/{name}", me,
                                             now=now, skip_keys=attempted)
                    if issue is not None:
                        picked = (name, issue)
                        break
                if picked is None:
                    break
                name, issue = picked
                full = f"{self.s.org}/{name}"
                key = f"{full}#{issue['number']}"
                attempted.add(key)
                attempts += 1
                act, kind = self._process_issue(full, name, issue, me, dry_run)
                if act:
                    actions.append(act)
                if kind == "failed" and not dry_run:
                    # Cooldown so this issue isn't re-picked immediately;
                    # other issues get a chance first.
                    retry_at = now + timedelta(seconds=self.s.failed_retry_seconds)
                    self.state.record_issue(key, failed_until=retry_at.isoformat())
                elif kind == "worked":
                    worked += 1
                    if worked >= self.s.max_issues_per_cycle:
                        break
            # Idle housekeeping: nothing to code and no PR work — tidy up
            # (finish my PRs, close stale/resolved issues), then seed new
            # backlog issues so there's always work to do.
            if not (worked or pr_actioned):
                if self.s.housekeeping:
                    for name in names:
                        actions += self._housekeeping_repo(f"{self.s.org}/{name}", name, me, dry_run)
                if self.s.backlog and (selection.pinned_name is None
                                       or selection.pinned_name == self.s.backlog_repo):
                    act = self._seed_backlog(dry_run)
                    if act:
                        actions.append(act)
        except AllProvidersExhausted as e:
            actions.append(f"ALL PROVIDERS EXHAUSTED ({', '.join(e.tried)}) — back off and retry later")
            return {"actions": actions, "exhausted": True, "me": me}
        return {"actions": actions, "exhausted": False, "me": me}

    # -- forced-target eligibility (#9) ------------------------------------------------
    def _pr_links_issue(self, pr: dict, number: int) -> bool:
        if number in parse_closes_refs(pr.get("body", "") or ""):
            return True
        head = pr.get("head_ref", "") or ""
        return bool(re.match(rf"^(?:{'|'.join(BRANCH_TYPES)})/{number}(?:-|$)", head))

    def _linked_pr_state(self, repo: str, number: int, rec: dict) -> str | None:
        """Why an issue already has PR/merge work in flight, else None."""
        if rec.get("merged_pr"):
            return f"already merged via PR #{rec['merged_pr']}"
        if rec.get("pr_opened"):
            return f"open loop PR #{rec.get('pr_number') or '?'} tracks it (PR feedback path)"
        for pr in self.gh.list_open_prs(repo):
            if self._pr_links_issue(pr, number):
                return f"open PR #{pr['number']} ({pr.get('head_ref', '')}) already references it"
        for pr in self.gh.list_merged_prs(repo):
            if self._pr_links_issue(pr, number):
                return f"merged PR #{pr['number']} already references/closes it"
        return None

    def _evaluate_target(self, repo: str, issue: dict, me: str,
                         now: datetime) -> TargetEligibility:
        """Read-only safety evaluation for an explicitly targeted issue.

        Mirrors the gates in ``_pick_issue`` plus merge-state and
        sufficiency reporting, so forcing a target never bypasses the
        loop's assignment/defer/duplicate-work safeguards.
        """
        s = self.s
        n = issue["number"]
        key = f"{repo}#{n}"
        labels = set(issue.get("labels", []))
        assignees = list(issue.get("assignees", []))
        mine = me in assignees
        stale = is_stale_assignment(issue, now, s.stale_assignee_days)
        gates: list[Gate] = []

        if assignees and not mine and not stale:
            gates.append(Gate(
                "assignee", False,
                f"assigned to {', '.join('@' + a for a in assignees)} and untouched "
                f"< {s.stale_assignee_days}d"))
        elif assignees and not mine and stale:
            gates.append(Gate(
                "assignee", True,
                f"assigned to {', '.join('@' + a for a in assignees)} but stale "
                f"≥ {s.stale_assignee_days}d — takeover allowed"))
        else:
            gates.append(Gate("assignee", True, "unassigned or already assigned to the loop"))

        if s.label_working in labels and not mine and not stale:
            gates.append(Gate(
                "working label", False,
                f"{s.label_working} present and assignment is not stale — another agent is on it"))
        else:
            gates.append(Gate("working label", True, "no active foreign-agent claim"))

        if s.label_needs_info in labels:
            rec = self.state.issue_record(key)
            pinged = rec.get("needs_info_pinged", "") or issue.get("updated_at", "")
            comments = self.gh.issue_comments(repo, n)
            author = issue.get("author", "")
            if pinged and author_replied_since(comments, author, pinged):
                gates.append(Gate(
                    "needs-info", True, "author replied — loop will clear the label and proceed"))
            else:
                gates.append(Gate(
                    "needs-info", False,
                    f"{s.label_needs_info}: waiting on @{author or 'author'} to supply detail"))
        else:
            gates.append(Gate("needs-info", True, "no detail request pending"))

        rec = self.state.issue_record(key)
        deferred_raw = rec.get("deferred_until", "")
        deferred_dt = _parse_dt(deferred_raw)
        if deferred_dt is not None and deferred_dt.tzinfo is None:
            deferred_dt = deferred_dt.replace(tzinfo=timezone.utc)
        if deferred_dt is not None and deferred_dt > now:
            gates.append(Gate("deferral", False, f"deferred until {deferred_raw}"))
        elif s.label_deferred in labels and not (deferred_dt is not None and deferred_dt <= now):
            gates.append(Gate(
                "deferral", False,
                f"{s.label_deferred} label present — deferred (comment /undefer to resume)"))
        elif deferred_dt is not None and deferred_dt <= now:
            gates.append(Gate("deferral", True, "deferral expired — loop will clear it"))
        else:
            gates.append(Gate("deferral", True, "not deferred"))

        merge_reason = self._linked_pr_state(repo, n, rec)
        if merge_reason:
            gates.append(Gate("merge state", False, merge_reason))
        else:
            gates.append(Gate("merge state", True, "no linked open/merged PR"))

        score, missing = score_issue(issue)
        if score >= s.min_issue_score:
            gates.append(Gate("sufficiency", True, f"score {score} ≥ {s.min_issue_score}",
                              hard=False))
        else:
            gates.append(Gate(
                "sufficiency", False,
                f"score {score} < {s.min_issue_score} — {'; '.join(missing[:2])}",
                hard=False))
        return TargetEligibility(gates)

    def _run_pinned_issue(self, selection: Selection, me: str, now: datetime,
                          dry_run: bool) -> list[str]:
        """Resolve one explicit issue target, report eligibility, process once."""
        number = selection.issue_number
        located = self._find_open_issue(selection.names, number)
        if located is None:
            # It was open at cycle start; the PR phase may have merged+closed it.
            return [f"target {selection.scope_text()}#{number}: no longer open "
                    "(likely closed by a PR merged this cycle) — nothing to do"]
        full, name, issue = located
        eligibility = self._evaluate_target(full, issue, me, now)
        prefix = "[dry-run] " if dry_run else ""
        lines = [f"{prefix}resolved target {full}#{number}: {issue.get('title', '')!r}"]
        for g in eligibility.gates:
            mark = "ok" if g.ok else ("warn" if not g.hard else "blocked")
            lines.append(f"{prefix}  [{mark}] {g.name}: {g.detail}")
        if eligibility.blockers:
            lines.append(
                f"{prefix}{full}#{number}: NOT eligible — "
                + "; ".join(eligibility.blockers))
            return lines
        # Soft gates (sufficiency) are enforced inside _process_issue, which
        # runs the existing detail-ping triage flow for thin issues.
        act, kind = self._process_issue(full, name, issue, me, dry_run)
        if act:
            lines.append(act)
        if kind == "failed" and not dry_run:
            retry_at = now + timedelta(seconds=self.s.failed_retry_seconds)
            self.state.record_issue(f"{full}#{number}", failed_until=retry_at.isoformat())
        return lines

    # -- idle housekeeping ---------------------------------------------------------
    def _housekeeping_repo(self, repo: str, repo_name: str, me: str, dry: bool) -> list[str]:
        actions: list[str] = []
        actions += self._finish_my_prs(repo, repo_name, me, dry)
        actions += self._close_stale_needs_info(repo, dry)
        actions += self._close_merged_issue_refs(repo, dry)
        return actions

    def _finish_my_prs(self, repo: str, repo_name: str, me: str, dry: bool) -> list[str]:
        """Flip my draft PRs to ready once their tests are green (forgotten work)."""
        out: list[str] = []
        cwd = self.s.home / repo_name
        for pr in self.gh.list_open_prs(repo):
            if pr["author"] != me or not pr.get("draft"):
                continue
            if not any(pr["head_ref"].startswith(f"{t}/") for t in BRANCH_TYPES):
                continue
            n = pr["number"]
            if dry:
                out.append(f"[dry-run] {repo}#{n}: would re-check tests, flip ready if green")
                continue
            if not cwd.exists():
                continue
            try:
                self._checkout_branch(cwd, pr["head_ref"], pr["base_ref"])
                cmd = discover_test_command(cwd)
                ok, _test_output = self._run_tests(cmd, cwd)
                if ok is True:
                    self.gh.mark_pr_ready(repo, n)
                    self.gh.comment_pr(repo, n, render_message(
                        self.s.messages, "housekeeping", "pr_ready",
                        "Tests are green now — marking this PR ready for review."))
                    out.append(f"{repo}#{n}: draft -> ready (tests pass)")
                else:
                    out.append(f"{repo}#{n}: still draft, tests not green (`{test_command_str(cmd)}`)")
            except Exception as e:  # keep housekeeping moving past one bad PR
                out.append(f"{repo}#{n}: finish-fail ({str(e)[:120]})")
            finally:
                base = pr.get("base_ref") or self.s.default_branch
                self._git(cwd, "checkout", base, check=False)
        return out

    def _close_stale_needs_info(self, repo: str, dry: bool) -> list[str]:
        """Close needs-info issues the author never answered (static comment first)."""
        now = datetime.now(timezone.utc)
        out: list[str] = []
        for issue in self.gh.list_open_issues(repo):
            if self.s.label_needs_info not in issue.get("labels", []):
                continue
            rec = self.state.issue_record(f"{repo}#{issue['number']}")
            pinged = rec.get("needs_info_pinged", "") or issue.get("updated_at", "")
            dt = _parse_dt(pinged)
            if dt is None:
                continue
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            age_days = (now - dt).total_seconds() / 86400.0
            if age_days < self.s.stale_needs_info_days:
                continue
            comments = self.gh.issue_comments(repo, issue["number"])
            if author_replied_since(comments, issue.get("author", ""), pinged):
                continue  # author answered; _pick_issue unblocks it instead
            n = issue["number"]
            if dry:
                out.append(f"[dry-run] {repo}#{n}: would close stale needs-info "
                           f"({age_days:.0f}d unanswered)")
                continue
            body = render_message(
                self.s.messages, "housekeeping", "stale_needs_info",
                "Closing this: no response to the detail request for {stale_days} days. "
                "Reopen or update the issue and the loop will pick it up again.",
                stale_days=int(age_days), issue=f"#{n}", title=issue.get("title", ""),
                repo=repo, author=issue.get("author", ""))
            self.gh.comment_issue(repo, n, body)
            self.gh.close_issue(repo, n)
            out.append(f"{repo}#{n}: closed stale needs-info ({age_days:.0f}d unanswered)")
        return out

    def _close_merged_issue_refs(self, repo: str, dry: bool) -> list[str]:
        """Close open issues whose `Closes #N` PR already merged."""
        open_nums = {i["number"] for i in self.gh.list_open_issues(repo)}
        out: list[str] = []
        for pr in self.gh.list_merged_prs(repo):
            for ref in parse_closes_refs(pr.get("body", "")):
                if ref not in open_nums:
                    continue
                if dry:
                    out.append(f"[dry-run] {repo}#{ref}: would close (merged in {repo}#{pr['number']})")
                    continue
                body = render_message(
                    self.s.messages, "housekeeping", "merged_issue",
                    "Closing: implemented and merged in {pr}.",
                    pr=f"#{pr['number']}", issue=f"#{ref}")
                self.gh.comment_issue(repo, ref, body)
                self.gh.close_issue(repo, ref)
                out.append(f"{repo}#{ref}: closed (merged in {repo}#{pr['number']})")
        return out

    def _seed_backlog(self, dry: bool) -> str | None:
        """Draft + create one new issue from the backlog repo's ROADMAP.md."""
        repo_name = self.s.backlog_repo
        repo = f"{self.s.org}/{repo_name}"
        cwd = self.s.home / repo_name
        try:
            issues = self.gh.list_open_issues(repo)
        except Exception:
            return None
        if len(issues) >= self.s.backlog_max_open:
            self.log(f"backlog: {len(issues)} open issues >= max {self.s.backlog_max_open} — no seeding")
            return None
        roadmap = cwd / "docs" / "ROADMAP.md"
        if not roadmap.exists():
            self.log(f"backlog: {roadmap} missing — nothing to seed from")
            return None
        items = parse_roadmap_items(roadmap.read_text(encoding="utf-8", errors="replace"))
        titles = [i.get("title", "") for i in issues]
        item = next((it for it in items if not item_covered(it, titles)), None)
        if item is None:
            self.log("backlog: roadmap fully covered by open issues — nothing to seed")
            return None
        if dry:
            return f"[dry-run] backlog: would draft+create issue from roadmap item: {item[:80]}"
        parsed = self.draft_issue(
            f"Roadmap backlog item for repo {repo_name} (from docs/ROADMAP.md):\n\n{item}",
            repo_name)
        if not parsed:
            return None  # issue_creation providers unavailable/unparsable; retry next cycle
        title, body = parsed
        if item_covered(title, titles):
            return None
        body += "\n\n_Backlog seed from `docs/ROADMAP.md` — drafted by the agentic loop._"
        created = self.gh.create_issue(repo, title, body)
        if created.get("number"):
            self.gh.ensure_label(repo, "agent:backlog", "c5def5", "Seeded from roadmap backlog")
            self.gh.add_labels(repo, created["number"], ["agent:backlog"])
            return f"backlog: created {repo}#{created['number']}: {title[:60]}"
        return None

    def _pick_issue(self, repo: str, me: str,
                    now: datetime | None = None,
                    skip_keys: set[str] | None = None) -> dict | None:
        # Priority/eligibility selection only. Explicit --issue targets go
        # through _run_pinned_issue + _evaluate_target (same gates, no bypass).
        issues = self.gh.list_open_issues(repo)
        now = now or datetime.now(timezone.utc)

        def sort_key(i: dict):
            mine = 0 if me in i.get("assignees", []) else 1
            return (mine, priority_rank(i), i.get("created_at", ""))

        for issue in sorted(issues, key=sort_key):
            labels = set(issue.get("labels", []))
            if self.s.label_needs_info in labels:
                # Unblock when the author answered our detail request.
                rec = self.state.issue_record(f"{repo}#{issue['number']}")
                pinged = rec.get("needs_info_pinged", "")
                comments = self.gh.issue_comments(repo, issue["number"])
                if pinged and author_replied_since(comments, issue.get("author", ""), pinged):
                    self.gh.remove_label(repo, issue["number"], self.s.label_needs_info)
                    self.state.record_issue(f"{repo}#{issue['number']}", needs_info=False,
                                            needs_info_pinged="")
                    labels.discard(self.s.label_needs_info)
                else:
                    continue  # waiting on a human after our ping
            assignees = issue.get("assignees", [])
            mine = me in assignees
            # Skip other people's issues — unless untouched for
            # LOOP_STALE_ASSIGNEE_DAYS, in which case we may take over.
            stale = is_stale_assignment(issue, now, self.s.stale_assignee_days)
            if self.s.label_working in labels and not mine and not stale:
                continue  # someone else's agent is actively on it
            if assignees and not mine and not stale:
                continue  # assigned to a human/other (not stale)
            rec = self.state.data.get("issues", {}).get(f"{repo}#{issue['number']}", {})
            if skip_keys and f"{repo}#{issue['number']}" in skip_keys:
                continue  # already attempted this cycle — don't retry it now
            if rec.get("pr_opened"):
                continue  # handled by PR-feedback path
            failed_until = rec.get("failed_until", "")
            if failed_until:
                dt = _parse_dt(failed_until)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt > now:
                        self.log(f"skip {repo}#{issue['number']}: failed recently, "
                                 f"retry after {failed_until}")
                        continue
                    self.state.record_issue(f"{repo}#{issue['number']}", failed_until="")
            deferred = rec.get("deferred_until", "")
            if deferred:
                dt = _parse_dt(deferred)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt > now:
                        self.log(f"skip {repo}#{issue['number']}: deferred until {deferred}")
                        continue
                    # Deferral expired — resume automatically.
                    self.state.record_issue(f"{repo}#{issue['number']}", deferred_until="")
                    self.gh.remove_label(repo, issue["number"], self.s.label_deferred)
            return issue
        return None

    # -- deferral -------------------------------------------------------------------
    def _process_defer_commands(self, repo: str, me: str, dry: bool) -> list[str]:
        """Handle /defer and /undefer commands in issue comments (agents & humans)."""
        out: list[str] = []
        for issue in self.gh.list_open_issues(repo):
            n = issue["number"]
            key = f"{repo}#{n}"
            rec = self.state.issue_record(key)
            try:
                comments = self.gh.issue_comments(repo, n)
            except Exception:
                continue

            def cid(c):
                try:
                    return int(c.get("id", 0))
                except (TypeError, ValueError):
                    return 0

            cursor = rec.get("comment_cursor")
            if cursor is None:
                # First sight: start tracking from now, don't replay history.
                self.state.record_issue(key, comment_cursor=max((cid(c) for c in comments), default=0))
                continue
            new = [c for c in comments if cid(c) > int(cursor) and c.get("author") != me]
            if not new:
                continue
            new.sort(key=cid)
            for c in new:
                cmd = parse_defer_command(c.get("body", ""))
                if not cmd:
                    continue
                kind, value, _rest = cmd
                author = c.get("author", "")
                if kind == "undefer":
                    if not dry:
                        self.state.record_issue(key, deferred_until="", defer_requested_by="")
                        self.gh.remove_label(repo, n, self.s.label_deferred)
                        self.gh.comment_issue(repo, n, render_message(
                            self.s.messages, "defer", "undefer",
                            "▶ Undeferred by {author} — this issue is eligible again.",
                            author=author, issue=f"#{n}", title=issue.get("title", "")))
                    out.append(f"{key}: undeferred by @{author}")
                else:
                    until = resolve_defer_until(kind, value,
                                                default_seconds=self.s.defer_default_seconds)
                    if dry:
                        out.append(f"[dry-run] {key}: would defer until {until.isoformat()}")
                        continue
                    self.state.record_issue(key, deferred_until=until.isoformat(),
                                            defer_requested_by=author)
                    self.gh.ensure_label(repo, self.s.label_deferred, "d4c5f9",
                                         "Agentic loop deferred this issue")
                    self.gh.add_labels(repo, n, [self.s.label_deferred])
                    self.gh.comment_issue(repo, n, render_message(
                        self.s.messages, "defer", "deferred",
                        "⏸ Deferred until {until} (requested by {author}). "
                        "I'll pick this up again automatically after that.",
                        until=until.strftime("%Y-%m-%d %H:%M UTC"), author=author,
                        issue=f"#{n}", title=issue.get("title", "")))
                    out.append(f"{key}: deferred until {until.isoformat()} by @{author}")
            self.state.record_issue(key, comment_cursor=max(cid(c) for c in new))
        return out

    # -- issue processing ---------------------------------------------------------------
    def _process_issue(self, repo: str, repo_name: str, issue: dict, me: str,
                       dry: bool) -> tuple[str, str]:
        """Process one issue. Returns (action_log, kind) where kind is one of
        worked | failed | blocked | skipped — run_cycle uses `kind` to decide
        whether to move on to the next issue or stop for this cycle."""
        n = issue["number"]
        key = f"{repo}#{n}"
        branch = branch_name(issue)
        # milestone: earliest open, else create next version milestone
        milestones = self.gh.list_open_milestones(repo)
        picked = pick_milestone(milestones)
        score, missing = score_issue(issue)
        if dry:
            ms = picked["title"] if picked else next_milestone_title(self.gh.latest_tag(repo))
            return (f"[dry-run] {key} '{issue['title']}' score={score} milestone={ms} "
                    f"branch={branch} assign=@{me} sufficient={score >= self.s.min_issue_score}",
                    "skipped")
        # FIRST THING: assign ourselves, then immediately post the static
        # on-it comment from messages.ini (default "On it!") — before
        # milestone, labels, or any model call, so the author sees the
        # loop has the issue right away.
        milestone_title = picked["title"] if picked else \
            next_milestone_title(self.gh.latest_tag(repo))
        self.gh.assign_issue(repo, n, me)
        rec0 = self.state.issue_record(key)
        if not rec0.get("on_it_commented") and not rec0.get("kicked"):
            on_it = render_message(
                self.s.messages, "kickoff", "on_it", "On it!",
                issue=f"#{n}", title=issue.get("title", ""), branch=branch,
                milestone=milestone_title, author=issue.get("author") or me, repo=repo)
            self.gh.comment_issue(repo, n, on_it)
            self.state.record_issue(key, on_it_commented=True)
        ensure_priority_labels(self.gh, repo)
        self.gh.ensure_label(repo, self.s.label_working, "5319e7", "Agentic loop is working on this")
        self.gh.ensure_label(repo, self.s.label_needs_info, "d93f0b", "Agentic loop needs more detail from a human")
        self.gh.ensure_label(repo, self.s.label_deferred, "d4c5f9", "Agentic loop deferred this issue")
        if picked is None:
            picked = self.gh.create_milestone(repo, milestone_title,
                                              milestone_due_iso(date.today()))
        self.gh.set_issue_milestone(repo, n, picked["number"])
        self.gh.add_labels(repo, n, [self.s.label_working])
        self.state.record_issue(key, branch=branch, milestone=picked["title"], score=score)

        if score < self.s.min_issue_score:
            author = issue.get("author") or me
            draft = self._run_text_agent(
                prompts.build_triage_comment_prompt(repo, issue, missing, author),
                self.s.home / repo_name, "issue_triage")
            if draft and f"@{author}" in draft and len(draft) <= 3000:
                comment_body = draft
            else:
                comment_body = prompts.needs_info_comment(author, missing, repo, n)
            self.gh.comment_issue(repo, n, comment_body)
            self.gh.add_labels(repo, n, [self.s.label_needs_info])
            self.gh.remove_label(repo, n, self.s.label_working)
            self.gh.unassign_issue(repo, n)
            self.state.record_issue(key, needs_info=True, pinged_author=author,
                                    needs_info_pinged=datetime.now(timezone.utc).isoformat())
            return (f"{key}: insufficient detail (score {score}) — pinged @{author}, "
                    f"labelled {self.s.label_needs_info}", "blocked")

        cwd = self.s.home / repo_name
        if not cwd.exists():
            return f"{key}: ERROR checkout missing at {cwd} (sync failed?)", "failed"
        base = self.s.default_branch
        try:
            base = self.gh.repo_default_branch(repo) or base
        except Exception:
            pass
        # (on-it comment was already posted right after assignment above)
        self._checkout_branch(cwd, branch, base)
        test_cmd = discover_test_command(cwd)
        prompt = prompts.build_coding_prompt(repo, issue, branch, base,
                                             test_command_str(test_cmd), picked["title"])
        outcome = self._agent_and_test(cwd, prompt,
                                       {"repo": repo, "issue": issue, "branch": branch},
                                       activity="coding")
        if not outcome["agent_ok"]:
            self.gh.comment_issue(repo, n,
                f"🤖 Agent run failed via {outcome['provider']} ({outcome.get('classification')}). "
                f"Details are in the loop log. I removed myself; a later cycle may retry.")
            self.gh.remove_label(repo, n, self.s.label_working)
            self.gh.unassign_issue(repo, n)
            rec = self.state.issue_record(key)
            failures = int(rec.get("failures", 0)) + 1
            self.state.record_issue(key, failures=failures)
            if self.s.auto_defer and failures >= self.s.max_agent_failures:
                until = resolve_defer_until("defer", self.s.defer_default_seconds,
                                            default_seconds=self.s.defer_default_seconds)
                self.state.record_issue(key, deferred_until=until.isoformat())
                self.gh.add_labels(repo, n, [self.s.label_deferred])
                self.gh.comment_issue(repo, n, render_message(
                    self.s.messages, "defer", "auto_deferred",
                    "⏸ Auto-deferred after {attempts} failed attempts until {until} — "
                    "I'll retry then. Free-tier rate limits are the usual culprit.",
                    attempts=failures, until=until.strftime("%Y-%m-%d %H:%M UTC"),
                    issue=f"#{n}", title=issue.get("title", "")))
                return (f"{key}: agent failed {failures}x — auto-deferred "
                        f"until {until.isoformat()}", "skipped")
            return (f"{key}: agent failed via {outcome['provider']} "
                    f"({outcome.get('classification')}) — moving on to next issue", "failed")

        # Agent escape hatch: "DEFER: 24h — reason" postpones the issue.
        agent_defer = extract_agent_defer(outcome.get("agent_text", ""))
        if agent_defer:
            dur, reason = agent_defer
            until = resolve_defer_until("defer", dur,
                                        default_seconds=self.s.defer_default_seconds)
            self.state.record_issue(key, deferred_until=until.isoformat(),
                                    defer_requested_by=f"{me} (agent)")
            self.gh.add_labels(repo, n, [self.s.label_deferred])
            self.gh.remove_label(repo, n, self.s.label_working)
            self.gh.unassign_issue(repo, n)
            self.gh.comment_issue(repo, n, render_message(
                self.s.messages, "defer", "agent_deferred",
                "⏸ Deferred by the agent until {until}: {reason}",
                until=until.strftime("%Y-%m-%d %H:%M UTC"), reason=reason,
                issue=f"#{n}", title=issue.get("title", "")))
            return f"{key}: agent deferred until {until.isoformat()}: {reason[:80]}", "skipped"

        changed = outcome["changed"]
        if not changed:
            self.gh.comment_issue(repo, n,
                "🤖 Agent finished but made no changes (it judged the issue unimplementable as written). "
                "Please add detail, then remove `agent:needs-info`... actually just comment `/loop retry` — "
                "or update the issue and I'll re-check next cycle.")
            self.gh.add_labels(repo, n, [self.s.label_needs_info])
            self.gh.remove_label(repo, n, self.s.label_working)
            return f"{key}: agent made no changes — flagged needs-info, moving on", "blocked"

        docs_only = only_docs_changed(changed)
        blocked = None
        if self.s.require_tests and not docs_only:
            if outcome["test_cmd"] is None:
                blocked = "no test harness exists and none was left passing (agent must bootstrap tests/)"
            elif outcome["tests_ok"] is False:
                blocked = "tests are failing"
        scope = scope_for_paths(changed)
        title = f"{detect_type(issue)}({scope}): {clean_title(issue['title'])} (#{n})"
        sha = self._commit_all(cwd, title)
        self.push_branch(cwd, branch)
        test_evidence = test_command_str(outcome["test_cmd"]) or "none discovered"
        test_result = "PASS" if outcome["tests_ok"] else ("FAIL" if outcome["tests_ok"] is False else "waived (docs-only / no harness)")
        pr_body = (
            f"Closes #{n}\n\n## What changed / why\n\n"
            f"Implements {repo}#{n} ({picked['title']}): {issue['title']}\n\n"
            f"🤖 Agent: {outcome['provider']} · Operator: @{me}\n\n"
            f"## Test evidence\n\n```\n{test_evidence} -> {test_result}\n{outcome['test_output'][-1500:]}\n```\n"
        )
        if blocked:
            pr_body += f"\n⚠️ **Draft — not mergeable:** {blocked}. Tests must pass first (see CONTRIBUTING §5/§6).\n"
        pr = self.gh.create_pr(repo, title, pr_body, branch, base,
                               draft=blocked is not None, cwd=cwd,
                               reviewers=[f"{self.s.org}/maintainers"])
        self.state.record_issue(key, pr_opened=True, pr_number=pr["number"], pr_url=pr["url"],
                                failures=0, deferred_until="")
        self.state.data.setdefault("prs", {})[f"{repo}#{pr['number']}"] = {"issue_number": n, "branch": branch}
        self.state.save()
        self.gh.comment_issue(repo, n,
            f"🤖 PR opened: {pr['url']} (commit {sha or '?'}, tests: {test_result})"
            + (f" — **draft, blocked: {blocked}**" if blocked else ""))
        if blocked:
            self.gh.add_labels(repo, n, [self.s.label_needs_info])
            self.gh.remove_label(repo, n, self.s.label_working)
            return f"{key}: draft PR #{pr['number']} opened, BLOCKED ({blocked})", "worked"
        if self.s.merge_mode == "admin-bypass":
            try:
                self.gh.merge_pr(repo, pr["number"], cwd=cwd, admin=True)
                self.gh.comment_issue(repo, n, f"🤖 Merged via loop admin-bypass mode (tests passed): {pr['url']}")
                return f"{key}: PR #{pr['number']} merged (admin-bypass, tests passed)", "worked"
            except Exception as e:
                self.gh.comment_pr(repo, pr["number"],
                    f"🤖 Merge failed ({e}); @{self.s.org}/maintainers please review/merge manually.")
                return (f"{key}: PR #{pr['number']} open, merge failed — "
                        f"maintainer action needed", "worked")
        # approved mode: a later cycle merges once a reviewer approves
        self.gh.comment_pr(repo, pr["number"],
            f"🤖 @{self.s.org}/maintainers review requested (≥1 approval required). "
            f"Loop will merge after approval + green tests. Address feedback here and I'll reply + push fixes.")
        return f"{key}: PR #{pr['number']} opened, awaiting approval (tests passed)", "worked"

    def draft_issue(self, rough_text: str, repo_name: str) -> tuple[str, str] | None:
        """Draft a structured issue from a rough note via the issue_creation route.

        Text-only: runs in the repo checkout with the clean-tree/discard
        guard, so a drafting agent can never modify code.
        """
        cwd = self.s.home / repo_name
        if not cwd.exists():
            cwd = self.s.repo_root
        text = self._run_text_agent(
            prompts.build_issue_draft_prompt(repo_name, rough_text), cwd, "issue_creation")
        if not text:
            return None
        return prompts.parse_issue_draft(text)

    # -- PR feedback / merge handling ------------------------------------------------------
    def _handle_pr(self, repo: str, repo_name: str, pr: dict, me: str, dry: bool) -> str | None:
        n = pr["number"]
        key = f"{repo}#{n}"
        tracked = self.state.data.get("prs", {}).get(key, {})
        issue_number = tracked.get("issue_number", pr["number"])
        reviews = self.gh.pr_reviews(repo, n)
        comments = self.gh.pr_comments(repo, n)
        seen = self.state.seen_comments(key)
        feedback: list[str] = []
        new_ids: list[str] = []
        for r in reviews:
            rid = f"review-{r['id']}"
            if r["author"] == me or rid in seen:
                continue
            if r["state"] in ("CHANGES_REQUESTED", "COMMENTED") and r["body"].strip():
                feedback.append(f"Review by @{r['author']} ({r['state']}): {r['body']}")
                new_ids.append(rid)
        for c in comments:
            if c["author"] == me or c["id"] in seen:
                continue
            if c["body"].strip():
                feedback.append(f"Comment by @{c['author']}: {c['body']}")
                new_ids.append(c["id"])
        approved = any(r["state"] == "APPROVED" and r["author"] != me for r in reviews)
        # Solo mode: no approval needed — merge any non-draft PR of ours once
        # its tests are green (the ruleset admin bypass covers the gate).
        bypass_merge = (self.s.merge_mode == "admin-bypass"
                        and not pr.get("draft") and pr["author"] == me)
        if dry:
            if feedback:
                return f"[dry-run] {key}: would address {len(feedback)} new feedback item(s)"
            if approved:
                return f"[dry-run] {key}: approved — would re-run tests and merge"
            if bypass_merge:
                return f"[dry-run] {key}: admin-bypass — would re-run tests and merge (no approval)"
            return None
        if feedback:
            has_changes = any(r["state"] == "CHANGES_REQUESTED" for r in reviews)
            kind = classify_feedback(feedback, has_changes)
            cwd = self.s.home / repo_name
            if kind == "text":
                # Questions/discussion only: cheap text model replies, no code.
                draft = self._run_text_agent(
                    prompts.build_comment_reply_prompt(repo, pr, feedback), cwd, "comment_reply")
                if draft:
                    body = draft[:4000]
                    if not body.lstrip().startswith("🤖"):
                        body = f"🤖 Agentic loop reply:\n\n{body}"
                    self.gh.comment_pr(repo, n, body)
                    self.state.mark_comments_seen(key, new_ids)
                    return f"{key}: replied to {len(feedback)} comment(s) via comment_reply (text only)"
                return f"{key}: text feedback pending (comment_reply unavailable) — will retry"
            # Code feedback: strong models only (pr_feedback activity).
            self._checkout_branch(cwd, pr["head_ref"], pr["base_ref"])
            pr_for_prompt = dict(pr, issue_number=issue_number)
            prompt = prompts.build_feedback_prompt(repo, pr_for_prompt, feedback)
            issue_lite = {"number": issue_number, "title": pr["title"]}
            outcome = self._agent_and_test(cwd, prompt,
                                           {"repo": repo, "issue": issue_lite, "branch": pr["head_ref"]},
                                           activity="pr_feedback")
            all_ids = [f"review-{r['id']}" for r in reviews] + [c["id"] for c in comments]
            self.state.mark_comments_seen(key, list(dict.fromkeys(new_ids + all_ids)))
            if not outcome["agent_ok"] or outcome["tests_ok"] is False:
                self.gh.comment_pr(repo, n,
                    f"🤖 I saw the feedback but couldn't get a passing fix "
                    f"(agent: {outcome.get('provider')}, tests_ok={outcome.get('tests_ok')}). "
                    f"Maintainer help needed.")
                return f"{key}: feedback seen, agent could not address it"
            btype = pr["head_ref"].split("/")[0]
            sha = self._commit_all(cwd, f"{btype}(review): address PR feedback (#{issue_number})")
            if sha:
                self.push_branch(cwd, pr["head_ref"])
            test_cmd = test_command_str(outcome["test_cmd"]) or "none (docs-only)"
            self.gh.comment_pr(repo, n,
                f"🤖 Addressed feedback in {sha or '(no new commit)'}; tests: `{test_cmd}` -> {outcome['tests_ok']}. "
                f"Re-review requested.")
            self.gh.request_reviewers(repo, n, [f"{self.s.org}/maintainers", f"{self.s.org}/reviewers"])
            return f"{key}: addressed {len(feedback)} feedback item(s), pushed {sha or 'no-change'}"
        if approved or bypass_merge:
            why = "approved" if approved else "admin-bypass (tests green, no approval needed)"
            cwd = self.s.home / repo_name
            self._checkout_branch(cwd, pr["head_ref"], pr["base_ref"])
            cmd = discover_test_command(cwd)
            changed = self._changed_paths(cwd)
            ok, out = self._run_tests(cmd, cwd)
            docs_only = only_docs_changed(changed) if changed else False
            passed = (ok is True) or (ok is None and (docs_only or not self.s.require_tests))
            if not passed:
                self.gh.comment_pr(repo, n,
                    f"🤖 {why.capitalize()}, but pre-merge test gate failed (`{test_command_str(cmd)}`):\n```\n{out[-1000:]}\n```\nNot merging.")
                return f"{key}: {why} but tests failing — not merging"
            self.gh.merge_pr(repo, n, cwd=cwd, admin=self.s.merge_mode == "admin-bypass")
            self.gh.comment_issue(repo, issue_number,
                                  f"🤖 PR #{n} {why} + tests passed — merged (squash).")
            self.state.record_issue(f"{repo}#{issue_number}", pr_opened=False, merged_pr=n)
            return f"{key}: merged via {why}"
        return None
