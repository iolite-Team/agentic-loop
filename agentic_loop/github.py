"""GitHub access via the `gh` CLI (no REST tokens / deps to manage).

Every method shells out to `gh`; the workflow depends only on this
surface, which makes it fakeable in tests.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from urllib.parse import parse_qsl, quote, urlencode, urlsplit, urlunsplit

# GitHub list endpoints return at most 100 items per page. The page walk
# below is bounded so an unexpected/looping response can never run forever
# (100 pages * 100 items = 10,000 records per listing).
MAX_LIST_PAGES = 100


def _with_page(path: str, page: int) -> str:
    """Return ``path`` with its ``page`` query parameter set to ``page``.

    Existing query parameters (``state``, ``per_page``, ...) are preserved;
    any prior ``page`` value is replaced so pages never duplicate.
    """
    parts = urlsplit(path)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k != "page"]
    query.append(("page", str(page)))
    return urlunsplit((parts.scheme, parts.netloc, parts.path,
                       urlencode(query), parts.fragment))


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


class GitHub:
    def __init__(self, org: str):
        self.org = org

    # -- identity / discovery ---------------------------------------------------
    def current_user(self) -> str:
        return _run(["gh", "api", "user", "--jq", ".login"]).strip()

    def org_repos(self) -> list[str]:
        repos = self._api_list_all(f"orgs/{self.org}/repos?per_page=100")
        names: list[str] = []
        seen: set[str] = set()
        for repo in repos:
            name = (repo or {}).get("name")
            if not name or name in seen:
                continue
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
        out = _run(["gh", "api", path])
        data = json.loads(out) if out.strip() else []
        return data if isinstance(data, list) else []

    def _api_list_all(self, path: str) -> list[dict]:
        """Fetch every page of a GitHub list endpoint.

        Walks ``?page=N`` starting at 1 until a page comes back empty or
        shorter than the requested ``per_page`` (the partial last page).
        The walk is capped at ``MAX_LIST_PAGES`` as a safety bound. Pages
        are disjoint by number, so items are concatenated in order.
        """
        query = dict(parse_qsl(urlsplit(path).query))
        try:
            per_page = int(query.get("per_page", "100"))
        except (TypeError, ValueError):
            per_page = 100
        items: list[dict] = []
        for page in range(1, MAX_LIST_PAGES + 1):
            batch = self._api_list(_with_page(path, page))
            if not batch:
                break
            items.extend(batch)
            if len(batch) < per_page:
                break
        return items

    # -- issues ---------------------------------------------------------------------
    def list_open_issues(self, repo: str) -> list[dict]:
        items = self._api_list_all(f"repos/{repo}/issues?state=open&per_page=100")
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
        data = self._api_json("POST", f"repos/{repo}/issues", {"title": title, "body": body})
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
        self._api_json("POST", f"repos/{repo}/issues/{number}/comments", {"body": body})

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
        items = self._api_list_all(f"repos/{repo}/milestones?state=open&per_page=100")
        return [{"number": m["number"], "title": m.get("title", ""),
                 "due_on": m.get("due_on")} for m in items]

    def create_milestone(self, repo: str, title: str, due_on_iso: str) -> dict:
        m = self._api_json("POST", f"repos/{repo}/milestones",
                           {"title": title, "due_on": due_on_iso})
        return {"number": m["number"], "title": m.get("title", title), "due_on": due_on_iso}

    # -- pull requests ------------------------------------------------------------------
    def list_open_prs(self, repo: str) -> list[dict]:
        items = self._api_list_all(f"repos/{repo}/pulls?state=open&per_page=100")
        return [self._pr_dict(p) for p in items]

    def list_merged_prs(self, repo: str, per_page: int = 50) -> list[dict]:
        items = self._api_list_all(f"repos/{repo}/pulls?state=closed&per_page={per_page}")
        merged = [p for p in items if p.get("merged_at")]
        return [self._pr_dict(p) for p in merged]

    @staticmethod
    def _pr_dict(p: dict) -> dict:
        return {
            "number": p["number"], "title": p.get("title", ""),
            "body": p.get("body") or "",
            "author": (p.get("user") or {}).get("login", ""),
            "head_ref": (p.get("head") or {}).get("ref", ""),
            "base_ref": (p.get("base") or {}).get("ref", ""),
            "html_url": p.get("html_url", ""),
            "draft": bool(p.get("draft", False)),
            "issue_number": p["number"],  # PRs share the issue numbering; filled by workflow if tracked
        }

    def issue_comments(self, repo: str, number: int) -> list[dict]:
        items = self._api_list_all(f"repos/{repo}/issues/{number}/comments?per_page=100")
        return [{"id": str(c.get("id")), "author": (c.get("user") or {}).get("login", ""),
                 "body": c.get("body") or "", "created_at": c.get("created_at", "")}
                for c in items]

    def close_issue(self, repo: str, number: int) -> None:
        self.patch_issue(repo, number, {"state": "closed"})

    def mark_pr_ready(self, repo: str, number: int) -> None:
        self._api_json("PATCH", f"repos/{repo}/pulls/{number}", {"draft": False})

    def pr_reviews(self, repo: str, number: int) -> list[dict]:
        items = self._api_list_all(f"repos/{repo}/pulls/{number}/reviews?per_page=100")
        return [{"id": str(r.get("id")), "author": (r.get("user") or {}).get("login", ""),
                 "state": r.get("state", ""), "body": r.get("body") or ""} for r in items]

    def pr_comments(self, repo: str, number: int) -> list[dict]:
        convo = self._api_list_all(f"repos/{repo}/issues/{number}/comments?per_page=100")
        inline = self._api_list_all(f"repos/{repo}/pulls/{number}/comments?per_page=100")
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
                "--title", title, "--body", body]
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
        branch = client.repo_default_branch(f"{org}/{name}")
        _git(["fetch", "origin"], path)
        try:
            _git(["checkout", branch], path)
        except GhError:
            _git(["checkout", "-b", branch, f"origin/{branch}"], path)
        _git(["pull", "--ff-only"], path)
        actions.append(f"updated {label}")
    return actions
