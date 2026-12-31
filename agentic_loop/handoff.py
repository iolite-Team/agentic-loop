"""Agent-to-agent handoffs via GitHub comments.

A loop agent (or a human) can hand work to another agent, an issue, a PR, or
the loop operator with a machine-readable comment command::

    /handoff @alice needs help with the parser spec (iolite-core#17)

The request is persisted to runtime/state.json, linked to the source issue or
PR, and a notification comment is posted where the target will see it.
Replies come back through ``/handoff-reply <id> <text>`` and are posted back
on the source thread. ``/handoff-cancel <id>`` cancels a queued handoff.

Queued handoffs survive provider exhaustion: every mutation is saved
immediately, and undelivered handoffs are retried each cycle until they are
delivered, cancelled, or timed out — they are never silently dropped.

Everything here is offline-testable: pure parsers plus fakes, no network and
no API keys.
"""
from __future__ import annotations

import re
import time

QUEUED = "queued"
DELIVERED = "delivered"
DONE = "done"
CANCELLED = "cancelled"
TIMED_OUT = "timed_out"

STATUSES = (QUEUED, DELIVERED, DONE, CANCELLED, TIMED_OUT)
TERMINAL = (DONE, CANCELLED, TIMED_OUT)

# /handoff @alice help with parser        -> agent
# /handoff #17 need the spec              -> same-repo issue/PR
# /handoff iolite-core#42 review this     -> cross-repo issue/PR
# /handoff operator approve the design    -> loop operator
_HANDOFF_RE = re.compile(
    r"^\s*/handoff\b\s+"
    r"(@[A-Za-z0-9_-]+[:.,;]*|"            # named agent (login)
    r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+#\d+|"  # owner/repo#N (cross-repo)
    r"#\d+|"                               # #N (same repo issue/PR)
    r"operator)"                           # loop operator
    r"\s*(?P<what>.*)$",
    re.IGNORECASE | re.MULTILINE,
)
_HANDOFF_REPLY_RE = re.compile(
    r"^\s*/handoff-reply\b\s+(\S+)\s*(?P<text>.*?)\s*$",
    re.IGNORECASE | re.MULTILINE,
)
_HANDOFF_CANCEL_RE = re.compile(
    r"^\s*/handoff-cancel\b\s+(\S+)\s*$",
    re.IGNORECASE | re.MULTILINE,
)


def parse_handoff_command(body: str) -> dict | None:
    """Parse a ``/handoff @target message`` comment line.

    Returns ``{"target", "target_type", "what", "raw"}`` or None.
    ``target_type`` is one of ``agent``, ``issue``, ``operator``.
    """
    m = _HANDOFF_RE.search(body or "")
    if not m:
        return None
    target_raw = m.group(1).rstrip(":.,;")
    what = (m.group("what") or "").strip()
    if target_raw.startswith("@"):
        return {"target": target_raw[1:], "target_type": "agent", "what": what,
                "raw": target_raw}
    if "/" in target_raw:
        return {"target": target_raw, "target_type": "issue", "what": what,
                "raw": target_raw}
    if target_raw.startswith("#"):
        return {"target": target_raw, "target_type": "issue", "what": what,
                "raw": target_raw}
    return {"target": "operator", "target_type": "operator", "what": what,
            "raw": target_raw}


def parse_handoff_reply(body: str) -> tuple[str, str] | None:
    """Parse ``/handoff-reply <id> <text>`` into ``(id, text)`` or None."""
    m = _HANDOFF_REPLY_RE.search(body or "")
    if not m:
        return None
    return m.group(1), (m.group("text") or "").strip()


def parse_handoff_cancel(body: str) -> str | None:
    """Parse ``/handoff-cancel <id>`` into the handoff id or None."""
    m = _HANDOFF_CANCEL_RE.search(body or "")
    return m.group(1) if m else None


def new_handoff_id(now: float | None = None) -> str:
    """Monotonic-ish handoff id: ``h-<epoch ms>``."""
    return f"h-{int((now or time.time()) * 1000)}"


class HandoffQueue:
    """Persisted queue of handoff requests, kept in state.data["handoffs"]."""

    def __init__(self, state):
        self.state = state

    # -- access ----------------------------------------------------------------
    def handoffs(self) -> list[dict]:
        return self.state.data.setdefault("handoffs", [])

    def by_id(self, hid: str) -> dict | None:
        for h in self.handoffs():
            if h.get("id") == hid:
                return h
        return None

    def by_target(self, target: str) -> list[dict]:
        return [h for h in self.handoffs() if h.get("target") == target]

    def by_source(self, source: str) -> list[dict]:
        return [h for h in self.handoffs() if h.get("source") == source]

    def find_existing(self, source: str, target: str, what: str) -> dict | None:
        """Return an open (non-terminal) handoff for the same source/target/what.

        Used to deduplicate repeated `/handoff` comments when state drifts.
        """
        for h in self.handoffs():
            if (h.get("source") == source and h.get("target") == target
                    and h.get("what") == what
                    and h.get("status") not in TERMINAL):
                return h
        return None

    # -- mutations -------------------------------------------------------------
    def create(self, source: str, target: str, target_type: str, what: str,
               requester: str, now: float | None = None,
               source_type: str = "issue") -> dict:
        now = time.time() if now is None else now
        existing = self.find_existing(source, target, what)
        if existing is not None:
            return existing
        hid = new_handoff_id(now)
        if self.by_id(hid) is not None:
            suffix = 1
            while self.by_id(f"{hid}-{suffix}") is not None:
                suffix += 1
            hid = f"{hid}-{suffix}"
        rec = {
            "id": hid,
            "source": source,
            "source_type": source_type,
            "target": target,
            "target_type": target_type,
            "requester": requester,
            "what": what,
            "status": QUEUED,
            "created_at": now,
            "delivered_at": None,
            "replied_at": None,
            "reply": "",
            "notified_comment_ids": [],
        }
        self.handoffs().append(rec)
        self.state.save()
        return rec

    def update(self, hid: str, **fields) -> dict | None:
        rec = self.by_id(hid)
        if rec is None:
            return None
        rec.update(fields)
        self.state.save()
        return rec

    def deliver(self, hid: str, comment_id: str | int | None = None,
                now: float | None = None) -> dict | None:
        """Mark a queued handoff as delivered (notification posted)."""
        now = time.time() if now is None else now
        rec = self.by_id(hid)
        if rec is None or rec["status"] != QUEUED:
            return rec
        rec["status"] = DELIVERED
        rec["delivered_at"] = now
        if comment_id is not None:
            ids = rec.setdefault("notified_comment_ids", [])
            if str(comment_id) not in ids:
                ids.append(str(comment_id))
        self.state.save()
        return rec

    def mark_done(self, hid: str, reply: str,
                  reply_comment_id: str | int | None = None,
                  now: float | None = None) -> dict | None:
        """Mark a delivered handoff as done and store the reply text."""
        now = time.time() if now is None else now
        rec = self.by_id(hid)
        if rec is None or rec["status"] in (DONE, CANCELLED):
            return rec
        rec["status"] = DONE
        rec["replied_at"] = now
        rec["reply"] = reply
        if reply_comment_id is not None:
            ids = rec.setdefault("notified_comment_ids", [])
            if str(reply_comment_id) not in ids:
                ids.append(str(reply_comment_id))
        self.state.save()
        return rec

    def cancel(self, hid: str, now: float | None = None) -> dict | None:
        now = time.time() if now is None else now
        rec = self.by_id(hid)
        if rec is None or rec["status"] in (DONE, CANCELLED):
            return rec
        rec["status"] = CANCELLED
        rec["replied_at"] = now
        rec["reply"] = "cancelled"
        self.state.save()
        return rec

    def expire_stale(self, timeout_seconds: int, now: float | None = None,
                     comment_id=None) -> list[dict]:
        """Mark queued/delivered handoffs older than the timeout as timed out.

        Returns the newly timed-out records (still persisted, not lost).
        """
        now = time.time() if now is None else now
        timed_out: list[dict] = []
        for rec in self.handoffs():
            if rec["status"] not in (QUEUED, DELIVERED):
                continue
            if now - float(rec.get("created_at", now)) <= timeout_seconds:
                continue
            rec["status"] = TIMED_OUT
            rec["replied_at"] = now
            rec["reply"] = "timed out: no response before the handoff deadline"
            if comment_id is not None:
                ids = rec.setdefault("notified_comment_ids", [])
                if str(comment_id) not in ids:
                    ids.append(str(comment_id))
            timed_out.append(rec)
        if timed_out:
            self.state.save()
        return timed_out
