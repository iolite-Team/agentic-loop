"""Machine-readable cycle status helpers (issue #25).

Redacts secrets and bounds raw agent/test output so a JSON cycle summary
can be emitted safely for daemons and schedulers.
"""
from __future__ import annotations

import re

_TOKEN_RE = re.compile(
    r"\b(?:sk-[A-Za-z0-9_\-]{6,}|ghp_[A-Za-z0-9_]{10,}|github_pat_[A-Za-z0-9_]{20,}|"
    r"xox[baprs]-[A-Za-z0-9_\-]{8,})\b"
)
_KEY_VALUE_RE = re.compile(
    r"((?:api[_-]?key|token|secret|password|passwd)\b['\"]?\s*[:=]\s*)['\"]?[^\s'\"]+",
    re.IGNORECASE,
)


def redact_secrets(text: str) -> str:
    """Replace secret-looking tokens / key-value assignments with a marker."""
    text = _TOKEN_RE.sub("[REDACTED]", text)
    text = _KEY_VALUE_RE.sub(lambda m: m.group(1) + "[REDACTED]", text)
    return text


def sanitize_output(text: str | None, limit: int = 1000) -> str | None:
    """Redact secrets and cap raw output length; None for empty output."""
    if not text:
        return None
    cleaned = redact_secrets(text)
    if len(cleaned) > limit:
        cleaned = cleaned[:limit] + "\n...[truncated]"
    return cleaned
