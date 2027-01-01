"""Per-agent runtime settings (agent_settings.ini).

An easy-to-edit INI file that declares every agent the loop runs and how
each one behaves. One section per agent under ``[agents]``:

    [agents.coder]
    work_type = work                     ; conversation|work|work_checker|
                                         ; pr_checker|worker (or a comma list)
    models = work=opencode,kilo;pr_checker=kilo
                                         ; per-work-type provider chain override
                                         ; (optional; empty = activities.ini)
    timeout_seconds = 1800               ; time per answer/action
    max_runs = 5                         ; runs before the agent ends its work
    interval_seconds = 0                 ; delay between runs (0 = ASAP)
    enabled = true
    concurrency = 1                      ; parallel slots for this agent

``max_runs`` is how many work runs the agent performs before it ends its
work and yields; ``0`` (the default) means it keeps running until stopped.
``models`` maps a work type/activity to a provider chain (same syntax as
activities.ini, comma-separated fallback order). Empty or absent models
falls back to the loop's activity routes.

The file is optional: when it is absent (or ``LOOP_MULTI_AGENT=0``) the
loop runs the classic single-cycle behaviour.
"""
from __future__ import annotations

import configparser
from dataclasses import dataclass, field
from pathlib import Path

# Mirrors config.WORK_TYPE_NAMES (defined here to avoid a circular import:
# config imports this module).
WORK_TYPE_NAMES = ("conversation", "work", "work_checker", "pr_checker", "worker")

DEFAULT_AGENT_SETTINGS_PATH = "agent_settings.ini"


class AgentSettingsError(Exception):
    """Raised when the agent settings file cannot be read or parsed."""


@dataclass
class Agent:
    """One configured agent."""

    name: str
    work_types: tuple[str, ...]
    models: dict[str, str] = field(default_factory=dict)  # work_type -> provider chain
    timeout_seconds: int | None = None  # None = use the loop default
    max_runs: int = 0  # 0 = unlimited (keeps running until stopped)
    interval_seconds: int = 0
    enabled: bool = True
    concurrency: int = 1

    @property
    def primary_work_type(self) -> str:
        return self.work_types[0]


@dataclass
class AgentSettingsFile:
    path: Path
    agents: list[Agent]

    def get(self, name: str) -> Agent | None:
        for agent in self.agents:
            if agent.name == name:
                return agent
        return None


def _parse_int(value: str, key: str, agent: str) -> int:
    try:
        return int(str(value).strip())
    except (TypeError, ValueError):
        raise AgentSettingsError(
            f"agent {agent!r}: {key} must be an integer, got {value!r}")


def _parse_bool(value: str, key: str, agent: str) -> bool:
    v = str(value).strip().lower()
    if v in ("1", "true", "yes", "on"):
        return True
    if v in ("0", "false", "no", "off"):
        return False
    raise AgentSettingsError(
        f"agent {agent!r}: {key} must be a boolean, got {value!r}")


def _parse_models(value: str, agent: str) -> dict[str, str]:
    """Parse ``work_type=provider,provider;work_type2=...`` overrides."""
    models: dict[str, str] = {}
    for chunk in value.split(";"):
        chunk = chunk.strip()
        if not chunk:
            continue
        work_type, _, chain = chunk.partition("=")
        work_type = work_type.strip()
        chain = chain.strip()
        if not work_type:
            raise AgentSettingsError(
                f"agent {agent!r}: models entry has empty work type: {chunk!r}")
        if not chain:
            raise AgentSettingsError(
                f"agent {agent!r}: models entry for {work_type!r} has no provider")
        if work_type not in WORK_TYPE_NAMES:
            raise AgentSettingsError(
                f"agent {agent!r}: models has unknown work type {work_type!r} "
                f"(expected one of: {', '.join(WORK_TYPE_NAMES)})")
        models[work_type] = chain
    return models


def parse_agent_settings_text(text: str, path: Path | None = None) -> AgentSettingsFile:
    """Parse agent_settings.ini text into an :class:`AgentSettingsFile`."""
    cp = configparser.ConfigParser(
        interpolation=None,
        strict=False,
        inline_comment_prefixes=("#", ";"),
        comment_prefixes=("#", ";"),
    )
    cp.optionxform = str
    try:
        cp.read_string(text)
    except configparser.Error as exc:
        raise AgentSettingsError(f"could not parse agent settings: {exc}") from exc

    if not cp.has_section("agents"):
        raise AgentSettingsError("agent settings file has no [agents] section")

    agents: list[Agent] = []
    for section in cp.sections():
        # Support both the grouped form [agents.<name>] and a flat
        # [<name>] under the optional [agents] header.
        if section == "agents":
            continue
        name = section[len("agents."):] if section.startswith("agents.") else section
        name = name.strip()
        if not name:
            raise AgentSettingsError("agent section has an empty name")
        if cp.get(section, "work_type", fallback="").strip():
            work_types = tuple(
                t.strip() for t in cp.get(section, "work_type").split(",") if t.strip()
            )
        else:
            # Fall back to "work" so a minimal [agents.x] section is usable.
            work_types = ("work",)
        unknown = [w for w in work_types if w not in WORK_TYPE_NAMES]
        if unknown:
            raise AgentSettingsError(
                f"agent {name!r}: unknown work type(s) {', '.join(unknown)} "
                f"(expected one of: {', '.join(WORK_TYPE_NAMES)})")

        models_raw = cp.get(section, "models", fallback="")
        models = _parse_models(models_raw, name) if models_raw.strip() else {}

        timeout_raw = cp.get(section, "timeout_seconds", fallback="").strip()
        timeout = _parse_int(timeout_raw, "timeout_seconds", name) if timeout_raw else None

        max_runs_raw = cp.get(section, "max_runs", fallback="0").strip()
        max_runs = _parse_int(max_runs_raw, "max_runs", name)
        if max_runs < 0:
            raise AgentSettingsError(f"agent {name!r}: max_runs must be >= 0")

        interval_raw = cp.get(section, "interval_seconds", fallback="0").strip()
        interval = _parse_int(interval_raw, "interval_seconds", name)
        if interval < 0:
            raise AgentSettingsError(f"agent {name!r}: interval_seconds must be >= 0")

        concurrency_raw = cp.get(section, "concurrency", fallback="1").strip()
        concurrency = _parse_int(concurrency_raw, "concurrency", name)
        if concurrency < 1:
            raise AgentSettingsError(f"agent {name!r}: concurrency must be >= 1")

        enabled = _parse_bool(
            cp.get(section, "enabled", fallback="true"), "enabled", name)

        agents.append(Agent(
            name=name,
            work_types=work_types,
            models=models,
            timeout_seconds=timeout,
            max_runs=max_runs,
            interval_seconds=interval,
            enabled=enabled,
            concurrency=concurrency,
        ))

    if not agents:
        raise AgentSettingsError("agent settings file has no agents under [agents]")
    return AgentSettingsFile(path=path or Path(DEFAULT_AGENT_SETTINGS_PATH), agents=agents)


def load_agent_settings(path: Path) -> AgentSettingsFile:
    """Load and parse ``agent_settings.ini`` from ``path``."""
    path = Path(path)
    try:
        text = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise AgentSettingsError(f"could not read {path}: {exc}") from exc
    return parse_agent_settings_text(text, path=path)