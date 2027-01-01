"""Run multiple agents concurrently, each with its own settings from
``agent_settings.ini``.

The scheduler is deliberately transport-agnostic: the caller supplies a
``work_fn(agent) -> int`` that performs one work run for an agent (for the
loop, that is a workflow cycle). The scheduler:

* runs every enabled agent in its own worker task (bounded by a global
  worker pool so the process cannot spawn unbounded threads),
* stops an agent after ``agent.max_runs`` runs (0 = until stopped),
* waits ``agent.interval_seconds`` between an agent's runs,
* propagates a shared ``threading.Event`` to stop everything (e.g. SIGINT),
* collects per-agent results and never lets one agent's failure kill the
  others.

The per-answer timeout is the caller's responsibility (``work_fn`` gets the
agent so it can pass ``agent.timeout_seconds`` down).
"""
from __future__ import annotations

import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from typing import Callable, Iterable

from .agent_settings import Agent

WorkFn = Callable[[Agent], int]


@dataclass
class AgentRunResult:
    agent: str
    runs: int = 0
    errors: list[str] = field(default_factory=list)
    stopped: bool = False

    @property
    def ok(self) -> bool:
        return not self.errors


@dataclass
class RunnerResult:
    runs: dict[str, AgentRunResult] = field(default_factory=dict)


class AgentRunner:
    def __init__(self, work_fn: WorkFn, stop_event: threading.Event | None = None,
                 max_workers: int | None = None):
        self._work_fn = work_fn
        self._stop = stop_event or threading.Event()
        self._max_workers = max_workers

    def _run_agent(self, agent: Agent, results: dict[str, AgentRunResult],
                   lock: threading.Lock) -> None:
        runs = 0
        try:
            while not self._stop.is_set():
                if agent.max_runs and runs >= agent.max_runs:
                    break
                try:
                    self._work_fn(agent)
                except Exception as exc:  # one agent must not kill the rest
                    with lock:
                        results[agent.name].errors.append(str(exc))
                runs += 1
                with lock:
                    results[agent.name].runs = runs
                if agent.interval_seconds:
                    # Sleep in slices so a stop event is honoured promptly.
                    deadline = time.monotonic() + agent.interval_seconds
                    while not self._stop.is_set() and time.monotonic() < deadline:
                        time.sleep(min(0.1, max(0.0, deadline - time.monotonic())))
        finally:
            with lock:
                results[agent.name].stopped = self._stop.is_set()

    def run(self, agents: Iterable[Agent]) -> RunnerResult:
        agents = [a for a in agents if a.enabled]
        if not agents:
            return RunnerResult()
        max_workers = self._max_workers or len(agents)
        max_workers = max(1, min(max_workers, len(agents)))
        results: dict[str, AgentRunResult] = {a.name: AgentRunResult(a.name) for a in agents}
        lock = threading.Lock()
        with ThreadPoolExecutor(max_workers=max_workers,
                               thread_name_prefix="agent") as pool:
            futures = [pool.submit(self._run_agent, a, results, lock) for a in agents]
            for fut in futures:
                fut.result()  # exceptions are captured inside _run_agent
        return RunnerResult(runs=results)


def run_agents(agents: Iterable[Agent], work_fn: WorkFn,
               stop_event: threading.Event | None = None,
               max_workers: int | None = None) -> RunnerResult:
    """Convenience wrapper: build a runner and run ``agents`` to completion."""
    return AgentRunner(work_fn, stop_event=stop_event, max_workers=max_workers).run(agents)