"""Client-side control contract for the TUI.

Mirrors the loop's control rules (work mode, repo/issue target, goal,
work specification, read-only flags) so an invalid edit is rejected
before anything is written. Independent of loop code on purpose: the
TUI repo must not depend on the loop repo.
"""
from __future__ import annotations

WORK_MODES = ("auto", "targeted")
CONTROL_KEYS = ("work_mode", "repo", "issue", "goal", "work_spec", "read_only")
READ_ONLY_FLAGS = ("edit_goal", "edit_work_spec", "change_target")
GOAL_MAX = 4000
WORK_SPEC_MAX = 8000


class ControlError(ValueError):
    """A control edit is invalid; nothing is applied."""


def redact(text: str, secrets) -> str:
    for secret in secrets:
        if isinstance(secret, str) and secret and secret in text:
            text = text.replace(secret, "***")
    return text


def contains_secret(text: str, secrets) -> bool:
    return any(isinstance(s, str) and bool(s) and s in text for s in secrets)


def default_control() -> dict:
    return {
        "work_mode": "auto",
        "repo": None,
        "issue": None,
        "goal": "",
        "work_spec": "",
        "read_only": {"edit_goal": True, "edit_work_spec": True, "change_target": True},
    }


def validate_control(payload, org_repos=None) -> dict:
    """Validate a control payload (same rules as the loop's). Returns the
    normalized control. Raises ControlError on any problem."""
    if not isinstance(payload, dict):
        raise ControlError("control payload must be a JSON object")
    unknown = sorted(set(payload) - set(CONTROL_KEYS))
    if unknown:
        raise ControlError(f"unknown control keys: {', '.join(unknown)}")
    missing = sorted(set(CONTROL_KEYS) - set(payload))
    if missing:
        raise ControlError(f"missing control keys: {', '.join(missing)}")
    if payload["work_mode"] not in WORK_MODES:
        raise ControlError(f"work_mode must be one of {list(WORK_MODES)}")
    control = default_control()
    control["work_mode"] = payload["work_mode"]
    repo, issue = payload["repo"], payload["issue"]
    if repo is not None:
        if not isinstance(repo, str):
            raise ControlError("repo must be a string or null")
        if org_repos is not None and repo not in org_repos:
            raise ControlError(f"repository {repo!r} is not in the organization")
    if issue is not None:
        if not isinstance(issue, int) or isinstance(issue, bool) or issue <= 0:
            raise ControlError(f"issue must be a positive integer (got {issue!r})")
    control["repo"] = repo
    control["issue"] = issue
    for key, max_len in (("goal", GOAL_MAX), ("work_spec", WORK_SPEC_MAX)):
        value = payload[key]
        if not isinstance(value, str):
            raise ControlError(f"{key} must be a string")
        if len(value.strip()) > max_len:
            raise ControlError(f"{key} is too long (max {max_len})")
        control[key] = value.strip()
    ro = payload["read_only"]
    if not isinstance(ro, dict):
        raise ControlError("read_only must be an object")
    for flag in READ_ONLY_FLAGS:
        if flag not in ro:
            raise ControlError(f"read_only is missing flag {flag!r}")
        if not isinstance(ro[flag], bool):
            raise ControlError(f"read_only.{flag} must be a boolean")
    control["read_only"] = dict(ro)
    return control


def save_control(path, control: dict) -> None:
    import json
    from pathlib import Path
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(control, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)
