"""Canonical agent responsibility/action/permission registry.

The registry is the source of truth for which agent handles each
responsibility/action and which permissions that agent has or needs.
It lives in `agents.ini` at the repo root and is cross-checked
against the per-activity provider routes in `activities.ini`
(validation helper `validate_registry`).
"""
from __future__ import annotations

import configparser
from dataclasses import dataclass, field
from pathlib import Path

from .config import ACTIVITY_NAMES

# The only permission tokens the registry may use (least privilege:
# nothing beyond what the loop's GitHub access and agent actions need).
KNOWN_PERMISSIONS = frozenset({
    "org:repos",
    "org:issues",
    "org:prs",
    "agent:branch",
    "agent:push:repo",
    "agent:open:pr",
    "agent:push:pr",
    "agent:test",
    "merge:approved",
    "merge:admin",
    "review",
})


class RegistryError(Exception):
    """Raised when the registry file cannot be read or parsed."""


@dataclass
class Registry:
    path: Path
    agents: dict[str, str] = field(default_factory=dict)
    actions: dict[str, list[str]] = field(default_factory=dict)
    permissions: dict[str, list[str]] = field(default_factory=dict)


def _parse_list(value: str) -> list[str]:
    return [tok.strip() for tok in value.split(",") if tok.strip()]


def load_registry(path: Path) -> Registry:
    """Parse `agents.ini` into a Registry. Raises RegistryError."""
    path = Path(path)
    cp = configparser.ConfigParser(
        interpolation=None,
        strict=False,
        inline_comment_prefixes=("#", ";"),
        comment_prefixes=("#", ";"),
    )
    cp.optionxform = str
    try:
        with open(path, encoding="utf-8") as fh:
            cp.read_file(fh)
    except FileNotFoundError:
        raise RegistryError(f"registry file not found: {path}")
    except (configparser.Error, UnicodeDecodeError, OSError) as exc:
        raise RegistryError(f"cannot parse registry {path}: {exc}")
    reg = Registry(path=path)
    if cp.has_section("agents"):
        for name in cp["agents"]:
            reg.agents[name] = cp.get("agents", name)
    if cp.has_section("actions"):
        for name in cp["actions"]:
            reg.actions[name] = _parse_list(cp.get("actions", name))
    if cp.has_section("permissions"):
        for name in cp["permissions"]:
            reg.permissions[name] = _parse_list(cp.get("permissions", name))
    return reg


def validate_registry(registry: Registry, routes: dict | None = None) -> list[str]:
    """Return a list of problems (empty means the registry is valid).

    Cross-checks (when `routes`, the per-activity provider routes from
    activities.ini, is given) that every CLI agent used by an activity
    is assigned to that action.
    """
    problems: list[str] = []
    if not registry.agents:
        problems.append("registry defines no agents")
    for action, agents in registry.actions.items():
        if not agents:
            problems.append(f"action {action} has no agents")
            continue
        for agent in agents:
            if agent not in registry.agents:
                problems.append(f"action {action} assigns unknown agent {agent!r}")
    for agent, perms in registry.permissions.items():
        if agent not in registry.agents:
            problems.append(f"agent {agent!r} has permissions but is not defined")
        for perm in perms:
            if perm not in KNOWN_PERMISSIONS:
                problems.append(f"agent {agent!r} has unknown permission {perm!r}")
    for act in ACTIVITY_NAMES:
        if act not in registry.actions:
            problems.append(f"registry is missing action {act!r}")
    if routes is not None:
        for act in ACTIVITY_NAMES:
            tokens = [tok for tok, _ in routes.get(act, [])]
            clis = {tok.split("-", 1)[0] for tok in tokens
                    if tok.split("-", 1)[0] in ("opencode", "kilo")}
            listed = {a for a in registry.actions.get(act, []) if a in ("opencode", "kilo")}
            for cli in sorted(clis - listed):
                problems.append(f"action {act!r} does not list agent {cli!r}")
    return problems


def load_registry_checked(repo_root, routes: dict | None = None) -> tuple[Registry | None, list[str]]:
    """Load `agents.ini` from `repo_root` and validate it.

    Returns (registry, problems); registry is None when the file
    cannot be read/parsed, in which case problems explains why.
    Cross-checks against `routes` (per-activity provider routes)
    are run when given.
    """
    path = Path(repo_root) / "agents.ini"
    try:
        registry = load_registry(path)
    except RegistryError as exc:
        return None, [str(exc)]
    return registry, validate_registry(registry, routes)
