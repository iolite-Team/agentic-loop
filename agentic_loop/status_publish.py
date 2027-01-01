"""Deterministic GitHub profile-status publishing for agent bots (issue #71).

Builds a short status from authoritative loop data (current/next work,
last cycle outcome) with no LLM/provider calls. Publishing reuses the
existing authenticated `gh` session; if it cannot set a status, the
limitation is reported and status is left unchanged. Publishing failures
never interrupt work.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Callable, Optional

MAX_MESSAGE = 100          # GitHub profile status message limit
MAX_STATUS_LEN = 40         # keep the emoji/status token short


@dataclass
class StatusInput:
    # Derived by the caller from State (no secrets/private details).
    phase: str = "idle"                  # running | idle | stopped
    current_work: str = ""               # e.g. "iolite-Team/repo#42"
    activity: str = ""                   # coding | repair | pr_feedback | ...
    queued: list[str] = field(default_factory=list)  # next up to N refs
    last_outcome: str | None = None      # "ok" | "exhausted" | "error" | None
    version: str = ""


@dataclass
class PublishedStatus:
    ok: bool
    status: str = ""
    message: str = ""
    error: str | None = None
    skipped_reason: str | None = None


def build_status_text(inp: StatusInput) -> tuple[str, str]:
    """Deterministically derive (status_emoji, message) from state.

    No LLM, no provider calls, no secrets. Message is length-limited.
    """
    if inp.phase == "stopped":
        return "⏸", "agentic loop stopped"
    if inp.phase == "running":
        if inp.current_work:
            # Show the live issue plus the fleet's upcoming queue (across repos),
            # e.g. "🤖 coding iolite-Team/iolite#42 · next: agentic-loop#12, iolite#5".
            refs = [inp.current_work] + list(inp.queued[:3])
            msg = " 🤖 " + inp.activity + " " + " · ".join(refs)
        elif inp.last_outcome:
            emoji = "✅" if inp.last_outcome == "ok" else "❌"
            msg = f"{emoji} last: {inp.last_outcome}"
        else:
            msg = "🤖 starting"
        # Truncate to GitHub limit while keeping the leading emoji/context.
        if len(msg) > MAX_MESSAGE:
            msg = msg[:MAX_MESSAGE - 1] + "…"
        # Status token reflects the last completed outcome when idle-ish,
        # otherwise the working emoji.
        if inp.last_outcome is not None and not inp.current_work:
            emoji = "✅" if inp.last_outcome == "ok" else "❌"
        else:
            emoji = "🎯"
        return (emoji, msg)
    # idle
    if inp.last_outcome:
        emoji = "✅" if inp.last_outcome == "ok" else "❌"
        msg = f"{emoji} last: {inp.last_outcome}"
        if inp.queued:
            msg += " · next: " + ", ".join(inp.queued[:3])
    else:
        msg = "⏸ idle"
    if len(msg) > MAX_MESSAGE:
        msg = msg[:MAX_MESSAGE - 1] + "…"
    return "✅" if (inp.last_outcome in (None, "ok")) else "❌", msg


def redact_secrets(text: str, secrets: list[str]) -> str:
    """Replace any known secret substrings with a placeholder."""
    out = text
    for s in secrets:
        if s:
            out = out.replace(s, "***")
    return out


def _truncate(s: str, limit: int = MAX_MESSAGE) -> str:
    return s if len(s) <= limit else s[: limit - 1] + "…"


def publish_status(
    *,
    inp: StatusInput,
    set_status: Callable[..., None],
    secrets: list[str] | None = None,
    log: Callable[..., None] = print,
) -> PublishedStatus:
    """Compose and publish the bot status. Never raises.

    - Uses existing auth via set_status (no new credentials).
    - Redacts secrets, truncates length, clears/replaces stale info by
      always setting a fresh status.
    - On API/permission failure returns ok=False with a clear error and
      leaves status unchanged (the caller reports the limitation).
    """
    emoji, msg = build_status_text(inp)
    if secrets:
        msg = redact_secrets(msg, secrets)
    msg = _truncate(msg)
    # GitHub expiration: statuses expire; set a far-future default and let
    # the loop refresh. Use a generous window (7 days) refreshed on publish.
    expiration = int(time.time()) + 7 * 24 * 3600
    try:
        set_status(status=emoji, message=msg, expiration=expiration)
        return PublishedStatus(ok=True, status=emoji, message=msg)
    except Exception as e:  # noqa: BLE001
        # Report the limitation; do NOT silently claim success.
        log(f"profile status publish failed (leaving status unchanged): {e}")
        return PublishedStatus(ok=False, status=emoji, message=msg,
                              error=str(e)[:300])


def status_from_state(data: dict[str, Any],
                      max_queued: int = 3) -> StatusInput:
    """Derive StatusInput from a State data dict (authoritative loop data).

    No LLM/provider calls; pure data mapping.
    """
    st = data.get("status") if isinstance(data.get("status"), dict) else {}
    phase = st.get("phase") or "idle"
    if phase not in ("running", "idle"):
        phase = "stopped" if st.get("stopped") else "idle"
    current = st.get("current_work") or ""
    activity = st.get("activity") or ""
    # queued: next_work list if present, else empty
    queued = list(data.get("next_work") or [])[:max_queued]
    last = st.get("last_cycle") or {}
    outcome = last.get("outcome") if isinstance(last, dict) else None
    return StatusInput(
        phase=phase,
        current_work=current,
        activity=activity,
        queued=queued,
        last_outcome=outcome,
        version=st.get("version") or "",
    )
