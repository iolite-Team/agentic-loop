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
import time
import tomllib
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

from . import __version__, prompts
from .config import Settings
from .cycle_status import redact_secrets, sanitize_output
from .defer import extract_agent_defer, parse_defer_command, resolve_defer_until
from .messages import render_message
from .handoff import (CANCELLED, DELIVERED, DONE, HandoffQueue, QUEUED,
                      parse_handoff_cancel, parse_handoff_command, parse_handoff_reply)
from .github import GitHub, sync_repos
from .providers import (
    Provider, classify_provider_cooldown, extract_reply_text,
    providers_for_activity, run_provider,
)
from .secrets import (
    SecretFinding, classify_secret_path, format_findings, redact_text,
    scan_diff, secret_env_values,
)
from .state import State
from .targeting import Selection, TargetError, build_selection
from .worktree_alloc import (
    AllocationRegistry, WorktreeAllocError,
)

BRANCH_TYPES = ("feat", "fix", "docs", "chore", "agent", "refactor")
# Queued next-work items are retried until they produce output (a PR),
# up to this many attempts across cycles, then dropped with a logged reason.
NEXT_WORK_MAX_ATTEMPTS = 3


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


class SecretDetected(WorkflowError):
    """Raised when the pre-commit secret scan finds credential content.

    Carries safe findings (kind + location only, never the secret value).
    """

    def __init__(self, findings: list[SecretFinding]):
        self.findings = findings
        self.report = format_findings(findings)
        super().__init__(
            "refusing to stage/commit secret-bearing content:\n" + self.report)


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


# Directories skipped while scanning a repository for test / project files.
_SKIP_DIRS = frozenset({
    ".git", ".hg", ".svn", "__pycache__", ".venv", "venv", "env", ".env",
    "node_modules", ".tox", ".mypy_cache", ".pytest_cache", "dist", "build", "target",
})

_PY_TEST_CONFIGS = ("pytest.ini", "pyproject.toml", "setup.cfg")
_PY_TEST_PATTERNS = ("test_", "_test.py")


def _iter_project_files(path: Path):
    """Yield files under path, skipping VCS, cache and dependency directories."""
    for root, dirs, files in os.walk(path):
        dirs[:] = [d for d in dirs if d not in _SKIP_DIRS]
        for name in files:
            yield Path(root) / name


def _has_pytest_config(path: Path) -> bool:
    for name in _PY_TEST_CONFIGS:
        cfg = path / name
        if not cfg.exists():
            continue
        text = cfg.read_text(errors="replace")
        if name == "pyproject.toml":
            try:
                data = tomllib.loads(text)
            except Exception:
                data = {}
            if isinstance(data, dict) and "pytest" in data.get("tool", {}):
                return True
        elif name == "setup.cfg":
            if "[tool:pytest]" in text:
                return True
        else:
            # pytest.ini is always a pytest configuration file.
            return True
    return False


def _has_python_test_files(path: Path) -> bool:
    for f in _iter_project_files(path):
        if f.suffix == ".py" and (f.name.startswith(_PY_TEST_PATTERNS[0])
                                  or f.name.endswith(_PY_TEST_PATTERNS[1])):
            return True
    return False


def _has_any_file(path: Path, suffixes: tuple[str, ...]) -> bool:
    return any(f.suffix in suffixes for f in _iter_project_files(path))


def discover_test_command(path: Path) -> list[str] | None:
    # 1. Repository-provided command always wins over inferred tool defaults.
    makefile = path / "Makefile"
    if makefile.exists() and re.search(r"^test\s*:", makefile.read_text(errors="replace"), re.M):
        return ["make", "test"]

    # 2. Python: pytest when configured or when pytest-discoverable tests exist
    #    anywhere in the repo (not only under a top-level tests/ directory).
    if _has_pytest_config(path) or _has_python_test_files(path):
        return [sys.executable, "-m", "pytest", "-q"]

    # 3. JavaScript: only when a test script is declared; pick the package
    #    manager from the lockfile instead of assuming npm.
    pkg = path / "package.json"
    if pkg.exists():
        try:
            scripts = json.loads(pkg.read_text(errors="replace")).get("scripts", {})
        except ValueError:
            scripts = {}
        if isinstance(scripts, dict) and scripts.get("test"):
            if (path / "pnpm-lock.yaml").exists():
                return ["pnpm", "test"]
            if (path / "yarn.lock").exists():
                return ["yarn", "test"]
            return ["npm", "test"]

    # 4. Go / Rust.
    if (path / "go.mod").exists():
        return ["go", "test", "./..."]
    if (path / "Cargo.toml").exists():
        return ["cargo", "test"]

    # 5. JVM: Gradle or Maven when the relevant project files exist.
    gradle_markers = ("build.gradle", "build.gradle.kts", "settings.gradle",
                      "settings.gradle.kts", "gradlew", "gradlew.bat")
    if any((path / n).exists() for n in gradle_markers):
        if (path / "gradlew").exists():
            return ["./gradlew", "test"]
        return ["gradle", "test"]
    if (path / "pom.xml").exists():
        return ["mvn", "test"]

    # 6. .NET when a project or solution file exists.
    if _has_any_file(path, (".csproj", ".sln")):
        return ["dotnet", "test"]

    # 7. Python: unittest fallback for a top-level tests/ directory.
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


def _norm_title(title: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^a-z0-9 ]", "", (title or "").lower())).strip()


def _title_covered(a: str, b: str) -> bool:
    """True if two issue titles refer to the same item (exact, prefix, or heavy token overlap)."""
    na, nb = _norm_title(a), _norm_title(b)
    if not na or not nb:
        return False
    if na == nb:
        return True
    pa, pb = na[:48], nb[:48]
    if pa and (pa in nb or pb in na):
        return True
    ta = {w for w in na.split() if len(w) > 3}
    tb = {w for w in nb.split() if len(w) > 3}
    if len(ta) >= 3 and len(tb) >= 3:
        overlap = len(ta & tb) / min(len(ta), len(tb))
        if overlap >= 0.75:
            return True
    return False


def item_covered(item: str, open_titles: list[str]) -> bool:
    """True if an open issue title already covers this backlog item."""
    return any(_title_covered(item, t) for t in open_titles)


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

# Log-fixing agent constants (module level; used by Workflow methods below).
_LOG_ERROR_RE = re.compile(
    r"\b(Traceback \(most recent call last\)|\b(?:ERROR|Error|ERRORS?)\b[:\s]|\b"
    r"Exception\b|\bpanic\b|\bfatal\b|\bSegmentation fault\b|\bFAILED\b|"
    r"\bassert(?:ion)?\b[^\n]*\bfail|\bout of memory\b|\bkilled\b)", re.I)
_LOG_NOISE_RE = re.compile(
    r"skip .*failed recently|retry after|stashed dirty worktree|worktree dirty,?"
    r"|recovered .*stashed|auto-deferred|deferred after|no changes|"
    r"nothing to commit|Already up\.to\.date|"
    r"profile status (?:publish failed|not updated)|leaving status unchanged|"
    r"gh api --method post", re.I)
_LOG_TIMESTAMP_RE = re.compile(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?")
_LOG_NOISE_CHARS_RE = re.compile(r"\b[0-9a-f]{7,}\b|\b\d+\b|/[\w./-]+\.(?:log|py|rs|ts|js|pyi|json|toml|yaml|yml|cfg|ini)\b")


def _log_signature(line: str) -> str:
    """Stable fingerprint of a log line (strip timestamps/numbers/paths/hex)."""
    s = _LOG_TIMESTAMP_RE.sub("<ts>", line)
    s = _LOG_NOISE_CHARS_RE.sub("<x>", s)
    s = re.sub(r"\s+", " ", s).strip().lower()
    return s[:160]


class Workflow:
    def __init__(self, settings: Settings, gh: GitHub, providers: list[Provider],
                 state: State, agent_runner=None, test_runner=None, log=print):
        self.s = settings
        self.gh = gh
        self.providers = providers
        self.state = state
        self.queue = HandoffQueue(state)
        self.agent_runner = agent_runner  # callable(prompt, cwd) -> result w/ .ok/.provider_name
        self.test_runner = test_runner    # callable(cmd, cwd) -> (ok, output)
        self.log = log
        self._cycle_info: dict | None = None
        # Issue #68: per-agent worktree allocation registry.
        self._alloc_registry = AllocationRegistry()
        self._alloc_path: Path | None = getattr(self.s, "worktree_allocations", None)
        self._status_publisher_fn = self._status_publisher()
        self._worktree_enabled = bool(getattr(self.s, "worktree_allocation", True))
        if self._worktree_enabled and self._alloc_path is not None:
            try:
                self._alloc_registry = AllocationRegistry.load(self._alloc_path)
            except OSError:
                self._alloc_registry = AllocationRegistry()

    # --- per-agent worktree allocation (issue #68) ---------------------------
    def _allocate_worktree(self, repo_name: str, agent_id: str, task_key: str,
                           base_ref: str) -> Path | None:
        """Create an isolated worktree for this agent/task.

        Returns the worktree path, or None when allocation is disabled or no
        registry path is configured (the loop then uses the shared checkout).
        Raises WorkflowError on a real collision (duplicate active task).
        """
        if not self._worktree_enabled or self._alloc_path is None:
            return None
        repo_path = Path(self.s.home) / repo_name
        if not repo_path.is_dir():
            return None
        # Resolve the base to an actual ref: the checkout may only have
        # origin/<base> (fresh clone), not a local <base>.
        if base_ref and not self._git(repo_path, "rev-parse", "--verify",
                                     "--quiet", base_ref, check=False).strip() \
                and self._git(repo_path, "rev-parse", "--verify", "--quiet",
                              f"origin/{base_ref}", check=False).strip():
            base_ref = f"origin/{base_ref}"
        try:
            alloc = self._alloc_registry.allocate(
                repo_path, agent_id, task_key, base_ref=base_ref)
        except WorktreeAllocError as e:
            raise WorkflowError(str(e)) from e
        path = Path(alloc.worktree_path)
        try:
            self._alloc_registry.save(self._alloc_path)
        except OSError:
            pass
        self.log(f"allocated worktree {path} on branch {alloc.branch} "
                 f"for agent {agent_id!r} task {task_key!r}")
        self._last_alloc = alloc
        return path

    def _release_worktree(self, alloc, *, force: bool = False) -> None:
        """Release a worktree allocation; never another agent's workspace."""
        if not hasattr(alloc, "repo"):
            alloc = getattr(self, "_last_alloc", None)
        if alloc is None:
            return
        try:
            released = self._alloc_registry.release(alloc, force=force)
        except WorktreeAllocError as e:
            self.log(f"worktree release refused: {e}")
            return
        try:
            self._alloc_registry.save(self._alloc_path)
        except OSError:
            pass
        self.log(f"released worktree {released.worktree_path} "
                 f"(branch {released.branch})")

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
            return
        # The branch exists only on the remote (fresh clone / replacement
        # home, or a later cycle on another checkout): track the REAL PR
        # branch. Cutting a fresh branch off the default branch here would
        # lose the PR's commits and make the later push non-fast-forward.
        if self._git(cwd, "rev-parse", "--verify",
                     f"refs/remotes/origin/{branch}", check=False).strip():
            self._git(cwd, "checkout", "-b", branch, f"origin/{branch}")
            return
        # Brand-new issue branch: cut from a fresh default-branch tip.
        if self._git(cwd, "rev-parse", "--verify", f"origin/{base}", check=False).strip():
            self._git(cwd, "checkout", "-b", branch, f"origin/{base}")
        elif self._git(cwd, "rev-parse", "--verify", f"refs/heads/{base}", check=False).strip():
            self._git(cwd, "checkout", "-b", branch, base)
        else:
            self._git(cwd, "checkout", "-b", branch)

    def _current_branch(self, cwd: Path) -> str:
        return self._git(cwd, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()

    def _assert_coding_branch(self, cwd: Path, branch: str, base: str) -> None:
        """Hard lifecycle invariant: coding commits land only on the issue/PR
        feature branch — never directly on the default branch or a detached
        HEAD. Called immediately before every lifecycle commit."""
        current = self._current_branch(cwd)
        if not current or current == "HEAD":
            raise WorkflowError(
                f"refusing to commit in {cwd}: detached HEAD; expected branch {branch!r}")
        if current == base or current == self.s.default_branch:
            raise WorkflowError(
                f"refusing to commit directly to the default branch {current!r}; "
                f"coding changes must be committed on {branch!r}")
        if branch and current != branch:
            raise WorkflowError(
                f"refusing to commit in {cwd}: current branch {current!r} does not "
                f"match the lifecycle branch {branch!r}")

    def _pr_changed_paths(self, cwd: Path, base: str) -> list[str]:
        """Files committed on the current branch relative to its base.

        The merge gate runs on a clean tree (everything is committed), so
        `git status` would be empty; diff against the base ref to detect
        docs-only PRs at merge time as well as during the initial run.
        """
        base_ref = base
        if not self._git(cwd, "rev-parse", "--verify", base, check=False).strip():
            if self._git(cwd, "rev-parse", "--verify", f"origin/{base}",
                         check=False).strip():
                base_ref = f"origin/{base}"
        out = self._git(cwd, "diff", "--name-only", f"{base_ref}...HEAD", check=False)
        paths = [ln.strip() for ln in out.splitlines() if ln.strip()]
        return paths or self._changed_paths(cwd)

    def _branch_ahead(self, cwd: Path, branch: str, base: str) -> bool:
        """True if `branch` has commits beyond `base` (prior work on the branch)."""
        base_ref = base
        if not self._git(cwd, "rev-parse", "--verify", base, check=False).strip():
            if self._git(cwd, "rev-parse", "--verify", f"origin/{base}", check=False).strip():
                base_ref = f"origin/{base}"
        out = self._git(cwd, "rev-list", "--count", f"{base_ref}..{branch}", check=False)
        try:
            return int(out.strip() or "0") > 0
        except ValueError:
            return False

    def _find_issue_pr(self, repo: str, number: int,
                       branch: str | None = None) -> dict | None:
        """The open PR that owns this issue/branch, or None.

        Prefers an exact head-branch match; falls back to the issue link
        (`Closes #N` / `<type>/N-` head prefix). Makes PR creation and
        later-cycle re-entry idempotent.
        """
        prs = self.gh.list_open_prs(repo)
        if branch:
            for pr in prs:
                if pr.get("head_ref") == branch:
                    return pr
        for pr in prs:
            if self._pr_links_issue(pr, number):
                return pr
        return None

    def _set_pr_draft(self, repo: str, pr: dict, draft: bool) -> bool:
        """Best-effort draft/ready transition; keeps the in-memory PR dict in
        sync. Returns True when the PR is in the requested state afterwards."""
        if bool(pr.get("draft")) == draft:
            return True
        number = pr["number"]
        try:
            if draft:
                self.gh.mark_pr_draft(repo, number)
            else:
                self.gh.mark_pr_ready(repo, number)
        except Exception as e:  # transition must never crash the cycle
            self.log(f"PR #{number} draft={draft} transition failed: {str(e)[:160]}")
            return False
        pr["draft"] = draft
        return True

    def _automerge_allowed(self, repo: str, issue: dict, pr: dict) -> bool:
        """True when admin-bypass auto-merge is allowed for this PR.

        Simple safety guard: allow when the issue/PR is explicitly labeled
        `automerge`, or when the issue is not marked high/critical priority.
        High/critical issues always require human approval.
        """
        def _names(items):
            out = set()
            for l in (items or []):
                if isinstance(l, dict):
                    out.add(str(l.get("name", "")).lower())
                else:
                    out.add(str(l).lower())
            return out
        labels = _names(issue.get("labels"))
        pr_labels = _names(pr.get("labels"))
        if "automerge" in labels or "automerge" in pr_labels:
            return True
        serious = {"priority: high", "priority: critical"}
        return not (labels & serious)

    def _comment_lifecycle_block(self, repo: str, number: int, key: str, stage: str,
                                 error: "Exception | str", *, branch: str | None = None,
                                 pr_number: int | None = None) -> str:
        """Leave an actionable issue comment + durable state when a lifecycle
        step (branch/commit/push/PR/merge) fails, instead of abandoning work."""
        detail = str(error).strip() or error.__class__.__name__
        detail = detail[-1500:]
        body = (
            f"⚠️ **Loop blocked at the `{stage}` step.**\n\n"
            "The coding work was not abandoned, but the issue→PR lifecycle "
            "could not complete automatically. The loop recorded the blocker "
            "and will retry on a later cycle; a maintainer can also finish "
            "manually.\n\n"
            f"- Branch: `{branch or 'unknown'}`\n"
            + (f"- PR: #{pr_number}\n" if pr_number else "")
            + f"- Error:\n```\n{detail}\n```\n\n"
            "After resolving the cause (permissions, branch protection, "
            "conflicts, or the failing command), re-run the loop or comment "
            "`/loop retry`."
        )
        try:
            self.gh.comment_issue(repo, number, body)
        except Exception as ce:  # the state record still captures the blocker
            self.log(f"lifecycle-block comment failed for {repo}#{number}: {str(ce)[:160]}")
        self.state.record_issue(
            key, lifecycle_blocked=stage, lifecycle_error=detail[-500:],
            lifecycle_blocked_at=datetime.now(timezone.utc).isoformat())
        return detail

    def _known_secrets(self) -> list[str]:
        """Exact secret values to scrub from output (provider keys + env)."""
        values: list[str] = []
        for p in getattr(self, "providers", []) or []:
            values.extend(getattr(p, "inject_values", {}).values())
        values.extend(secret_env_values(getattr(self.s, "env", {}) or {}))
        seen: set[str] = set()
        out: list[str] = []
        for v in values:
            if isinstance(v, str) and len(v) >= 6 and v not in seen:
                seen.add(v)
                out.append(v)
        return out

    def _path_secret_findings(self, cwd: Path, paths: list[str]) -> list[SecretFinding]:
        """Flag secret-bearing file names and symlinks pointing at them.

        Symlinks are inspected with readlink only — the target is never
        opened/followed, so a link to a file outside the checkout cannot
        leak its contents into the scan.
        """
        findings: list[SecretFinding] = []
        for p in paths:
            full = cwd / p
            try:
                if full.is_symlink():
                    target = os.readlink(full)
                    target_kind = classify_secret_path(target)
                    if target_kind:
                        findings.append(SecretFinding(
                            kind=f"symlink-to-{target_kind}", path=p,
                            detail=f"link target {target}"))
                    elif classify_secret_path(p):
                        # The link itself carries a credential-file name.
                        findings.append(SecretFinding(
                            kind=classify_secret_path(p), path=p))
                    continue
            except OSError:
                pass
            if not full.exists():
                # Deleted/renamed-away path: removing a secret-bearing file
                # must not be blocked (scan_diff likewise ignores removals).
                continue
            kind = classify_secret_path(p)
            if kind:
                findings.append(SecretFinding(kind=kind, path=p))
        return findings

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
        # 1) Changed paths: env/credential file names + suspicious symlinks,
        #    checked before anything is staged.
        findings = self._path_secret_findings(cwd, changed)
        if findings:
            raise SecretDetected(findings)
        if not changed:
            return None
        self._git(cwd, "add", "-A")
        staged_names = [ln.strip() for ln in
                        self._git(cwd, "diff", "--cached", "--name-only").splitlines()
                        if ln.strip()]
        # 2) Staged paths (covers untracked directories whose contents only
        #    become visible after `git add -A`).
        findings = self._path_secret_findings(cwd, staged_names)
        # 3) Staged content: scan only added diff lines for token formats,
        #    private keys, auth headers and credential URLs/query strings.
        findings.extend(scan_diff(self._git(cwd, "diff", "--cached")))
        if findings:
            # Never leave the secret staged: unstage everything, keep the
            # working tree untouched for the operator to clean.
            self._git(cwd, "reset", check=False)
            raise SecretDetected(findings)
        self._git(cwd, "commit", "-m", message)
        return self._git(cwd, "rev-parse", "--short", "HEAD").strip()

    def _report_secret_block(self, repo: str, number: int, err: "SecretDetected",
                             *, pr: bool = False) -> None:
        """Log + comment a safe warning (kind/location only, no values)."""
        self.log(f"SECRET SCAN blocked commit for {repo}#{number}:\n{err.report}")
        body = (
            "🛑 **Commit blocked by the loop's secret scan.**\n\n"
            "The loop refused to stage/commit because secret-bearing content or "
            "credential files were detected in the changes. The secret value is "
            "not shown here.\n\n"
            f"```\n{err.report}\n```\n\n"
            "If this is a real credential, rotate/revoke it, remove it from the "
            "working tree (and from git history if it was ever committed), then "
            "comment `/loop retry`."
        )
        try:
            if pr:
                self.gh.comment_pr(repo, number, body)
            else:
                self.gh.comment_issue(repo, number, body)
        except Exception as e:  # the warning must never crash the cycle
            self.log(f"secret-block comment failed: {str(e)[:160]}")

    def push_branch(self, cwd: Path, branch: str) -> None:
        self._git(cwd, "push", "-u", "origin", branch)

    # -- machine-readable status for `aloop info` (best-effort, never fatal) -----
    def _status_update(self, **fields) -> None:
        try:
            self.state.record_status(**self._feed_fields(fields))
        except Exception as e:  # status telemetry must never break a cycle
            self.log(f"status recording failed (continuing): {e}")

    def _feed_fields(self, fields: dict) -> dict:
        """Issue #101: non-feed work types don't publish the live activity feed.

        Agents whose work type isn't in ``settings.feed_work_types`` still run
        and log, but must not overwrite the shared activity/provider/
        current-work feed (reserved for worker-type agents).
        """
        work_type = getattr(self.s, "agent_work_type", None)
        if work_type is None:
            return fields
        if work_type in getattr(self.s, "feed_work_types", ("worker",)):
            return fields
        filtered = dict(fields)
        for key in ("activity", "provider", "current_work"):
            filtered.pop(key, None)
        return filtered

    def _feed_allowed(self) -> bool:
        """Issue #101: whether this agent may publish the shared activity feed."""
        work_type = getattr(self.s, "agent_work_type", None)
        if work_type is None:
            return True
        return work_type in getattr(self.s, "feed_work_types", ("worker",))

    def _status_cycle_started(self, dry_run: bool) -> None:
        if dry_run:
            return
        if not self._feed_allowed():
            # Non-feed agent: don't clear the worker's live feed.
            return
        try:
            self.state.cycle_started(__version__)
        except Exception as e:
            self.log(f"status recording failed (continuing): {e}")

    def _status_cycle_finished(self, actions, dry_run: bool,
                                exhausted: bool = False) -> None:
        if dry_run:
            return
        try:
            self.state.finish_cycle(actions, exhausted=exhausted)
        except Exception as e:
            self.log(f"status recording failed (continuing): {e}")

    # -- GitHub profile status publishing (issue #71) ---------------------------
    def _status_publisher(self):
        """Return a callable that publishes the bot profile status from
        authoritative state, or None when disabled/unavailable.

        Reuses the existing gh auth (no new tokens). Failures never raise;
        they are logged and reported without claiming success.
        """
        if not getattr(self.s, "publish_github_status", True):
            return None
        gh = self.gh

        def _publish(data: dict | None = None) -> None:
            if getattr(self, "_status_publish_disabled", False):
                return
            try:
                from .status_publish import (StatusInput, publish_status,
                                            status_from_state)
                src = data if data is not None else self.state.data
                inp = status_from_state(src)
                result = publish_status(
                    inp=inp,
                    set_status=lambda status, message, expiration: gh.set_user_status(
                        status, message, expiration),
                    secrets=secret_env_values(self.s.env),
                    log=lambda *a: None,  # handled below to avoid duplicate noise
                )
                if not result.ok:
                    err = result.error or ""
                    if ("INSUFFICIENT_SCOPES" in err
                            or ("scope" in err.lower() and "user" in err.lower())):
                        self._status_publish_disabled = True
                        self.log("profile status publishing disabled: the gh token "
                                 "lacks the 'user' scope. Run "
                                 "'gh auth refresh -h github.com -s user' to "
                                 "enable it; status left unchanged.")
                    else:
                        self.log(f"profile status not updated: {result.error}")
            except Exception as e:  # never interrupt work for status
                self.log(f"profile status publish error (continuing): {e}")

        return _publish

    def _publish_status(self) -> None:
        pub = getattr(self, "_status_publisher_fn", None)
        if pub is not None:
            try:
                pub()
            except Exception:
                pass

    # -- agent execution -----------------------------------------------------------
    def _run_agent(self, prompt: str, cwd: Path, activity: str = "coding"):
        if self.agent_runner is not None:
            res = self.agent_runner(prompt, cwd)
            if self._cycle_info is not None and getattr(res, "provider_name", None):
                self._cycle_info["provider"] = res.provider_name
            return res
        base_env = dict(os.environ)
        base_env.update(self.s.env)
        chain = providers_for_activity(activity, self.providers, self.s.activity_routes)
        self.log(f"activity {activity}: chain {[p.name for p in chain]}")
        tried: list[str] = []
        last = None
        for p in chain:
            if not self.state.provider_available(p.name, p.model):
                self.log(f"provider {p.name} ({p.model}): in cooldown, skipping")
                continue
            if self._cycle_info is not None:
                self._cycle_info.setdefault("provider_attempts", []).append(p.name)
            self.log(f"agent run via {p.name} (model {p.model}) in {cwd}")
            self._status_update(activity=activity, provider=p.name)
            res = run_provider(p, prompt, cwd, base_env, self.s.agent_timeout_seconds)
            if self._cycle_info is not None and res.ok:
                self._cycle_info["provider"] = p.name
            last = res
            if res.ok:
                return res
            tried.append(p.name)
            if res.classification in ("exhausted", "dead"):
                cooldown = (classify_provider_cooldown(
                    res.output_tail, self.s.provider_cooldown_seconds)
                    if res.classification == "exhausted"
                    else self.s.provider_cooldown_seconds)
                self.state.mark_provider_exhausted(
                    p.name, cooldown,
                    f"{res.classification}: {res.output_tail[-160:]}", model=p.model)
                self.log(f"provider {p.name} ({p.model}) {res.classification} for {cooldown}s — rotating to next")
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
        known = self._known_secrets()
        if self.test_runner is not None:
            # Redact even injected/fake runner output: tests assert on this
            # boundary and production callers pass real output through it.
            ok, output = self.test_runner(cmd, cwd)
            if self._cycle_info is not None:
                self._cycle_info["test"] = {
                    "command": test_command_str(cmd),
                    "result": "pass" if ok is True else ("fail" if ok is False else "none"),
                    "output": sanitize_output(output),
                }
            return ok, redact_text(output or "", known)
        else:
            try:
                r = subprocess.run(cmd, cwd=cwd, timeout=self.s.test_timeout_seconds,
                                   capture_output=True, text=True)
                ok, output = r.returncode == 0, ((r.stdout or "") + (r.stderr or ""))[-3000:]
            except subprocess.TimeoutExpired:
                ok, output = False, "[loop] test command timed out"
        if self._cycle_info is not None:
            self._cycle_info["test"] = {
                "command": test_command_str(cmd),
                "result": "pass" if ok is True else ("fail" if ok is False else "none"),
                "output": sanitize_output(output),
            }
        return ok, output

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
    # Log-fixing agent (work_type "logfix"): read the loop logs, dedupe errors
    # into issues (creating one when missing), and self-fix the newest new issue
    # through the same gated work path (worktree -> agent -> tests -> commit ->
    # push -> PR). Repo errors become deduped issues for the work agents.
    def _scan_log_errors(self, paths) -> list[dict]:
        counts: dict[str, dict] = {}
        for p in paths:
            try:
                text = Path(p).read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            # Only recent lines, so we don't re-file issues for ancient,
            # already-fixed errors in long-lived logs.
            lines = text.splitlines()[-int(getattr(self.s, "logfix_scan_lines", 2000) or 2000):]
            repo = self._repo_for_log(str(p))
            for line in lines:
                if not _LOG_ERROR_RE.search(line):
                    continue
                if _LOG_NOISE_RE.search(line):
                    continue
                sig = _log_signature(line)
                entry = counts.setdefault(sig, {"signature": sig, "repo": repo,
                                               "count": 0, "excerpt": line.strip()[:400],
                                               "first_seen": None})
                entry["count"] += 1
                if entry["first_seen"] is None:
                    m = _LOG_TIMESTAMP_RE.search(line)
                    entry["first_seen"] = m.group(0) if m else time.strftime(
                        "%Y-%m-%dT%H:%M:%SZ", time.gmtime())
        out = sorted(counts.values(), key=lambda e: (-e["count"], e["signature"]))
        return out

    def _repo_for_log(self, path: str) -> str:
        try:
            names = self.gh.org_repos()
        except Exception:  # noqa: BLE001
            names = []
        for n in names:
            if n and n.lower() in path.lower():
                return f"{self.s.org}/{n}"
        return f"{self.s.org}/agentic-loop"

    def _issue_has_pr_or_branch(self, repo_full: str, number: int) -> bool:
        needle = str(number)
        try:
            for pr in self.gh.list_open_prs(repo_full):
                blob = " ".join(str(pr.get(k) or "") for k in ("headRefName", "title", "body"))
                if needle in blob or f"#{needle}" in blob:
                    return True
        except Exception:  # noqa: BLE001
            pass
        try:
            r = subprocess.run(["gh", "api", f"repos/{repo_full}/branches",
                                "--per_page", "100"], capture_output=True, text=True)
            if r.returncode == 0:
                for b in json.loads(r.stdout or "[]"):
                    if needle in (b or {}).get("name", ""):
                        return True
        except Exception:  # noqa: BLE001
            pass
        return False

    def _ensure_log_issue(self, repo_full: str, err: dict, me: str,
                          dry_run: bool) -> tuple[dict | None, bool]:
        sig = err["signature"]
        store = self.state.data.setdefault("log_errors", {})
        known = store.get(sig)
        if known and known.get("number"):
            try:
                r = subprocess.run(["gh", "issue", "view", str(known["number"]),
                                    "--repo", repo_full, "--json", "state"],
                                   capture_output=True, text=True)
                state = json.loads(r.stdout).get("state") if r.returncode == 0 else None
            except Exception:  # noqa: BLE001
                state = None
            if state in (None, "OPEN"):
                known["count"] = int(known.get("count", 0)) + 1
                known["last_seen"] = err["first_seen"]
                self.state.save()
                return None, False
        try:
            fresh = self.gh.list_open_issues(repo_full)
        except Exception:  # noqa: BLE001
            fresh = []
        title = f"log: {err['signature'][:80]}"
        if item_covered(title, [i.get("title", "") for i in fresh]):
            store[sig] = {"repo": repo_full, "number": None, "count": err["count"],
                          "first_seen": err["first_seen"], "last_seen": err["first_seen"],
                          "title": title}
            self.state.save()
            return None, False
        if dry_run:
            return None, False
        body = (
            f"Auto-detected in logs ({repo_full}).\n\n"
            f"- signature: `{err['signature']}`\n"
            f"- occurrences: {err['count']}\n"
            f"- first seen: {err['first_seen']}\n"
            f"- excerpt:\n  ```\n  {err['excerpt']}\n  ```\n\n"
            f"Triage/fix: reproduce, patch on a branch, run tests, open a PR. "
            f"Logfix self-fixes the newest new issue via the gated work path.\n"
        )
        try:
            issue = self.gh.create_issue(repo_full, title, body)
        except Exception as e:  # noqa: BLE001
            self.log(f"logfix: create_issue failed for {repo_full}: {e}")
            return None, False
        number = issue.get("number") if isinstance(issue, dict) else None
        store[sig] = {"repo": repo_full, "number": number, "count": err["count"],
                      "first_seen": err["first_seen"], "last_seen": err["first_seen"],
                      "title": title}
        self.state.save()
        return issue, True

    def _run_logfix_cycle(self, dry_run: bool) -> dict:
        actions: list[str] = []
        me = self.s.operator
        if not me:
            try:
                me = self.gh.current_user()
            except Exception:  # noqa: BLE001
                me = "loop-bot"
        try:
            try:
                sync_repos(self.s.home, self.s.org, self.gh, dry_run, self.log)
            except Exception as e:  # noqa: BLE001
                actions.append(f"logfix: sync skipped: {e}")
            log_dir = Path(self.s.repo_root) / "runtime" / "logs"
            paths = sorted(log_dir.glob("*.log")) if log_dir.is_dir() else []
            errors = self._scan_log_errors(paths)
            cap = int(getattr(self.s, "logfix_max_new_issues", 5) or 5)
            new = []
            for err in errors[:cap * 3]:
                issue, created = self._ensure_log_issue(err["repo"], err, me, dry_run)
                if created and issue is not None:
                    new.append((err["repo"], issue))
                    actions.append(f"logfix: created {err['repo']}#{issue.get('number')} "
                                   f"({err['count']}x) — {err['signature'][:60]}")
                if len(new) >= cap:
                    break
            if new and not dry_run:
                repo_full, issue = new[-1]
                number = issue.get("number") if isinstance(issue, dict) else None
                if number and not self._issue_has_pr_or_branch(repo_full, number):
                    # create_issue returns a minimal dict (number/url); the work
                    # path needs the full issue (title/body/labels/assignees),
                    # so re-fetch it by number before processing. Otherwise
                    # _process_issue crashes on issue['title'] (KeyError).
                    full_issue = next(
                        (i for i in self.gh.list_open_issues(repo_full)
                         if i.get("number") == number), None)
                    if full_issue is None:
                        actions.append(
                            f"logfix: self-fix {repo_full}#{number} skipped: "
                            "could not re-fetch full issue")
                    else:
                        try:
                            act, kind = self._process_issue(
                                repo_full, repo_full.split("/")[-1], full_issue, me, dry_run)
                            actions.append(f"logfix: self-fixed {repo_full}#{number} ({kind}): {act}")
                        except Exception as e:  # noqa: BLE001
                            actions.append(f"logfix: self-fix {repo_full}#{number} failed: {e}")
        except Exception as e:  # noqa: BLE001
            actions.append(f"logfix cycle error: {type(e).__name__}: {e}")
        return {"actions": actions, "exhausted": False, "me": me}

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
        if getattr(self.s, "agent_work_type", None) == "logfix":
            return self._run_logfix_cycle(dry_run)
        mode = "dry-run" if dry_run else "cycle"
        info: dict = {
            "issues": [], "prs": [],
            "issue": None, "pr": None, "provider": None,
            "provider_attempts": [], "test": None, "mutations": [],
            "exhausted": False, "error": None,
        }
        self._cycle_info = info
        start = time.perf_counter()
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
                _full, resolved_name, _issue = matches[0]
                selection.pinned_name = resolved_name
                selection.names = [resolved_name]
                names = selection.names
        if manual_target:
            actions.append(f"target: {selection.describe()}")
        self._status_cycle_started(dry_run)
        self._publish_status()
        pr_actioned = False
        repository = None
        try:
            names = [only_repo] if only_repo else self.gh.org_repos()
            repository = f"{self.s.org}/{names[0]}" if names else None
            actions += sync_repos(self.s.home, self.s.org, self.gh, dry_run, self.log,
                                  only_repo=only_repo)
            for name in names:
                full = f"{self.s.org}/{name}"
                for pr in self.gh.list_open_prs(full):
                    # Handle ALL open PRs by any author (not just the loop's
                    # own) so every PR gets reviewed/actioned promptly.
                    if not any(pr["head_ref"].startswith(f"{t}/") for t in BRANCH_TYPES):
                        continue
                    try:
                        act = self._handle_pr(full, name, pr, me, dry_run)
                    except AllProvidersExhausted:
                        raise
                    except Exception as e:
                        # One bad PR (e.g. merge conflict) must never kill
                        # the cycle — issues still need picking/working.
                        act = f"{full}#{pr['number']}: PR handling failed: {e}"
                    if act:
                        actions.append(act)
                        pr_actioned = True
                        if info["pr"] is None:
                            info["pr"] = {"repo": full, "number": pr["number"]}
                        info["prs"].append({"repo": full, "number": pr["number"]})
            # Honor /defer and /undefer commands before picking work.
            for name in names:
                actions += self._process_defer_commands(f"{self.s.org}/{name}", me, dry_run)
            # Scan issue threads for /handoff commands, then deliver or expire
            # queued handoffs across repos. Handoffs are retried every cycle
            # instead of being lost when providers are exhausted.
            all_repos = [f"{self.s.org}/{name}" for name in names]
            for name in names:
                actions += self._scan_handoffs_repo(f"{self.s.org}/{name}", name, me, dry_run)
            actions += self._deliver_handoffs(all_repos, me, dry_run)
            actions += self._expire_handoffs(me, dry_run)
            now = datetime.now(timezone.utc)
            if selection.issue_number is not None:
                # Explicit issue target: evaluate the SAME safeguards as normal
                # selection (labels, assignment, deferral, merge state,
                # sufficiency) and process it at most once — never fall back to
                # priority picking another issue.
                actions += self._run_pinned_issue(selection, me, now, dry_run)
                self._status_cycle_finished(actions, dry_run)
                return {"actions": actions, "exhausted": False, "me": me}
            # Pick issues and work them. If one can't be done right now
            # (agent failure, no changes, deferred, needs-info), record why
            # and MOVE ON to the next issue instead of ending the cycle —
            # capped by LOOP_MAX_ATTEMPTS_PER_CYCLE. `max_issues_per_cycle`
            # still caps how many issues may reach a PR in one cycle.
            worked = 0
            attempts = 0
            attempted: set[str] = set()
            # Operator next-work queue (--next-work) takes precedence over
            # priority picking. Each queued issue is safety-checked with
            # the same gates as a forced target and processed once per
            # cycle; it leaves the queue only when it produces output
            # (kind == "worked"), after NEXT_WORK_MAX_ATTEMPTS without
            # output, or when closed/ineligible. Provider exhaustion
            # propagates before any dequeue, so the item stays queued.
            if dry_run and self.state.next_work():
                actions.append(f"[dry-run] next-work queue: "
                               f"{', '.join(self.state.next_work())} (would be worked first)")
            self.state.reload_next_work()  # pick up externally-queued (--next-work) items
            while (not dry_run and self.state.next_work()
                   and attempts < self.s.max_attempts_per_cycle
                   and worked < self.s.max_issues_per_cycle):
                ref = self.state.next_work()[0]
                repo_full, _sep, num = ref.rpartition("#")
                try:
                    number = int(num)
                except ValueError:
                    self.state.pop_next_work()
                    actions.append(f"next-work {ref}: malformed ref — dropped from queue")
                    continue
                qname = repo_full.split("/", 1)[-1] if "/" in repo_full else repo_full
                qname = next((n for n in names if n.lower() == qname.lower()), None)
                if qname is None:
                    break  # outside this cycle's scope; queue waits
                located = self._find_open_issue([qname], number)
                if located is None:
                    self.state.pop_next_work()
                    self.state.data.get("next_work_attempts", {}).pop(ref, None)
                    self.state.save()
                    actions.append(f"next-work {ref}: no longer open — dropped from queue")
                    continue
                full, name, issue = located
                elig = self._evaluate_target(full, issue, me, now)
                if elig.blockers:
                    self.state.pop_next_work()
                    self.state.data.get("next_work_attempts", {}).pop(ref, None)
                    self.state.save()
                    actions.append(f"next-work {ref}: NOT eligible "
                                   f"({'; '.join(elig.blockers)}) — dropped from queue")
                    continue
                key = f"{full}#{issue['number']}"
                attempted.add(key)
                attempts += 1
                try:
                    act, kind = self._process_issue(full, name, issue, me, dry_run)
                except AllProvidersExhausted:
                    raise  # stays queued; retried when providers recover
                except Exception as e:
                    act, kind = f"{key}: processing failed: {e}", "failed"
                if kind == "worked":
                    # Output produced (PR opened/merged) — dequeue for good.
                    self.state.data.get("next_work_attempts", {}).pop(ref, None)
                    self.state.pop_next_work()
                else:
                    # No output: stay queued and retry next cycle (one
                    # queued attempt per cycle), up to the attempt bound.
                    attempts_map = self.state.data.setdefault("next_work_attempts", {})
                    attempts_map[ref] = int(attempts_map.get(ref, 0)) + 1
                    made = attempts_map[ref]
                    if made >= NEXT_WORK_MAX_ATTEMPTS:
                        self.state.pop_next_work()
                        attempts_map.pop(ref, None)
                        self.state.save()
                        actions.append(
                            f"next-work {ref}: giving up after {made} attempts "
                            "without output — dropped from queue")
                    else:
                        self.state.save()
                        actions.append(
                            f"next-work {ref}: no output yet "
                            f"(attempt {made}/{NEXT_WORK_MAX_ATTEMPTS}) — stays queued")
                if act:
                    actions.append(f"next-work {ref}: {act}")
                if kind == "failed":
                    retry_at = now + timedelta(seconds=self.s.failed_retry_seconds)
                    self.state.record_issue(key, failed_until=retry_at.isoformat())
                elif kind == "worked":
                    worked += 1
                break  # one queued attempt per cycle; retry next cycle
            while attempts < self.s.max_attempts_per_cycle:
                # The next-work queue may already have produced a PR this
                # cycle: the per-cycle PR budget is shared, so don't open more
                # normal-work PRs once it is exhausted.
                if worked >= self.s.max_issues_per_cycle:
                    break
                picked = None
                for name in names:
                    issue = self._pick_issue(f"{self.s.org}/{name}", me,
                                             now=now, skip_keys=attempted,
                                             dry_run=dry_run)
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
                try:
                    act, kind = self._process_issue(full, name, issue, me, dry_run)
                except AllProvidersExhausted:
                    raise
                except Exception as e:
                    act, kind = f"{key}: processing failed: {e}", "failed"
                if act:
                    actions.append(act)
                if info["issue"] is None:
                    info["issue"] = {"repo": full, "number": issue["number"]}
                info["issues"].append({"repo": full, "number": issue["number"], "kind": kind})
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
            info["exhausted"] = True
        except Exception as e:
            info["error"] = f"{type(e).__name__}: {redact_secrets(str(e))[:200]}"
            self.log(f"cycle failed: {info['error']}")
        elapsed = time.perf_counter() - start
        self._cycle_info = None
        self._status_cycle_finished(actions, dry_run, exhausted=info["exhausted"])
        self._publish_status()
        if info["error"]:
            status = "error"
        elif info["exhausted"]:
            status = "exhausted"
        elif not actions:
            status = "noop"
        elif any(i.get("kind") == "blocked" for i in info["issues"]) or \
                any("BLOCKED" in a for a in actions):
            status = "blocked"
        else:
            status = "success"
        return {
            "actions": actions,
            "exhausted": bool(info["exhausted"]),
            "me": me,
            "mode": mode,
            "repository": repository,
            "issue": info["issue"],
            "pr": info["pr"],
            "provider": info["provider"],
            "provider_attempts": list(info["provider_attempts"]),
            "test": info["test"],
            "mutations": list(info["mutations"]),
            "elapsed_seconds": round(elapsed, 3),
            "status": status,
            "issues": info["issues"],
            "prs": info["prs"],
            "error": info["error"],
        }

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
        # Re-fetch right before creating: the original `titles` can be stale when
        # parallel/rapid agents have created issues since we started, which is how
        # duplicates (#169/#170/#171) slipped through.
        fresh = self.gh.list_open_issues(repo)
        if item_covered(title, [i.get("title", "") for i in fresh]):
            return None
        made = getattr(self, "_backlog_created_titles", None)
        if made is None:
            made = self._backlog_created_titles = set()
        if _norm_title(title) in made:
            return None
        body += "\n\n_Backlog seed from `docs/ROADMAP.md` — drafted by the agentic loop._"
        created = self.gh.create_issue(repo, title, body)
        if created.get("number"):
            num = created["number"]
            # Self-heal: if a same-title issue already exists (lower number),
            # close the one we just created so duplicates do not accumulate even
            # under a cross-process race.
            fresh2 = self.gh.list_open_issues(repo)
            dup = next((i for i in fresh2
                        if i["number"] != num
                        and _title_covered(title, i.get("title", ""))
                        and i["number"] < num), None)
            if dup:
                try:
                    self.gh.close_issue(repo, num)
                except Exception:
                    pass
                return f"backlog: closed duplicate #{num} (same title as #{dup['number']})"
            made.add(_norm_title(title))
            self.gh.ensure_label(repo, "agent:backlog", "c5def5", "Seeded from roadmap backlog")
            self.gh.add_labels(repo, num, ["agent:backlog"])
            return f"backlog: created {repo}#{num}: {title[:60]}"
        return None

    def _pick_issue(self, repo: str, me: str,
                    now: datetime | None = None,
                    skip_keys: set[str] | None = None,
                    dry_run: bool = False) -> dict | None:
        issues = self.gh.list_open_issues(repo)
        now = now or datetime.now(timezone.utc)

        # Issues that already have an open PR (body "Closes #N" or a
        # <type>/N-... head branch) must never be re-picked from local state
        # alone. With multiple loop instances sharing one GitHub identity,
        # another instance's PR otherwise looks like unowned work.
        pr_linked: set[int] = set()
        try:
            for linked_pr in self.gh.list_open_prs(repo):
                for ref_n in parse_closes_refs(linked_pr.get("body", "") or ""):
                    pr_linked.add(int(ref_n))
                m = re.match(
                    rf"^(?:{'|'.join(BRANCH_TYPES)})/(\d+)(?:-|$)",
                    linked_pr.get("head_ref", "") or "")
                if m:
                    pr_linked.add(int(m.group(1)))
        except Exception as e:  # never let PR enrichment break issue picking
            self.log(f"PR-link enrichment failed for {repo}: {str(e)[:160]}")

        preferred = [str(l).lower() for l in self.s.label_preferred]
        excluded = {str(l).lower() for l in self.s.label_least_preferred}
        if dry_run:
            self.log(f"[dry-run] issue-pick policy: preferred={', '.join(preferred) or 'none'} "
                     f"excluded={', '.join(sorted(excluded)) or 'none'}")

        def sort_key(i: dict):
            mine = 0 if me in i.get("assignees", []) else 1
            labels = {str(l).lower() for l in i.get("labels", [])}
            # Ordered preferred labels: the first matching preferred label wins,
            # and any preferred label sorts ahead of every non-preferred issue.
            pref_order = len(preferred)
            for idx, name in enumerate(preferred):
                if name in labels:
                    pref_order = idx
                    break
            return (mine, pref_order, priority_rank(i), i.get("created_at", ""))

        for issue in sorted(issues, key=sort_key):
            labels = {str(l).lower() for l in issue.get("labels", [])}
            if issue.get("number") in pr_linked and self.s.allow_issue_skip:
                # An open PR already references this issue (any instance) —
                # don't re-pick it; move to the next eligible issue.
                continue
            # Excluded ("least-preferred") labels make the issue ineligible for
            # normal selection — it is never forced just because it ranks high.
            # Skippable only when LOOP_ALLOW_ISSUE_SKIP is true.
            if labels & excluded and self.s.allow_issue_skip:
                continue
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
            if (skip_keys and f"{repo}#{issue['number']}" in skip_keys
                    and self.s.allow_issue_skip):
                continue  # already attempted this cycle — don't retry it now
            if rec.get("pr_opened") and self.s.allow_issue_skip:
                continue  # handled by PR-feedback path
            failed_until = rec.get("failed_until", "")
            if failed_until:
                dt = _parse_dt(failed_until)
                if dt is not None:
                    if dt.tzinfo is None:
                        dt = dt.replace(tzinfo=timezone.utc)
                    if dt > now and self.s.allow_issue_skip:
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
                    if dt > now and self.s.allow_issue_skip:
                        self.log(f"skip {repo}#{issue['number']}: deferred until {deferred}")
                        continue
                    # Deferral expired — resume automatically.
                    self.state.record_issue(f"{repo}#{issue['number']}", deferred_until="")
                    self.gh.remove_label(repo, issue["number"], self.s.label_deferred)
            if dry_run:
                mine = 0 if me in issue.get("assignees", []) else 1
                pref = next((n for n in preferred if n in labels), None)
                rank = priority_rank(issue)
                rank_names = {0: "critical", 1: "high", 2: "medium", 3: "low", 4: "none"}
                self.log(f"[dry-run] pick {repo}#{issue['number']} '{issue['title']}': "
                         f"{'loop-assigned' if mine else 'unclaimed'} "
                         f"{'preferred: ' + pref if pref else 'no preferred match'} "
                         f"priority={rank_names[rank]} created={issue.get('created_at', '')}")
            return issue
        return None

    def _register_failure(self, key: str, repo: str, n: int, issue: dict, me: str,
                          action_desc: str, comment: str | None) -> tuple[str, str]:
        """Shared failure bookkeeping: optional comment, unassign, failure
        count, cooldown (via kind='failed'), auto-defer after N attempts."""
        if comment:
            self.gh.comment_issue(repo, n, comment)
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
            return (f"{key}: {action_desc} {failures}x — auto-deferred "
                    f"until {until.isoformat()}", "skipped")
        return (f"{key}: {action_desc} (attempt {failures}) — moving on to next issue",
                "failed")

    def _on_it_already_posted(self, repo: str, n: int, me: str, on_it: str) -> bool:
        """True if we already posted this exact on-it comment on GitHub.

        Guards against duplicate "On it!" comments when local state drifts
        (e.g. a second loop instance elsewhere processed the issue first).
        """
        try:
            comments = self.gh.issue_comments(repo, n)
        except Exception:
            return False
        target = (on_it or "").strip()
        return any(c.get("author") == me and (c.get("body") or "").strip() == target
                   for c in comments)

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

    # -- agent-to-agent handoffs ---------------------------------------------------
    def _scan_handoffs_repo(self, repo: str, repo_name: str, me: str,
                            dry: bool) -> list[str]:
        """Scan this repo's open issue and PR threads for /handoff commands."""
        actions: list[str] = []
        threads: list[tuple[int, str]] = [
            (issue["number"], "issue") for issue in self.gh.list_open_issues(repo)]
        seen = {n for n, _ in threads}
        for pr in self.gh.list_open_prs(repo):
            if pr["number"] not in seen:
                threads.append((pr["number"], "pr"))
                seen.add(pr["number"])
        for n, source_type in threads:
            key = f"{repo}#{n}"
            actions += self._scan_handoff_thread(
                repo, n, key, me, dry, source_type=source_type)
        return actions

    def _scan_handoff_thread(self, repo: str, number: int, key: str, me: str,
                             dry: bool, source_type: str = "issue") -> list[str]:
        """Process new (cursor-tracked) /handoff /handoff-reply /handoff-cancel
        comments on one issue/PR thread."""
        actions: list[str] = []
        rec = self.state.issue_record(key)
        cursor = rec.get("handoff_comment_cursor")
        try:
            comments = self.gh.issue_comments(repo, number)
        except Exception:
            return actions

        def cid(c):
            try:
                return int(c.get("id", 0))
            except (TypeError, ValueError):
                return 0

        if cursor is None:
            # First sight: start tracking from now, don't replay history.
            if not dry:
                cursor = max((cid(c) for c in comments), default=0)
                self.state.record_issue(key, handoff_comment_cursor=cursor)
            else:
                cursor = -1  # dry runs re-preview every time; no state to advance
        cursor_i = int(cursor)
        new = [c for c in comments if cid(c) > cursor_i
               and c.get("author") != me]
        if not new:
            return actions
        new.sort(key=cid)
        for c in new:
            body = c.get("body", "")
            author = c.get("author", "")
            cmd = parse_handoff_command(body)
            if cmd:
                actions += self._handle_handoff_create(
                    repo, number, key, cmd, author, me, dry,
                    source_type=source_type)
                continue
            reply = parse_handoff_reply(body)
            if reply:
                actions += self._handle_handoff_reply(key, reply, author, me, dry)
                continue
            cancel = parse_handoff_cancel(body)
            if cancel:
                actions += self._handle_handoff_cancel(key, cancel, author, me, dry)
        if not dry:
            self.state.record_issue(key, handoff_comment_cursor=max(cid(c) for c in new))
        return actions

    def _handle_handoff_create(self, repo: str, number: int, key: str,
                               cmd: dict, author: str, me: str, dry: bool,
                               source_type: str = "issue") -> list[str]:
        actions: list[str] = []
        handoff = self.queue.find_existing(key, cmd["target"], cmd["what"])
        if handoff is None:
            if dry:
                actions.append(f"{key}: would handoff to {cmd['target']} — {cmd['what']}")
                return actions
            handoff = self.queue.create(
                key, cmd["target"], cmd["target_type"], cmd["what"], author,
                source_type=source_type)
        target_display = f"@{handoff['target']}" if handoff["target_type"] == "agent" \
            else handoff["target"]
        ack = render_message(
            self.s.messages, "handoff", "queued",
            "🤖 Handoff queued: asked {target} — {what} (from {source}) — "
            "status: queued, awaiting response.",
            target=target_display, what=handoff["what"], source=key,
            requester=author, id=handoff["id"], issue=f"#{number}", repo=repo)
        if not dry and not self._my_comment_matches(repo, number, me, ack):
            created = self.gh.comment_issue(repo, number, ack) or {}
            cid = created.get("id")
            if cid:
                rec = self.queue.by_id(handoff["id"])
                ids = list(rec.get("notified_comment_ids", []))
                if str(cid) not in ids:
                    ids.append(str(cid))
                    self.queue.update(handoff["id"], notified_comment_ids=ids)
        actions.append(f"{key}: handoff queued to {cmd['target']} ({handoff['id']})")
        return actions

    def _handle_handoff_reply(self, key: str, reply: tuple[str, str], author: str,
                              me: str, dry: bool) -> list[str]:
        hid, text = reply
        rec = self.queue.by_id(hid)
        actions: list[str] = []
        if rec is None or rec["status"] in (DONE, CANCELLED):
            return actions
        if not self._handoff_actor_allowed(rec, author, me):
            return actions
        if dry:
            actions.append(f"{key}: would mark handoff {hid} done")
            return actions
        marked = self.queue.mark_done(hid, text)
        if marked is None or marked["status"] != DONE:
            return actions
        # post the reply back on the source thread, not the thread the
        # reply comment was found on (that is the target's thread)
        src_repo, src_n = self._split_source(rec["source"])
        target_display = f"@{rec['target']}" if rec["target_type"] == "agent" else rec["target"]
        body = render_message(
            self.s.messages, "handoff", "done",
            "🤖 Handoff {id} is done — reply from {target}: {reply}",
            id=hid, target=target_display, reply=text,
            requester=rec.get("requester", ""), what=rec.get("what", ""),
            source=rec["source"], issue=f"#{src_n}", repo=src_repo,
            timeout=self.s.handoff_timeout_seconds)
        if not dry and not self._my_comment_matches(src_repo, src_n, me, body):
            created = self.gh.comment_issue(src_repo, src_n, body) or {}
            cid = created.get("id")
            if cid:
                rec2 = self.queue.by_id(hid)
                ids = list(rec2.get("notified_comment_ids", []))
                if str(cid) not in ids:
                    ids.append(str(cid))
                    self.queue.update(hid, notified_comment_ids=ids)
        actions.append(f"{key}: handoff {hid} done — reply posted to {key}")
        return actions

    def _handle_handoff_cancel(self, key: str, cancel: str, author: str,
                               me: str, dry: bool) -> list[str]:
        rec = self.queue.by_id(cancel)
        actions: list[str] = []
        if rec is None or rec["status"] in (DONE, CANCELLED):
            return actions
        if not self._handoff_actor_allowed(rec, author, me):
            return actions
        if dry:
            actions.append(f"{key}: would cancel handoff {cancel}")
            return actions
        self.queue.cancel(cancel)
        # Always confirm cancellation on the source thread so the requester
        # sees it even when the target cancelled from their own thread.
        src_repo, src_n = self._split_source(rec["source"])
        body = render_message(
            self.s.messages, "handoff", "cancelled",
            "🤖 Handoff {id} cancelled: {reason}",
            id=cancel, target=rec["target"], reason=f"cancelled by @{author}",
            requester=rec.get("requester", ""), what=rec.get("what", ""),
            source=rec["source"], issue=f"#{src_n}", repo=src_repo,
            timeout=self.s.handoff_timeout_seconds)
        if not dry and not self._my_comment_matches(src_repo, src_n, me, body):
            created = self.gh.comment_issue(src_repo, src_n, body) or {}
            cid = created.get("id")
            if cid:
                rec2 = self.queue.by_id(cancel)
                ids = list(rec2.get("notified_comment_ids", []))
                if str(cid) not in ids:
                    ids.append(str(cid))
                    self.queue.update(cancel, notified_comment_ids=ids)
        actions.append(f"{key}: handoff {cancel} cancelled")
        return actions

    @staticmethod
    def _handoff_actor_allowed(rec: dict, author: str, me: str) -> bool:
        """Requester, target agent, or the loop may update a handoff; for
        issue/operator targets any human/agent commenter can answer."""
        a = (author or "").lower()
        if a == (me or "").lower() or a == str(rec.get("requester", "")).lower():
            return True
        if rec.get("target_type") == "agent":
            return a == str(rec.get("target", "")).lower()
        return rec.get("target_type") in ("issue", "operator")

    def _deliver_handoffs(self, all_repos: list[str], me: str,
                          dry: bool) -> list[str]:
        """Post a notification comment for every queued handoff.

        Undelivered handoffs are retried every cycle, so provider exhaustion
        or a temporarily unavailable target never loses a request.
        """
        actions: list[str] = []
        now = time.time()
        for rec in list(self.queue.handoffs()):
            if rec["status"] != QUEUED:
                continue
            target, ttype = rec["target"], rec["target_type"]
            if ttype == "issue":
                t_repo, t_num = self._split_target(target, rec["source"].split("#")[0])
                if t_repo is None or t_num is None or t_repo not in all_repos:
                    continue  # outside this org: cannot reach yet
                if dry:
                    actions.append(f"{rec['source']}: would deliver handoff {rec['id']} to {target}")
                    continue
                body = render_message(
                    self.s.messages, "handoff", "delivered",
                    "🤖 Handoff {id}: {requester} asks {target} — {what}. "
                    "Status: delivered on {target}; awaiting your reply. "
                    "Reply with `/handoff-reply {id} <text>`.",
                    id=rec["id"], requester=rec["requester"], target=target,
                    what=rec["what"], source=rec["source"],
                    issue=f"#{t_num}", repo=t_repo,
                    timeout=self.s.handoff_timeout_seconds)
                try:
                    comment_id = None
                    if not self._my_comment_matches(t_repo, t_num, me, body):
                        created = self.gh.comment_issue(t_repo, t_num, body) or {}
                        comment_id = created.get("id")
                    self.queue.deliver(rec["id"], comment_id=comment_id, now=now)
                    actions.append(f"{rec['source']}: handoff {rec['id']} delivered to {target}")
                except Exception as e:
                    # Stays QUEUED — retried on the next cycle, never dropped.
                    actions.append(
                        f"{rec['source']}: handoff {rec['id']} delivery to {target} failed ({str(e)[:120]})")
            elif ttype == "agent":
                if dry:
                    actions.append(f"{rec['source']}: would deliver handoff {rec['id']} to @{target}")
                    continue
                delivered = False
                for t_repo in all_repos:
                    try:
                        issues = self.gh.list_open_issues(t_repo)
                    except Exception:
                        continue
                    active = [i for i in issues
                              if target.lower() in {a.lower() for a in i.get("assignees", [])}
                              and self.s.label_working in i.get("labels", [])]
                    if not active:
                        continue
                    active.sort(key=lambda i: i.get("updated_at", ""), reverse=True)
                    t_num = active[0]["number"]
                    target_display = f"@{target}"
                    body = render_message(
                        self.s.messages, "handoff", "delivered",
                        "🤖 Handoff {id}: {requester} asks {target} — {what}. "
                        "Status: delivered on {target}; awaiting your reply. "
                        "Reply with `/handoff-reply {id} <text>`.",
                        id=rec["id"], requester=rec["requester"], target=target_display,
                        what=rec["what"], source=rec["source"],
                        issue=f"#{t_num}", repo=t_repo,
                        timeout=self.s.handoff_timeout_seconds)
                    try:
                        comment_id = None
                        if not self._my_comment_matches(t_repo, t_num, me, body):
                            created = self.gh.comment_issue(t_repo, t_num, body) or {}
                            comment_id = created.get("id")
                        self.queue.deliver(rec["id"], comment_id=comment_id, now=now)
                        delivered = True
                        actions.append(
                            f"{rec['source']}: handoff {rec['id']} delivered to @{target} via {t_repo}#{t_num}")
                        break
                    except Exception as e:
                        actions.append(
                            f"{rec['source']}: handoff {rec['id']} delivery to @{target} failed ({str(e)[:120]})")
                if not delivered:
                    actions.append(
                        f"{rec['source']}: handoff {rec['id']} to @{target} queued (no active issue yet)")
            # operator targets are humans: the queued ack on the source thread
            # is the notification; nothing to auto-deliver here.
        return actions

    def _expire_handoffs(self, me: str, dry: bool) -> list[str]:
        """Mark handoffs older than LOOP_HANDOFF_TIMEOUT_SECONDS as timed out."""
        actions: list[str] = []
        now = time.time()
        candidates = [rec for rec in self.queue.handoffs()
                      if rec["status"] in (QUEUED, DELIVERED)
                      and now - float(rec.get("created_at", now)) > self.s.handoff_timeout_seconds]
        if dry:
            for rec in candidates:
                actions.append(f"{rec['source']}: would expire handoff {rec['id']}")
            return actions
        timed_out = self.queue.expire_stale(
            self.s.handoff_timeout_seconds, now=now)
        for rec in timed_out:
            src_repo, src_n = self._split_source(rec["source"])
            target_display = f"@{rec['target']}" if rec["target_type"] == "agent" else rec["target"]
            body = render_message(
                self.s.messages, "handoff", "timed_out",
                "🤖 Handoff {id} to {target} on {source} timed out after {timeout}s with no response "
                "— still tracked, not lost. Reply with `/handoff-reply {id} <text>` "
                "or cancel with `/handoff-cancel {id}`.",
                id=rec["id"], target=target_display, source=rec["source"],
                requester=rec.get("requester", ""), what=rec.get("what", ""),
                issue=f"#{src_n}", repo=src_repo,
                timeout=self.s.handoff_timeout_seconds)
            if not dry and not self._my_comment_matches(src_repo, src_n, me, body):
                created = self.gh.comment_issue(src_repo, src_n, body) or {}
                cid = created.get("id")
                if cid:
                    rec2 = self.queue.by_id(rec["id"])
                    ids = list(rec2.get("notified_comment_ids", []))
                    if str(cid) not in ids:
                        ids.append(str(cid))
                        self.queue.update(rec["id"], notified_comment_ids=ids)
            actions.append(f"{rec['source']}: handoff {rec['id']} timed out")
        return actions

    @staticmethod
    def _split_source(key: str) -> tuple[str, int]:
        repo, _, num = key.rpartition("#")
        return repo, int(num)

    @staticmethod
    def _split_target(target: str, default_repo: str | None
                      ) -> tuple[str | None, int | None]:
        if "#" not in target:
            return default_repo, None
        repo_part, _, num = target.partition("#")
        try:
            n = int(num)
        except ValueError:
            return default_repo, None
        return (repo_part if "/" in repo_part else default_repo), n

    def _my_comment_matches(self, repo: str, number: int, me: str,
                            body: str) -> bool:
        """True if we already posted this exact body on the thread (dedupe)."""
        try:
            comments = self.gh.issue_comments(repo, number)
        except Exception:
            return False
        target = (body or "").strip()
        return any(c.get("author") == me and (c.get("body") or "").strip() == target
                   for c in comments)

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
        self._status_update(current_work=key)
        self._publish_status()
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
            if self._on_it_already_posted(repo, n, me, on_it):
                # GitHub-side dedupe: another instance (or an earlier run with
                # drifted state) already posted it — don't double-comment.
                self.state.record_issue(key, on_it_commented=True)
            else:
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

        if self.s.min_issue_score > 0 and score < self.s.min_issue_score:
            # Pre-gate is opt-in (LOOP_MIN_ISSUE_SCORE): by default the agent
            # attempts every issue and resolves ambiguity with assumptions.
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

        # Later-cycle idempotency: if an open PR already tracks this issue or
        # its branch, never re-run coding or open a duplicate PR. The PR
        # feedback/merge phase at the top of this cycle already owns that PR;
        # just reconcile local state and treat the issue as having output.
        existing_pr = self._find_issue_pr(repo, n, branch)
        if existing_pr is not None:
            pr_url = existing_pr.get("url") or existing_pr.get("html_url", "")
            self.state.record_issue(
                key, branch=branch, pr_opened=True,
                pr_number=existing_pr["number"], pr_url=pr_url,
                failures=0, deferred_until="")
            self.state.data.setdefault("prs", {})[
                f"{repo}#{existing_pr['number']}"] = {
                "issue_number": n, "branch": existing_pr.get("head_ref") or branch}
            self.state.save()
            return (f"{key}: existing PR #{existing_pr['number']} "
                    f"({existing_pr.get('head_ref', branch)}) already tracks this "
                    "issue — feedback/merge stays on that PR, no duplicate opened",
                    "worked")

        cwd = self.s.home / repo_name
        if not cwd.exists():
            return f"{key}: ERROR checkout missing at {cwd} (sync failed?)", "failed"
        base = self.s.default_branch
        try:
            base = self.gh.repo_default_branch(repo) or base
        except Exception:
            pass
        # (on-it comment was already posted right after assignment above)
        # Issue #68: run in an isolated worktree when an allocation registry
        # is configured; otherwise reuse the shared checkout.
        worktree = None
        agent_cwd = cwd
        alloc = None
        if self._worktree_enabled and self._alloc_path is not None:
            agent_id = getattr(self, "_current_agent_id", None) or me
            task_key = f"{repo}#{n}"
            try:
                worktree = self._allocate_worktree(repo_name, agent_id, task_key, base)
            except WorkflowError as e:
                return f"{key}: {e}", "failed"
            agent_cwd = worktree if worktree is not None else cwd
            alloc = self._last_alloc
        try:
            self._checkout_branch(agent_cwd, branch, base)
            test_cmd = discover_test_command(agent_cwd)
            prompt = prompts.build_coding_prompt(repo, issue, branch, base,
                                                 test_command_str(test_cmd), picked["title"])
            outcome = self._agent_and_test(agent_cwd, prompt,
                                           {"repo": repo, "issue": issue, "branch": branch},
                                           activity="coding")
            if self._cycle_info is not None:
                self._cycle_info["mutations"].extend(outcome["changed"] or [])
            if not outcome["agent_ok"]:
                return self._register_failure(
                    key, repo, n, issue, me,
                    f"agent failed via {outcome['provider']} ({outcome.get('classification')})",
                    comment=("🤖 Agent run failed — details are in the loop log. "
                             "I removed myself; a later cycle may retry."))

            # Force output: a run that changes nothing — including one that
            # only REFUSES/DEFERs — is not accepted. Re-prompt in-process with
            # escalating pressure (bounded by LOOP_FORCE_RETRIES) before the
            # defer/no-changes paths below get their say.
            for force_attempt in range(self.s.force_retries):
                if outcome["changed"]:
                    break
                was_defer = bool(extract_agent_defer(outcome.get("agent_text", "")))
                self.log(f"{key}: agent produced no changes"
                         f"{' (DEFER)' if was_defer else ''} — force retry "
                         f"{force_attempt + 1}/{self.s.force_retries}")
                force_prompt = prompt + (
                    f"\n\n## FORCE RETRY {force_attempt + 1}/{self.s.force_retries} "
                    "— previous attempt produced NO file changes. "
                    "No file changes = failure. Do not refuse, do not DEFER, "
                    "do not ask for more detail, and do not reply with a plan "
                    "only. You MUST create or modify files in this run. If "
                    "the full scope is too large, implement a working "
                    "subset/skeleton with tests NOW and list assumptions in "
                    "your final summary. Write code first, run the tests, "
                    "iterate until green.")
                outcome = self._agent_and_test(
                    agent_cwd, force_prompt,
                    {"repo": repo, "issue": issue, "branch": branch},
                    activity="coding")
                if not outcome["agent_ok"]:
                    return self._register_failure(
                        key, repo, n, issue, me,
                        f"agent failed via {outcome['provider']} ({outcome.get('classification')})",
                        comment=("🤖 Agent run failed — details are in the loop log. "
                                 "I removed myself; a later cycle may retry."))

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
                # No new diff. If the feature branch already has commits beyond
                # base (prior partial work committed earlier), re-running will not
                # help immediately — note it and back off instead of failing in a
                # retry loop. Genuinely no work (branch not ahead) still fails.
                if self._branch_ahead(agent_cwd, branch, base):
                    self.gh.comment_issue(
                        repo, n,
                        "🤖 No new changes and the branch already has commits "
                        f"beyond the base ({branch}) — likely prior partial work. "
                        "Not failing; a later cycle or review can pick this up.")
                    return (f"{key}: no new changes; {branch} already ahead of base "
                            "— left for review/later cycle", "blocked")
                # No ping, no needs-info label: a silent retry with cooldown.
                # Piling "please add detail" on the operator is exactly what
                # this loop is supposed to stop doing — assume, retry, auto-defer.
                return self._register_failure(key, repo, n, issue, me,
                                              "agent made no changes", comment=None)

            docs_only = only_docs_changed(changed)
            blocked = None
            if self.s.require_tests and not docs_only:
                if outcome["test_cmd"] is None:
                    blocked = "no test harness exists and none was left passing (agent must bootstrap tests/)"
                elif outcome["tests_ok"] is False:
                    blocked = "tests are failing"
            scope = scope_for_paths(changed)
            title = f"{detect_type(issue)}({scope}): {clean_title(issue['title'])} (#{n})"
            # Hard invariant: the coding commit goes on the issue branch, never
            # directly on the default branch.
            try:
                self._assert_coding_branch(agent_cwd, branch, base)
                sha = self._commit_all(agent_cwd, title)
            except SecretDetected as e:
                # Never push secret-bearing changes; warn the operator and let
                # the failed-issue cooldown stop immediate re-picking.
                self._report_secret_block(repo, n, e)
                return (f"{key}: commit blocked by secret scan — operator warned "
                         f"({len(e.findings)} finding(s))", "failed")
            except Exception as e:
                self._comment_lifecycle_block(repo, n, key, "commit", e, branch=branch)
                return (f"{key}: commit failed on {branch} — issue commented and "
                        "state recorded", "failed")
            try:
                self.push_branch(agent_cwd, branch)
            except Exception as e:
                # The commit is safe locally; record exactly how to recover rather
                # than silently abandoning the issue.
                self._comment_lifecycle_block(repo, n, key, "push", e, branch=branch)
                return (f"{key}: commit {sha or '?'} saved on {branch} but push "
                        "failed — issue commented and state recorded", "failed")
            test_cmd_str = test_command_str(outcome["test_cmd"]) or "none discovered"
            if blocked:
                test_result = "FAIL" if outcome["tests_ok"] is False else "BLOCKED"
            elif outcome["tests_ok"] is True:
                test_result = "PASS"
            elif outcome["tests_ok"] is False:
                test_result = "FAIL"
            else:
                test_result = "NOT RUN"
            evidence = (outcome.get("test_output") or "").strip() or "(no test output captured)"
            pr_body = (
                f"Closes #{n}\n\n## What changed / why\n\n"
                f"Implements {repo}#{n} ({picked['title']}): {issue['title']}\n\n"
                f"🤖 Agent: {outcome['provider']} · Operator: @{me}\n\n"
                f"## Test evidence\n\n"
                f"Command: `{test_cmd_str}`\nResult: **{test_result}**\n\n"
                f"```\n{evidence[-1500:]}\n```\n"
            )
            if blocked:
                pr_body += (
                    f"\n⚠️ **Draft — blocked:** {blocked}. The exact test output is "
                    "in the evidence block above; tests must pass before this PR is "
                    "marked ready or merged (CONTRIBUTING §5/§6).\n")
            # Idempotent PR open: reuse an open PR that already owns this branch
            # (later cycle / a create call whose response was lost) instead of
            # failing on GitHub's "a pull request already exists" error.
            pr = self._find_issue_pr(repo, n, branch)
            if pr is None:
                try:
                    pr = self.gh.create_pr(repo, title, pr_body, branch, base,
                                           draft=blocked is not None, cwd=agent_cwd,
                                           reviewers=[f"{self.s.org}/maintainers"])
                except Exception as e:
                    pr = self._find_issue_pr(repo, n, branch)
                    if pr is None:
                        self._comment_lifecycle_block(
                            repo, n, key, "pull-request creation", e, branch=branch)
                        return (f"{key}: branch {branch} pushed but PR creation "
                                "failed — issue commented and state recorded", "failed")
            pr_url = pr.get("url") or pr.get("html_url", "")
            if blocked is not None:
                # Reused PR may predate the red gate: force/keep it draft.
                self._set_pr_draft(repo, pr, True)
            self.state.record_issue(key, pr_opened=True, pr_number=pr["number"], pr_url=pr_url,
                                    failures=0, deferred_until="",
                                    lifecycle_blocked="", lifecycle_error="")
            self.state.data.setdefault("prs", {})[f"{repo}#{pr['number']}"] = {"issue_number": n, "branch": branch}
            if self._cycle_info is not None and pr.get("number"):
                if self._cycle_info["pr"] is None:
                    self._cycle_info["pr"] = {"repo": repo, "number": pr["number"]}
                self._cycle_info["prs"].append({"repo": repo, "number": pr["number"]})
            self.state.save()
            self.gh.comment_issue(repo, n,
                f"🤖 PR opened: {pr_url} (commit {sha or '?'}, tests: {test_result})"
                + (f" — **draft, blocked: {blocked}**" if blocked else ""))
            if blocked:
                self.gh.add_labels(repo, n, [self.s.label_needs_info])
                self.gh.remove_label(repo, n, self.s.label_working)
                return f"{key}: draft PR #{pr['number']} opened, BLOCKED ({blocked})", "worked"
            if self.s.merge_mode == "admin-bypass" and self._automerge_allowed(repo, issue, pr):
                try:
                    self.gh.merge_pr(repo, pr["number"], cwd=agent_cwd, admin=True)
                    self.gh.comment_issue(repo, n, f"🤖 Merged via loop admin-bypass mode (tests passed, non-serious): {pr_url}")
                    self.state.record_issue(key, pr_opened=False, merged_pr=pr["number"],
                                            merge_failed=False, merge_error="")
                    return f"{key}: PR #{pr['number']} merged (admin-bypass, tests passed)", "worked"
                except Exception as e:
                    detail = self._comment_lifecycle_block(
                        repo, n, key, "merge", e, branch=branch, pr_number=pr["number"])
                    try:
                        self.gh.comment_pr(repo, pr["number"],
                            f"🤖 Merge failed after green tests: {detail}\n\n"
                            f"@{self.s.org}/maintainers please review/merge manually.")
                    except Exception:
                        pass
                    return (f"{key}: PR #{pr['number']} open, merge failed — "
                            "actionable comment + state recorded", "worked")
            # approved mode (or admin-bypass but serious/not labeled): wait for approval
            if self.s.merge_mode == "admin-bypass":
                self.gh.comment_pr(repo, pr["number"],
                    f"🤖 Admin-bypass mode is set, but this PR is not marked safe to auto-merge "
                    f"(needs `automerge` label or a non-high/critical issue). "
                    f"@{self.s.org}/maintainers review requested (≥1 approval required).")
            else:
                self.gh.comment_pr(repo, pr["number"],
                    f"🤖 @{self.s.org}/maintainers review requested (≥1 approval required). "
                    f"Loop will merge after approval + green tests. Address feedback here and I'll reply + push fixes.")
            return f"{key}: PR #{pr['number']} opened, awaiting approval (tests passed)", "worked"
        finally:
            if alloc is not None:
                self._release_worktree(alloc, force=True)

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
    # -- conflicted PR branch updates (#75) ----------------------------------------
    def _pr_detail(self, repo: str, number: int, fallback: dict) -> dict:
        """Best-effort single-PR detail (mergeability) merged over ``fallback``."""
        fetch = getattr(self.gh, "pull_request", None)
        if fetch is None:
            return dict(fallback)
        try:
            detail = fetch(repo, number) or {}
        except Exception as e:
            self.log(f"PR detail fetch failed for {repo}#{number}: {str(e)[:200]}")
            return dict(fallback)
        merged = dict(fallback)
        merged.update({k: v for k, v in detail.items() if v not in (None, "")})
        return merged

    def _conflicted_files(self, cwd: Path) -> list[str]:
        out = self._git(cwd, "diff", "--name-only", "--diff-filter=U", check=False)
        return [ln.strip() for ln in out.splitlines() if ln.strip()]

    def _abort_merge(self, cwd: Path) -> None:
        self._git(cwd, "merge", "--abort", check=False)
        self._git(cwd, "rebase", "--abort", check=False)

    def _mark_pr_draft_quietly(self, repo: str, number: int) -> None:
        mark = getattr(self.gh, "mark_pr_draft", None)
        if mark is None:
            return
        try:
            mark(repo, number)
        except Exception as e:
            self.log(f"mark_pr_draft failed for {repo}#{number}: {str(e)[:200]}")

    def _update_conflicted_pr(self, repo: str, repo_name: str, pr: dict,
                              issue_number: int) -> str:
        """Merge ``origin/<base>`` into a conflicted PR branch and push the fix.

        Clean merges land without spending agent tokens; real conflicts go to
        the ``pr_feedback`` agent. Failures abort the merge (never push
        conflict markers), draft the PR, comment the blocker, and are retried
        after ``failed_retry_seconds``, at most 3 attempts per head/base SHA.
        """
        n = pr["number"]
        key = f"{repo}#{n}"
        issue_key = f"{repo}#{issue_number}"
        head_ref = pr.get("head_ref") or ""
        base_ref = pr.get("base_ref") or "development"
        if not head_ref or head_ref == base_ref:
            return f"{key}: conflicted but head/base refs unusable — maintainer action needed"
        attempt_key = f"{pr.get('head_sha') or '?'}:{pr.get('base_sha') or '?'}"
        rec = self.state.issue_record(issue_key)
        same_key = rec.get("conflict_attempt_key") == attempt_key
        attempts = int(rec.get("conflict_attempts") or 0) if same_key else 0
        if attempts >= 3:
            return (f"{key}: still conflicted after {attempts} update attempts "
                    f"({attempt_key}) — maintainer help needed")
        last_at = None
        if same_key and rec.get("conflict_attempted_at"):
            try:
                last_at = datetime.fromisoformat(str(rec["conflict_attempted_at"]))
            except ValueError:
                last_at = None
        now = datetime.now(timezone.utc)
        if last_at is not None and (now - last_at).total_seconds() < self.s.failed_retry_seconds:
            return f"{key}: conflict update retry in cooldown (attempt {attempts} for {attempt_key})"
        self.state.record_issue(
            issue_key, conflict_attempt_key=attempt_key, conflict_attempts=attempts + 1,
            conflict_attempted_at=now.isoformat(), conflict_blocked="agent")
        cwd = self.s.home / repo_name
        btype = head_ref.split("/")[0] or "fix"
        msg = f"{btype}(pr): update from {base_ref} and resolve conflicts (#{issue_number})"
        try:
            self._checkout_branch(cwd, head_ref, base_ref)
            self._abort_merge(cwd)
            if self._changed_paths(cwd):
                self.gh.comment_pr(
                    repo, n,
                    "🤖 This PR is marked conflicted, but the loop checkout has "
                    "uncommitted changes, so I did not update the branch. "
                    "Maintainer: please clean the checkout or update the branch manually.")
                self.state.record_issue(issue_key, conflict_blocked="dirty-checkout")
                return f"{key}: conflict update blocked (dirty checkout)"
            cur = self._git(cwd, "rev-parse", "--abbrev-ref", "HEAD", check=False).strip()
            if cur != head_ref:
                self.state.record_issue(issue_key, conflict_blocked="wrong-branch")
                return f"{key}: conflict update blocked (on {cur!r}, expected {head_ref!r})"
            self._git(cwd, "merge", "--no-commit", "--no-ff",
                      f"origin/{base_ref}", check=False)
            conflicted = self._conflicted_files(cwd)
            if not conflicted:
                cmd = discover_test_command(cwd)
                ok, out = self._run_tests(cmd, cwd)
                sha = self._commit_all(cwd, msg)
                if ok is False:
                    if sha:
                        self.push_branch(cwd, head_ref)
                    self._mark_pr_draft_quietly(repo, n)
                    self.gh.comment_pr(
                        repo, n,
                        f"🤖 Updated this branch from `{base_ref}` ({sha or 'no new commit'}), "
                        f"but the test gate failed (`{test_command_str(cmd)}`). "
                        "The PR is kept **draft** until tests pass.\n\n"
                        f"Blocker: branch update left tests failing.\n\n```\n{(out or '')[-1500:]}\n```")
                    self.state.record_issue(issue_key, conflict_blocked="tests",
                                            conflict_error=(out or "")[-500:])
                    return f"{key}: branch updated from {base_ref}; tests failing — kept draft"
                if sha:
                    self.push_branch(cwd, head_ref)
                if pr.get("draft"):
                    try:
                        self.gh.mark_pr_ready(repo, n)
                    except Exception:
                        pass
                self.gh.comment_pr(
                    repo, n,
                    f"🤖 Updated this branch from `{base_ref}` ({sha or 'already up to date'}); "
                    f"tests: `{test_command_str(cmd) or 'none (docs-only)'}` -> PASS. "
                    "Re-review requested.")
                self.gh.request_reviewers(repo, n, [f"{self.s.org}/maintainers", f"{self.s.org}/reviewers"])
                self.state.record_issue(issue_key, conflict_blocked="", conflict_attempts=0,
                                        conflict_attempt_key="", conflict_error="")
                return f"{key}: branch updated from {base_ref}, pushed {sha or 'no-change'}"
            issue_lite = {"number": issue_number, "title": pr.get("title", "")}
            prompt = prompts.build_conflict_prompt(
                repo, dict(pr, issue_number=issue_number), base_ref, conflicted)
            outcome = self._agent_and_test(
                cwd, prompt, {"repo": repo, "issue": issue_lite, "branch": head_ref},
                activity="pr_feedback")
            # Files the agent rewrote without markers are resolved once staged
            # (the agent is told not to commit; staging completes its work and
            # lets the merge commit below record the resolution).
            for rel in self._conflicted_files(cwd):
                try:
                    content = (cwd / rel).read_text(errors="ignore")
                except OSError:
                    continue
                if any(ln.startswith(("<<<<<<<", ">>>>>>>", "|||||||"))
                       for ln in content.splitlines()):
                    continue
                self._git(cwd, "add", "--", rel, check=False)
            remaining = self._conflicted_files(cwd)
            if not outcome["agent_ok"] or remaining:
                self._abort_merge(cwd)
                self._mark_pr_draft_quietly(repo, n)
                self.gh.comment_pr(
                    repo, n,
                    "🤖 I tried to update this conflicted branch but couldn't resolve it "
                    f"(agent: {outcome.get('provider')}, classification: "
                    f"{outcome.get('classification')}).\n\n"
                    f"Still conflicted: {', '.join(remaining or conflicted) or '(unknown file)'}\n\n"
                    "The merge was aborted — the branch is unchanged. "
                    "The loop will retry after a cooldown; maintainer help is welcome.")
                self.state.record_issue(
                    issue_key, conflict_blocked="agent",
                    conflict_error=(outcome.get("test_output") or "")[-500:])
                return f"{key}: conflict update failed — aborted, PR kept draft, will retry"
            sha = self._commit_all(cwd, msg)
            cmd_str = test_command_str(outcome["test_cmd"]) or "none (docs-only)"
            if outcome["tests_ok"] is False:
                if sha:
                    self.push_branch(cwd, head_ref)
                self._mark_pr_draft_quietly(repo, n)
                self.gh.comment_pr(
                    repo, n,
                    f"🤖 I resolved the conflicts ({sha or 'no new commit'}), but tests are "
                    f"still failing (`{cmd_str}`), so this PR stays/becomes a **draft** "
                    "until they pass.\n\n"
                    f"Blocker: conflict resolution left tests failing.\n\n"
                    f"```\n{(outcome.get('test_output') or '')[-1500:]}\n```")
                self.state.record_issue(
                    issue_key, conflict_blocked="tests",
                    conflict_error=(outcome.get("test_output") or "")[-500:])
                return f"{key}: conflicts resolved but tests failing — pushed draft"
            if sha:
                self.push_branch(cwd, head_ref)
            if pr.get("draft"):
                try:
                    self.gh.mark_pr_ready(repo, n)
                except Exception:
                    pass
            self.gh.comment_pr(
                repo, n,
                f"🤖 Updated this branch from `{base_ref}` and resolved conflicts in "
                f"{sha or '(no new commit)'}; tests: `{cmd_str}` -> PASS. Re-review requested.")
            self.gh.request_reviewers(repo, n, [f"{self.s.org}/maintainers", f"{self.s.org}/reviewers"])
            self.state.record_issue(issue_key, conflict_blocked="", conflict_attempts=0,
                                    conflict_attempt_key="", conflict_error="")
            return f"{key}: conflicts resolved, pushed {sha or 'no-change'}"
        except SecretDetected as e:
            self._abort_merge(cwd)
            self.state.record_issue(issue_key, conflict_blocked="secret")
            self._report_secret_block(repo, n, e, pr=True)
            return f"{key}: conflict update blocked by secret scan — operator warned"
        except Exception as e:
            self._abort_merge(cwd)
            self.log(f"conflict update failed for {key}: {str(e)[:300]}")
            self.state.record_issue(issue_key, conflict_blocked="error",
                                    conflict_error=str(e)[-500:])
            return f"{key}: conflict update failed ({str(e)[:160]}) — will retry after cooldown"

    def _handle_pr(self, repo: str, repo_name: str, pr: dict, me: str, dry: bool) -> str | None:
        n = pr["number"]
        key = f"{repo}#{n}"
        tracked = self.state.data.get("prs", {}).get(key, {})
        issue_number = tracked.get("issue_number", pr["number"])
        issue: dict = {"number": issue_number, "labels": []}
        try:
            raw = self.gh._api_json("GET", f"repos/{repo}/issues/{issue_number}")
            if isinstance(raw, dict):
                issue = {
                    "number": raw.get("number", issue_number),
                    "labels": [l.get("name", "") for l in (raw.get("labels") or []) if isinstance(l, dict)],
                    "title": raw.get("title", ""),
                }
        except Exception:
            pass
        # Conflicted PRs get their branch updated first (#75): feedback/merge
        # paths assume a mergeable branch.
        detail = self._pr_detail(repo, n, pr)
        if detail.get("mergeable") is False or detail.get("mergeable_state") == "dirty":
            if dry:
                return (f"[dry-run] {key}: conflicted against "
                        f"{detail.get('base_ref') or pr.get('base_ref')} — would update PR branch")
            return self._update_conflicted_pr(repo, repo_name, {**pr, **detail}, issue_number)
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
        # Gate on each reviewer's LATEST review state: an approval followed by
        # CHANGES_REQUESTED (or an approval dismissed by a fresh push) must not
        # count, matching the repository ruleset (fresh approval after pushes).
        latest_review: dict[str, str] = {}
        for r in reviews:
            if r["author"] == me:
                continue
            latest_review[r["author"]] = r["state"]
        changes_requested = any(s == "CHANGES_REQUESTED" for s in latest_review.values())
        approved = (not changes_requested
                    and any(s == "APPROVED" for s in latest_review.values()))
        # Admin-bypass mode: merge clean non-draft PRs (any author) once tests
        # are green, but only when nothing was changed-requested and the work
        # is "not serious" (automerge label or non-high/critical). High/critical
        # and red/draft PRs still need a human / are never merged here.
        bypass_merge = (self.s.merge_mode == "admin-bypass"
                        and not pr.get("draft")
                        and not changes_requested
                        and self._automerge_allowed(repo, issue, pr))
        if dry:
            if feedback:
                return f"[dry-run] {key}: would address {len(feedback)} new feedback item(s)"
            if approved:
                return f"[dry-run] {key}: approved — would re-run tests and merge"
            if bypass_merge:
                return f"[dry-run] {key}: admin-bypass — would re-run tests and merge (no approval)"
            return None
        self._status_update(current_work=key)
        self._publish_status()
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
            if self._cycle_info is not None:
                self._cycle_info["mutations"].extend(outcome["changed"] or [])
            all_ids = [f"review-{r['id']}" for r in reviews] + [c["id"] for c in comments]
            cmd_str = test_command_str(outcome["test_cmd"]) or "none discovered"
            evidence = (outcome.get("test_output") or "").strip()
            issue_key = f"{repo}#{issue_number}"
            if not outcome["agent_ok"]:
                # Provider/agent failure: nothing reliable to commit or push.
                # Keep the feedback un-seen so a later cycle retries.
                self.gh.comment_pr(repo, n,
                    "🤖 I saw the feedback but couldn't get a passing fix — the "
                    f"agent run failed (provider: {outcome.get('provider')}, "
                    f"classification: {outcome.get('classification')}).\n\n"
                    f"```\n{str(outcome.get('test_output') or '')[-1200:] or '(no output)'}\n```\n"
                    "The feedback stays queued for a retry; maintainer help is welcome.")
                self.state.record_issue(issue_key, feedback_blocked="agent",
                                        feedback_test_output=evidence[-500:])
                return f"{key}: feedback seen, agent could not address it"
            if outcome["tests_ok"] is False:
                # Unified red-state lifecycle: preserve the repair on the SAME
                # PR branch as a draft with exact evidence + blocker, so failing
                # tests are never hidden and a red PR cannot be merged. Feedback
                # stays un-seen and is retried on a later cycle.
                try:
                    self._assert_coding_branch(cwd, pr["head_ref"], pr["base_ref"])
                    btype = pr["head_ref"].split("/")[0]
                    sha = self._commit_all(
                        cwd, f"{btype}(review): address PR feedback "
                            f"(#{issue_number}) [tests failing]")
                except SecretDetected as e:
                    self._report_secret_block(repo, n, e, pr=True)
                    return f"{key}: feedback fix commit blocked by secret scan — operator warned"
                except Exception as e:
                    self.gh.comment_pr(repo, n,
                        f"🤖 Feedback repair could not be committed: {str(e)[-800:]}\n"
                        "The feedback stays queued for retry.")
                    return f"{key}: feedback repair commit failed — {str(e)[:120]}"
                if sha:
                    try:
                        self.push_branch(cwd, pr["head_ref"])
                    except Exception as e:
                        self.gh.comment_pr(repo, n,
                            f"🤖 Feedback repair was committed locally ({sha}) but "
                            f"push failed: {str(e)[-600:]}\nMaintainer intervention may be needed.")
                        return f"{key}: feedback repair {sha} committed but push failed"
                self._set_pr_draft(repo, pr, True)
                self.gh.comment_pr(repo, n,
                    "🤖 I attempted to address the feedback, but the tests are "
                    "still failing, so this PR stays/becomes a **draft** until "
                    "they pass.\n\n"
                    "Blocker: feedback repair left tests failing.\n\n"
                    f"Test command: `{cmd_str}`\n\nExact output:\n"
                    f"```\n{evidence[-1500:] or '(no output)'}\n```")
                self.state.record_issue(issue_key, feedback_blocked="tests",
                                        feedback_test_output=evidence[-500:])
                return f"{key}: feedback repair pushed to draft PR; tests still failing"
            # Green repair: mark feedback seen, commit + push to the SAME PR
            # branch (never a new PR), then draft -> ready only now.
            self.state.mark_comments_seen(key, list(dict.fromkeys(new_ids + all_ids)))
            btype = pr["head_ref"].split("/")[0]
            try:
                self._assert_coding_branch(cwd, pr["head_ref"], pr["base_ref"])
                sha = self._commit_all(
                    cwd, f"{btype}(review): address PR feedback (#{issue_number})")
            except SecretDetected as e:
                self._report_secret_block(repo, n, e, pr=True)
                return f"{key}: feedback fix commit blocked by secret scan — operator warned"
            if sha:
                self.push_branch(cwd, pr["head_ref"])
            became_ready = bool(pr.get("draft")) and self._set_pr_draft(repo, pr, False)
            result_label = "PASS" if outcome["tests_ok"] is True else "NOT RUN"
            self.gh.comment_pr(repo, n,
                f"🤖 Addressed feedback in {sha or '(no new commit)'}; tests: "
                f"`{cmd_str}` -> {result_label}. Re-review requested."
                + ("\n\n✅ Tests pass on the PR branch — marking this draft PR ready for review."
                   if became_ready else ""))
            if became_ready:
                self.gh.comment_pr(repo, n, render_message(
                    self.s.messages, "housekeeping", "pr_ready",
                    "Tests are green now — marking this PR ready for review."))
            self.gh.request_reviewers(repo, n, [f"{self.s.org}/maintainers", f"{self.s.org}/reviewers"])
            self.state.record_issue(issue_key, feedback_blocked="",
                                    feedback_test_output="")
            return f"{key}: addressed {len(feedback)} feedback item(s), pushed {sha or 'no-change'}"
        if approved or bypass_merge:
            why = "approved" if approved else "admin-bypass (tests green, no approval needed)"
            cwd = self.s.home / repo_name
            self._checkout_branch(cwd, pr["head_ref"], pr["base_ref"])
            cmd = discover_test_command(cwd)
            # The tree is clean at merge time; use the branch-vs-base diff so
            # docs-only PRs are still recognised and waived correctly.
            changed = self._pr_changed_paths(cwd, pr["base_ref"])
            ok, out = self._run_tests(cmd, cwd)
            docs_only = only_docs_changed(changed) if changed else False
            passed = (ok is True) or (ok is None and (docs_only or not self.s.require_tests))
            if not passed:
                # Red gate: keep/make the PR a draft with exact evidence. It
                # must never merge while the readiness gate is red.
                self._set_pr_draft(repo, pr, True)
                self.gh.comment_pr(repo, n,
                    f"🤖 {why.capitalize()}, but the pre-merge test gate failed "
                    f"(`{test_command_str(cmd)}`). **Not merging**; the PR stays "
                    f"draft until tests pass.\n\nExact output:\n```\n{out[-1500:]}\n```")
                self.state.record_issue(f"{repo}#{issue_number}",
                                        merge_blocked="tests",
                                        merge_test_output=(out or "")[-500:])
                return f"{key}: {why} but tests failing — PR kept draft, not merging"
            try:
                self.gh.merge_pr(repo, n, cwd=cwd, admin=self.s.merge_mode == "admin-bypass")
            except Exception as e:
                # Conflicts / failing checks / branch protection: leave an
                # actionable PR comment + durable state and move on. Never let
                # one unmergeable PR kill the cycle (this crash-looped the
                # daemon on a conflicting PR) and never fail silently.
                detail = str(e).strip()[-1200:] or e.__class__.__name__
                self.log(f"merge failed for {key}: {detail[:200]}")
                try:
                    self.gh.comment_pr(repo, n,
                        f"🤖 Merge failed after the readiness gates passed: {detail}\n\n"
                        "The PR and branch are intact. Common causes: a merge "
                        "conflict, a branch-protection/ruleset block, or a "
                        "transient API error. The loop recorded the failure and "
                        "will retry; a maintainer can also merge manually.")
                except Exception as ce:
                    self.log(f"merge-failure comment failed for {key}: {str(ce)[:160]}")
                self.state.record_issue(
                    f"{repo}#{issue_number}", merge_failed=True,
                    merge_error=detail[-500:],
                    merge_failed_at=datetime.now(timezone.utc).isoformat())
                return f"{key}: merge failed ({str(e)[:160]}) — commented + state recorded"
            self.gh.comment_issue(repo, issue_number,
                                  f"🤖 PR #{n} {why} + tests passed — merged (squash).")
            self.state.record_issue(f"{repo}#{issue_number}", pr_opened=False, merged_pr=n,
                                    merge_failed=False, merge_error="", merge_blocked="")
            return f"{key}: merged via {why}"
        return None
