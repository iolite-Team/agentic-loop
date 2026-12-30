"""Issue deferral: /defer command parsing, durations, and the agent DEFER marker.

Three ways an issue gets postponed ("do it later"):
1. A `/defer ...` comment command from any agent or human.
2. The loop's coding agent ending a run with a `DEFER: 24h — reason` line.
3. Auto-defer after repeated failed coding attempts (see workflow.py).
"""
from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone

UNIT_SECONDS = {"m": 60, "h": 3600, "d": 86400, "w": 604800}
DEFAULT_DEFER_TEXT = "24h"
DEFAULT_DEFER_SECONDS = 86400


def parse_defer_duration(text: str) -> int | None:
    """'2h'/'3d'/'30m'/'1w' -> seconds. None when no duration is present."""
    m = re.search(r"(\d+)\s*([mhdw])\b", text or "", re.IGNORECASE)
    if not m:
        return None
    return int(m.group(1)) * UNIT_SECONDS[m.group(2).lower()]


def parse_defer_default(text: str) -> int:
    seconds = parse_defer_duration(text)
    return seconds if seconds else DEFAULT_DEFER_SECONDS


def parse_defer_until_date(text: str) -> str | None:
    m = re.search(r"(\d{4}-\d{2}-\d{2})", text or "")
    return m.group(1) if m else None


def parse_defer_command(body: str) -> tuple | None:
    """Find a defer/undefer command line in a comment body.

    Returns (kind, value, rest) with kind in {defer, defer-date, undefer},
    or None when the comment carries no command. `value` is seconds for
    `defer` (None = default), an ISO date string for `defer-date`.
    """
    for line in (body or "").splitlines():
        s = line.strip()
        low = s.lower()
        if low.startswith("/undefer") or low in ("/defer cancel", "/defer off", "/defer none"):
            return ("undefer", None, "")
        if low.startswith("/defer"):
            rest = s[6:].strip()
            date_s = parse_defer_until_date(rest)
            if date_s:
                return ("defer-date", date_s, rest)
            dur = parse_defer_duration(rest)
            if dur:
                return ("defer", dur, rest)
            return ("defer", None, rest)  # default duration
    return None


def resolve_defer_until(kind: str, value, now: datetime | None = None,
                        default_seconds: int = DEFAULT_DEFER_SECONDS) -> datetime:
    now = now or datetime.now(timezone.utc)
    if kind == "defer-date":
        try:
            return datetime.strptime(str(value), "%Y-%m-%d").replace(
                tzinfo=timezone.utc, hour=12)
        except (ValueError, TypeError):
            return now + timedelta(seconds=default_seconds)
    seconds = value if isinstance(value, int) and value > 0 else default_seconds
    return now + timedelta(seconds=seconds)


_AGENT_DEFER_RE = re.compile(r"^\s*DEFER:\s*(.+)$", re.IGNORECASE | re.MULTILINE)


def extract_agent_defer(text: str) -> tuple[int | None, str] | None:
    """Parse the agent's escape line, e.g. `DEFER: 24h — needs Windows hardware`.

    Returns (duration_seconds_or_None, reason), or None when absent.
    """
    m = _AGENT_DEFER_RE.search(text or "")
    if not m:
        return None
    rest = m.group(1).strip()
    dur = parse_defer_duration(rest)
    reason = re.sub(r"^\d+\s*[mhdw]\b\s*[—–-]?\s*", "", rest).strip(" —–-")
    return (dur, reason or "no reason given")
