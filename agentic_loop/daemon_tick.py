"""Daemon update tick (issue #78.3 / #85).

Runs the update check on the configured interval, applies only at a safe
point (no active cycle), restarts through the supervisor, health-checks, and
rolls back on failure. Deferred when a cycle is running (resumes next tick).
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import Callable, Optional

from .update import (
    UpdateError, UpdateSettings, apply_update, fetch_update_info,
    load_update_settings, save_update_settings,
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

    info = fetch_update_info(client, settings, repo_slug, installed_version)
    if info is None:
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
