"""Static GitHub comment templates, loaded from messages.ini.

These are deliberately NOT model-generated: assignment acknowledgements
and similar loop comments must be instant, deterministic, and exactly
what the operator configured. Placeholders: {issue} ({repo}#42),
{title}, {branch}, {milestone}, {author}, {repo}.
"""
from __future__ import annotations

import string
from pathlib import Path

DEFAULT_MESSAGES_TEXT = """\
; Static comment templates for the agentic loop (not model-generated).
; Placeholders: {issue} {title} {branch} {milestone} {author} {repo}
; Handoff placeholders: {id} {target} {what} {source} {requester} {reply} {timeout}
[kickoff]
on_it = On it!

[housekeeping]
stale_needs_info = Closing this: no response to the detail request for {stale_days} days. Reopen or update the issue and the loop will pick it up again.
merged_issue = Closing: implemented and merged in {pr}.
pr_ready = Tests are green now — marking this PR ready for review.

[defer]
deferred = ⏸ Deferred until {until} (requested by {author}). I'll pick this up again automatically after that.
undefer = ▶ Undeferred by {author} — this issue is eligible again.
auto_deferred = ⏸ Auto-deferred after {attempts} failed attempts until {until} — I'll retry then. Free-tier rate limits are the usual culprit.
agent_deferred = ⏸ Deferred by the agent until {until}: {reason}

[handoff]
queued = 🤖 Handoff queued: asked {target} — {what} (from {source}) — status: queued, awaiting response.
delivered = 🤖 Handoff {id}: {requester} asks {target} — {what}. Status: delivered on {target}; awaiting your reply. Reply with `/handoff-reply {id} <text>`.
done = 🤖 Handoff {id} is done — reply from {target}: {reply}
cancelled = 🤖 Handoff {id} cancelled: {reason}
timed_out = 🤖 Handoff {id} to {target} on {source} timed out after {timeout}s with no response — still tracked, not lost. Reply with `/handoff-reply {id} <text>` or cancel with `/handoff-cancel {id}`.
"""


def parse_messages_text(text: str) -> dict[tuple[str, str], str]:
    """Parse messages.ini into {(section, key): template}."""
    out: dict[tuple[str, str], str] = {}
    section = ""
    last_key: tuple[str, str] | None = None
    for raw in text.splitlines():
        if raw[:1] in (" ", "\t") and raw.strip() and last_key is not None:
            # continuation line of a multi-line template value
            out[last_key] = out[last_key] + "\n" + raw.strip()
            continue
        line = raw.strip()
        last_key = None
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            section = line[1:-1].strip().lower()
            continue
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        k = (section, key.strip().lower())
        out[k] = value.strip()
        last_key = k
    return out


class _SafeDict(dict):
    def __missing__(self, key):
        return "{" + key + "}"


def render_message(messages: dict[tuple[str, str], str], section: str, key: str,
                   default: str = "", **placeholders) -> str:
    template = messages.get((section, key), default)
    try:
        return string.Formatter().vformat(template, (), _SafeDict(placeholders))
    except (ValueError, IndexError):
        return template


def load_messages(repo_root: Path, override: str = "") -> tuple[dict[tuple[str, str], str], Path | None]:
    if override.strip():
        path = Path(override.strip()).expanduser()
        if not path.is_absolute():
            path = repo_root / path
    else:
        path = repo_root / "messages.ini"
    if path.exists():
        return parse_messages_text(path.read_text(encoding="utf-8", errors="replace")), path
    return parse_messages_text(DEFAULT_MESSAGES_TEXT), None
