"""Operator status: collect + render loop status for `aloop info`.

The machine-readable status source is the "status" section that the
State helpers (record_status / cycle_started / finish_cycle) maintain
in runtime/state.json. This module only reads that file — it never
writes state — and never prints secret values: only key names and
present/missing are reported.
"""
from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

from . import __version__
from .providers import _SPECS
from .registry import load_registry_checked

CLI_AGENTS = ("opencode", "kilo")
LAST_CYCLE_KEYS = ("finished_at", "outcome", "exhausted", "actions")


# --- redaction ---------------------------------------------------------------


def redact(text: str, secrets) -> str:
    """Replace every known secret value with *** (best effort)."""
    for secret in secrets:
        if isinstance(secret, str) and secret and secret in text:
            text = text.replace(secret, "***")
    return text


# --- status source reading ---------------------------------------------------


def load_state_status(path: Path) -> tuple[dict | None, str | None]:
    """Read the "status" section of runtime/state.json.

    Returns (status, error). status is None when the file is
    missing, unreadable, or has no status section.
    """
    path = Path(path)
    try:
        if not path.exists():
            return None, "missing"
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return None, f"unreadable ({exc})"
    if not isinstance(data, dict):
        return None, "not a JSON object"
    status = data.get("status")
    if not isinstance(status, dict):
        return None, "no status section"
    return status, None


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except (TypeError, ValueError, OverflowError, OSError):
        return False
    return True


def _loop_info(status: dict | None) -> dict:
    """Normalise the status section into loop fields."""
    info = {
        "running": False,
        "state": None,  # "running" | "idle" | "stale" | None
        "pid": None,
        "phase": None,
        "version": None,
        "started_at": None,
        "updated_at": None,
        "finished_at": None,
        "current_work": None,
        "activity": None,
        "provider": None,
    }
    if not isinstance(status, dict):
        return info
    phase = status.get("phase")
    if isinstance(phase, str) and phase:
        info["phase"] = phase
    pid = status.get("pid")
    if isinstance(pid, int):
        info["pid"] = pid
    version = status.get("version")
    if isinstance(version, str) and version:
        info["version"] = version
    for key in ("started_at", "updated_at", "finished_at"):
        value = status.get(key)
        if isinstance(value, (int, float)):
            info[key] = value
    for key in ("current_work", "activity", "provider"):
        value = status.get(key)
        if isinstance(value, str) and value:
            info[key] = value
    if phase == "running":
        if info["pid"] is not None and _pid_alive(info["pid"]):
            info["running"] = True
            info["state"] = "running"
        else:
            info["state"] = "stale"
    elif phase == "idle":
        info["state"] = "idle"
    return info


def _safe_last_cycle(entry) -> dict | None:
    """Copy only known last_cycle fields (never arbitrary status keys)."""
    if not isinstance(entry, dict):
        return None
    out = {}
    for key in LAST_CYCLE_KEYS:
        if key in entry:
            out[key] = entry[key]
    return out or None


# --- collection ---------------------------------------------------------------


def collect_status(settings) -> dict:
    """Build the status dict for `aloop info`.

    Read-only: nothing is written; missing/unreadable status is
    reported, not invented.
    """
    repo_root = settings.repo_root
    env = settings.env
    status_path = settings.state_path
    status, state_error = load_state_status(status_path)
    registry, registry_problems = load_registry_checked(repo_root, settings.activity_routes)

    loop = _loop_info(status)
    version_note = None
    if status is not None and isinstance(status.get("version"), str) and status["version"]:
        if status["version"] != __version__:
            version_note = (f"status version {status['version']} != "
                             f"installed version {__version__}")

    # Active agent/provider/work from the status section.
    activity = loop["activity"]
    provider = loop["provider"]
    work = loop["current_work"]
    agent = None
    if provider and provider.split("-", 1)[0] in CLI_AGENTS:
        agent = provider.split("-", 1)[0]
    if agent is None and activity and registry is not None:
        listed = {a for a in registry.actions.get(activity, []) if a in CLI_AGENTS}
        if listed:
            agent = sorted(listed)[0]

    # Agent registry (agents.ini) -> per-agent actions/permissions/status.
    agents: dict[str, dict] = {}
    if registry is not None:
        for name in registry.agents:
            actions = sorted({a for a, members in registry.actions.items() if name in members})
            agents[name] = {
                "description": registry.agents[name],
                "actions": actions,
                "permissions": list(registry.permissions.get(name, [])),
                "status": "ok",
            }

    credentials: dict[str, str] = {}
    for spec in _SPECS:
        key = spec[2]
        if key:
            credentials[key] = "present" if key in env and str(env[key]).strip() else "missing"

    cli_agents = {name: ("present" if shutil.which(name) else "missing")
                  for name in CLI_AGENTS}

    return {
        "version": __version__,
        "loop": loop,
        "active": {"agent": agent, "provider": provider, "work": work,
                   "activity": activity},
        "last_cycle": _safe_last_cycle(status.get("last_cycle")) if status else None,
        "agents": agents,
        "credentials": credentials,
        "cli_agents": cli_agents,
        "registry": {"path": str(Path(repo_root) / "agents.ini") if registry is not None else None,
                     "problems": list(registry_problems)},
        "state": {"path": str(status_path), "available": status is not None,
                  "error": state_error},
        "version_note": version_note,
    }


# --- rendering -----------------------------------------------------------------


def _fmt_ts(value) -> str:
    if value is None:
        return "none"
    try:
        return str(int(value))
    except (TypeError, ValueError):
        return str(value)


def _fmt_list(values) -> str:
    if not values:
        return "none"
    return ", ".join(str(v) for v in values)


def render_status(status: dict) -> str:
    lines: list[str] = []
    lines.append(f"Agentic Loop {status.get('version', '?')}")
    loop = status.get("loop", {}) or {}
    state = loop.get("state")
    if state is None:
        lines.append("Loop: unknown (no cycle status)")
    elif state == "running":
        lines.append(f"Loop: running (pid={loop.get('pid')})")
    elif state == "stale":
        lines.append("Loop: stale (recorded as running but the process is gone)")
    else:
        lines.append("Loop: idle")
    lines.append("  phase=%s version=%s started_at=%s updated_at=%s finished_at=%s "
                 "current_work=%s activity=%s provider=%s" % (
                     loop.get("phase") or "none",
                     loop.get("version") or "none",
                     _fmt_ts(loop.get("started_at")),
                     _fmt_ts(loop.get("updated_at")),
                     _fmt_ts(loop.get("finished_at")),
                     loop.get("current_work") or "none",
                     loop.get("activity") or "none",
                     loop.get("provider") or "none"))
    active = status.get("active", {}) or {}
    lines.append("Active: agent=%s provider=%s work=%s activity=%s" % (
        active.get("agent") or "none",
        active.get("provider") or "none",
        active.get("work") or "none",
        active.get("activity") or "none"))
    last_cycle = status.get("last_cycle")
    if last_cycle is None:
        lines.append("Last cycle: none")
    else:
        bits = []
        if last_cycle.get("outcome"):
            bits.append(str(last_cycle["outcome"]))
        if last_cycle.get("finished_at") is not None:
            bits.append(f"finished_at={_fmt_ts(last_cycle['finished_at'])}")
        lines.append(f"Last cycle: {', '.join(bits) or 'unknown'}")
        if last_cycle.get("actions"):
            lines.append(f"  actions: {_fmt_list(last_cycle['actions'])}")
    agents = status.get("agents", {}) or {}
    if agents:
        lines.append("Agents:")
        for name in sorted(agents):
            entry = agents[name]
            lines.append("  %s: status=%s actions=[%s] permissions=[%s]" % (
                name, entry.get("status", "ok"), _fmt_list(entry.get("actions") or []),
                _fmt_list(entry.get("permissions") or [])))
    else:
        lines.append("Agents: none (registry unavailable)")
    credentials = status.get("credentials", {}) or {}
    if credentials:
        lines.append("Credentials:")
        for key in sorted(credentials):
            lines.append(f"  {key}: {credentials[key]}")
    cli_agents = status.get("cli_agents", {}) or {}
    if cli_agents:
        lines.append("CLI agents: " + ", ".join(
            f"{name}={cli_agents[name]}" for name in sorted(cli_agents)))
    registry_info = status.get("registry", {}) or {}
    problems = registry_info.get("problems") or []
    if registry_info.get("path"):
        detail = f"path={registry_info['path']}"
        if problems:
            detail += f" problems=[{'; '.join(str(p) for p in problems)}]"
        lines.append(f"Registry: {detail}")
    else:
        lines.append("Registry: unavailable")
    state_info = status.get("state", {}) or {}
    error = state_info.get("error")
    if state_info.get("available"):
        lines.append(f"State: {state_info.get('path')} ok")
    elif error:
        lines.append(f"State: {state_info.get('path')} {error}")
    else:
        lines.append(f"State: {state_info.get('path')} missing")
    version_note = status.get("version_note")
    if version_note:
        lines.append(f"Version note: {version_note}")
    return "\n".join(lines)
