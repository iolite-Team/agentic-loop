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

from .defer import parse_defer_default
from .messages import DEFAULT_MESSAGES_TEXT, load_messages, parse_messages_text
from .update import UpdateSettings, normalize_interval
from .agent_settings import (DEFAULT_AGENT_SETTINGS_PATH, AgentSettingsError,
                            AgentSettingsFile, load_agent_settings)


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


# --- Per-activity provider routing -------------------------------------------
# Each activity lists providers in fallback order: the first available,
# non-exhausted provider wins; on quota/auth failure the next is tried.
# Weak models (e.g. groq) are deliberately only in text activities.
ACTIVITY_NAMES = ("coding", "repair", "pr_feedback", "comment_reply",
                  "issue_triage", "issue_creation")

# Per-agent work types. Each runs independently; only "worker" activity
# shows up in the shared activity feed.
WORK_TYPE_NAMES = ("conversation", "work", "work_checker",
                   "pr_checker", "triage", "worker", "logfix")

DEFAULT_ACTIVITIES_TEXT = """\
; Agentic loop — per-activity provider routing.
; One section per activity. Lines are providers in FALLBACK ORDER:
; the first available, non-exhausted provider is used; if its tokens
; run out (or it errors), the next line is tried, and so on.
; A line is a built provider name, optionally "= <model-id>" to
; override the model for this activity only. Aliases work too:
; groq, openrouter, google/gemini, nvidia, crowllm.
; Weak/cheap models are listed ONLY under text activities below —
; never under coding, repair, or pr_feedback.

[coding]
; Implementing an issue from scratch. Strong models only.
opencode-openrouter
kilo-openrouter
opencode-opencode
opencode-crowllm
opencode-nvidia
opencode-google

[repair]
; Fixing failing tests in code the loop just wrote. Strong models only.
opencode-openrouter
kilo-openrouter
opencode-opencode
opencode-crowllm
kilo-google
opencode-nvidia

[pr_feedback]
; Addressing review feedback that requires CODE changes. Strong only.
opencode-openrouter
kilo-openrouter
opencode-opencode
opencode-crowllm
opencode-nvidia
opencode-google

[comment_reply]
; Replying to comments/questions with TEXT only (no code edits).
; This is where the cheap models live.
opencode-groq
kilo-groq
opencode-ollama
opencode-google
opencode-openrouter

[issue_triage]
; Drafting "needs more detail" pings and other triage text. Cheap first.
opencode-groq
kilo-groq
opencode-ollama
opencode-google

[issue_creation]
; Drafting new issues (title/body) from a rough task note. Text task:
; best available first, cheap fallbacks after.
opencode-openrouter
opencode-groq
kilo-groq
opencode-ollama
opencode-google
"""


def parse_activities_text(text: str) -> dict[str, list[tuple[str, str]]]:
    """Parse activities.ini into {activity: [(provider_token, model_override)]}."""
    routes: dict[str, list[tuple[str, str]]] = {}
    current: str | None = None
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith(("#", ";")):
            continue
        if line.startswith("[") and line.endswith("]"):
            current = line[1:-1].strip().lower()
            routes.setdefault(current, [])
            continue
        if current is None:
            continue
        if line.lower().startswith("providers"):
            _, _, rest = line.partition("=")
            for tok in rest.split(","):
                tok = tok.strip()
                if tok:
                    routes[current].append((tok, ""))
            continue
        token, _, model = line.partition("=")
        token = token.strip()
        if token:
            routes[current].append((token, model.strip()))
    return routes


# Verified 2026-12-30 (see README provider-health notes): crowllm's free
# Nemotron shelf works with the operator key; nvidia/google are free-tier
# with rate limits; groq only fits small (text) prompts; kilo gateway works
# on its :free model after `kilo auth login`; openrouter key is at $0.
DEFAULT_PROVIDER_ORDER = [
    "opencode-crowllm",
    "opencode-nvidia",
    "opencode-google",
    "opencode-ollama",
    "kilo-google",
    "kilo-gateway",
    "opencode-groq",
    "opencode-opencode",
    "opencode-openrouter",
    "opencode-cerebras",
    "opencode-sambanova",
    "opencode-together",
    "opencode-huggingface",
    "opencode-mistral",
    "opencode-deepseek",
    "opencode-fireworks",
    "opencode-githubmodels",
    "opencode-siliconflow",
    "opencode-novita",
    "opencode-chutes",
    "opencode-hyperbolic",
]


def _update_settings_from_env(env: dict) -> UpdateSettings:
    from .update import normalize_interval
    enabled = _bool(env, "LOOP_AUTO_UPDATE", True)
    channel = env.get("LOOP_UPDATE_CHANNEL", "stable").strip().lower()
    if channel not in ("stable", "nightly", "dev"):
        channel = "stable"
    interval_raw = env.get("LOOP_UPDATE_CHECK_INTERVAL", "30m").strip()
    try:
        interval = normalize_interval(interval_raw)
    except ValueError:
        interval = 30 * 60
    pinned = env.get("LOOP_UPDATE_PIN_VERSION", "").strip() or None
    priority_raw = env.get("LOOP_UPDATE_CHANNEL_PRIORITY", "").strip()
    channel_priority = tuple(p.strip() for p in priority_raw.replace(",", " ").split() if p.strip()) or None
    repos_raw = env.get("LOOP_UPDATE_REPOS_TO_UPDATE", "").strip()
    repos_to_update = tuple(r for r in repos_raw.replace(",", " ").split() if r) or ()
    fix_commit = env.get("LOOP_UPDATE_FIX_COMMIT", "").strip() or None
    nightly_branch = env.get("LOOP_UPDATE_NIGHTLY_BRANCH", "nightly").strip() or "nightly"
    nightly_enabled = _bool(env, "LOOP_UPDATE_NIGHTLY_RELEASE", False)
    try:
        nightly_interval = normalize_interval(env.get("LOOP_UPDATE_NIGHTLY_INTERVAL", "24h"))
    except ValueError:
        nightly_interval = 24 * 3600
    return UpdateSettings(
        enabled=enabled,
        channel=channel,
        check_interval_seconds=interval,
        pinned_version=pinned,
        channel_priority=channel_priority or ("stable", "nightly", "dev"),
        nightly_branch=nightly_branch,
        repos_to_update=repos_to_update,
        fix_commit=fix_commit,
        nightly_release_enabled=nightly_enabled,
        nightly_interval_seconds=nightly_interval,
    )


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
    force_retries: int = 2  # in-process re-prompts when an agent run changes nothing / only defers
    agent_timeout_seconds: int = 1800
    test_timeout_seconds: int = 600
    retry_after_seconds: int = 3600  # wait before retrying exhausted providers
    poll_seconds: int = 300  # daemon idle sleep between cycles
    provider_cooldown_seconds: int = 3600
    require_tests: bool = True
    min_issue_score: int = 0  # 0 = no pre-gate: attempt every issue
    default_branch: str = "development"
    label_working: str = "agent:working"
    label_needs_info: str = "agent:needs-info"
    # Issue-routing policy (issue #22): operators may prefer or deprioritize
    # labels without changing the base safety rules (priority, deferral,
    # needs-info, agent state). Preferred (ordered) labels sort eligible
    # issues ahead of the rest; excluded ("least-preferred") labels make
    # matching issues ineligible for normal selection.
    label_preferred: list[str] = field(default_factory=list)
    label_least_preferred: list[str] = field(default_factory=list)
    provider_order: list[str] = field(default_factory=lambda: list(DEFAULT_PROVIDER_ORDER))
    models: dict[str, str] = field(default_factory=dict)
    activities_file: Path | None = None
    activity_routes: dict[str, list[tuple[str, str]]] = field(
        default_factory=lambda: parse_activities_text(DEFAULT_ACTIVITIES_TEXT))
    stale_assignee_days: int = 7  # reassign other people's untouched issues after this long
    housekeeping: bool = True  # when no work: finish my PRs, close stale issues, seed backlog
    backlog: bool = True  # create new issues from the backlog repo's ROADMAP when idle
    backlog_repo: str = "iolite"  # repo whose docs/ROADMAP.md seeds new issues
    backlog_max_open: int = 8  # don't seed a backlog issue if this many are already open
    stale_needs_info_days: int = 14  # close needs-info issues unanswered this long
    label_deferred: str = "agent:deferred"
    defer_default_seconds: int = 86400  # LOOP_DEFER_DEFAULT ("24h")
    handoff_timeout_seconds: int = 86400  # LOOP_HANDOFF_TIMEOUT_SECONDS: queued handoff TTL
    auto_defer: bool = True  # defer after repeated coding failures
    # Per-agent work type counts (default one of each except workers).
    work_type_counts: dict = field(default_factory=lambda: {
        "conversation": 1, "work": 1, "work_checker": 1, "pr_checker": 1,
        "triage": 1, "worker": 3})
    work_checker_interval_seconds: int = 600
    repo_discovery_script: str = "scripts/discover_repos.py"
    # Per-agent runtime settings (issue #103): an optional INI file declaring
    # the agents the loop runs (work type, models per work type, per-answer
    # timeout, run limit, ...). When set/valid, the daemon runs multiple
    # agents concurrently instead of the classic single cycle.
    agent_settings_file: Path | None = None
    multi_agent: bool = False
    agent_settings: AgentSettingsFile | None = None
    agent_settings_error: str | None = None
    # Issue #101: work types allowed to publish the shared activity feed.
    # Non-worker agents still run but don't overwrite the feed with their
    # activity/provider. Defaults to ("worker",).
    feed_work_types: tuple[str, ...] = ("worker",)
    # Set per-agent by multi_agent.build_agent_workflow; when set, the
    # workflow only publishes the shared feed for feed work types.
    agent_work_type: str | None = None
    max_agent_failures: int = 3  # failures before auto-defer kicks in
    # If the picked issue can't be done right now (agent failure, no changes),
    # move on to the next issue instead of ending the cycle; retry the failed
    # one only after LOOP_FAILED_RETRY_SECONDS.
    max_attempts_per_cycle: int = 5  # issue attempts (incl. failures) per cycle
    failed_retry_seconds: int = 3600  # cooldown before re-picking a failed issue
    # When false (default), _pick_issue does not skip issues for bookkeeping
    # reasons (already attempted this cycle, in a failure/deferral cooldown).
    allow_issue_skip: bool = False
    # Issue #68: per-agent worktree allocation. When an allocation path is
    # configured, each agent run gets its own worktree + branch; otherwise
    # the shared checkout is used (single-issue cycles unchanged).
    worktree_allocation: bool = True
    worktree_allocations: Path | None = None
    # Issue #78: safe self-update settings.
    updates: "UpdateSettings" = field(default_factory=UpdateSettings)
    update_state_path: Path | None = None
    # Issue #71: publish the bot's GitHub profile status from loop state.
    publish_github_status: bool = True
    messages_file: Path | None = None
    messages: dict[tuple[str, str], str] = field(
        default_factory=lambda: parse_messages_text(DEFAULT_MESSAGES_TEXT))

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
        if env is None:
            # Production path: values come from the repo's .env file, and the
            # real process environment wins over file values for the same key.
            merged = load_env(repo_root / ".env")
            for k, v in os.environ.items():
                if k.startswith(("LOOP_",)) or k in merged:
                    merged[k] = v
        else:
            # An explicit mapping is the complete environment (unit tests and
            # embedded callers); ambient LOOP_* variables must not leak in and
            # override the injected values, keeping callers hermetic.
            merged = dict(env)
        home_raw = merged.get("LOOP_HOME", "").strip()
        home = Path(home_raw).expanduser() if home_raw else repo_root.resolve().parent
        order_raw = merged.get("LOOP_PROVIDER_ORDER", "").strip()
        order = [p.strip() for p in order_raw.split(",") if p.strip()] or list(DEFAULT_PROVIDER_ORDER)
        merge_mode = merged.get("LOOP_MERGE_MODE", "approved").strip().lower()
        if merge_mode not in ("approved", "admin-bypass"):
            merge_mode = "approved"
        models = {}
        for name in ("OPENROUTER", "GROQ", "GOOGLE", "OPENCODE", "NVIDIA", "CROWLLM", "OLLAMA",
                     "CEREBRAS", "SAMBANOVA", "TOGETHER", "HUGGINGFACE", "MISTRAL",
                     "DEEPSEEK", "FIREWORKS", "GITHUB_MODELS", "KILO_GATEWAY",
                     "SILICONFLOW", "NOVITA", "CHUTES", "HYPERBOLIC"):
            v = merged.get(f"LOOP_MODEL_{name}", "").strip()
            if v:
                models[name] = v
        # Activity routes: activities.ini (or LOOP_ACTIVITIES_FILE), then
        # LOOP_ACTIVITY_<NAME>=provider1,provider2 env overrides win.
        ini_raw = merged.get("LOOP_ACTIVITIES_FILE", "").strip()
        if ini_raw:
            ini_path = Path(ini_raw).expanduser()
            if not ini_path.is_absolute():
                ini_path = repo_root / ini_path
        else:
            ini_path = repo_root / "activities.ini"
        if ini_path.exists():
            routes = parse_activities_text(ini_path.read_text(encoding="utf-8", errors="replace"))
            activities_file: Path | None = ini_path
        else:
            routes = parse_activities_text(DEFAULT_ACTIVITIES_TEXT)
            activities_file = None
        for act in ACTIVITY_NAMES:
            override = merged.get(f"LOOP_ACTIVITY_{act.upper()}", "").strip()
            if override:
                routes[act] = [(tok.strip(), "") for tok in override.split(",") if tok.strip()]
        messages, messages_file = load_messages(
            repo_root, merged.get("LOOP_MESSAGES_FILE", "").strip())
        # Per-agent settings (issue #103): an INI file declaring the agents the
        # loop runs. Multi-agent mode is ON BY DEFAULT whenever a settings
        # file is present (the default agent_settings.ini, or an explicit
        # LOOP_AGENT_SETTINGS_FILE); set LOOP_MULTI_AGENT=0 to force the
        # classic single cycle. The file is also the source of the fleet
        # (counts/expanded agents) and per-agent basic data. An invalid file
        # is reported via settings.agent_settings_error rather than crashing
        # startup so the classic single-cycle mode still works.
        agent_settings_file = repo_root / DEFAULT_AGENT_SETTINGS_PATH
        explicit = merged.get("LOOP_AGENT_SETTINGS_FILE", "").strip()
        if explicit:
            agent_settings_file = Path(explicit).expanduser()
            if not agent_settings_file.is_absolute():
                agent_settings_file = repo_root / agent_settings_file
        # Default: multi-agent when a settings file exists. The example
        # agent_settings.ini ships in the repo, so multi-agent is on by
        # default; LOOP_MULTI_AGENT=0 opts back into the single cycle.
        multi_agent = _bool(merged, "LOOP_MULTI_AGENT",
                           agent_settings_file.exists() or bool(explicit))
        feed_work_types = tuple(
            t.strip() for t in merged.get("LOOP_FEED_WORK_TYPES", "worker").split(",")
            if t.strip()) or ("worker",)
        unknown_feed = [w for w in feed_work_types if w not in WORK_TYPE_NAMES]
        if unknown_feed:
            # Bad feed work type: ignore the override and keep the default.
            feed_work_types = ("worker",)
        agent_settings: AgentSettingsFile | None = None
        agent_settings_error: str | None = None
        if multi_agent:
            try:
                agent_settings = load_agent_settings(agent_settings_file)
            except (AgentSettingsError, OSError) as exc:
                agent_settings_error = str(exc)
                multi_agent = False
        # Issue #68: default the allocation registry so the multi-agent fleet
        # runs each agent in its own worktree (parallel, isolated). Single-issue
        # cycles keep the shared checkout unless LOOP_WORKTREE_ALLOCATIONS is
        # set explicitly. The path matches cli/tui's display default.
        worktree_allocation = _bool(merged, "LOOP_WORKTREE_ALLOCATION", True)
        alloc_raw = merged.get("LOOP_WORKTREE_ALLOCATIONS", "").strip()
        if alloc_raw:
            worktree_allocations: Path | None = Path(alloc_raw).expanduser()
        elif worktree_allocation and multi_agent:
            worktree_allocations = repo_root / "runtime" / "worktree_allocations.json"
        else:
            worktree_allocations = None
        return cls(
            repo_root=repo_root,
            env=merged,
            org=merged.get("LOOP_ORG", "iolite-Team").strip() or "iolite-Team",
            home=home,
            operator=merged.get("LOOP_OPERATOR_GITHUB", "").strip(),
            merge_mode=merge_mode,
            max_issues_per_cycle=max(1, _int(merged, "LOOP_MAX_ISSUES_PER_CYCLE", 1)),
            max_repair_attempts=max(0, _int(merged, "LOOP_MAX_REPAIR_ATTEMPTS", 2)),
            force_retries=max(0, _int(merged, "LOOP_FORCE_RETRIES", 2)),
            agent_timeout_seconds=max(60, _int(merged, "LOOP_AGENT_TIMEOUT_SECONDS", 1800)),
            test_timeout_seconds=max(30, _int(merged, "LOOP_TEST_TIMEOUT_SECONDS", 600)),
            retry_after_seconds=max(60, _int(merged, "LOOP_RETRY_AFTER_SECONDS", 3600)),
            poll_seconds=max(10, _int(merged, "LOOP_POLL_SECONDS", 300)),
            provider_cooldown_seconds=max(60, _int(merged, "LOOP_PROVIDER_COOLDOWN_SECONDS", 3600)),
            require_tests=_bool(merged, "LOOP_REQUIRE_TESTS", True),
            min_issue_score=_int(merged, "LOOP_MIN_ISSUE_SCORE", 0),
            provider_order=order,
            models=models,
            activities_file=activities_file,
            activity_routes=routes,
            stale_assignee_days=max(1, _int(merged, "LOOP_STALE_ASSIGNEE_DAYS", 7)),
            housekeeping=_bool(merged, "LOOP_HOUSEKEEPING", True),
            backlog=_bool(merged, "LOOP_BACKLOG", True),
            backlog_repo=merged.get("LOOP_BACKLOG_REPO", "iolite").strip() or "iolite",
            backlog_max_open=max(1, _int(merged, "LOOP_BACKLOG_MAX_OPEN", 8)),
            stale_needs_info_days=max(1, _int(merged, "LOOP_STALE_NEEDS_INFO_DAYS", 14)),
            label_deferred=merged.get("LOOP_LABEL_DEFERRED", "agent:deferred").strip() or "agent:deferred",
            label_preferred=[l.strip() for l in merged.get("LOOP_LABEL_PREFERRED", "").split(",") if l.strip()],
            label_least_preferred=[l.strip() for l in merged.get("LOOP_LABEL_LEAST_PREFERRED", "").split(",") if l.strip()],
            defer_default_seconds=parse_defer_default(merged.get("LOOP_DEFER_DEFAULT", "24h")),
            handoff_timeout_seconds=max(60, _int(merged, "LOOP_HANDOFF_TIMEOUT_SECONDS", 86400)),
            auto_defer=_bool(merged, "LOOP_AUTO_DEFER", True),
            max_agent_failures=max(1, _int(merged, "LOOP_MAX_AGENT_FAILURES", 3)),
            max_attempts_per_cycle=max(1, _int(merged, "LOOP_MAX_ATTEMPTS_PER_CYCLE", 5)),
            failed_retry_seconds=max(1, _int(merged, "LOOP_FAILED_RETRY_SECONDS", 3600)),
            allow_issue_skip=_bool(merged, "LOOP_ALLOW_ISSUE_SKIP", False),
            worktree_allocation=worktree_allocation,
            worktree_allocations=worktree_allocations,
            updates=_update_settings_from_env(merged),
            messages_file=messages_file,
            messages=messages,
            agent_settings_file=agent_settings_file,
            multi_agent=multi_agent,
            agent_settings=agent_settings,
            agent_settings_error=agent_settings_error,
            feed_work_types=feed_work_types,
        )
