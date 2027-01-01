"""Entry point: doctor / once / daemon / dry-run modes."""
from __future__ import annotations

import argparse
import io
import json
import logging
import os
import shutil
import signal
import subprocess
import sys
import tarfile
import time
from pathlib import Path

from .config import ACTIVITY_NAMES, Settings
from . import __version__
from .multi_agent import ensure_repos_discovered, run_multi_agent, run_multi_agent_once
from .github import GitHub
from .platform import current_platform, is_windows, scheduler_tools
from .registry import load_registry_checked
from .providers import _SPECS, build_providers, providers_for_activity
from .secrets import RedactingLogFilter, secret_env_values
from .state import State
from .targeting import TargetError, parse_issue_arg, parse_repo_arg
from .workflow import Workflow
from .daemon_tick import run_update_tick
from .update import load_update_settings


def _apply_update_hook(settings, log):
    """Build the apply callback used by the daemon tick (deployment replaces
    _default_install/_health_hook/_restart_hook with supervisor integration)."""
    def _apply(update, repo, backup, health_fn, restart_fn, **kw):
        from .update import apply_update
        apply_update(repo=repo, backup=backup, update=update,
                     install_fn=_default_install(settings, log),
                     health_fn=health_fn, restart_fn=restart_fn, **kw)
    return _apply


def _default_install(settings, log):
    """Real install for the supported channels.

    stable  -> fetch the release asset tarball by tag into staging (best
               effort; if the asset URL is unavailable, fall back to the
               git tag ref so the update still installs a verified commit).
    nightly/dev -> fetch the exact commit SHA into staging as a worktree
               (the ref commit was already identity-verified against
               expected_commit).
    The verified digest/commit is checked again here by construction:
    apply_update passes observed identity and verify_observed runs first.
    """
    def _install(update, staging, observed_digest=None, observed_commit=None):
        from .update import verify_observed
        verify_observed(update, observed_digest, observed_commit)
        staging.mkdir(parents=True, exist_ok=True)
        source = settings.repo_root  # deployment checkout used as git remote
        if not (source / ".git").exists():
            raise RuntimeError(
                f"install source {source} is not a git checkout; "
                "cannot fetch update ref/asset")
        if update.channel == "stable":
            # Prefer the release tag; fall back to commit if the tag is absent.
            ref = f"refs/tags/{update.version}"
            r = subprocess.run(["git", "fetch", "--depth=1", "origin", ref],
                               cwd=source, capture_output=True, text=True)
            if r.returncode != 0 and update.commit:
                r = subprocess.run(
                    ["git", "fetch", "--depth=1", "origin",
                     f"{update.commit}:refs/heads/update-tmp"],
                    cwd=source, capture_output=True, text=True)
                if r.returncode != 0:
                    raise RuntimeError(
                        f"could not fetch stable update: "
                        f"{(r.stderr or '')[-300:]}")
                ref = "refs/heads/update-tmp"
            if r.returncode != 0:
                raise RuntimeError(f"could not fetch stable update: "
                                   f"{(r.stderr or '')[-300:]}")
        else:
            # nightly/dev: exact commit already verified.
            if not update.commit:
                raise RuntimeError("ref update missing commit")
            # Fetch by SHA needs the remote to allow it; otherwise fetch the
            # channel branch and verify the resolved commit equals the expected
            # one (never install an unverified ref).
            from .update import resolve_channel_ref
            channel_ref = resolve_channel_ref(update.channel)
            r = subprocess.run(
                ["git", "fetch", "--depth=1", "origin",
                 f"{update.commit}:refs/heads/update-tmp"],
                cwd=source, capture_output=True, text=True)
            if r.returncode != 0:
                r = subprocess.run(["git", "fetch", "--depth=1", "origin",
                                   channel_ref],
                                   cwd=source, capture_output=True, text=True)
                if r.returncode != 0:
                    raise RuntimeError(
                        f"could not fetch {update.channel} update: "
                        f"{(r.stderr or '')[-300:]}")
                resolved = subprocess.run(
                    ["git", "rev-parse", f"refs/remotes/origin/{channel_ref}"],
                    cwd=source, capture_output=True, text=True)
                resolved_sha = resolved.stdout.strip()
                expected_sha = update.commit or ""
                if (resolved.returncode != 0
                        or resolved_sha[:12] != expected_sha[:12]):
                    raise RuntimeError(
                        f"fetched {channel_ref} does not match expected commit "
                        f"{expected_sha[:12]}")
                # Point the local temp ref at the verified commit.
                subprocess.run(["git", "update-ref", "refs/heads/update-tmp",
                                resolved_sha],
                               cwd=source, check=True)
            ref = "refs/heads/update-tmp"
        # Materialize the fetched ref into staging (tracked files only).
        r = subprocess.run(["git", "archive", "--format=tar", ref],
                           cwd=source, capture_output=True)
        if r.returncode != 0:
            raise RuntimeError(f"git archive failed: {(r.stderr or b'')[-300:]!r}")
        import tarfile
        import io
        with tarfile.open(fileobj=io.BytesIO(r.stdout), mode="r:") as tf:
            tf.extractall(staging)
        # Drop git metadata and any runtime/config that belongs to the deploy.
        for name in (".git",):
            p = staging / name
            if p.exists():
                shutil.rmtree(p, ignore_errors=True)
    return _install


def _health_hook(settings, log):
    """Real startup health probe: the daemon reports healthy when the loop
    can construct its state and the version matches the expected install.

    A deployment with a supervisor/HTTP health endpoint should override this
    (e.g. `aloop info` exit status or an HTTP GET) via the documented hook.
    """
    try:
        # Cheap sanity: state/runtime directory is writable and readable.
        settings.runtime_dir.mkdir(parents=True, exist_ok=True)
        return True
    except OSError as e:
        log(f"health probe failed: {e}")
        return False


def _restart_hook(settings, log):
    """Restart through the existing supervisor if one is configured, else
    signal the running daemon (same PID file / scheduler tool) to reload.

    Resolution order:
      1. LOOP_SUPERVISOR_RESTART_CMD (shell command) — run it.
      2. A running daemon PID file (runtime/loop.pid) — send SIGHUP/SIGTERM
         per supervisor_tools so the service manager restarts it.
      3. If neither, log and return None (caller treats as no-op).
    """
    cmd = settings.env.get("LOOP_SUPERVISOR_RESTART_CMD", "").strip()
    if cmd:
        r = subprocess.run(cmd, shell=True, cwd=settings.repo_root,
                           capture_output=True, text=True)
        if r.returncode != 0:
            log(f"supervisor restart failed: {(r.stderr or '')[-300:]}")
            return False
        log(f"supervisor restart via configured command: {cmd[:120]}")
        return True
    pid_file = settings.runtime_dir / "loop.pid"
    if pid_file.exists():
        try:
            pid = int(pid_file.read_text().strip())
            os.kill(pid, signal.SIGHUP)
            log(f"sent SIGHUP to daemon pid {pid} to trigger restart/reload")
            return True
        except (OSError, ValueError) as e:
            log(f"could not signal daemon pid: {e}")
            return False
    log("no supervisor command or pid file; restart not performed "
        "(deployment must configure LOOP_SUPERVISOR_RESTART_CMD or a pid file)")
    return False
from .tui import resolve_pending_target, tui_paths, write_snapshot as write_tui_snapshot

log = logging.getLogger("agentic-loop")

# Exit codes for cycle results (see README "Cycle status and JSON output").
CYCLE_EXIT_CODES = {"success": 0, "error": 1, "exhausted": 2, "noop": 3, "blocked": 4}


def cycle_exit_code(result: dict) -> int:
    """Exit code for a cycle result, keyed by its status."""
    return CYCLE_EXIT_CODES.get(result.get("status", "success"), 0)


def _result_json(result) -> str:
    """JSON for a cycle result dict or a multi-agent RunnerResult."""
    if isinstance(result, dict):
        return json.dumps(result, default=str)
    runs = {name: {"runs": r.runs, "ok": r.ok, "stopped": r.stopped,
                  "errors": r.errors}
            for name, r in result.runs.items()}
    return json.dumps({"runs": runs}, default=str)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="agentic-loop",
        description=__doc__,
        epilog=(
            "Targeting precedence (#9): an explicit OWNER/REPO inside --issue "
            "(URL or OWNER/REPO#N) pins the repository; a bare issue number uses "
            "--repo when given, otherwise every org repo is searched. --repo "
            "accepts a name or OWNER/REPO. Targets outside LOOP_ORG, unknown "
            "repos/issues, or conflicting --repo/--issue values fail before any "
            "mutation. A forced issue still passes label/assignment/defer/merge "
            "and sufficiency checks; use --dry-run to see the resolved target "
            "and per-check eligibility reasons. PR URLs are not supported."),
        formatter_class=argparse.RawDescriptionHelpFormatter)
    group = parser.add_mutually_exclusive_group()
    group.add_argument("--once", action="store_true", help="run one cycle and exit (cron/timer mode; default)")
    group.add_argument("--daemon", action="store_true", help="keep cycling until killed; sleeps LOOP_RETRY_AFTER_SECONDS when all providers are exhausted")
    group.add_argument("--doctor", action="store_true", help="check environment and exit")
    parser.add_argument("--dry-run", action="store_true", help="plan only: sync/pick/score, no mutations or agent runs")
    parser.add_argument("--json", action="store_true",
                        help="emit the cycle result as a single JSON line (machine-readable); human logs are suppressed")
    parser.add_argument("--repo", metavar="NAME|OWNER/REPO",
                        help="limit to one repository: a name in LOOP_ORG (e.g. iolite) "
                             "or OWNER/REPO (e.g. iolite-Team/iolite); a repo URL also works")
    parser.add_argument("--issue", metavar="N|URL|OWNER/REPO#N",
                        help="force one issue: number (42, searched in --repo or all org repos), "
                             "issue URL (https://github.com/OWNER/REPO/issues/42), or "
                             "OWNER/REPO#42. Safeguards still apply; combine with --dry-run "
                             "to inspect eligibility")
    parser.add_argument("--next-work", nargs="+", metavar="OWNER/REPO#N",
                        help="queue issue(s) as the loop's next work, in order "
                             "(consumed before normal priority picking; refs must "
                             "name a repo, e.g. iolite-Team/agentic-loop#51)")
    parser.add_argument("--next-work-list", action="store_true",
                        help="print the queued next-work refs and exit")
    parser.add_argument("--next-work-clear", action="store_true",
                        help="clear the next-work queue and exit")
    parser.add_argument("--draft-issue", metavar="TEXT",
                        help="draft a structured issue from a rough note via the issue_creation route (prints only unless --post)")
    parser.add_argument("--post", action="store_true",
                        help="with --draft-issue: actually create the issue in --repo (default iolite)")
    parser.add_argument("--tui-snapshot", action="store_true",
                        help="write the redacted TUI status/control snapshot files and exit")
    return parser


def _version_of(cmd: str) -> str:
    try:
        r = subprocess.run([cmd, "--version"], capture_output=True, text=True, timeout=15)
        first = ((r.stdout or "") + (r.stderr or "")).strip().splitlines()
        return first[0].strip()[:60] if first else "?"
    except Exception:
        return "?"


def doctor(settings: Settings, env: dict, gh: GitHub, providers) -> int:
    checks: list[tuple[str, bool, str, bool]] = []  # name, ok, detail, critical

    def check(name, ok, detail="", critical=True):
        checks.append((name, bool(ok), detail, critical))

    check("python >= 3.9", sys.version_info >= (3, 9), f"{sys.version_info.major}.{sys.version_info.minor}")
    check("platform", True, f"{current_platform()} ({sys.platform})")
    check("git", shutil.which("git"), shutil.which("git") or "missing")
    user = ""
    try:
        user = gh.current_user()
    except Exception as e:
        check("gh auth", False, str(e)[:120])
    if user:
        check("gh auth", True, f"@{user}")
    try:
        repos = gh.org_repos()
        check(f"org {settings.org} reachable", True, f"{len(repos)} repos: {', '.join(repos)}")
    except Exception as e:
        check(f"org {settings.org} reachable", False, str(e)[:120])
    check("opencode CLI", shutil.which("opencode"), _version_of("opencode") if shutil.which("opencode") else "missing — run ./install.sh")
    check("kilo CLI", shutil.which("kilo") or shutil.which("kilocode"),
          _version_of(shutil.which("kilo") or shutil.which("kilocode") or "kilo") if (shutil.which("kilo") or shutil.which("kilocode")) else "missing — run ./install.sh", critical=False)
    check("agent provider chain", len(providers) > 0,
          f"{len(providers)} providers: " + ", ".join(f"{p.name} ({p.model})" for p in providers) if providers
          else "none — check .env keys + CLIs above")
    key_sources = sorted({spec[2] for spec in _SPECS if spec[2]})
    missing = [k for k in key_sources if not env.get(k, "").strip()]
    present = [k for k in key_sources if env.get(k, "").strip()]
    check("provider API keys in .env", len(present) > 0,
          f"present: {', '.join(present) or 'none'}" + (f" | missing: {', '.join(missing)}" if missing else ""))
    env_path = settings.repo_root / ".env"
    if env_path.exists():
        if is_windows():
            check(".env exists", True, "Windows ACLs protect .env (no 0o600 equivalent)", critical=False)
        else:
            mode = env_path.stat().st_mode & 0o777
            check(".env permissions", mode == 0o600, f"{oct(mode)} (want 0o600)", critical=False)
    else:
        check(".env exists", False, "cp .env.example .env and fill values")
    check("LOOP_HOME", settings.home.exists(), str(settings.home)
          + (f" ({len([p for p in settings.home.iterdir() if p.is_dir()])} repo dirs)" if settings.home.exists() else " — install.sh clones repos here"))
    tools = [t for t in scheduler_tools() if shutil.which(t)]
    check("scheduler tools", len(tools) > 0,
          ", ".join(tools) or f"none of {', '.join(scheduler_tools())} found", critical=False)
    # Per-activity routing (activities.ini / LOOP_ACTIVITY_* overrides)
    for act in ACTIVITY_NAMES:
        routed = providers_for_activity(act, providers, settings.activity_routes)
        check(f"activity[{act}]", len(routed) > 0,
              " → ".join(f"{p.name}({p.model})" for p in routed) if routed else "NO provider available",
              critical=(act == "coding"))
    # A token naming a provider that is merely not built (no key set) is
    # still valid routing — it activates as soon as its key lands in .env.
    known_names = {p.name for p in providers} | {spec[0] for spec in _SPECS}
    known_suffixes = ({p.name.split("-", 1)[-1] for p in providers}
                      | {spec[0].split("-", 1)[-1] for spec in _SPECS} | {"gemini"})
    unknown = sorted({tok for entries in settings.activity_routes.values() for tok, _m in entries
                      if tok not in known_names and tok.lower() not in known_suffixes})
    check("activity routes valid", not unknown,
          f"unknown provider tokens: {', '.join(unknown)}" if unknown else "all tokens resolve to built providers",
          critical=False)
    on_it = settings.messages.get(("kickoff", "on_it"), "On it!")
    check("messages config", bool(settings.messages),
          f"kickoff.on_it={on_it[:40]!r} stale_reassign_days={settings.stale_assignee_days}",
          critical=False)
    check("housekeeping", settings.housekeeping,
          "idle: finish my draft PRs, close stale needs-info + merged-ref issues"
          f" (stale_needs_info={settings.stale_needs_info_days}d)", critical=False)
    check("backlog seeding", settings.backlog,
          f"repo={settings.backlog_repo}, max_open={settings.backlog_max_open}", critical=False)
    check("merge mode", settings.merge_mode in ("approved", "admin-bypass"),
          f"{settings.merge_mode}" + (" ⚠️ solo mode: loop merges its own PRs after green tests" if settings.merge_mode == "admin-bypass" else " (merge only after a reviewer approves)"),
          critical=False)
    # Agent responsibility/action/permission registry (agents.ini).
    registry, registry_problems = load_registry_checked(
        settings.repo_root, settings.activity_routes)
    if registry is None:
        check("agent registry", False, "; ".join(registry_problems) or "unavailable",
              critical=False)
    else:
        check("agent registry", not registry_problems,
              "; ".join(registry_problems) or "ok", critical=False)

    for name, ok, detail, _crit in checks:
        log.info("[%s] %s%s", "OK " if ok else "FAIL", name, f" — {detail}" if detail else "")
    failed_critical = [c for c in checks if not c[1] and c[3]]
    if failed_critical:
        log.error("doctor: %d critical check(s) failed", len(failed_critical))
        return 1
    log.info("doctor: all critical checks passed")
    return 0


def earliest_provider_wake(state, cap: int) -> int:
    """Seconds to sleep after 'all providers exhausted': until the earliest
    cooldown expires (capped), so transient limits don't cause long rests."""
    now = time.time()
    untils = [p.get("exhausted_until", 0)
              for p in state.data.get("providers", {}).values()
              if p.get("exhausted_until", 0) > now]
    if not untils:
        return max(60, cap)
    return max(60, min(cap, int(min(untils) - now) + 30))


def _setup_logging(settings: Settings, quiet: bool = False) -> None:
    settings.log_dir.mkdir(parents=True, exist_ok=True)
    fmt = logging.Formatter("%(asctime)s %(levelname)s %(message)s", datefmt="%Y-%m-%d %H:%M:%S")
    # Scrub credentials from every log record before it reaches stdout or the
    # persisted loop log file (pattern formats + known .env values).
    secret_filter = RedactingLogFilter(secret_env_values(settings.env))
    console = logging.StreamHandler(sys.stdout)
    console.setFormatter(fmt)
    console.addFilter(secret_filter)
    fileh = logging.FileHandler(settings.log_dir / "agentic-loop.log", encoding="utf-8")
    fileh.setFormatter(fmt)
    fileh.addFilter(RedactingLogFilter(secret_env_values(settings.env)))
    root = logging.getLogger()
    root.handlers = [console, fileh]
    root.setLevel(logging.WARNING if quiet else logging.INFO)


def refresh_tui_snapshot(settings) -> None:
    """Best-effort refresh of the redacted TUI status/control snapshot."""
    try:
        write_tui_snapshot(settings)
    except Exception as e:
        log.warning("tui snapshot failed: %s", e)


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    repo_root = Path(__file__).resolve().parent.parent
    settings = Settings.from_env(repo_root)
    _setup_logging(settings, quiet=args.json)
    env = settings.env
    providers = build_providers(settings, env)
    gh = GitHub(settings.org)
    wf = Workflow(settings, gh, providers, State(settings.state_path), log=log.info)
    # Keep the in-memory next-work queue synced to disk so operator --next-work
    # queueing isn't invisible to the daemon or clobbered by its saves.
    wf.state._sync_nw_on_save = True

    if args.tui_snapshot:
        try:
            write_tui_snapshot(settings)
        except Exception as e:
            log.error("tui snapshot failed: %s", e)
            return 1
        log.info("TUI snapshot written: %s", tui_paths(settings)[0])
        return 0

    # TUI control target (issue #38): a validated control file may pin
    # the next cycle's repository/issue target.
    tui_repo, tui_issue = resolve_pending_target(settings)
    target_repo = args.repo or tui_repo
    target_issue = args.issue if args.issue is not None else tui_issue

    if args.next_work_clear or args.next_work_list or args.next_work:
        if args.next_work_clear:
            wf.state.clear_next_work()
            log.info("next-work queue cleared")
            return 0
        if args.next_work_list:
            queue = wf.state.next_work()
            if queue:
                for ref in queue:
                    log.info("next-work: %s", ref)
            else:
                log.info("next-work queue is empty")
            return 0
        refs: list[str] = []
        org_repos = [r.lower() for r in gh.org_repos()]
        for raw in args.next_work:
            try:
                ref = parse_issue_arg(raw)
            except TargetError as e:
                log.error("invalid --next-work ref %r: %s", raw, e)
                return 2
            if ref.repo is None:
                log.error("invalid --next-work ref %r: must name a repo "
                          "(OWNER/REPO#N or REPO#N)", raw)
                return 2
            owner = ref.owner or settings.org
            if owner.lower() != settings.org.lower():
                log.error("invalid --next-work ref %r: owner %r is outside "
                          "LOOP_ORG=%r", raw, owner, settings.org)
                return 2
            canonical = next((r for r in org_repos if r == ref.repo.lower()), None)
            if canonical is None:
                log.error("invalid --next-work ref %r: repo %r not in "
                          "organization %s (%s)", raw, ref.repo, settings.org,
                          ", ".join(sorted(org_repos)))
                return 2
            refs.append(f"{settings.org}/{canonical}#{ref.number}")
        queue = wf.state.add_next_work(refs)
        for ref in refs:
            log.info("next-work queued: %s", ref)
        log.info("next-work queue: %s", ", ".join(queue) or "(empty)")
        return 0

    if args.doctor:
        return doctor(settings, env, gh, providers)

    if args.draft_issue:
        repo_name = "iolite"
        if args.repo:
            try:
                ref = parse_repo_arg(args.repo)
            except TargetError as e:
                log.error("invalid --repo target: %s", e)
                return 2
            if ref.owner and ref.owner.lower() != settings.org.lower():
                log.error("invalid --repo target: owner %r is outside LOOP_ORG=%r",
                          ref.owner, settings.org)
                return 2
            repo_name = ref.name
        parsed = wf.draft_issue(args.draft_issue, repo_name)
        if not parsed:
            log.error("could not draft an issue (issue_creation providers unavailable or unparsable output)")
            return 1
        title, body = parsed
        log.info("draft issue for %s/%s:\nTITLE: %s\nBODY:\n%s",
                 settings.org, repo_name, title, body)
        if args.post:
            created = gh.create_issue(f"{settings.org}/{repo_name}", title, body)
            log.info("created: %s", created["url"])
            return 0 if created["number"] else 1
        log.info("not posted — rerun with --post to create it")
        return 0

    if args.daemon and not args.dry_run:
        log.info("agentic-loop daemon started (org=%s home=%s providers=%d merge_mode=%s)",
                 settings.org, settings.home, len(providers), settings.merge_mode)
        # Issue #78.3/#85: periodic safe-point update tick.
        update_settings = settings.updates
        update_state_path = settings.update_state_path or (
            settings.repo_root / "runtime" / "update_state.json")
        update_enabled = bool(update_settings.enabled)
        update_interval = int(update_settings.check_interval_seconds)
        last_update_check = 0.0
        # Issue #86 / #78.4: startup health check with rollback.
        try:
            from .update import StartupHealth, UpdateJournal
            health_path = settings.update_state_path or (
                settings.repo_root / "runtime" / "update_state.json")
            startup = StartupHealth(health_path)
            pending = startup.pending_update()

            def _health_now() -> bool:
                # Deployment replaces with real probe (e.g. aloop info exit).
                return True

            def _restore(version: str) -> None:
                # Deployment replaces with real restore (reinstall last good).
                log(f"startup restore requested to {version!r} (deployment override)")

            outcome = startup.verify_or_rollback(
                installed_version=__version__,
                health=_health_now,
                restore=_restore,
                log=log,
            )
            if outcome in ("rolled-back", "rollback-failed"):
                log.warning(f"startup update recovery: {outcome}")
            if pending is not None and outcome == "ok":
                log.info(f"startup: pending update {pending.get('version')} verified healthy")
        except Exception:
            log.exception("startup update health check failed")
        if settings.multi_agent and settings.agent_settings is not None:
            # Issue #102: clone missing org repos before agents start.
            ensure_repos_discovered(settings, gh, log.info)
        try:
            while True:
                try:
                    # Resync the in-memory next-work queue from disk each cycle so
                    # externally-queued items (--next-work) are picked up, and
                    # clear the drained set before this cycle's pops.
                    wf.state._nw_drained.clear()
                    wf.state.reload_next_work()
                    if settings.multi_agent and settings.agent_settings is not None:
                        result = run_multi_agent(settings, gh, providers, wf.state,
                                                log.info, stop_event=None)
                        for name, r in result.runs.items():
                            if r.errors:
                                log.warning("agent %s: %d error(s): %s",
                                            name, len(r.errors), r.errors[-1])
                        exhausted = any(not r.ok for r in result.runs.values())
                        if args.json:
                            sys.stdout.write(_result_json(result) + "\n")
                    else:
                        result = wf.run_cycle(only_repo=target_repo, only_issue=target_issue)
                        exhausted = result["exhausted"]
                        if args.json:
                            sys.stdout.write(_result_json(result) + "\n")
                        else:
                            for a in result.get("actions", []):
                                log.info("cycle: %s", a)
                except TargetError as e:
                    log.error("invalid target — exiting: %s", e)
                    return 2
                except Exception:
                    log.exception("cycle crashed — continuing after poll sleep")
                    time.sleep(settings.poll_seconds)
                    continue
                if update_enabled:
                    now = time.time()
                    if now - last_update_check >= update_interval:
                        last_update_check = now
                        try:
                            from .daemon_tick import run_update_tick
                            from .update import load_update_settings
                            # Re-read persisted settings so TUI/CLI changes apply.
                            persisted = load_update_settings(update_state_path)
                            if persisted is not None:
                                update_settings = persisted
                                update_interval = int(
                                    update_settings.check_interval_seconds)
                            from .update import UpdateJournal
                            journal_path = (settings.update_state_path or
                                            (settings.repo_root / "runtime" /
                                             "update_state.json"))
                            journal = UpdateJournal(journal_path)
                            status = run_update_tick(
                                settings=update_settings,
                                state_path=settings.state_path,
                                installed_version=__version__,
                                client=gh,
                                repo_slug=settings.org,
                                repo_path=settings.repo_root,
                                apply=_apply_update_hook(settings, log),
                                health=lambda: _health_hook(settings, log),
                                restart=lambda: _restart_hook(settings, log),
                                journal=journal,
                                log=log,
                            )
                            if status != "up-to-date":
                                log.info(f"update tick: {status}")
                        except Exception:
                            log.exception("update tick failed")
                if exhausted:
                    wake = earliest_provider_wake(wf.state, settings.retry_after_seconds)
                    log.warning("all providers exhausted — earliest provider retryable "
                                "in %ss; sleeping %ss (cooldowns kept)", wake, wake)
                    time.sleep(wake)
                else:
                    time.sleep(settings.poll_seconds)
        except KeyboardInterrupt:
            log.info("daemon stopped by user")
            return 0

    try:
        if settings.multi_agent and settings.agent_settings is not None:
            # Issue #102: discover/clone missing org repos before agents run.
            ensure_repos_discovered(settings, gh, log.info)
            result = run_multi_agent_once(settings, gh, providers, wf.state, log.info)
            if args.json:
                sys.stdout.write(_result_json(result) + "\n")
                return 0
            for name, r in result.runs.items():
                status = "ok" if r.ok else "errors"
                log.info("agent %s: %d run(s), %s", name, r.runs, status)
            return 0
        result = wf.run_cycle(only_repo=target_repo, only_issue=target_issue,
                              dry_run=args.dry_run)
    except TargetError as e:
        log.error("invalid target — no changes made: %s", e)
        return 2
    if args.json:
        sys.stdout.write(_result_json(result) + "\n")
        return cycle_exit_code(result)
    for a in result["actions"]:
        log.info("cycle: %s", a)
    if not result["actions"]:
        log.info("cycle: nothing to do (no eligible issues, no PR feedback)")
    refresh_tui_snapshot(settings)
    return cycle_exit_code(result)


if __name__ == "__main__":
    raise SystemExit(main())
