"""Manual ``--repo`` / ``--issue`` targeting parsing and validation (#9).

The loop defaults to org-wide, priority-based issue selection. Operators
can pin one repository and/or one issue for recovery/focused work. This
module parses every accepted spelling and validates it against the
configured org *before* the cycle performs any mutation:

* repository: ``name`` or ``owner/repo`` (a GitHub repo URL also works);
* issue: ``123``, ``owner/repo#123``, ``repo#123`` or a GitHub issue URL.

Nothing here performs I/O: the caller supplies the visible org repo list
so the whole resolution is unit-testable offline.
"""
from __future__ import annotations

import re
from dataclasses import dataclass
from urllib.parse import urlparse

_ISSUE_NUMBER_RE = re.compile(r"#?(\d+)\s*$")
_SLUG_RE = re.compile(r"^[A-Za-z0-9_.-]+$")


class TargetError(ValueError):
    """A manual target is malformed, ambiguous, missing, or out of org."""


@dataclass(frozen=True)
class RepoRef:
    owner: str | None  # None => owner not spelled out (defaults to LOOP_ORG)
    name: str


@dataclass(frozen=True)
class IssueRef:
    owner: str | None
    repo: str | None
    number: int


@dataclass
class Selection:
    """The resolved scope a cycle should run against."""

    org: str
    names: list[str]                       # canonical bare repo names to scan
    issue_number: int | None = None
    pinned_name: str | None = None         # set when exactly one repo is pinned
    repo_arg: str | None = None
    issue_arg: str | None = None

    @property
    def pinned_repo(self) -> str | None:
        return f"{self.org}/{self.pinned_name}" if self.pinned_name else None

    def scope_text(self) -> str:
        if self.pinned_name:
            return f"{self.org}/{self.pinned_name}"
        return f"all {len(self.names)} repo(s) in {self.org}"

    def describe(self) -> str:
        if self.issue_number is not None:
            if self.pinned_name:
                return f"{self.org}/{self.pinned_name}#{self.issue_number}"
            return f"issue #{self.issue_number} searched across {self.scope_text()}"
        if self.pinned_name:
            return f"repository {self.org}/{self.pinned_name}"
        return f"all {len(self.names)} repo(s) in {self.org} (default priority selection)"


def _nonempty(value) -> bool:
    return value is not None and str(value).strip() != ""


def _strip_git_suffix(name: str) -> str:
    return name[:-4] if name.endswith(".git") else name


def _validate_slug(kind: str, value: str) -> None:
    if not value or not _SLUG_RE.match(value) or value in (".", ".."):
        raise TargetError(
            f"invalid {kind} {value!r}: expected letters, digits, '-', '_' or '.'")


def _split_owner_repo(text: str) -> tuple[str, str]:
    parts = [p for p in text.split("/") if p]
    if len(parts) != 2:
        raise TargetError(f"expected NAME or OWNER/REPO, got {text!r}")
    owner, name = parts
    _validate_slug("owner", owner)
    _validate_slug("repo", name)
    return owner, _strip_git_suffix(name)


def _as_url(text: str):
    candidate = text
    if "://" not in candidate and re.match(r"^[\w.-]+\.[A-Za-z]{2,}(?:/|$)", candidate):
        candidate = "https://" + candidate
    parsed = urlparse(candidate)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None
    parts = [p for p in parsed.path.split("/") if p]
    return parsed.netloc.lower(), parts


def parse_repo_arg(value) -> RepoRef:
    """Parse ``--repo``: bare name, owner/repo, or a GitHub repo URL."""
    text = str(value).strip().rstrip("/")
    if not text:
        raise TargetError("--repo value is empty")
    url = _as_url(text)
    if url is not None and len(url[1]) >= 2:
        _host, parts = url
        owner, name = parts[0], _strip_git_suffix(parts[1])
        _validate_slug("owner", owner)
        _validate_slug("repo", name)
        return RepoRef(owner, name)
    if "/" in text:
        owner, name = _split_owner_repo(text)
        return RepoRef(owner, name)
    _validate_slug("repo", text)
    return RepoRef(None, _strip_git_suffix(text))


def parse_issue_arg(value) -> IssueRef:
    """Parse ``--issue``: number, URL, ``owner/repo#123`` or ``repo#123``."""
    if isinstance(value, int):
        if value <= 0:
            raise TargetError(f"issue number must be positive, got {value}")
        return IssueRef(None, None, value)
    text = str(value).strip()
    if not text:
        raise TargetError("--issue value is empty")

    url = _as_url(text)
    if url is not None:
        _host, parts = url
        if len(parts) >= 4 and parts[2] in ("issues", "issue") and parts[3].isdigit():
            owner, repo = parts[0], _strip_git_suffix(parts[1])
            _validate_slug("owner", owner)
            _validate_slug("repo", repo)
            return IssueRef(owner, repo, int(parts[3]))
        if len(parts) >= 4 and parts[2] in ("pull", "pulls"):
            raise TargetError(
                f"{text!r} is a pull-request URL; PR targeting is out of scope — "
                "let the PR feedback flow handle it")
        # Not a recognizable issue URL (e.g. an owner/repo#n ref whose owner
        # looks like a host) — fall through to the '#'/number parsers.

    if "#" in text:
        before, _, num = text.rpartition("#")
        if not num.isdigit() or int(num) <= 0:
            raise TargetError(f"invalid issue reference {text!r}: '#<number>' must end with digits")
        number = int(num)
        if "/" in before:
            owner, repo = _split_owner_repo(before)
            return IssueRef(owner, repo, number)
        repo = before.strip()
        if repo:
            _validate_slug("repo", repo)
        return IssueRef(None, repo or None, number)

    m = _ISSUE_NUMBER_RE.fullmatch(text)
    if m and m.group(1).isdigit():
        number = int(m.group(1))
        if number <= 0:
            raise TargetError(f"issue number must be positive, got {number}")
        return IssueRef(None, None, number)

    raise TargetError(
        f"could not parse --issue {text!r}: expected a number (42), an issue URL "
        "(https://github.com/OWNER/REPO/issues/42), or OWNER/REPO#42")


def _canonical_repo(name: str, org_repos: list[str]) -> str | None:
    for known in org_repos:
        if known.lower() == name.lower():
            return known
    return None


def build_selection(repo_arg, issue_arg, org: str, org_repos: list[str]) -> Selection:
    """Validate raw selectors against the org and produce a Selection.

    Raises :class:`TargetError` for cross-org, unknown, conflicting, or
    malformed targets. ``org_repos`` is the live list of repo names in
    ``org`` (the caller fetches it read-only).
    """
    org = (org or "").strip()
    repos = [r for r in (org_repos or []) if r]

    repo_ref = parse_repo_arg(repo_arg) if _nonempty(repo_arg) else None
    issue_ref = parse_issue_arg(issue_arg) if _nonempty(issue_arg) else None

    for flag, owner in (("--repo", repo_ref.owner if repo_ref else None),
                        ("--issue", issue_ref.owner if issue_ref else None)):
        if owner and org and owner.lower() != org.lower():
            raise TargetError(
                f"{flag} target {owner!r} is outside LOOP_ORG={org!r}; "
                "refusing to touch another organization")

    repo_name = repo_ref.name if repo_ref else None
    issue_repo = issue_ref.repo if issue_ref and issue_ref.repo else None
    if repo_name and issue_repo and repo_name.lower() != issue_repo.lower():
        raise TargetError(
            f"conflicting repository targets: --repo names {repo_name!r} but "
            f"--issue {issue_arg!r} belongs to {issue_repo!r}; pass only one "
            "repository or make them agree")

    pinned_input = repo_name or issue_repo
    pinned: str | None = None
    if pinned_input:
        pinned = _canonical_repo(pinned_input, repos)
        if pinned is None:
            known = ", ".join(repos) if repos else "(no repositories visible)"
            raise TargetError(
                f"repository {pinned_input!r} is not in organization {org!r}; "
                f"known repos: {known}")
        names = [pinned]
    else:
        names = list(repos)

    return Selection(
        org=org, names=names,
        issue_number=issue_ref.number if issue_ref else None,
        pinned_name=pinned,
        repo_arg=str(repo_arg) if _nonempty(repo_arg) else None,
        issue_arg=str(issue_arg) if _nonempty(issue_arg) else None)
