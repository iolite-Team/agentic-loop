"""Daemon update tick (issue #78.3 / #85).

Runs the update check on the configured interval, applies only at a safe
point (no active cycle), restarts through the supervisor, health-checks, and
rolls back on failure. Deferred when a cycle is running (resumes next tick).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

import json

from .update import (
    UpdateError, UpdateSettings, apply_update, fetch_update_info,
    load_update_settings, save_update_settings, resolve_update_target,
    updater_selfcheck, create_nightly_release,
)


def is_cycle_active(state_path: Path) -> bool:
    """Cheap heuristic: a cycle is active when the state records a running
    loop with a recent heartbeat. Overrides can inject a precise check."""
    try:
        import json
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return False
    loop = data.get("loop") or {}
    if loop.get("state") not in ("running", "cycling"):
        return False
    updated = loop.get("updated_at") or loop.get("last_heartbeat")
    try:
        return (time.time() - float(updated)) < 120
    except (TypeError, ValueError):
        return False


def _maybe_nightly(settings, repo: str, state_path: Path, log) -> None:
    """Optionally cut an automated nightly prerelease from development (configurable)."""
    marker = state_path.parent / "update_last_nightly.json"
    now = time.time()
    try:
        last = float(json.loads(marker.read_text()).get("last_nightly", 0))
    except Exception:
        last = 0.0
    if now - last < settings.nightly_interval_seconds:
        return
    try:
        tag = create_nightly_release(repo)
        marker.write_text(json.dumps({"last_nightly": now, "tag": tag}))
        log(f"created nightly release {tag} for {repo}")
    except Exception as e:  # noqa: BLE001
        log(f"nightly release failed: {e}")


def run_update_tick(
    *,
    settings: UpdateSettings,
    state_path: Path,
    installed_version: str | None,
    client,
    repo_slug: str,
    repo_path: Path,
    apply: Callable[..., None],
    health: Callable[[], bool],
    restart: Callable[[], None],
    journal=None,
    log=print,
) -> str:
    """One tick. Returns one of: 'ok', 'up-to-date', 'deferred', 'disabled',
    'updated', 'rolled-back', 'error'.

    Safe-point rule: if a cycle is active, skip this tick (defer) rather than
    risk interrupting work; the next tick retries.
    """
    if not settings.enabled:
        return "disabled"
    if settings.defer_until is not None and time.time() < settings.defer_until:
        return "deferred"
    if is_cycle_active(state_path):
        log("update tick deferred: cycle active")
        return "deferred"

    # Issue #87: recover any interrupted update from a previous run.
    if journal is not None and journal.pending() is not None:
        outcome = journal.recover(health=health, restore=restore, log=log)
        if outcome in ("recovered", "restore-failed"):
            return outcome

    ok, detail = updater_selfcheck(client, settings, repo_slug, installed_version,
                                  fix_commit=settings.fix_commit, repo_path=repo_path)
    log(f"update selfcheck: {'ok' if ok else 'FAIL'} — {detail}")
    if not ok:
        return "error"
    try:
        info = resolve_update_target(client, settings, repo_slug, installed_version,
                                    fix_commit=settings.fix_commit, repo_path=repo_path)
    except Exception as e:  # noqa: BLE001
        log(f"resolve_update_target failed ({e}); falling back to single-channel fetch")
        info = fetch_update_info(client, settings, repo_slug, installed_version)
    if info is None:
        if settings.nightly_release_enabled:
            _maybe_nightly(settings, repo_slug, state_path, log)
        return "up-to-date"

    backup = state_path.parent / "update_backup"
    try:
        apply(update=info, repo=repo_path, backup=backup,
              health_fn=health, restart_fn=restart)
        # Ensure the supervisor restart happens even if the apply hook only
        # swapped files; deployment-specific apply hooks may already restart.
        try:
            restart()
        except Exception:
            pass
        return "updated"
    except UpdateError as e:
        log(f"update failed/rolled back: {e}")
        return "rolled-back"
    except Exception as e:  # noqa: BLE001
        log(f"update tick error: {e}")
        return "error"
