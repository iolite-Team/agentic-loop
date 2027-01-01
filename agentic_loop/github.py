"""GitHub access via the `gh` CLI (no REST tokens / deps to manage).

Every method shells out to `gh`; the workflow depends only on this
surface, which makes it fakeable in tests.
"""
from __future__ import annotations

import json
import subprocess
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import quote

from .secrets import redact_text


class GhError(RuntimeError):
    def __init__(self, message: str, output: str = ""):
        super().__init__(message)
        self.output = output


def _run(args: list[str], cwd: Path | None = None, input_text: str | None = None) -> str:
    r = subprocess.run(args, cwd=cwd, input=input_text, capture_output=True, text=True)
    if r.returncode != 0:
        # gh prints API error JSON on stdout and the summary on stderr;
        # callers (ensure_label) match on both.
        combined = ((r.stderr or "") + "\n" + (r.stdout or "")).strip()
        raise GhError(f"command failed ({r.returncode}): {' '.join(args[:4])}...",
                      output=combined[-2000:])
    return r.stdout or ""


def _git(args: list[str], cwd: Path) -> str:
    return _run(["git", *args], cwd=cwd)


def _decode_pages(out: str) -> list[dict]:
    """Decode one or more concatenated JSON documents into a flat item list.

    ``gh api --paginate`` prints each page's body as its own JSON document
    (for list endpoints, e.g. ``[{...}][{...}]``, possibly newline-separated),
    so decode them one at a time and flatten the result.
    """
    data: list[dict] = []
    decoder = json.JSONDecoder()
    text = out.strip()
    idx = 0
    n = len(text)
    while idx < n:
        while idx < n and text[idx].isspace():
            idx += 1
        if idx >= n:
            break
        obj, end = decoder.raw_decode(text, idx)
        idx = end
        if isinstance(obj, list):
            data.extend(obj)
        elif isinstance(obj, dict):
            data.append(obj)
    return data


class GitHub:
    def __init__(self, org: str):
        self.org = org

    # -- identity / discovery ---------------------------------------------------
    def current_user(self) -> str:
        return _run(["gh", "api", "user", "--jq", ".login"]).strip()

    def org_repos(self) -> list[str]:
        out = _run(["gh", "api", "--paginate", f"orgs/{self.org}/repos",
                    "--jq", ".[].name"])
        seen: set[str] = set()
        names: list[str] = []
        for ln in out.splitlines():
            name = ln.strip()
            if name and name not in seen:
                seen.add(name)
                names.append(name)
        return names

    def repo_default_branch(self, repo: str) -> str:
        return _run(["gh", "api", f"repos/{repo}", "--jq", ".default_branch"]).strip() or "development"

    def latest_tag(self, repo: str) -> str:
        try:
            return _run(["gh", "api", f"repos/{repo}/tags?per_page=5",
                         "--jq", ".[0].name"]).strip()
        except GhError:
            return ""

    # -- JSON REST helpers --------------------------------------------------------
    def _api_json(self, method: str, path: str, payload: dict | None = None):
        args = ["gh", "api", "--method", method, path]
        input_text = None
        if payload is not None:
            args += ["--input", "-"]
            input_text = json.dumps(payload)
        out = _run(args, input_text=input_text)
        return json.loads(out) if out.strip() else {}

    def _api_list(self, path: str) -> list[dict]:
        """Return every item from a paginated REST list endpoint.

        Uses ``gh api --paginate`` so all pages are consumed (gh follows the
        ``Link``/next-page metadata) instead of stopping after the default
        100-result page. Each page body is a separate JSON document; they are
        decoded and flattened into one list.
        """
        out = _run(["gh", "api", "--paginate", path])
        return _decode_pages(out)

    # -- issues ---------------------------------------------------------------------
    def list_open_issues(self, repo: str) -> list[dict]:
        items = self._api_list(f"repos/{repo}/issues?state=open&per_page=100")
        issues = []
        for it in items:
            if "pull_request" in it:
                continue
            issues.append({
                "number": it["number"], "title": it.get("title", ""),
                "body": it.get("body") or "",
                "author": (it.get("user") or {}).get("login", ""),
                "labels": [l.get("name", "") for l in it.get("labels", [])],
                "assignees": [a.get("login", "") for a in it.get("assignees", [])],
                "milestone": (it.get("milestone") or {}).get("title"),
                "created_at": it.get("created_at", ""),
                "updated_at": it.get("updated_at", ""),
                "html_url": it.get("html_url", ""),
            })
        return sorted(issues, key=lambda i: i["created_at"])

    def create_issue(self, repo: str, title: str, body: str) -> dict:
        payload = {"title": redact_text(title or ""), "body": redact_text(body or "")}
        data = self._api_json("POST", f"repos/{repo}/issues", payload)
        return {"number": data.get("number", 0), "url": data.get("html_url", "")}

    def patch_issue(self, repo: str, number: int, payload: dict) -> None:
        self._api_json("PATCH", f"repos/{repo}/issues/{number}", payload)

    def assign_issue(self, repo: str, number: int, user: str) -> None:
        self.patch_issue(repo, number, {"assignees": [user]})

    def unassign_issue(self, repo: str, number: int) -> None:
        self.patch_issue(repo, number, {"assignees": []})

    def set_issue_milestone(self, repo: str, number: int, milestone_number: int) -> None:
        self.patch_issue(repo, number, {"milestone": milestone_number})

    def comment_issue(self, repo: str, number: int, body: str) -> None:
        # Persistence boundary: never send a credential to GitHub even if an
        # upstream redaction step was missed.
        self._api_json("POST", f"repos/{repo}/issues/{number}/comments",
                       {"body": redact_text(body or "")})

    def comment_pr(self, repo: str, number: int, body: str) -> None:
        # PR conversation comments live on the issue thread endpoint.
        self.comment_issue(repo, number, body)

    def ensure_label(self, repo: str, name: str, color: str = "5319e7",
                     description: str = "Agentic loop") -> None:
        try:
            self._api_json("POST", f"repos/{repo}/labels",
                           {"name": name, "color": color, "description": description})
        except GhError as e:
            if "already_exists" not in (e.output or "") and "already exists" not in (e.output or "").lower():
                raise

    def add_labels(self, repo: str, number: int, labels: list[str]) -> None:
        self._api_json("POST", f"repos/{repo}/issues/{number}/labels", {"labels": labels})

    def remove_label(self, repo: str, number: int, label: str) -> None:
        try:
            _run(["gh", "api", "--method", "DELETE",
                  f"repos/{repo}/issues/{number}/labels/{quote(label, safe='')}"])
        except GhError:
            pass  # label may not be present; removal is best-effort

    # -- milestones -------------------------------------------------------------------
    def list_open_milestones(self, repo: str) -> list[dict]:
        items = self._api_list(f"repos/{repo}/milestones?state=open&per_page=100")
        return [{"number": m["number"], "title": m.get("title", ""),
                 "due_on": m.get("due_on")} for m in items]

    def create_milestone(self, repo: str, title: str, due_on_iso: str) -> dict:
        m = self._api_json("POST", f"repos/{repo}/milestones",
                           {"title": title, "due_on": due_on_iso})
        return {"number": m["number"], "title": m.get("title", title), "due_on": due_on_iso}

    # -- pull requests ------------------------------------------------------------------
    def _pulls_list(self, repo: str, query: str) -> list[dict]:
        """List PRs, tolerating GitHub's 404s on the pulls endpoint.

        Some repositories answer 404 for every pulls REST call (list and
        single) while issues REST and GraphQL PR listing work — observed on
        iolite-Team/iolite. Treating that as "no PRs" keeps a cycle from
        dying before issue picking; any other failure still propagates.
        """
        try:
            return self._api_list(f"repos/{repo}/pulls?{query}")
        except GhError as e:
            out = e.output or ""
            if "404" in out or "Not Found" in out:
                return []
            raise

    def list_open_prs(self, repo: str) -> list[dict]:
        items = self._pulls_list(repo, "state=open&per_page=100")
        return [self._pr_dict(p) for p in items]

    def list_merged_prs(self, repo: str, per_page: int = 50) -> list[dict]:
        items = self._pulls_list(repo, f"state=closed&per_page={per_page}")
        merged = [p for p in items if p.get("merged_at")]
        return [self._pr_dict(p) for p in merged]

    def pull_request(self, repo: str, number: int) -> dict:
        """Fetch one PR in detail.

        The list endpoint does not reliably compute mergeability, so callers
        that need it (conflict detection) fetch the single-PR object, which
        carries ``mergeable``/``mergeable_state`` (``None`` while GitHub is
        still computing them).
        """
        return self._pr_dict(self._api_json("GET", f"repos/{repo}/pulls/{number}"))

    @staticmethod
    def _pr_dict(p: dict) -> dict:
        return {
            "number": p["number"], "title": p.get("title", ""),
            "body": p.get("body") or "",
            "author": (p.get("user") or {}).get("login", ""),
            "head_ref": (p.get("head") or {}).get("ref", ""),
            "base_ref": (p.get("base") or {}).get("ref", ""),
            "head_sha": (p.get("head") or {}).get("sha", ""),
            "base_sha": (p.get("base") or {}).get("sha", ""),
            "mergeable": p.get("mergeable"),
            "mergeable_state": p.get("mergeable_state"),
            "html_url": p.get("html_url", ""),
            "draft": bool(p.get("draft", False)),
            "issue_number": p["number"],  # PRs share the issue numbering; filled by workflow if tracked
        }

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        items = self._api_list(f"repos/{repo}/issues/{number}/comments?per_page=100")
        return [{"id": str(c.get("id")), "author": (c.get("user") or {}).get("login", ""),
                 "body": c.get("body") or "", "created_at": c.get("created_at", "")}
                for c in items]

    def close_issue(self, repo: str, number: int) -> None:
        self.patch_issue(repo, number, {"state": "closed"})

    def mark_pr_ready(self, repo: str, number: int) -> None:
        self._api_json("PATCH", f"repos/{repo}/pulls/{number}", {"draft": False})

    def mark_pr_draft(self, repo: str, number: int) -> None:
        # Keep a PR with red tests / unresolved feedback in draft so it
        # cannot be merged until the readiness gates pass. Symmetric with
        # mark_pr_ready (same PATCH surface the loop already relies on).
        self._api_json("PATCH", f"repos/{repo}/pulls/{number}", {"draft": True})

    def pr_reviews(self, repo: str, number: int) -> list[dict]:
        items = self._api_list(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
        return [{"id": str(r.get("id")), "author": (r.get("user") or {}).get("login", ""),
                 "state": r.get("state", ""), "body": r.get("body") or ""} for r in items]

    def pr_comments(self, repo: str, number: int) -> list[dict]:
        convo = self._api_list(f"repos/{repo}/issues/{number}/comments?per_page=100")
        inline = self._api_list(f"repos/{repo}/pulls/{number}/comments?per_page=100")
        out = []
        for c in convo:
            out.append({"id": f"issue-{c.get('id')}",
                        "author": (c.get("user") or {}).get("login", ""),
                        "body": c.get("body") or ""})
        for c in inline:
            out.append({"id": f"review-{c.get('id')}",
                        "author": (c.get("user") or {}).get("login", ""),
                        "body": c.get("body") or ""})
        return out

    def create_pr(self, repo: str, title: str, body: str, head: str, base: str,
                  draft: bool = False, cwd: Path | None = None,
                  reviewers: list[str] | None = None) -> dict:
        args = ["gh", "pr", "create", "-R", repo, "--base", base, "--head", head,
                "--title", redact_text(title or ""), "--body", redact_text(body or "")]
        if draft:
            args.append("--draft")
        for r in (reviewers or []):
            args += ["--reviewer", r]
        out = _run(args, cwd=cwd).strip()
        url = out.splitlines()[-1].strip() if out else ""
        try:
            number = int(url.rstrip("/").split("/")[-1])
        except (ValueError, IndexError):
            number = 0
        return {"number": number, "url": url}

    def request_reviewers(self, repo: str, number: int, teams: list[str]) -> None:
        slugs = [t.split("/")[-1] for t in teams]
        try:
            self._api_json("POST", f"repos/{repo}/pulls/{number}/requested_reviewers",
                           {"team_reviewers": slugs})
        except GhError:
            pass  # best-effort; CODEOWNERS auto-requests maintainers anyway

    def merge_pr(self, repo: str, number: int, cwd: Path | None = None,
                 admin: bool = False) -> None:
        args = ["gh", "pr", "merge", str(number), "-R", repo, "--squash", "--delete-branch"]
        if admin:
            # Solo mode: use the org/repo admin ruleset bypass explicitly so
            # the merge never waits on a review that the author cannot give.
            args.append("--admin")
        _run(args, cwd=cwd)

    def set_user_status(self, status: str, message: str | None = None,
                        expiration: int | None = None) -> None:
        """Set the authenticated user's GitHub profile status.

        GitHub exposes profile status only via the GraphQL ``changeUserStatus``
        mutation (there is no REST endpoint), which requires the ``user``
        scope on the authenticated token. Uses the existing gh session (no
        new credentials). Raises GhError on failure so callers can report
        the limitation and leave status unchanged.
        """
        args = ["gh", "api", "graphql",
                "-f", "query=mutation($emoji: String, $message: String, $expiresAt: DateTime) { changeUserStatus(input: {emoji: $emoji, message: $message, expiresAt: $expiresAt}) { status { emoji message } } }",
                "-f", f"emoji={status}"]
        if message is not None:
            args += ["-f", f"message={message[:100]}"]
        else:
            args += ["-f", "message="]
        if expiration is not None:
            args += ["-f", "expiresAt=" + datetime.fromtimestamp(
                expiration, tz=timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")]
        else:
            args += ["-F", "expiresAt=null"]
        try:
            _run(args)
        except GhError as e:
            # Surface the API error body so callers (e.g. status publisher)
            # can distinguish missing scopes from other failures.
            detail = getattr(e, "output", "") or str(e)
            raise GhError(f"{e} :: {detail[:300]}") from e
        _run(args)

    def clone_repo(self, name: str, dest: Path) -> None:
        _run(["gh", "repo", "clone", f"{self.org}/{name}", str(dest)],
             cwd=dest.parent)


def sync_repos(home: Path, org: str, client: GitHub, dry_run: bool, log,
               only_repo: str | None = None) -> list[str]:
    """Clone missing org repos into home; fast-forward pull clean ones.

    When ``only_repo`` is set (``--repo``), sync just that repository so a
    single-repo manual run never fetches or pulls unrelated org checkouts.
    Without it, every org repo is synced as before.
    """
    actions: list[str] = []
    names = [only_repo] if only_repo else client.org_repos()
    for name in names:
        path = home / name
        label = f"{org}/{name}"
        if dry_run:
            actions.append(f"sync {label} ({'clone' if not path.exists() else 'pull'}) [dry-run]")
            continue
        if not path.exists():
            log(f"cloning {label} -> {path}")
            client.clone_repo(name, path)
            actions.append(f"cloned {label}")
            continue
        # existing checkout: pull only when clean and a remote exists
        try:
            dirty = _git(["status", "--porcelain"], path).strip()
            _git(["remote", "get-url", "origin"], path)
        except GhError:
            actions.append(f"skip {label} (not a git checkout with origin)")
            continue
        if dirty:
            actions.append(f"skip {label} (dirty worktree)")
            continue
        # Empty repos (no commits anywhere) have an unborn HEAD and no
        # remote refs; syncing them would raise on checkout. Skip them.
        try:
            has_commits = bool(_git(["rev-parse", "--verify", "--quiet", "HEAD"], path).strip())
        except GhError:
            has_commits = False
        if not has_commits:
            actions.append(f"skip {label} (empty repository)")
            continue
        branch = client.repo_default_branch(f"{org}/{name}")
        _git(["fetch", "origin"], path)
        try:
            _git(["checkout", branch], path)
        except GhError:
            _git(["checkout", "-b", branch, f"origin/{branch}"], path)
        try:
            # Fast-forward from the remote branch explicitly: a repo whose
            # local branch has no upstream (or is ahead/diverged) must not
            # fail the whole cycle. Skip just this repo and log.
            _git(["merge", "--ff-only", f"origin/{branch}"], path)
            actions.append(f"updated {label}")
        except GhError:
            log(f"skip {label} (not fast-forwardable to origin/{branch}; left local)")
            actions.append(f"skip {label} (not fast-forwardable)")
            continue
    return actions
