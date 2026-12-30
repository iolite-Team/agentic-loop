"""Configuration loading for the agentic loop.

All settings come from the single ``.env`` file in the repo root
(gitignored) or the process environment. No third-party dotenv
dependency: the parser here covers the KEY=value shapes people
actually write (``export`` prefix, quotes, comments).
"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path


def parse_env_text(text: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        if line.startswith("export "):
            line = line[7:].lstrip()
        if "=" not in line:
            continue
        key, value = line.split("=", 1)
        key = key.strip()
        value = value.strip()
        if len(value) >= 2 and value[0] == value[-1] and value[0] in "\"'":
            value = value[1:-1]
        if key:
            out[key] = value
    return out


def load_env(path: Path) -> dict[str, str]:
    try:
        return parse_env_text(path.read_text(encoding="utf-8", errors="replace"))
    except FileNotFoundError:
        return {}


def _int(env: dict, key: str, default: int) -> int:
    try:
        return int(env[key].strip())
    except (KeyError, ValueError, AttributeError):
        return default


def _bool(env: dict, key: str, default: bool) -> bool:
    v = env.get(key)
    if v is None:
        return default
    return v.strip().lower() in ("1", "true", "yes", "on")


DEFAULT_PROVIDER_ORDER = [
    "opencode-openrouter",
    "kilo-openrouter",
    "opencode-groq",
    "opencode-google",
    "opencode-opencode",
    "opencode-nvidia",
    "kilo-groq",
    "kilo-google",
    "opencode-crowllm",
]


@dataclass
class Settings:
    repo_root: Path
    env: dict[str, str] = field(default_factory=dict)
    org: str = "iolite-Team"
    home: Path = Path.home() / "iolite-Team"
    operator: str = ""  # GitHub login to ping; falls back to gh user / issue author
    merge_mode: str = "approved"  # approved | admin-bypass
    max_issues_per_cycle: int = 1
    max_repair_attempts: int = 2
    agent_timeout_seconds: int = 1800
    test_timeout_seconds: int = 600
    retry_after_seconds: int = 3600  # wait before retrying exhausted providers
    poll_seconds: int = 300  # daemon idle sleep between cycles
    provider_cooldown_seconds: int = 3600
    require_tests: bool = True
    min_issue_score: int = 4
    default_branch: str = "development"
    label_working: str = "agent:working"
    label_needs_info: str = "agent:needs-info"
    provider_order: list[str] = field(default_factory=lambda: list(DEFAULT_PROVIDER_ORDER))
    models: dict[str, str] = field(default_factory=dict)

    @property
    def runtime_dir(self) -> Path:
        return self.repo_root / "runtime"

    @property
    def state_path(self) -> Path:
        return self.runtime_dir / "state.json"

    @property
    def log_dir(self) -> Path:
        return self.runtime_dir / "logs"

    @classmethod
    def from_env(cls, repo_root: Path, env: dict[str, str] | None = None) -> "Settings":
        env = dict(env if env is not None else load_env(repo_root / ".env"))
        # Process environment wins over file values for the same key.
        merged = dict(env)
        for k, v in os.environ.items():
            if k.startswith(("LOOP_",)) or k in env:
                merged[k] = v
        home_raw = merged.get("LOOP_HOME", "").strip()
        home = Path(home_raw).expanduser() if home_raw else repo_root.resolve().parent
        order_raw = merged.get("LOOP_PROVIDER_ORDER", "").strip()
        order = [p.strip() for p in order_raw.split(",") if p.strip()] or list(DEFAULT_PROVIDER_ORDER)
        merge_mode = merged.get("LOOP_MERGE_MODE", "approved").strip().lower()
        if merge_mode not in ("approved", "admin-bypass"):
            merge_mode = "approved"
        models = {}
        for name in ("OPENROUTER", "GROQ", "GOOGLE", "OPENCODE", "NVIDIA", "CROWLLM"):
            v = merged.get(f"LOOP_MODEL_{name}", "").strip()
            if v:
                models[name] = v
        return cls(
            repo_root=repo_root,
            env=merged,
            org=merged.get("LOOP_ORG", "iolite-Team").strip() or "iolite-Team",
            home=home,
            operator=merged.get("LOOP_OPERATOR_GITHUB", "").strip(),
            merge_mode=merge_mode,
            max_issues_per_cycle=max(1, _int(merged, "LOOP_MAX_ISSUES_PER_CYCLE", 1)),
            max_repair_attempts=max(0, _int(merged, "LOOP_MAX_REPAIR_ATTEMPTS", 2)),
            agent_timeout_seconds=max(60, _int(merged, "LOOP_AGENT_TIMEOUT_SECONDS", 1800)),
            test_timeout_seconds=max(30, _int(merged, "LOOP_TEST_TIMEOUT_SECONDS", 600)),
            retry_after_seconds=max(60, _int(merged, "LOOP_RETRY_AFTER_SECONDS", 3600)),
            poll_seconds=max(10, _int(merged, "LOOP_POLL_SECONDS", 300)),
            provider_cooldown_seconds=max(60, _int(merged, "LOOP_PROVIDER_COOLDOWN_SECONDS", 3600)),
            require_tests=_bool(merged, "LOOP_REQUIRE_TESTS", True),
            min_issue_score=_int(merged, "LOOP_MIN_ISSUE_SCORE", 4),
            provider_order=order,
            models=models,
        )
