"""Small JSON state persisted in runtime/state.json (gitignored)."""
from __future__ import annotations

import json
import time
from pathlib import Path


class State:
    def __init__(self, path: Path):
        self.path = path
        self.data: dict = {}
        if path.exists():
            try:
                self.data = json.loads(path.read_text(encoding="utf-8"))
            except (ValueError, OSError):
                self.data = {}

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(".json.tmp")
        tmp.write_text(json.dumps(self.data, indent=2, sort_keys=True), encoding="utf-8")
        tmp.replace(self.path)

    # --- provider cooldowns -------------------------------------------------
    def provider_cooldown_until(self, name: str) -> float:
        return float(self.data.get("providers", {}).get(name, {}).get("exhausted_until", 0))

    def provider_available(self, name: str, now: float | None = None) -> bool:
        return self.provider_cooldown_until(name) <= (time.time() if now is None else now)

    def mark_provider_exhausted(self, name: str, cooldown_seconds: int, reason: str) -> None:
        providers = self.data.setdefault("providers", {})
        providers[name] = {
            "exhausted_until": time.time() + cooldown_seconds,
            "last_reason": reason[:300],
            "updated_at": time.time(),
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

    # --- generic per-issue records ---------------------------------------------
    def issue_record(self, key: str) -> dict:
        return self.data.setdefault("issues", {}).setdefault(key, {})

    def record_issue(self, key: str, **fields) -> None:
        rec = self.issue_record(key)
        rec.update(fields)
        rec["updated_at"] = time.time()
        self.save()
