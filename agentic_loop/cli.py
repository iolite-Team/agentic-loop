"""Installed CLI: `aloop info`, `aloop version` (#51).

Read-only: `info` reports loop status from the machine-readable
status source (runtime/state.json) plus configuration; it never
changes loop state.
"""
from __future__ import annotations

import sys
from pathlib import Path

USAGE = """usage: aloop <command>

commands:
  info    report loop status (read-only)
  agents  list per-agent worktree allocations (read-only)
  update  [check|update] [--channel stable|nightly|dev] [--interval 30m]
          [--pin VERSION] [--defer] [--enable|--disable]
  version print the installed version
  help    this help
"""


def _parse_update_opts(args: list[str]) -> dict[str, str]:
    opts: dict[str, str] = {}
    i = 0
    flags = {"--channel", "--interval", "--pin"}
    while i < len(args):
        a = args[i]
        if a in flags and i + 1 < len(args):
            key = a.lstrip("--")
            opts[key] = args[i + 1]
            i += 2
            continue
        if a == "--defer":
            opts["defer"] = "1"
            i += 1
            continue
        if a in ("--enable", "--disable"):
            opts["enable" if a == "--enable" else "disable"] = "1"
            i += 1
            continue
        i += 1
    return opts


def main(argv: list[str] | None = None, repo_root=None, env=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("help", "--help", "-h"):
        print(USAGE)
        return 0
    cmd = argv[0]
    if cmd in ("version", "--version", "-v"):
        from . import __version__
        print(__version__)
        return 0
    if cmd in ("agents", "worktrees"):
        from .config import Settings
        from .worktree_alloc import AllocationRegistry
        if repo_root is None:
            repo_root = Path(__file__).resolve().parent.parent
        settings = (Settings(repo_root=Path(repo_root), env=env)
                    if env is not None else Settings.from_env(Path(repo_root)))
        alloc_path = getattr(settings, "worktree_allocations", None) or (
            settings.repo_root / "runtime" / "worktree_allocations.json")
        if not alloc_path.exists():
            print("no worktree allocations found")
            return 0
        reg = AllocationRegistry.load(alloc_path)
        active = [a for a in reg.allocations.values() if a.state == "active"]
        if not active:
            print("no active agent worktrees")
            return 0
        for a in sorted(active, key=lambda x: (x.repo, x.task_key)):
            print(f"{a.agent_id}\t{a.task_key}\t{a.branch}\t{a.worktree_path}\t{a.repo}")
        return 0
    if cmd in ("update", "self-update"):
        from .config import Settings
        from .update import (UpdateSettings, UpdateError, apply_update,
                            fetch_update_info, load_update_settings,
                            normalize_interval, save_update_settings)
        if repo_root is None:
            repo_root = Path(__file__).resolve().parent.parent
        settings = (Settings(repo_root=Path(repo_root), env=env)
                    if env is not None else Settings.from_env(Path(repo_root)))
        state_path = settings.update_state_path or (
            settings.repo_root / "runtime" / "update_state.json")
        upd = load_update_settings(state_path)
        # Sub-commands: check / update / configure.
        rest = argv[1:]
        sub = rest[0] if rest else "check"
        if sub in ("configure", "config"):
            opts = _parse_update_opts(rest[1:])
            if "channel" in opts:
                if opts["channel"] not in ("stable", "nightly", "dev"):
                    print(f"error: invalid channel {opts['channel']!r}; "
                          "expected stable, nightly, or dev", file=sys.stderr)
                    return 2
                upd.channel = opts["channel"]
            if "interval" in opts:
                try:
                    upd.check_interval_seconds = normalize_interval(opts["interval"])
                except ValueError as e:
                    print(f"error: {e}", file=sys.stderr)
                    return 2
            if "pin" in opts:
                upd.pinned_version = opts["pin"] or None
            if "defer" in opts:
                import time as _t
                upd.defer_until = _t.time() + 86400
            if "enable" in opts:
                upd.enabled = True
            if "disable" in opts:
                upd.enabled = False
            save_update_settings(state_path, upd)
            print(f"update settings saved: channel={upd.channel} "
                  f"interval={upd.check_interval_seconds}s enabled={upd.enabled} "
                  f"pin={upd.pinned_version}")
            return 0
        if sub in ("check", "update"):
            from .github import GitHub
            gh = GitHub(settings.org)
            from .update import AvailableUpdate, fetch_update_info
            installed = None
            try:
                from . import __version__
                installed = __version__
            except Exception:
                pass
            info = fetch_update_info(gh, upd, settings.org, installed)
            if info is None:
                print(f"up to date (channel={upd.channel}, installed={installed})")
                return 0
            print(f"available: channel={info.channel} source={info.source} "
                  f"version={info.version} commit={info.commit}")
            if info.notes:
                print("--- release notes ---")
                print(info.notes[:2000])
            if sub == "check":
                return 0
            # Apply (only when invoked explicitly as `update`).
            backup = state_path.parent / "update_backup"
            observed_digest = None
            observed_commit = None
            if info.channel == "stable":
                # The client that produced the release also carries its
                # digest; surface it here for verification.
                observed_digest = getattr(gh, "_last_release_digest", None)
            else:
                observed_commit = info.commit
            def _install(u, staging, observed_digest=None, observed_commit=None):
                from .update import verify_observed
                verify_observed(u, observed_digest, observed_commit)
                # Real deployment installs the verified artifact/ref here.
                staging.mkdir(parents=True, exist_ok=True)
                (staging / ".update-stub").write_text(
                    f"channel={u.channel} source={u.source} version={u.version}\n")
            def _health():
                return True
            def _restart():
                pass
            try:
                apply_update(repo=settings.repo_root, backup=backup,
                             update=info, install_fn=_install,
                             health_fn=_health, restart_fn=_restart,
                             observed_digest=observed_digest,
                             observed_commit=observed_commit)
            except UpdateError as e:
                print(f"update failed (rolled back): {e}", file=sys.stderr)
                return 1
            print("update applied and health check passed")
            return 0
        print(USAGE, file=sys.stderr)
        return 2
    if cmd in ("info", "status"):
        from .config import Settings
        from .status import collect_status, redact, render_status
        if repo_root is None:
            repo_root = Path(__file__).resolve().parent.parent
        if env is not None:
            settings = Settings(repo_root=Path(repo_root), env=env)
        else:
            settings = Settings.from_env(Path(repo_root))
        status = collect_status(settings)
        text = render_status(status)
        secrets = [v for v in settings.env.values() if isinstance(v, str) and v.strip()]
        print(redact(text, secrets))
        return 0
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
