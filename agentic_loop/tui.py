"""TUI contract: redacted status + validated control files (issue #38).

The standalone TUI (``agentic-loop-tui``, a separate repository) is a
consumer only: it reads the JSON files this module writes and never
imports loop internals.  The loop owns all validation — an invalid
control value is never applied.

Contract files (under the loop repo's ``runtime/``):

* ``tui_status.json`` — redacted machine-readable status snapshot
* ``tui_control.json`` — validated control: work mode, repo/issue
  target, goal and work specification

Status must expose: cycle mode and start/end time, org/repo/issue/PR
context, selected provider + provider health/cooldown state, test
result, mutation state, exhausted/blocked/idle state, and redacted
recent actions.  Control must support: goal, work specification,
work mode, repository/issue target, and explicit read-only flags.
No secret value is ever written to these files.
"""
from __future__ import annotations

import json
import re
import shutil
import time
from pathlib import Path

from . import __version__
from . import status as status_mod
from .providers import _SPECS
from .secrets import redact_text, secret_env_values
from .targeting import TargetError, parse_issue_arg, parse_repo_arg

# Work modes: "auto" = the loop's default priority selection;
# "targeted" = the control's repo/issue target is used for the next cycle.
WORK_MODES = ("auto", "targeted")

CONTROL_KEYS = ("work_mode", "repo", "issue", "goal", "work_spec", "read_only",
                "update")
READ_ONLY_FLAGS = ("edit_goal", "edit_work_spec", "change_target")

GOAL_MAX = 4000
WORK_SPEC_MAX = 8000

_WORK_RE = re.compile(r"^(\S+)/([^/#]+)#(\d+)$")


class TuiControlError(ValueError):
    """A control payload is malformed, ambiguous, or unsafe."""


# --- control ----------------------------------------------------------------


def default_control() -> dict:
    return {
        "work_mode": "auto",
        "repo": None,
        "issue": None,
        "goal": "",
        "work_spec": "",
        "read_only": {"edit_goal": True, "edit_work_spec": True, "change_target": True},
        "update": {},
    }


def _check_text(value, name: str, max_len: int) -> str:
    if not isinstance(value, str):
        raise TuiControlError(f"{name} must be a string")
    text = value.strip()
    if len(text) > max_len:
        raise TuiControlError(f"{name} is {len(text)} chars (max {max_len})")
    return text


def _contains_secret(text: str, env: dict | None) -> bool:
    return any(bool(s) and s in text for s in secret_env_values(env))


def _parse_repo(value: str, org_repos: list[str]) -> str:
    try:
        ref = parse_repo_arg(value)
    except TargetError as exc:
        raise TuiControlError(str(exc)) from None
    if org_repos is not None and ref.name not in org_repos:
        raise TuiControlError(f"repository {ref.name!r} is not in organization")
    return ref.name


def _parse_issue(value, org_repos: list[str]):
    try:
        ref = parse_issue_arg(value)
    except TargetError as exc:
        raise TuiControlError(str(exc)) from None
    if org_repos is not None and ref.repo is not None and ref.repo not in org_repos:
        raise TuiControlError(
            f"repository {ref.repo!r} (of the issue target) is not in organization")
    if ref.number is None or ref.number <= 0:
        raise TuiControlError(f"issue number must be positive (got {value!r})")
    return ref


def parse_control(payload, org_repos=None, env=None) -> dict:
    """Validate a control payload. Returns a normalized control dict.

    Raises TuiControlError for unknown/missing keys, bad values,
    cross-org or unknown targets, oversize text, or secret values in
    goal/work_spec. Nothing is applied unless this returns.
    """
    if not isinstance(payload, dict):
        raise TuiControlError("control payload must be a JSON object")
    # "update" is optional (defaults to empty); all other keys are required.
    optional = {"update"}
    unknown = sorted(set(payload) - set(CONTROL_KEYS))
    if unknown:
        raise TuiControlError(f"unknown control keys: {', '.join(unknown)}")
    missing = sorted(set(CONTROL_KEYS) - optional - set(payload))
    if missing:
        raise TuiControlError(f"missing control keys: {', '.join(missing)}")

    work_mode = payload["work_mode"]
    if work_mode not in WORK_MODES:
        raise TuiControlError(f"work_mode must be one of {list(WORK_MODES)} (got {work_mode!r})")

    repo, issue = payload["repo"], payload["issue"]
    if repo is not None and not isinstance(repo, str):
        raise TuiControlError("repo must be a string or null")
    if issue is not None and not isinstance(issue, (str, int)):
        raise TuiControlError("issue must be a number, a string, or null")
    control = default_control()
    control["work_mode"] = work_mode
    if repo is not None:
        control["repo"] = _parse_repo(repo, org_repos)
    if issue is not None:
        ref = _parse_issue(issue, org_repos)
        control["issue"] = ref.number
        if control["repo"] is None and ref.repo is not None:
            control["repo"] = ref.repo
    for key, max_len in (("goal", GOAL_MAX), ("work_spec", WORK_SPEC_MAX)):
        value = payload[key]
        if not isinstance(value, str):
            raise TuiControlError(f"{key} must be a string")
        control[key] = _check_text(value, key, max_len)
        if env is not None and _contains_secret(control[key], env):
            raise TuiControlError(f"{key} contains a secret value; refusing to store it")
    ro = payload["read_only"]
    if not isinstance(ro, dict):
        raise TuiControlError("read_only must be an object")
    unknown_ro = sorted(set(ro) - set(READ_ONLY_FLAGS))
    if unknown_ro:
        raise TuiControlError(f"unknown read_only flags: {', '.join(unknown_ro)}")
    for flag in READ_ONLY_FLAGS:
        if flag not in ro:
            raise TuiControlError(f"read_only is missing flag {flag!r}")
        if not isinstance(ro[flag], bool):
            raise TuiControlError(f"read_only.{flag} must be a boolean")
    control["read_only"] = dict(ro)
    # Issue #88: optional update settings block (channel/interval/enable/disable/pin).
    upd = payload.get("update")
    if upd is None:
        control["update"] = {}
    else:
        if not isinstance(upd, dict):
            raise TuiControlError("update must be an object or null")
        control["update"] = _parse_update_control(upd, env)
    return control


def _parse_update_control(upd: dict, env: dict | None) -> dict:
    """Validate and normalize an update-settings block.

    Keys: channel (stable|nightly|dev), interval (e.g. 30m/6h/seconds),
    enabled (bool), pin (version string). Unknown keys are rejected. Values
    are validated via update.normalize_interval / UpdateSettings.
    """
    from .update import UpdateSettings, normalize_interval

    unknown = sorted(set(upd) - {"channel", "interval", "enabled", "pin",
                                "check_interval_seconds"})
    if unknown:
        raise TuiControlError(f"unknown update keys: {', '.join(unknown)}")
    out: dict = {}
    if "channel" in upd:
        ch = upd["channel"]
        if not isinstance(ch, str) or ch.lower() not in ("stable", "nightly", "dev"):
            raise TuiControlError(
                f"update.channel must be stable|nightly|dev (got {ch!r})")
        out["channel"] = ch.lower()
    if "interval" in upd:
        try:
            out["check_interval_seconds"] = normalize_interval(upd["interval"])
            out["interval"] = upd["interval"]  # keep the operator-facing string
        except ValueError as e:
            raise TuiControlError(f"update.interval: {e}") from None
    if "enabled" in upd:
        if not isinstance(upd["enabled"], bool):
            raise TuiControlError("update.enabled must be a boolean")
        out["enabled"] = upd["enabled"]
    if "pin" in upd:
        pin = upd["pin"]
        if pin is not None and not isinstance(pin, str):
            raise TuiControlError("update.pin must be a string or null")
        out["pinned_version"] = pin or None
    return out


def load_control(path) -> dict:
    """Load and validate the control file. Raises TuiControlError if the
    file is invalid; returns the default control when the file is missing."""
    path = Path(path)
    if not path.exists():
        return default_control()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        raise TuiControlError(f"control file is unreadable ({exc})") from None
    return parse_control(payload)


def load_control_safe(path) -> tuple[dict | None, str | None]:
    """Like load_control but returns (control, error) instead of raising."""
    try:
        return load_control(path), None
    except TuiControlError as exc:
        return None, str(exc)


def save_control(path, control: dict) -> None:
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(control, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(path)


def apply_control(payload, org_repos=None, env=None) -> dict:
    """Validate a control payload and return the normalized control.
    The caller persists it (save_control) only after this succeeds."""
    return parse_control(payload, org_repos=org_repos, env=env)


# --- status -----------------------------------------------------------------


def _read_state_data(settings) -> dict:
    path = Path(settings.state_path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _org_repo_names(settings) -> list[str]:
    home = Path(settings.home)
    if not home.is_dir():
        return []
    return sorted(d.name for d in home.iterdir() if d.is_dir() and (d / ".git").exists())


def _context_from_work(work) -> dict:
    out = {"repo": None, "issue": None}
    if isinstance(work, str) and work:
        m = _WORK_RE.match(work.strip())
        if m:
            out["repo"] = m.group(2)
            out["issue"] = int(m.group(3))
    return out


def _provider_health(settings) -> dict:
    env = settings.env
    health: dict[str, dict] = {}
    for name, cli, key_source, _inject, _model_key, _default_model, _custom in _SPECS:
        cli_ok = shutil.which(cli) is not None
        if key_source:
            key_ok = bool(env.get(key_source, "").strip())
        else:
            key_ok = True
        if not key_source:
            key_state = "n/a"
        else:
            key_state = "present" if key_ok else "missing"
        health[name] = {
            "cli": "present" if cli_ok else "missing",
            "key": key_state,
            "available": bool(cli_ok and key_ok),
        }
    return health


def _provider_cooldowns(data: dict, known_secrets=()) -> dict:
    out: dict[str, dict] = {}
    providers = data.get("providers", {})
    if not isinstance(providers, dict):
        return out
    now = time.time()
    for name, rec in providers.items():
        if not isinstance(rec, dict):
            continue
        try:
            until = float(rec.get("exhausted_until", 0) or 0)
        except (TypeError, ValueError):
            until = 0.0
        # Provider exhaustion output is raw agent/provider text: never write
        # secret-bearing values into the TUI status file.
        reason = redact_text(rec.get("last_reason") or "", known_secrets) or None
        out[name] = {
            "state": "cooling_down" if until > now else "available",
            "until": until if until > now else None,
            "reason": reason,
        }
    return out


def collect_status(settings, cycle_mode: str | None = None) -> dict:
    """Build the redacted TUI status dict from the loop state."""
    status, _err = status_mod.load_state_status(settings.state_path)
    data = _read_state_data(settings)
    if status is not None:
        loop = status_mod._loop_info(status)
    else:
        loop = {
            "running": False, "state": None, "pid": None, "phase": None,
            "version": None, "started_at": None, "updated_at": None,
            "finished_at": None, "current_work": None, "activity": None,
            "provider": None,
        }
    last_cycle = status_mod._safe_last_cycle(status.get("last_cycle")) if status else None

    started = loop["started_at"]
    ended = loop["finished_at"]
    if ended is None and last_cycle is not None:
        ended = last_cycle.get("finished_at")
    cycle = {
        "mode": cycle_mode,
        "started_at": started,
        "ended_at": ended,
        "elapsed_seconds": None,
    }
    if started is not None and ended is not None:
        try:
            cycle["elapsed_seconds"] = round(float(ended) - float(started), 3)
        except (TypeError, ValueError):
            pass

    ctx = _context_from_work(loop["current_work"])
    known_secrets = secret_env_values(settings.env)
    actions: list[str] = []
    if last_cycle:
        for a in last_cycle.get("actions") or []:
            actions.append(redact_text(str(a), known_secrets))

    exhausted = bool(last_cycle and last_cycle.get("exhausted"))
    outcome = (last_cycle or {}).get("outcome") or None
    blocked = outcome is not None and "blocked" in str(outcome).lower()
    loop_state = loop["state"]
    idle = loop_state == "idle"

    test = {"result": None, "command": None}
    if last_cycle:
        if "test_result" in last_cycle:
            test["result"] = last_cycle["test_result"]
        if "test_command" in last_cycle:
            test["command"] = last_cycle["test_command"]

    agents = None
    alloc_path = getattr(settings, "worktree_allocations", None) or (
        Path(settings.repo_root) / "runtime" / "worktree_allocations.json")
    if getattr(settings, "worktree_allocation", True) and alloc_path.exists():
        try:
            from .worktree_alloc import AllocationRegistry
            agents = [a.to_dict() for a in
                      AllocationRegistry.load(alloc_path).allocations.values()
                      if a.state == "active"]
        except Exception:
            agents = None

    updates = None
    upath = getattr(settings, "update_state_path", None) or (
        Path(settings.repo_root) / "runtime" / "update_state.json")
    try:
        from .update import UpdateSettings
        updates = UpdateSettings.from_dict(
            json.loads(upath.read_text(encoding="utf-8"))
            if upath.exists() else None).to_dict()
    except Exception:
        updates = None

    return {
        "version": __version__,
        "agents": agents,
        "updates": updates,
        "loop": {
            "state": loop_state,
            "phase": loop["phase"],
            "pid": loop["pid"],
            "started_at": started,
            "updated_at": loop["updated_at"],
            "finished_at": ended,
            "current_work": loop["current_work"],
            "activity": loop["activity"],
            "provider": loop["provider"],
        },
        "cycle": cycle,
        "context": {"org": settings.org, "repos": _org_repo_names(settings), **ctx},
        "provider": {
            "selected": loop["provider"],
            "health": _provider_health(settings),
            "cooldown": _provider_cooldowns(data, known_secrets=known_secrets),
        },
        "test": test,
        "mutation": {"state": "running" if loop["phase"] == "running" else "idle"},
        "state": {"exhausted": exhausted, "blocked": blocked, "idle": idle},
        "actions": actions,
        "last_cycle": last_cycle,
    }


# --- snapshot files ---------------------------------------------------------


def tui_paths(settings) -> tuple[Path, Path]:
    root = Path(settings.repo_root) / "runtime"
    return root / "tui_status.json", root / "tui_control.json"


def write_snapshot(settings, cycle_mode: str | None = None) -> tuple[dict, dict]:
    """Write the redacted status + control snapshot files."""
    status_path, control_path = tui_paths(settings)
    status = collect_status(settings, cycle_mode=cycle_mode)
    control = load_control(control_path)
    status_path.parent.mkdir(parents=True, exist_ok=True)
    tmp = status_path.with_suffix(".json.tmp")
    tmp.write_text(json.dumps(status, indent=2, sort_keys=True), encoding="utf-8")
    tmp.replace(status_path)
    save_control(control_path, control)
    return status, control


def resolve_pending_target(settings) -> tuple[str | None, int | None]:
    """Resolve the control's target into a (repo, issue) pair, using the
    existing targeting rules. Returns (None, None) for default mode."""
    control, err = load_control_safe(tui_paths(settings)[1])
    if err is not None or control is None:
        return None, None
    if control["work_mode"] != "targeted":
        return None, None
    if control["repo"] is None and control["issue"] is None:
        return None, None
    return control["repo"], control["issue"]
