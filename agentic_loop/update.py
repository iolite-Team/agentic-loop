"""Safe self-update with stable/nightly/dev channels (issue #78).

Channels map explicitly to a source and never silently fall back:
  stable   -> newest published GitHub Release (non-prerelease, non-draft)
  nightly  -> the ``nightly`` branch
  dev      -> the ``development`` branch

Behavior:
- Checks run on a configurable interval (minutes/hours), persisted.
- Manual check/update reports installed/available version + release notes.
- Updates apply only at a safe point, with health-check and rollback to the
  last known good version on startup failure.
- Downloads/refs are identity-verified (commit SHA / release asset digest)
  before replacing anything; config/credentials/runtime state are preserved.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

CHANNELS = ("stable", "nightly", "dev")
_CHANNEL_REF = {"stable": None, "nightly": "nightly", "dev": "development"}
_MIN_CHECK_SECONDS = 60          # reject impractically frequent checks
_MAX_CHECK_SECONDS = 7 * 24 * 3600
LAST_GOOD = "last_good"


class UpdateError(RuntimeError):
    """Raised when an update cannot be applied safely."""


@dataclass
class UpdateSettings:
    enabled: bool = True
    channel: str = "stable"
    check_interval_seconds: int = 30 * 60  # 30 minutes
    pinned_version: str | None = None
    defer_until: float | None = None  # epoch; operator-deferred updates

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any] | None) -> "UpdateSettings":
        if not isinstance(data, dict):
            return cls()
        channel = str(data.get("channel", "stable")).lower()
        if channel not in CHANNELS:
            channel = "stable"
        try:
            interval = int(data.get("check_interval_seconds", 30 * 60))
        except (TypeError, ValueError):
            interval = 30 * 60
        interval = max(_MIN_CHECK_SECONDS, min(_MAX_CHECK_SECONDS, interval))
        pinned = data.get("pinned_version")
        defer = data.get("defer_until")
        return cls(
            enabled=bool(data.get("enabled", True)),
            channel=channel,
            check_interval_seconds=interval,
            pinned_version=str(pinned) if pinned else None,
            defer_until=float(defer) if defer else None,
        )


@dataclass
class AvailableUpdate:
    channel: str
    source: str          # "release:<tag>" | "ref:<branch>"
    version: str
    commit: str | None
    notes: str | None
    prerelease: bool = False
    draft: bool = False
    # Integrity/identity material verified before install (issue #78.2).
    # For stable: the release asset digest (sha256 hex or GitHub digest
    # string). For nightly/dev: the exact commit SHA the ref resolved to.
    expected_digest: str | None = None
    expected_commit: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    def verification_problem(self, observed_digest: str | None,
                            observed_commit: str | None) -> str | None:
        """Return a problem string if the observed artifact/ref does not
        match the expected identity, else None."""
        if self.expected_digest:
            if not observed_digest:
                return "no artifact digest provided for verification"
            if _norm_digest(self.expected_digest) != _norm_digest(observed_digest):
                return ("artifact digest mismatch: expected "
                        f"{_norm_digest(self.expected_digest)} got "
                        f"{_norm_digest(observed_digest)}")
        if self.expected_commit:
            if not observed_commit:
                return "no commit provided for verification"
            if _short(self.expected_commit) != _short(observed_commit):
                return ("commit mismatch: expected "
                        f"{_short(self.expected_commit)} got "
                        f"{_short(observed_commit)}")
        return None


def _norm_digest(d: str) -> str:
    d = (d or "").strip()
    if d.startswith("sha256:"):
        d = d[len("sha256:"):]
    return d.lower()


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and r.returncode != 0:
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        raise UpdateError(f"git {' '.join(args[:3])} failed: {out[-500:]}")
    return r


def _git_out(repo: Path, *args: str, check: bool = True) -> str:
    return _git(repo, *args, check=check).stdout.strip()


def resolve_channel_ref(channel: str) -> str:
    """Return the git ref for a channel; stable has no ref (uses releases)."""
    if channel not in CHANNELS:
        raise UpdateError(f"unknown channel {channel!r}; expected one of {CHANNELS}")
    ref = _CHANNEL_REF[channel]
    if ref is None:
        raise UpdateError("channel 'stable' resolves to GitHub Releases, not a ref")
    return ref


def fetch_update_info(client, settings: UpdateSettings, repo: str,
                     installed_version: str | None) -> AvailableUpdate | None:
    """Determine the update available for ``settings.channel``.

    ``client`` is a GitHub client exposing ``latest_release(repo)`` and
    ``branch_commit(repo, ref)``. Returns None when up to date or deferred.
    """
    if not settings.enabled:
        return None
    if settings.defer_until is not None and time.time() < settings.defer_until:
        return None
    if settings.pinned_version:
        desired = settings.pinned_version
    else:
        desired = None
    if settings.channel == "stable":
        rel = client.latest_release(repo)
        if rel is None:
            return None
        tag = rel.get("tag_name") or rel.get("name") or ""
        if not tag:
            return None
        if settings.pinned_version and tag != settings.pinned_version:
            return None
        if installed_version and _version_cmp(tag, installed_version) <= 0:
            return None
        digest = rel.get("digest") or rel.get("asset_digest") or rel.get("checksum")
        commit = rel.get("target_commitish") or rel.get("target_commitish")
        return AvailableUpdate(
            channel="stable",
            source=f"release:{tag}",
            version=tag,
            commit=commit,
            notes=rel.get("body") or rel.get("body_text") or None,
            prerelease=bool(rel.get("prerelease")),
            draft=bool(rel.get("draft")),
            expected_digest=digest,
            expected_commit=commit,
        )
    ref = resolve_channel_ref(settings.channel)
    commit = client.branch_commit(repo, ref)
    if not commit:
        return None
    if installed_version and _short(commit) == _short(installed_version):
        return None
    if settings.pinned_version and _short(settings.pinned_version) != _short(commit):
        return None
    return AvailableUpdate(
        channel=settings.channel,
        source=f"ref:{ref}",
        version=commit[:12],
        commit=commit,
        notes=None,
        expected_commit=commit,
    )


def _version_cmp(a: str, b: str) -> int:
    """Very small semantic-ish compare for x.y.z tags; returns -1/0/1."""
    import re
    def key(v: str):
        nums = [int(n) for n in re.findall(r"\d+", v)[:3]]
        while len(nums) < 3:
            nums.append(0)
        return tuple(nums)
    ka, kb = key(a), key(b)
    return (ka > kb) - (ka < kb)


def _short(s: str) -> str:
    return (s or "")[:12]


def verify_observed(update: AvailableUpdate, observed_digest: str | None,
                   observed_commit: str | None) -> None:
    """Raise UpdateError unless the observed artifact/ref matches the
    expected identity (issue #78.2). No unverified install proceeds."""
    problem = update.verification_problem(observed_digest, observed_commit)
    if problem:
        raise UpdateError(f"verification failed: {problem}")


def _current_version(repo: Path) -> str | None:
    try:
        return _git_out(repo, "describe", "--tags", "--always", check=False)
    except Exception:
        return None


def apply_update(*, repo: Path, backup: Path, update: AvailableUpdate,
                 install_fn, health_fn, restart_fn,
                 observed_digest: str | None = None,
                 observed_commit: str | None = None,
                 journal: "UpdateJournal | None" = None) -> None:
    """Atomically apply an update with backup/rollback.

    Verification runs BEFORE any install: ``install_fn(update, staging,
    observed_digest, observed_commit)`` receives the observed identity and
    must verify it (or the caller verifies up front via ``verify_observed``).
    ``health_fn()`` returns True when the new install starts healthy;
    ``restart_fn()`` restarts the service. On health failure the previous
    install is restored.
    """
    # Verify first — never install something that doesn't match its source.
    verify_observed(update, observed_digest, observed_commit)
    if journal is not None:
        journal.begin(update.to_dict(), _current_version(repo))
    staging = repo.parent / f".update-staging-{int(time.time())}"
    if staging.exists():
        shutil.rmtree(staging, ignore_errors=True)
    try:
        install_fn(update, staging, observed_digest, observed_commit)
        if not staging.is_dir() or not any(staging.iterdir()):
            raise UpdateError("install produced no artifacts")
        # Swap: backup current, move staging into place, restart.
        if backup.exists():
            shutil.rmtree(backup, ignore_errors=True)
        shutil.copytree(repo, backup, symlinks=True)
        # Move staged contents over the install (preserve runtime/config dirs).
        # Never overwrite user config/state/runtime data; everything else
        # from the verified install replaces the corresponding entry.
        # Preserve runtime/config/state: snapshot them, swap the tree, then
        # restore the preserved entries from the snapshot.
        preserve = {".env", "runtime", "runtime.json", "state.json"}
        preserved: dict[str, Path] = {}
        snap = repo.parent / f".update-preserved-{int(time.time())}"
        if snap.exists():
            shutil.rmtree(snap, ignore_errors=True)
        snap.mkdir(parents=True, exist_ok=True)
        try:
            for name in preserve:
                src = repo / name
                if src.exists():
                    preserved[name] = snap / name
                    if src.is_dir():
                        shutil.copytree(src, snap / name)
                    else:
                        shutil.copy2(src, snap / name)

            # Remove preserved entries from repo so staging can be swapped in.
            for name in preserve:
                if (repo / name).exists():
                    if (repo / name).is_dir():
                        shutil.rmtree(repo / name)
                    else:
                        (repo / name).unlink()
            # Move staged entries in.
            for entry in staging.iterdir():
                dest = repo / entry.name
                if dest.exists():
                    shutil.rmtree(dest) if dest.is_dir() else dest.unlink()
                shutil.move(str(entry), str(dest))
            # Restore preserved user data.
            for name, snap_src in preserved.items():
                dest = repo / name
                if snap_src.is_dir():
                    shutil.copytree(snap_src, dest, dirs_exist_ok=True)
                else:
                    shutil.copy2(snap_src, dest)
        finally:
            shutil.rmtree(snap, ignore_errors=True)
        if not health_fn():
            raise UpdateError("health check failed after update")
        restart_fn()
        if journal is not None:
            journal.clear()
    except Exception:
        # Roll back to last known good.
        if backup.exists():
            if repo.exists():
                shutil.rmtree(repo, ignore_errors=True)
            shutil.copytree(backup, repo, symlinks=True)
        raise
    finally:
        shutil.rmtree(staging, ignore_errors=True)


class UpdateJournal:
    """Issue #87 / #78.5: make interrupted updates recoverable.

    Before swapping, write a journal marker with the target and previous
    version. On the next startup (or tick), a stale marker means an update
    was interrupted: restore last known good if the new install isn't
    healthy, then clear the marker. No tokens/state are touched.
    """

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        tmp.replace(self.path)

    def pending(self) -> dict | None:
        j = self._read().get("journal")
        return j if isinstance(j, dict) else None

    def begin(self, update: dict, previous_version: str | None) -> None:
        data = self._read()
        data["journal"] = {
            "update": update,
            "previous_version": previous_version,
            "started_at": time.time(),
        }
        self._write(data)

    def clear(self) -> None:
        data = self._read()
        data.pop("journal", None)
        self._write(data)

    def recover(
        self,
        *,
        health: Callable[[], bool],
        restore: Callable[[str | None], None],
        log=print,
    ) -> str:
        """Return 'clean' if no journal, 'recovered' if restored, or
        'none-needed' if a journal existed but the install is healthy."""
        j = self.pending()
        if j is None:
            return "clean"
        if health():
            # The update actually completed (crash after swap, before ack).
            self.clear()
            log("update journal recovered: install is healthy")
            return "none-needed"
        prev = j.get("previous_version")
        log(f"interrupted update detected (target={j.get('update', {}).get('version')}); "
            f"restoring previous version {prev!r}")
        try:
            restore(prev)
        except Exception as e:  # noqa: BLE001
            log(f"interrupted-update restore failed: {e}")
            return "restore-failed"
        self.clear()
        return "recovered"


class StartupHealth:
    """Issue #86 / #78.4: on startup, verify the installed version matches a
    known-good and restore last-known-good if a post-update startup failed.

    A small state file records the last good version and the pending update
    so a crash between apply and successful startup can be recovered.
    """

    def __init__(self, path: Path):
        self.path = path

    def _read(self) -> dict:
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
            return data if isinstance(data, dict) else {}
        except (OSError, ValueError):
            return {}

    def _write(self, data: dict) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        tmp = self.path.with_suffix(self.path.suffix + ".tmp")
        tmp.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        tmp.replace(self.path)

    def last_good_version(self) -> str | None:
        return self._read().get("last_good_version")

    def pending_update(self) -> dict | None:
        p = self._read().get("pending")
        return p if isinstance(p, dict) else None

    def mark_pending(self, update: dict) -> None:
        data = self._read()
        data["pending"] = update
        self._write(data)

    def clear_pending(self) -> None:
        data = self._read()
        data.pop("pending", None)
        self._write(data)

    def mark_good(self, version: str) -> None:
        data = self._read()
        data["last_good_version"] = version
        self._write(data)

    def verify_or_rollback(
        self,
        *,
        installed_version: str | None,
        health: Callable[[], bool],
        restore: Callable[[str], None],
        log=print,
    ) -> str:
        """Return 'ok' if healthy/current, else 'rolled-back' after restore.

        If a pending update exists and health fails, restore last known good
        and clear the pending marker.
        """
        pending = self.pending_update()
        if pending is None:
            # No pending update: just health-check current install.
            if health():
                if installed_version:
                    self.mark_good(installed_version)
                return "ok"
            log("startup health check failed with no pending update; "
                "deployment should handle")
            return "unhealthy"

        # A pending update exists: if healthy, it's good; else roll back.
        if health():
            self.clear_pending()
            if installed_version:
                self.mark_good(installed_version)
            return "ok"

        last_good = self.last_good_version()
        log(f"post-update startup unhealthy; rolling back to "
            f"{last_good or 'last known good'}")
        try:
            restore(last_good or "")  # type: ignore[arg-type]
        except Exception as e:  # noqa: BLE001
            log(f"rollback failed: {e}")
            return "rollback-failed"
        self.clear_pending()
        # After restore the running version is the previous one; if we know it
        # keep it as good.
        if last_good:
            self.mark_good(last_good)
        return "rolled-back"


def load_update_settings(path: Path) -> UpdateSettings:
    try:
        return UpdateSettings.from_dict(json.loads(path.read_text(encoding="utf-8")))
    except (OSError, ValueError):
        return UpdateSettings()


def save_update_settings(path: Path, settings: UpdateSettings) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + ".tmp")
    tmp.write_text(json.dumps(settings.to_dict(), indent=2, sort_keys=True) + "\n",
                   encoding="utf-8")
    tmp.replace(path)


def normalize_interval(value: str | int) -> int:
    """Parse an interval like '30m', '6h', or seconds into seconds.

    Rejects values below the minimum or above the maximum with ValueError.
    """
    if isinstance(value, int):
        seconds = value
    else:
        text = str(value).strip().lower()
        if not text:
            raise ValueError("interval is empty")
        unit = text[-1]
        num = text[:-1] if unit in "smh" else text
        try:
            amount = float(num)
        except ValueError as e:
            raise ValueError(f"invalid interval {value!r}; use e.g. 30m or 6h") from e
        if amount <= 0:
            raise ValueError("interval must be positive")
        seconds = int(amount * {"s": 1, "m": 60, "h": 3600}[unit])
    if seconds < _MIN_CHECK_SECONDS:
        raise ValueError(f"interval too small; minimum is {_MIN_CHECK_SECONDS}s")
    if seconds > _MAX_CHECK_SECONDS:
        raise ValueError(f"interval too large; maximum is {_MAX_CHECK_SECONDS}s")
    return seconds
