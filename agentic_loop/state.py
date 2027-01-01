"""Small JSON state persisted in runtime/state.json (gitignored)."""
from __future__ import annotations

import json
import os
import time
import uuid
from pathlib import Path


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        # next-work queue sync: the daemon holds this in memory and otherwise
        # never re-reads the file, so operator queueing (--next-work) would be
        # invisible and its periodic saves could clobber it. When enabled, saves
        # re-read the queue from disk and drop only refs drained this cycle.
        self._nw_drained: set = set()
        self._sync_nw_on_save: bool = False
        # True when the in-memory next_work queue was changed without the disk
        # being re-read first (queue add/clear/pop). A save must then write
        # memory, never re-read stale disk and overwrite the operator's queue.
        self._nw_pending: bool = False
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.data = {}

    def save(self) -> None:
        if self._sync_nw_on_save:
            if self._nw_pending:
                # In-memory queue is the fresher state (operator add/clear or
                # a pop); write it directly instead of re-reading old disk.
                self._nw_pending = False
            else:
                # Never write a stale in-memory next-work queue over externally
                # queued items: re-read from disk and drop only this cycle's drains.
                try:
                    disk_nw = json.loads(self.path.read_text(encoding="utf-8")).get(
                        "next_work", [])
                    self.data["next_work"] = [str(x) for x in disk_nw
                                             if str(x) not in self._nw_drained] \
                        if isinstance(disk_nw, list) else []
                except (OSError, ValueError):  # noqa: BLE001
                    pass
        self.path.parent.mkdir(parents=True, exist_ok=True)
        # Unique tmp per save: a shared "state.json.tmp" let concurrent saves
        # collide (one rename consumed the tmp before the other's, raising
        # FileNotFoundError). See #293.
        tmp = self.path.with_name(
            f"{self.path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp")
        try:
            tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True),
                           encoding="utf-8")
            tmp.replace(self.path)
        finally:
            try:
                tmp.unlink()
            except FileNotFoundError:
                pass

    # --- machine-readable status (read by `aloop info`, see status.py) -------
    # The "status" section is the documented status source for operators:
    #   pid          process that ran/writes the cycle (liveness check)
    #   version      installed agentic-loop version when the cycle ran
    #   phase        "running" while a cycle runs, "idle" after it finishes
    #   started_at / updated_at / finished_at   epoch seconds
    #   current_work "owner/repo#N" being worked ("" when idle)
    #   activity     current activity route (coding, comment_reply, ...)
    #   provider     provider running the current activity ("" when idle)
    #   last_cycle   {finished_at, outcome, exhausted, actions[...]} of the
    #                most recent finished cycle (bounded, truncated strings)
    def record_status(self, **fields) -> dict:
        status = self.data.get("status")
        if not isinstance(status, dict):
            status = {}
            self.data["status"] = status
        status.update(fields)
        status["updated_at"] = time.time()
        self.save()
        return status

    def cycle_started(self, version: str = "") -> dict:
        prev = self.data.get("status") if isinstance(self.data.get("status"), dict) else {}
        fields = {
            "pid": os.getpid(),
            "version": version,
            "phase": "running",
            "started_at": time.time(),
            "current_work": "",
            "activity": "",
            "provider": "",
        }
        if prev.get("last_cycle"):
            fields["last_cycle"] = prev["last_cycle"]
        return self.record_status(**fields)

    def set_current(self, work: str | None = None, activity: str | None = None,
                    provider: str | None = None) -> dict:
        fields = {}
        if work is not None:
            fields["current_work"] = work
        if activity is not None:
            fields["activity"] = activity
        if provider is not None:
            fields["provider"] = provider
        return self.record_status(**fields)

    def finish_cycle(self, actions, exhausted: bool = False,
                     outcome: str | None = None) -> dict:
        now = time.time()
        last = {
            "finished_at": now,
            "outcome": outcome or ("exhausted" if exhausted else "ok"),
            "exhausted": bool(exhausted),
            "actions": [str(a)[:300] for a in list(actions)[-20:]],
        }
        return self.record_status(
            phase="idle", current_work="", activity="", provider="",
            finished_at=now, last_cycle=last)

    # --- provider cooldowns -------------------------------------------------
    def _provider_key(self, name: str, model: str | None = None) -> str:
        return f"{name}::{model}" if model else name

    def provider_cooldown_until(self, name: str, model: str | None = None) -> float:
        providers = self.data.get("providers", {})
        legacy = float(providers.get(name, {}).get("exhausted_until", 0))
        if model:
            key = self._provider_key(name, model)
            # Honour both the model-specific and legacy provider-wide entries
            # so old state.json data cannot be bypassed by a newer model key.
            specific = (float(providers[key].get("exhausted_until", 0))
                        if key in providers else 0.0)
            return max(legacy, specific)
        return legacy

    def provider_available(self, name: str, model: str | None = None, now: float | None = None) -> bool:
        now = time.time() if now is None else now
        providers = self.data.get("providers", {})
        if model:
            return self.provider_cooldown_until(name, model) <= now
        # A legacy provider-wide entry blocks every model on the provider.
        legacy = float(providers.get(name, {}).get("exhausted_until", 0))
        if legacy > now:
            return False
        # No model specified: provider is available iff at least one of its
        # per-model entries is not cooled (an unlisted model is unknown here).
        untils = [float(v.get("exhausted_until", 0))
                  for k, v in providers.items()
                  if k.startswith(f"{name}::")]
        if not untils:
            return True
        return any(u <= now for u in untils)

    def mark_provider_exhausted(self, name: str, cooldown_seconds: int, reason: str, model: str | None = None) -> None:
        providers = self.data.setdefault("providers", {})
        key = self._provider_key(name, model)
        providers[key] = {
            "exhausted_until": time.time() + cooldown_seconds,
            "last_reason": reason[:300],
            "updated_at": time.time(),
            "model": model or "",
        }
        self.save()

    def clear_provider_cooldowns(self) -> None:
        self.data["providers"] = {}
        self.save()

    # --- PR comment tracking --------------------------------------------------
    def seen_comments(self, key: str) -> set[str]:
        return set(self.data.get("pr_seen_comments", {}).get(key, []))

    def mark_comments_seen(self, key: str, ids: list[str]) -> None:
        seen = self.data.setdefault("pr_seen_comments", {})
        current = set(seen.get(key, []))
        current.update(ids)
        seen[key] = sorted(current)[-200:]  # keep state file bounded
        self.save()

    # --- operator next-work queue -------------------------------------------
    # Ordered "owner/repo#N" refs the operator asked the loop to work on
    # before normal priority picking (loop.py --next-work). Consumed first
    # by run_cycle; an item leaves the queue once processed (worked,
    # failed, blocked, ineligible, or no longer open) — but stays queued
    # when providers are exhausted so it is retried next cycle.
    def next_work(self) -> list[str]:
        q = self.data.get("next_work", [])
        return [str(x) for x in q] if isinstance(q, list) else []

    def reload_next_work(self) -> list[str]:
        """Re-read the next-work queue from disk into memory.

        The daemon holds State in memory and otherwise never re-reads the file,
        so queueing via --next-work would otherwise be invisible and could be
        clobbered by the next save. Refresh the queue from disk each cycle.
        """
        self._nw_pending = False
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            q = data.get("next_work", [])
            self.data["next_work"] = [str(x) for x in q] if isinstance(q, list) else []
        except (OSError, ValueError):  # noqa: BLE001
            pass
        return self.next_work()

    def note_nw_drained(self, ref: str) -> None:
        """Track a ref popped from the queue this cycle (so saves don't resurrect it)."""
        self._nw_drained.add(str(ref))

    def set_next_work(self, refs: list[str]) -> list[str]:
        self._nw_pending = True
        self.data["next_work"] = list(dict.fromkeys(refs))
        self.save()
        return self.next_work()

    def add_next_work(self, refs: list[str]) -> list[str]:
        return self.set_next_work(self.next_work() + list(refs))

    def pop_next_work(self) -> str | None:
        q = self.next_work()
        if not q:
            return None
        if self._sync_nw_on_save:
            self._nw_drained.add(q[0])
        self._nw_pending = True
        self.data["next_work"] = q[1:]
        self.save()
        return q[0]

    def clear_next_work(self) -> None:
        self._nw_pending = True
        self.data["next_work"] = []
        self.save()

    # --- generic per-issue records ---------------------------------------------
    def issue_record(self, key: str) -> dict:
        return self.data.setdefault("issues", {}).setdefault(key, {})

    def record_issue(self, key: str, **fields) -> None:
        rec = self.issue_record(key)
        rec.update(fields)
        rec["updated_at"] = time.time()
        self.save()
