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
import threading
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
        entries = [(tok.strip(), "") for tok in chain.split(",") if tok.strip()]
        for activity in WORK_TYPE_ACTIVITIES.get(work_type, ()):
            routes[activity] = entries
    return routes


def build_agent_workflow(settings: Settings, gh: GitHub, providers: list[Provider],
                        state: State, agent: Agent, log) -> Workflow:
    """A Workflow for ``agent`` with its model chains and timeout applied."""
    overrides = dict(settings.activity_routes)
    if agent.models:
        overrides = _agent_activity_routes(overrides, agent)
    agent_settings = dataclasses.replace(
        settings,
        activity_routes=overrides,
        agent_timeout_seconds=(agent.timeout_seconds
                              or settings.agent_timeout_seconds),
    )
    return Workflow(agent_settings, gh, providers, state,
                    log=lambda msg: log(msg))


def run_multi_agent(settings: Settings, gh: GitHub, providers: list[Provider],
                   state: State, log, stop_event: threading.Event | None = None,
                   max_workers: int | None = None) -> RunnerResult:
    """Run every enabled agent from ``settings.agent_settings`` concurrently."""
    if settings.agent_settings is None:
        raise RuntimeError("no agent settings loaded")
    lock = threading.Lock()

    def work_fn(agent: Agent) -> int:
        # Serialize cycles so shared provider cooldowns/state stay consistent.
        with lock:
            wf = build_agent_workflow(settings, gh, providers, state, agent, log)
            result = wf.run_cycle()
        return len(result.get("actions", []))

    runner = AgentRunner(work_fn, stop_event=stop_event, max_workers=max_workers)
    return runner.run(settings.agent_settings.agents)


def run_multi_agent_once(settings: Settings, gh: GitHub, providers: list[Provider],
                   state: State, log, max_workers: int | None = None) -> RunnerResult:
    """Run each configured agent exactly one cycle (used by ``--once``)."""
    if settings.agent_settings is None:
        raise RuntimeError("no agent settings loaded")
    # Cap every agent to a single run for --once.
    one_shot = dataclasses.replace(
        settings.agent_settings,
        agents=[dataclasses.replace(a, max_runs=1) for a in settings.agent_settings.agents],
    )
    original = settings.agent_settings
    try:
        settings.agent_settings = one_shot
        return run_multi_agent(settings, gh, providers, state, log,
                              max_workers=max_workers)
    finally:
        settings.agent_settings = original