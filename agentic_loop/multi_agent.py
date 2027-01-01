"""Wire ``agent_settings.ini`` into the daemon: run multiple agents, each
with its own work type, provider/model chain, per-answer timeout and run
limit (issue #103 / #100).

Cycles share the loop's provider cooldowns/state, so cycles are serialized
with a lock (true per-agent parallelism needs per-agent state + worktrees,
tracked in #100). Configuration is fully per-agent: models, timeout and
the run limit (``max_runs``) come from the agent's settings.
"""
from __future__ import annotations

import dataclasses
import os
import subprocess
import sys
import threading
from pathlib import Path
from typing import Callable

from .agent_runner import AgentRunner, RunnerResult
from .agent_settings import Agent, AgentSettingsFile
from .config import Settings
from .github import GitHub
from .providers import Provider
from .state import State
from .workflow import Workflow

# Map a work type to the activities it drives. Providers/models override
# these activities when the agent declares ``models``.
WORK_TYPE_ACTIVITIES: dict[str, tuple[str, ...]] = {
    "conversation": ("comment_reply", "issue_triage"),
    "work": ("coding", "repair"),
    "work_checker": ("repair", "pr_feedback"),
    "pr_checker": ("pr_feedback",),
    "triage": ("issue_triage", "issue_creation"),
    "worker": ("coding", "repair", "pr_feedback"),
}


def _agent_activity_routes(base: dict[str, list[tuple[str, str]]],
                          agent: Agent) -> dict[str, list[tuple[str, str]]]:
    """Copy of ``base`` with the agent's ``models`` overrides applied."""
    routes = {k: list(v) for k, v in base.items()}
    for work_type in agent.work_types:
        chain = agent.models.get(work_type)
        if not chain:
            continue
        entries: list[tuple[str, str]] = []
        for tok in chain.split(","):
            tok = tok.strip()
            if not tok:
                continue
            # Support "provider=model" per-entry overrides (e.g.
            # opencode-nvidia=nvidia/nvidia/nemotron-...).
            token, _, model = tok.partition("=")
            entries.append((token.strip(), model.strip()))
        for activity in WORK_TYPE_ACTIVITIES.get(work_type, ()):
            routes[activity] = entries
    return routes


def build_agent_workflow(settings: Settings, gh: GitHub, providers: list[Provider],
                        state: State, agent: Agent, log) -> Workflow:
    """A Workflow for ``agent`` with its model chains, timeout and feed role."""
    overrides = dict(settings.activity_routes)
    if agent.models:
        overrides = _agent_activity_routes(overrides, agent)
    agent_settings = dataclasses.replace(
        settings,
        activity_routes=overrides,
        agent_timeout_seconds=(agent.timeout_seconds
                              or settings.agent_timeout_seconds),
        agent_work_type=agent.primary_work_type,
    )
    return Workflow(agent_settings, gh, providers, state,
                    log=lambda msg: log(msg))


def build_agents(settings: Settings) -> list[Agent]:
    """Concrete agent fleet: explicit agents plus any work-type counts."""
    if settings.agent_settings is None:
        return []
    from .agent_settings import build_fleet
    defaults = dict(getattr(settings, "work_type_counts", {}) or {})
    return build_fleet(settings.agent_settings, default_counts=defaults)


def ensure_repos_discovered(settings: Settings, gh, log,
                           dry_run: bool = False) -> list[str]:
    """Clone any missing org repos before agents run (issue #102).

    Uses the configured ``repo_discovery_script`` when present, else the
    loop's built-in ``sync_repos`` (clone missing / ff-pull clean).
    """
    actions: list[str] = []
    script = getattr(settings, "repo_discovery_script", None)
    repo_path = getattr(settings, "repo_root", None)
    if script and repo_path is not None:
        script_path = Path(script)
        if not script_path.is_absolute():
            script_path = repo_path / script_path
        if script_path.exists():
            # Run .py files with the interpreter; other scripts (with a
            # shebang) are executed directly. Never let discovery break the loop.
            if script_path.suffix == ".py":
                cmd = [sys.executable, str(script_path)]
            else:
                cmd = [str(script_path)]
            try:
                r = subprocess.run(
                    cmd + [settings.org, str(settings.home)],
                    capture_output=True, text=True, timeout=600)
                for line in (r.stdout or "").splitlines():
                    if line.strip():
                        actions.append(line.strip())
                if r.returncode != 0:
                    log(f"repo discovery exited {r.returncode}: "
                        f"{(r.stderr or '')[-300:]}")
            except Exception as e:  # discovery must never break the loop
                log(f"repo discovery failed (continuing): {e}")
            return actions
    # Fallback: built-in sync (clones missing, pulls clean).
    try:
        from .github import sync_repos
        actions = sync_repos(settings.home, settings.org, gh, dry_run, log)
    except Exception as e:
        log(f"repo discovery failed (continuing): {e}")
    return actions


def run_multi_agent(settings: Settings, gh: GitHub, providers: list[Provider],
                   state: State, log, stop_event: threading.Event | None = None,
                   max_workers: int | None = None) -> RunnerResult:
    """Run every enabled agent from ``settings.agent_settings`` concurrently."""
    if settings.agent_settings is None:
        raise RuntimeError("no agent settings loaded")
    lock = threading.Lock()
    # The review/PR-feedback agent must not be starved by long coding agents:
    # give it its own lock so PRs still get reviewed/merged while agents work.
    # It operates on PR branches (worktrees/shared checkout), and conflicts with
    # a coding agent in the same main checkout are retried on the next cycle.
    review_lock = threading.Lock()

    def _is_isolated_lock_agent(agent: "Agent") -> bool:
        name = getattr(agent, "name", "") or ""
        tasks = getattr(agent, "tasks", None) or []
        if isinstance(tasks, str):
            tasks = [tasks]
        # review (PR feedback/merge) and logfix (log scan/self-fix) get their own
        # lock so they are never starved behind the ASAP coding workers that share
        # the global lock. logfix otherwise can miss its whole interval while a
        # coding agent holds the global lock, delaying self-fixes.
        return name in ("review", "logfix") or any(
            t in ("pr_feedback", "pr_checker", "work_checker", "logfix") for t in tasks)

    def work_fn(agent: Agent) -> int:
        # Serialize cycles so shared provider cooldowns/state stay consistent.
        # review/logfix use their own lock so PR handling and log self-fixes are
        # never blocked behind a long coding run.
        lock_for = review_lock if _is_isolated_lock_agent(agent) else lock
        with lock_for:
            wf = build_agent_workflow(settings, gh, providers, state, agent, log)
            result = wf.run_cycle()
        actions = result.get("actions", [])
        if actions:
            preview = "; ".join(str(a)[:160] for a in actions[:8])
            if len(actions) > 8:
                preview += f"; … (+{len(actions) - 8} more)"
            log("agent %s: cycle produced %d action(s): %s",
                agent.name, len(actions), preview)
        else:
            log("agent %s: cycle produced no actions (idle/blocked)",
                agent.name)
        return len(actions)

    runner = AgentRunner(work_fn, stop_event=stop_event, max_workers=max_workers)
    return runner.run(build_agents(settings))


def run_multi_agent_once(settings: Settings, gh: GitHub, providers: list[Provider],
                   state: State, log, max_workers: int | None = None) -> RunnerResult:
    """Run each configured agent exactly one cycle (used by ``--once``)."""
    if settings.agent_settings is None:
        raise RuntimeError("no agent settings loaded")
    # Cap every agent to a single run for --once.
    one_shot = dataclasses.replace(
        settings.agent_settings,
        agents=[dataclasses.replace(a, max_runs=1) for a in build_agents(settings)],
    )
    original = settings.agent_settings
    try:
        settings.agent_settings = one_shot
        return run_multi_agent(settings, gh, providers, state, log,
                              max_workers=max_workers)
    finally:
        settings.agent_settings = original