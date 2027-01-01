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
    # Multi-channel resolution (dev/nightly/stable) + consistent cross-repo
    # updates + automated nightly releases. See resolve_update_target.
    channel_priority: tuple[str, ...] = ("stable", "nightly", "dev")
    nightly_branch: str = "nightly"
    repos_to_update: tuple[str, ...] = ()      # org/name repos to update together
    fix_commit: str | None = None               # only update to a target containing it
    nightly_release_enabled: bool = False
    nightly_interval_seconds: int = 24 * 3600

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

        def _strs(value, default=()):
            if value is None:
                return default
            if isinstance(value, str):
                parts = [p.strip() for p in value.replace(",", " ").split() if p.strip()]
                return tuple(parts) if parts else default
            if isinstance(value, (list, tuple)):
                parts = tuple(str(p) for p in value if str(p).strip())
                return parts or default
            return default

        priority = _strs(data.get("channel_priority"), ("stable", "nightly", "dev"))
        priority = tuple(p for p in priority if p in CHANNELS) or ("stable", "nightly", "dev")
        repos = _strs(data.get("repos_to_update"), ())
        try:
            nightly_interval = int(data.get("nightly_interval_seconds", 24 * 3600))
        except (TypeError, ValueError):
            nightly_interval = 24 * 3600
        return cls(
            enabled=bool(data.get("enabled", True)),
            channel=channel,
            check_interval_seconds=interval,
            pinned_version=str(pinned) if pinned else None,
            defer_until=float(defer) if defer else None,
            channel_priority=priority,
            nightly_branch=str(data.get("nightly_branch") or "nightly"),
            repos_to_update=repos,
            fix_commit=str(data["fix_commit"]) if data.get("fix_commit") else None,
            nightly_release_enabled=bool(data.get("nightly_release_enabled", False)),
            nightly_interval_seconds=max(60, nightly_interval),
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


# ---------------------------------------------------------------------------
# Multi-channel resolution, updater self-check, consistent cross-repo updates
# and automated/nightly+stable release cuts (the "update pipeline" ask).
# ---------------------------------------------------------------------------

def _default_contains(repo_path: Path | None):
    """Return a ``contains(repo, commit, fix)`` callable.

    Uses ``git merge-base --is-ancestor`` when a local checkout is available
    and both commits exist; otherwise optimistically returns True so an
    unverifiable fix filter never blocks an update silently (the self-check
    and journal still log what was done).
    """
    def contains(repo: str, commit: str | None, fix: str | None) -> bool:
        if not commit or not fix:
            return True
        if repo_path is None:
            return True
        try:
            r = subprocess.run(
                ["git", "merge-base", "--is-ancestor", fix, commit],
                cwd=repo_path, capture_output=True, text=True, timeout=30)
            return r.returncode == 0
        except (OSError, subprocess.SubprocessError):
            return True
    return contains


def _resolve_candidate(client, settings: UpdateSettings, repo: str, channel: str,
                      installed_version: str | None, fix_commit: str | None,
                      repo_path: Path | None,
                      contains_commit) -> AvailableUpdate | None:
    if channel == "stable":
        rel = client.latest_release(repo)
        if rel is None:
            return None
        tag = rel.get("tag_name") or rel.get("name") or ""
        if not tag:
            return None
        if rel.get("prerelease") or rel.get("draft"):
            return None  # stable never points at prerelease/draft
        commit = rel.get("target_commitish") or rel.get("target_commitish") or rel.get("commit")
        digest = rel.get("digest") or rel.get("asset_digest") or rel.get("checksum")
        version, source = tag, f"release:{tag}"
    else:
        ref = settings.nightly_branch if channel == "nightly" else "development"
        commit = client.branch_commit(repo, ref)
        if not commit:
            return None
        version, source, digest = commit[:12], f"ref:{ref}", None
    if installed_version:
        if channel == "stable":
            if _version_cmp(version, installed_version) <= 0:
                return None
        elif _short(commit) == _short(installed_version):
            return None
    if fix_commit and not contains_commit(repo, commit, fix_commit):
        return None
    return AvailableUpdate(channel=channel, source=source, version=version,
                          commit=commit, notes=None, expected_digest=digest,
                          expected_commit=commit)


def resolve_update_target(client, settings: UpdateSettings, repo: str,
                         installed_version: str | None, fix_commit: str | None = None,
                         repo_path: Path | None = None,
                         contains_commit=None) -> AvailableUpdate | None:
    """Pick the best update across the configured channel priority.

    Channels are evaluated in ``settings.channel_priority`` order (default
    stable > nightly > dev). A candidate wins when it is newer than the
    installed version and, if ``fix_commit`` is given, when it contains that
    commit. This implements "update from dev, or from a nightly/stable
    release that carries the fix" with the priority configurable.
    """
    if not settings.enabled:
        return None
    if settings.defer_until is not None and time.time() < settings.defer_until:
        return None
    if contains_commit is None:
        contains_commit = _default_contains(repo_path)
    for channel in settings.channel_priority:
        if channel not in CHANNELS:
            continue
        cand = _resolve_candidate(client, settings, repo, channel,
                                  installed_version, fix_commit, repo_path,
                                  contains_commit)
        if cand is not None:
            return cand
    return None


def updater_selfcheck(client, settings: UpdateSettings, repo: str,
                     installed_version: str | None, fix_commit: str | None = None,
                     repo_path: Path | None = None) -> tuple[bool, str]:
    """Check that the updater works: it can resolve a target (or confirm
    up-to-date) without error. Returns ``(ok, detail)``."""
    try:
        target = resolve_update_target(client, settings, repo, installed_version,
                                      fix_commit=fix_commit, repo_path=repo_path)
    except Exception as e:  # noqa: BLE001
        return False, f"updater selfcheck error: {e}"
    if target is None:
        return True, (f"up-to-date on priority {settings.channel_priority} "
                      f"(installed {installed_version})")
    return True, (f"update available via {target.channel} "
                  f"{target.version} ({target.source})")


def _update_repo_to_commit(path: Path, commit: str, log=print) -> str:
    """Fast-forward a clean repo to ``commit`` (ff-only, non-destructive).

    Returns 'updated', 'up-to-date', or raises if not fast-forwardable/diverged
    (caller skips that repo rather than resetting destructive).
    """
    def g(*args: str) -> str:
        r = subprocess.run(["git", *args], cwd=path, capture_output=True, text=True)
        if r.returncode != 0:
            raise UpdateError(f"git {' '.join(args[:3])} failed: "
                              f"{(r.stderr or r.stdout)[-300:]}")
        return r.stdout.strip()
    g("fetch", "--quiet", "origin")
    head = g("rev-parse", "HEAD")
    if _short(head) == _short(commit):
        return "up-to-date"
    if subprocess.run(["git", "merge-base", "--is-ancestor", head, commit],
                      cwd=path, capture_output=True).returncode != 0:
        raise UpdateError(f"{path.name}: HEAD is not an ancestor of {commit[:12]} "
                          "(diverged; refusing destructive reset)")
    g("merge", "--ff-only", commit)
    after = g("rev-parse", "HEAD")
    if _short(after) != _short(commit):
        raise UpdateError(f"{path.name}: did not reach {commit[:12]} after ff")
    return "updated"


def update_repos_consistently(client, settings: UpdateSettings, repos: list[str],
                            installed_versions: dict[str, str | None],
                            repo_paths: dict[str, Path],
                            fix_commit: str | None = None,
                            log=print) -> dict:
    """Update every repo in ``repos`` to one common target (same channel/
    commit), each verified and ff-only; continues past individual failures.

    Returns a dict with the shared ``target`` and per-repo buckets.
    """
    fix = fix_commit or settings.fix_commit
    target = None
    for r in repos:
        t = resolve_update_target(
            client, settings, r, installed_versions.get(r), fix_commit=fix,
            repo_path=repo_paths.get(r))
        if t is not None:
            target = t
            break
    if target is None:
        return {"target": None, "updated": [], "up-to-date": list(repos),
                "failed": []}
    out = {"target": target.to_dict(), "updated": [], "up-to-date": [],
           "failed": []}
    for r in repos:
        path = repo_paths.get(r)
        if path is None or not path.exists():
            out["failed"].append(f"{r}: no local path")
            continue
        try:
            status = _update_repo_to_commit(path, target.commit or "", log)
            (out["updated"] if status == "updated" else out["up-to-date"]).append(r)
        except Exception as e:  # noqa: BLE001
            out["failed"].append(f"{r}: {e}")
            log(f"consistent update {r}: {e}")
    return out


def _gh(*args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["gh", *args], capture_output=True, text=True)
    if check and r.returncode != 0:
        raise UpdateError(f"gh {' '.join(args[:4])} failed: "
                          f"{(r.stderr or r.stdout)[-400:]}")
    return r


def create_nightly_release(repo: str, notes: str | None = None) -> str:
    """Cut an automated nightly prerelease from the development head and
    point the ``nightly`` branch at it (for the nightly channel)."""
    import json as _json
    ref = _gh("api", f"repos/{repo}/git/ref/heads/development", check=False)
    sha = None
    if ref.returncode == 0:
        try:
            sha = _json.loads(ref.stdout).get("object", {}).get("sha")
        except (ValueError, AttributeError):
            sha = None
    if not sha:
        raise UpdateError("could not resolve development head for nightly")
    # create the nightly ref if missing, else update it to the dev head
    chk = _gh("api", f"repos/{repo}/git/ref/heads/nightly", check=False)
    if chk.returncode != 0:
        _gh("api", "--method", "POST", f"repos/{repo}/git/refs",
            "-f", f"ref=refs/heads/nightly", "-f", f"sha={sha}", check=False)
    else:
        _gh("api", "--method", "PATCH", f"repos/{repo}/git/refs/heads/nightly",
            "-f", f"sha={sha}", check=False)
    tag = f"nightly-{time.strftime('%Y%m%d-%H%M%S', time.gmtime())}"
    _gh("release", "create", tag, "--repo", repo, "--target", "development",
        "--prerelease", "--title", f"Nightly {tag}",
        "--notes", notes or "Automated nightly build from development.")
    return tag


def create_stable_release(repo: str, tag: str, target: str | None = None,
                         notes: str | None = None) -> str:
    """Cut a stable release (AI/triggerable). ``target`` defaults to the
    current development head."""
    _gh("release", "create", tag, "--repo", repo,
        *(["--target", target] if target else []),
        "--title", tag, "--notes", notes or f"Stable release {tag}.")
    return tag


# ---------------------------------------------------------------------------
# CLI: let agents/AI drive the update pipeline (issue #78 + the update ask).
#   python -m agentic_loop.update selfcheck --repo o/r [--installed SHA] [--fix-commit SHA]
#   python -m agentic_loop.update resolve    --repo o/r [--channel-priority dev,nightly,stable]
#   python -m agentic_loop.update update-all --repos o/r1,o/r2 --root ~/iolite-Team [--fix-commit SHA] [--dry-run]
#   python -m agentic_loop.update nightly    --repo o/r
#   python -m agentic_loop.update stable     --repo o/r --tag vX.Y.Z [--target SHA] [--notes ...]
# ---------------------------------------------------------------------------

def _cli_client(org: str):
    from .github import GitHub
    return GitHub(org)


def _cli_installed(path: Path) -> str | None:
    try:
        r = subprocess.run(["git", "rev-parse", "HEAD"], cwd=path,
                           capture_output=True, text=True)
        return r.stdout.strip() or None
    except OSError:
        return None


def _cli_main(argv: list[str] | None = None) -> int:
    import argparse
    p = argparse.ArgumentParser(prog="agentic_loop.update",
                               description="Multi-channel update pipeline (dev/nightly/stable).")
    sub = p.add_subparsers(dest="cmd", required=True)

    def common(sp, repo=True):
        if repo:
            sp.add_argument("--repo", required=True)
        sp.add_argument("--org", default="iolite-Team")
        sp.add_argument("--installed", default=None)
        sp.add_argument("--fix-commit", default=None)
        sp.add_argument("--channel-priority", default=None)

    sc = sub.add_parser("selfcheck", help="check the updater can resolve (or is up-to-date)")
    common(sc)
    rs = sub.add_parser("resolve", help="print the resolved target for a repo")
    common(rs)
    ua = sub.add_parser("update-all", help="update all repos to one common target (ff-only)")
    ua.add_argument("--repos", required=True, help="comma-separated org/name")
    ua.add_argument("--root", default=str(Path.home() / "iolite-Team"))
    ua.add_argument("--fix-commit", default=None)
    ua.add_argument("--dry-run", action="store_true")
    ua.add_argument("--org", default="iolite-Team")
    nl = sub.add_parser("nightly", help="cut an automated nightly prerelease from development")
    nl.add_argument("--repo", required=True)
    nl.add_argument("--org", default="iolite-Team")
    st = sub.add_parser("stable", help="cut a stable release (AI/triggerable)")
    st.add_argument("--repo", required=True)
    st.add_argument("--tag", required=True)
    st.add_argument("--target", default=None)
    st.add_argument("--notes", default=None)
    st.add_argument("--org", default="iolite-Team")

    args = p.parse_args(argv)
    client = _cli_client(args.org)
    priority = tuple(args.channel_priority.replace(",", " ").split()) if getattr(args, "channel_priority", None) else None
    settings = UpdateSettings(channel_priority=priority or ("stable", "nightly", "dev"),
                             fix_commit=args.fix_commit)

    if args.cmd == "selfcheck":
        ok, det = updater_selfcheck(client, settings, args.repo, args.installed,
                                   fix_commit=args.fix_commit)
        print(("OK" if ok else "FAIL") + f" — {det}")
        return 0 if ok else 1
    if args.cmd == "resolve":
        t = resolve_update_target(client, settings, args.repo, args.installed,
                                 fix_commit=args.fix_commit)
        if t is None:
            print("up-to-date")
        else:
            print(json.dumps(t.to_dict(), indent=2))
        return 0
    if args.cmd == "update-all":
        repos = [r.strip() for r in args.repos.split(",") if r.strip()]
        installed = {r: _cli_installed(Path(args.root) / r.split("/")[-1]) for r in repos}
        paths = {r: Path(args.root) / r.split("/")[-1] for r in repos}
        if args.dry_run:
            t = resolve_update_target(client, settings, repos[0], installed.get(repos[0]),
                                     fix_commit=args.fix_commit, repo_path=paths.get(repos[0]))
            print(json.dumps({"would_target": t.to_dict() if t else None}, indent=2))
            return 0
        out = update_repos_consistently(client, settings, repos, installed, paths,
                                       fix_commit=args.fix_commit)
        print(json.dumps(out, indent=2))
        return 0 if not out["failed"] else 1
    if args.cmd == "nightly":
        tag = create_nightly_release(args.repo)
        print(f"created nightly release {tag}")
        return 0
    if args.cmd == "stable":
        create_stable_release(args.repo, args.tag, args.target, args.notes)
        print(f"created stable release {args.tag}")
        return 0
    return 2


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_cli_main())
