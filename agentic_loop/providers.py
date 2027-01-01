"""Agent provider chain: opencode + kilo CLIs over the .env API keys.

Each provider is (agent CLI x model provider). Providers are built only
when their API key is present in .env and their CLI binary exists.
When an agent run fails with quota/rate-limit/auth errors the provider
is marked exhausted (see state.py) and the next provider in the chain
is tried — the daemon keeps going until every provider is exhausted,
then sleeps LOOP_RETRY_AFTER_SECONDS and retries from the top.
"""
from __future__ import annotations

import json
import re
import shutil
import subprocess
import urllib.request
from dataclasses import dataclass, field, replace
from pathlib import Path

from .config import Settings
from .secrets import redact_text, scrub_known

# Backwards-compatible name; the implementation now lives in secrets.py.
scrub = scrub_known

EXHAUSTION_RE = re.compile(
    r"rate.?limit|too many requests|"
    r"(?:\b(?:http|status|error|code|response)\b[^\n]{0,20}\b429\b|"
    r"\b429\b[^\n]{0,20}\b(?:too many|rate.?limit|error|status)\b)|"
    r"(?:exceeded|over|out of|no|reached)\s+(?:your\s+|the\s+|current\s+)?quota|"
    r"quota\s+(?:exceeded|limit|reached|error|exhausted)|"
    r"insufficient (credit|balance|funds|tokens?|quota)|"
    r"exceeded your current quota|"
    r"billing[^\n]{0,30}(?:limit|reached|exhausted|error|required)|"
    r"(?:error|failed)[^\n]{0,30}billing|payment required|"
    r"(?:\b(?:http|status|error|code|response)\b[^\n]{0,20}\b402\b|"
    r"\b402\b[^\n]{0,20}\b(?:payment|required|error)\b)|"
    r"free (usage )?limit|"
    r"usage limit|limit exceeded|tokens? exhausted|no credits?|out of (credits|tokens|quota)|"
    r"tokens per minute|\btpm\b|usage_limit|credits required|add credits",
    re.IGNORECASE,
)
DEAD_RE = re.compile(
    r"invalid (api )?key|invalid_api_key|unauthorized|\b401\b|\b403\b|authentication failed|"
    r"api key is not valid|key is not valid|api key is missing|key is missing|"
    r"provider not found|model not found|no such (provider|model)|model unavailable|"
    r"need to sign in|auth login",
    re.IGNORECASE,
)


# Normal test-run output can mention words like "quota"/"billing"/"rate limit"
# or a test count such as "Ran 429 tests in ..." without any provider failure.
# Ignore these harness summary/result lines before looking for provider errors.
_TEST_OUTPUT_LINE_RE = re.compile(
    r"^\s*(?:"
    r"Ran \d+ tests? in [\d.]+s"
    r"|OK(?:\s*\([^)]*\))?"
    r"|FAILED\s*\([^)]*\)"
    r"|test result: (?:ok|FAILED)\b.*"
    r"|Tests run:\s*\d+.*"
    r"|(?:Tests|Test Suites):\s+.*"
    r"|\d+ (?:tests?|examples?|specs?|passing|failing|passed|failed|skipped)\b.*"
    r"|(?:all\s+)?(?:tests?|checks?)\s+(?:passed|succeeded|ok)\b.*"
    r"|.*\b(?:tests?|checks?|suites?)\s+(?:passed|succeeded|ok)\b.*"
    r"|(?:test\S*|\S+ \([\w.]+\))\s+\.\.\.\s+"
    r"(?:ok|FAIL|ERROR|skipped(?:\s.*)?|expected failure|unexpected success)"
    r"|\S.*\s+\.\.\.\s+"
    r"(?:ok|FAIL|ERROR|skipped(?:\s.*)?|expected failure|unexpected success)"
    r"|[^\s]+::[^\s]+\s+(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\b.*"
    r"|(?:PASSED|FAILED|ERROR|SKIPPED|XFAIL|XPASS)\s+[^\s]+::.*"
    r"|test\S*\s+(?:passed|ok|failed)\b.*"
    r"|(?:✓|✔|✗|×)\s+.*"
    r"|--- (?:PASS|FAIL|SKIP):.*"
    r"|ok\s+\d+\s+-\s+.*"
    r"|ok\s+\S+\s+[\d.]+s\b.*"
    r"|PASS"
    r"|FAIL"
    r")\s*$",
    re.IGNORECASE,
)


def classify_failure(text: str) -> str | None:
    """Return 'exhausted', 'dead', or None for agent output text."""
    text = text or ""
    lines = [line for line in text.splitlines()
             if not _TEST_OUTPUT_LINE_RE.match(line)]
    meaningful = "\n".join(lines)
    if EXHAUSTION_RE.search(meaningful):
        return "exhausted"
    if DEAD_RE.search(meaningful):
        return "dead"
    return None


_RETRY_DELAY_RE = re.compile(r"retrydelay\D{0,6}(\d+)\s*s", re.IGNORECASE)
_RETRY_IN_RE = re.compile(
    r"(?:retry|try again|wait)\D{0,15}(\d+)\s*(second|minute|hour)s?\b", re.IGNORECASE)
_TRANSIENT_RE = re.compile(
    r"tokens per minute|\btpm\b|rate.?limit|\b429\b|resource.{0,25}exhausted|temporar",
    re.IGNORECASE)
_DAILY_RE = re.compile(
    r"\bdaily\b|per day|\b24 ?hours?\b|resets? (at|in|tomorrow)|free usage limit reached",
    re.IGNORECASE)


def classify_provider_cooldown(text: str, default: int = 3600) -> int:
    """Cooldown seconds for an exhausted provider, derived from the error.

    Transient limits (per-minute TPM, an explicit retryDelay) recover in
    minutes and must not be parked for an hour; daily/free-tier caps wait
    hours; unknown failures keep the configured default.
    """
    text = text or ""
    m = _RETRY_DELAY_RE.search(text)
    if m:
        return max(60, min(int(m.group(1)) * 3, 1800))
    m = _RETRY_IN_RE.search(text)
    if m:
        secs = int(m.group(1)) * {"second": 1, "minute": 60, "hour": 3600}[m.group(2).lower()]
        return max(60, min(secs * 2, 3600))
    if _DAILY_RE.search(text):
        return max(default, 6 * 3600)
    if _TRANSIENT_RE.search(text):
        return min(default, 300)
    return default


def default_prober(cli_name: str, cli_path: str) -> str:
    try:
        r = subprocess.run([cli_path, "run", "--help"], capture_output=True,
                           text=True, timeout=15)
        return (r.stdout or "") + (r.stderr or "")
    except Exception:
        return ""


def _fetch_crowllm_models(base_url: str) -> list[str]:
    req = urllib.request.Request(base_url.rstrip("/") + "/models",
                                   headers={"Accept": "application/json"})
    with urllib.request.urlopen(req, timeout=10) as resp:
        data = json.loads(resp.read().decode("utf-8", "replace"))
    return [str(m.get("id")) for m in data.get("data", []) if isinstance(m, dict) and m.get("id")]


_CROWLLM_FREE_HINTS = ("nemotron-3.5-super-vl", "deepseek", "nemotron-3-ultra",
                       "kimi", "glm", "qwen")
_CROWLLM_PAID_HINTS = ("claude-sonnet", "gpt-5", "gemini", "deepseek", "llama", "qwen", "kimi")


def resolve_crowllm_model(base_url: str, fetcher=None) -> str:
    """Pick a sensible chat model id from CrowLLM's catalogue.

    Free models first: operator keys are typically free-tier, and paid
    models come back as "This API key is not valid" (verified 2026-12-30
    — the key itself is fine for the `:free` shelf).
    """
    try:
        raw = (fetcher or _fetch_crowllm_models)(base_url)
        ids = [str(x.get("id")) if isinstance(x, dict) else str(x) for x in raw if x]
    except Exception:
        return ""
    if not ids:
        return ""
    free = [i for i in ids if i.lower().endswith(":free")]
    pool, hints = (free, _CROWLLM_FREE_HINTS) if free else (ids, _CROWLLM_PAID_HINTS)
    for hint in hints:
        for mid in pool:
            if hint in mid.lower():
                return mid
    return pool[0]


# name, cli, source key in .env, env vars to inject {target: source_key},
# model-settings key, default model, custom provider config (or None).
# Custom configs register OpenAI-compatible providers (opencode.json in the
# repo) because these CLIs' bundled catalogs don't include every provider —
# verified 2026-12-30: groq/google/openrouter/crowllm work via custom config;
# kilo has built-in groq/google but its custom-provider schema is broken.
# Model IDs verified against live catalogs on 2026-12-30; Ollama checked
# 2026-12-31 (local, no API key — provider is built whenever opencode is
# installed; the run fails fast and fails over if Ollama isn't running).
_GOOGLE_OPENAI_BASE = "https://generativelanguage.googleapis.com/v1beta/openai"
_GOOGLE_MODEL = "gemini-3.5-flash-lite"  # gemini-2.5-flash retired for new users
_GROQ_MODEL_ID = "openai/gpt-oss-120b"  # llama-3.3-70b-versatile retired

def _oc_custom(provider_key, name, base_url, api_key_env, models):
    """Custom OpenAI-compatible provider config for the opencode CLI."""
    return {"config_file": "opencode.json", "provider_key": provider_key,
            "npm": "@ai-sdk/openai-compatible", "name": name,
            "base_url": base_url, "api_key_env": api_key_env,
            "models": {short: {"id": mid, "name": mid}
                       for short, mid in models.items()}}


_SPECS = [
    # (name, cli, key_source, inject, model_key, default_model, custom)
    ("opencode-nvidia", "opencode", "buildNvidia",
     {"NVIDIA_API_KEY": "buildNvidia"}, "NVIDIA",
     "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", None),
    ("opencode-google", "opencode", "GEMINI_API_KEY",
     {"GEMINI_API_KEY": "GEMINI_API_KEY", "GOOGLE_API_KEY": "GEMINI_API_KEY",
      "GOOGLE_GENERATIVE_AI_API_KEY": "GEMINI_API_KEY"}, "GOOGLE",
     f"gg/{_GOOGLE_MODEL}",
     {"config_file": "opencode.json", "provider_key": "gg",
      "npm": "@ai-sdk/openai-compatible", "name": "Google",
      "base_url": _GOOGLE_OPENAI_BASE, "api_key_env": "GEMINI_API_KEY",
      "models": {_GOOGLE_MODEL: {"id": _GOOGLE_MODEL, "name": _GOOGLE_MODEL}}}),
    ("opencode-groq", "opencode", "GROQ_API_KEY",
     {"GROQ_API_KEY": "GROQ_API_KEY"}, "GROQ",
     "gq/gpt-oss-120b",
     {"config_file": "opencode.json", "provider_key": "gq",
      "npm": "@ai-sdk/openai-compatible", "name": "Groq",
      "base_url": "https://api.groq.com/openai/v1", "api_key_env": "GROQ_API_KEY",
      "models": {"gpt-oss-120b": {"id": _GROQ_MODEL_ID, "name": _GROQ_MODEL_ID}}}),
    ("opencode-opencode", "opencode", "OPENCODE_API_KEY",
     {"OPENCODE_API_KEY": "OPENCODE_API_KEY"}, "OPENCODE",
     "opencode/deepseek-v4.1-flash-free", None),
    ("kilo-google", "kilo", "GEMINI_API_KEY",
     {"GEMINI_API_KEY": "GEMINI_API_KEY", "GOOGLE_API_KEY": "GEMINI_API_KEY",
      "GOOGLE_GENERATIVE_AI_API_KEY": "GEMINI_API_KEY"}, "GOOGLE",
     f"google/{_GOOGLE_MODEL}", None),
    # Kilo's own gateway: needs `kilo auth login`, no .env key. Paid models
    # need credits; on a $0 balance only the :free model works (verified).
    ("kilo-gateway", "kilo", "", {}, "KILO_GATEWAY",
     "kilo/~recursive/flint-latest:free", None),
    # Ollama: local, completely free, no API key. OpenCode speaks Ollama
    # natively (no custom config). No .env key is required; the provider is
    # built whenever the opencode CLI is installed and fails over cleanly if
    # Ollama isn't running. Set OLLAMA_BASE_URL only if not localhost:11434.
    ("opencode-ollama", "opencode", "", {"OLLAMA_HOST": "OLLAMA_BASE_URL"}, "OLLAMA",
     "ollama/llama3.2", None),
    # Key currently exhausted ($0 per-key limit) — kept for when it's topped up.
    ("opencode-openrouter", "opencode", "OPENROUTER_API_KEY",
     {"OPENROUTER_API_KEY": "OPENROUTER_API_KEY"}, "OPENROUTER",
     "or/auto",
     {"config_file": "opencode.json", "provider_key": "or",
      "npm": "@ai-sdk/openai-compatible", "name": "OpenRouter",
      "base_url": "https://openrouter.ai/api/v1", "api_key_env": "OPENROUTER_API_KEY",
      "models": {"auto": {"id": "openrouter/auto", "name": "openrouter/auto"}}}),
    # Key currently invalid — kept for when it's replaced.
    ("opencode-crowllm", "opencode", "crowllm",
     {"CROWLLM_API_KEY": "crowllm"}, "CROWLLM", "", 
     {"config_file": "opencode.json", "provider_key": "crowllm",
      "npm": "@ai-sdk/openai-compatible", "name": "CrowLLM",
      "base_url": "https://crowllm.com/v1", "api_key_env": "CROWLLM_API_KEY",
      "models": {}}),
    # --- Additional free-tier / cheap OpenAI-compatible coding APIs ---
    # Each is built only when its key is present in .env (blank = skipped),
    # and every model is overridable via LOOP_MODEL_<KEY>. Defaults are
    # published free-tier models; verify against the provider's catalogue.
    ("opencode-cerebras", "opencode", "CEREBRAS_API_KEY",
     {"CEREBRAS_API_KEY": "CEREBRAS_API_KEY"}, "CEREBRAS",
     "cerebras/qwen-3-32b",
     _oc_custom("cerebras", "Cerebras", "https://api.cerebras.ai/v1",
                "CEREBRAS_API_KEY", {"qwen-3-32b": "qwen-3-32b"})),
    ("opencode-sambanova", "opencode", "SAMBANOVA_API_KEY",
     {"SAMBANOVA_API_KEY": "SAMBANOVA_API_KEY"}, "SAMBANOVA",
     "sambanova/DeepSeek-V3.1",
     _oc_custom("sambanova", "SambaNova", "https://api.sambanova.ai/v1",
                "SAMBANOVA_API_KEY", {"DeepSeek-V3.1": "DeepSeek-V3.1"})),
    ("opencode-together", "opencode", "TOGETHER_API_KEY",
     {"TOGETHER_API_KEY": "TOGETHER_API_KEY"}, "TOGETHER",
     "together/Qwen2.5-Coder-32B-Instruct",
     _oc_custom("together", "Together AI", "https://api.together.xyz/v1",
                "TOGETHER_API_KEY",
                {"Qwen2.5-Coder-32B-Instruct": "Qwen/Qwen2.5-Coder-32B-Instruct"})),
    ("opencode-huggingface", "opencode", "HF_TOKEN",
     {"HF_TOKEN": "HF_TOKEN"}, "HUGGINGFACE",
     "hf/Qwen2.5-Coder-32B-Instruct",
     _oc_custom("hf", "Hugging Face", "https://router.huggingface.co/v1",
                "HF_TOKEN",
                {"Qwen2.5-Coder-32B-Instruct": "Qwen/Qwen2.5-Coder-32B-Instruct"})),
    ("opencode-mistral", "opencode", "MISTRAL_API_KEY",
     {"MISTRAL_API_KEY": "MISTRAL_API_KEY"}, "MISTRAL",
     "mistral/codestral-latest",
     _oc_custom("mistral", "Mistral", "https://api.mistral.ai/v1",
                "MISTRAL_API_KEY", {"codestral-latest": "codestral-latest"})),
    ("opencode-deepseek", "opencode", "DEEPSEEK_API_KEY",
     {"DEEPSEEK_API_KEY": "DEEPSEEK_API_KEY"}, "DEEPSEEK",
     "deepseek/deepseek-flash",
     _oc_custom("deepseek", "DeepSeek", "https://api.deepseek.com",
                "DEEPSEEK_API_KEY", {"deepseek-flash": "deepseek-flash"})),
    ("opencode-fireworks", "opencode", "FIREWORKS_API_KEY",
     {"FIREWORKS_API_KEY": "FIREWORKS_API_KEY"}, "FIREWORKS",
     "fireworks/deepseek-v3p1",
     _oc_custom("fireworks", "Fireworks AI", "https://api.fireworks.ai/inference/v1",
                "FIREWORKS_API_KEY",
                {"deepseek-v3p1": "accounts/fireworks/models/deepseek-v3p1"})),
    # GitHub Models: free tier for PATs with the models permission.
    ("opencode-githubmodels", "opencode", "GITHUB_MODELS_TOKEN",
     {"GITHUB_MODELS_TOKEN": "GITHUB_MODELS_TOKEN"}, "GITHUB_MODELS",
     "ghmodels/gpt-4o-mini",
     _oc_custom("ghmodels", "GitHub Models", "https://models.github.ai/inference",
                "GITHUB_MODELS_TOKEN", {"gpt-4o-mini": "openai/gpt-4o-mini"})),
    # --- More OpenAI-compatible gateways (verified APIs, 2026-12-31) ---
    ("opencode-siliconflow", "opencode", "SILICONFLOW_API_KEY",
     {"SILICONFLOW_API_KEY": "SILICONFLOW_API_KEY"}, "SILICONFLOW",
     "siliconflow/Qwen3-Coder-30B-A3B-Instruct",
     _oc_custom("siliconflow", "SiliconFlow", "https://api.siliconflow.com/v1",
                "SILICONFLOW_API_KEY",
                {"Qwen3-Coder-30B-A3B-Instruct": "Qwen/Qwen3-Coder-30B-A3B-Instruct"})),
    ("opencode-novita", "opencode", "NOVITA_API_KEY",
     {"NOVITA_API_KEY": "NOVITA_API_KEY"}, "NOVITA",
     "novita/deepseek-v4.1-flash",
     _oc_custom("novita", "Novita AI", "https://api.novita.ai/openai/v1",
                "NOVITA_API_KEY", {"deepseek-v4.1-flash": "deepseek/deepseek-v4.1-flash"})),
    ("opencode-chutes", "opencode", "CHUTES_API_KEY",
     {"CHUTES_API_KEY": "CHUTES_API_KEY"}, "CHUTES",
     "chutes/Kimi-K2.7-Code",
     _oc_custom("chutes", "Chutes", "https://llm.chutes.ai/v1",
                "CHUTES_API_KEY", {"Kimi-K2.7-Code": "moonshotai/Kimi-K2.7-Code"})),
    # Hyperbolic inference: needs a funded account (personal min. $5).
    ("opencode-hyperbolic", "opencode", "HYPERBOLIC_API_KEY",
     {"HYPERBOLIC_API_KEY": "HYPERBOLIC_API_KEY"}, "HYPERBOLIC",
     "hyperbolic/deepseek-v4.1-flash",
     _oc_custom("hyperbolic", "Hyperbolic", "https://api.hyperbolic.ai/inference/v1",
                "HYPERBOLIC_API_KEY", {"deepseek-v4.1-flash": "deepseek-v4.1-flash"})),
]


@dataclass
class Provider:
    name: str
    cli: str
    cli_path: str
    model: str
    inject_values: dict[str, str] = field(default_factory=dict)  # env var -> secret value
    custom: dict | None = None  # custom OpenAI-compatible provider config
    supports_standalone: bool = False

    def command(self, prompt: str) -> list[str]:
        cmd = [self.cli_path, "run"]
        if self.cli == "opencode" and self.supports_standalone:
            cmd.append("--standalone")
        cmd.append("--auto")
        if self.cli == "opencode":
            cmd.append("--archived")
        cmd += ["--model", self.model, prompt]
        return cmd


@dataclass
class AgentResult:
    ok: bool
    provider_name: str
    returncode: int | None
    classification: str | None  # exhausted | dead | error | None
    output_tail: str
    text: str = ""  # assistant reply text (for text-only activities)


def build_providers(settings: Settings, env: dict[str, str],
                    which=None, prober=None, crowllm_fetcher=None) -> list[Provider]:
    """Build the ordered provider chain from available keys + CLIs."""
    which = which or shutil.which
    prober = prober or default_prober
    cli_paths: dict[str, str] = {}
    for cli in ("opencode", "kilo"):
        p = which(cli) or (which("kilocode") if cli == "kilo" else None)
        if p:
            cli_paths[cli] = p
    help_cache: dict[str, str] = {}

    def supports_standalone(cli: str) -> bool:
        if cli not in help_cache:
            help_cache[cli] = prober(cli, cli_paths.get(cli, cli)) if cli in cli_paths else ""
        return "--standalone" in help_cache[cli]

    crowllm_resolved = False
    providers: list[Provider] = []
    for name, cli, key_source, inject, model_key, default_model, custom in _SPECS:
        if cli not in cli_paths:
            continue
        if key_source and not env.get(key_source, "").strip():
            continue  # key-backed provider without its key
        custom = dict(custom) if custom else None
        model = settings.models.get(model_key, "") or default_model
        if custom and not model:
            # CrowLLM-style: resolve a model id from the gateway catalogue.
            if not crowllm_resolved:
                base = (settings.env.get("LOOP_CROWLLM_BASE_URL", "").strip()
                        or custom.get("base_url", ""))
                resolved = resolve_crowllm_model(base, crowllm_fetcher)
                if resolved:
                    short = resolved.split("/", 1)[1] if "/" in resolved else resolved
                    custom["models"][short] = {"id": resolved, "name": resolved}
                    model = f"{custom['provider_key']}/{short}"
                crowllm_resolved = True
            if not model:
                continue  # cannot resolve a model; provider unavailable
        if custom and custom.get("models") and model:
            # Keep the config's model entry in sync with an env-overridden model.
            short = model.split("/", 1)[1] if "/" in model else model
            custom["models"].setdefault(short, {"id": short, "name": short})
        providers.append(Provider(
            name=name, cli=cli, cli_path=cli_paths[cli], model=model,
            inject_values={tgt: env.get(src, "") for tgt, src in inject.items()
                           if env.get(src, "").strip()},
            custom=custom,
            supports_standalone=supports_standalone(cli),
        ))
    order = {name: i for i, name in enumerate(settings.provider_order)}
    providers.sort(key=lambda p: (order.get(p.name, 1000), p.name))
    return providers


def extract_reply_text(stdout: str) -> str:
    """Best-effort extraction of the assistant's reply from agent stdout.

    Handles opencode/kilo JSONL event streams (``type: "text"`` events)
    and falls back to plain stdout text.
    """
    if not stdout:
        return ""
    collected: list[str] = []

    def walk(node):
        if isinstance(node, dict):
            t = str(node.get("type", ""))
            if t in ("reasoning", "thinking"):
                return
            if t == "text":
                for key in ("text", "content"):
                    v = node.get(key)
                    if isinstance(v, str) and v.strip():
                        collected.append(v.strip())
                        return
                # text may be nested under "part"
                part = node.get("part")
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    if part["text"].strip():
                        collected.append(part["text"].strip())
                    return
            for v in node.values():
                walk(v)
        elif isinstance(node, list):
            for v in node:
                walk(v)

    saw_json = False
    for line in stdout.splitlines():
        s = line.strip()
        if not s.startswith("{"):
            continue
        try:
            parsed = json.loads(s)
        except ValueError:
            continue
        saw_json = True
        walk(parsed)
    if saw_json and collected:
        return "\n".join(collected).strip()
    lines = [ln.rstrip() for ln in stdout.splitlines()]
    lines = [ln for ln in lines if ln.strip() and not ln.startswith(("Note:", "<opencode", "<kilo"))]
    # unwrap a single markdown fence wrapping the whole reply
    if len(lines) >= 2 and lines[0].strip().startswith("```") and lines[-1].strip() == "```":
        lines = lines[1:-1]
    return "\n".join(lines).strip()


# --- Per-activity routing -----------------------------------------------------

_PROVIDER_ALIASES = {
    "gemini": "google",
}


def _expand_token(token: str, providers: list[Provider]) -> list[Provider]:
    """Resolve an activities.ini token to built providers, in chain order."""
    by_name: dict[str, list[Provider]] = {}
    for p in providers:
        by_name.setdefault(p.name, []).append(p)
    if token in by_name:
        return list(by_name[token])
    key = _PROVIDER_ALIASES.get(token.lower(), token.lower())
    return [p for p in providers if p.name.split("-", 1)[-1] == key]


def providers_for_activity(activity: str, providers: list[Provider],
                           routes: dict[str, list[tuple[str, str]]] | None) -> list[Provider]:
    """Ordered providers for one activity, with per-activity model overrides.

    Unknown/absent activity routes fall back to the full provider chain.
    Cooldown state is keyed by (provider, model), so one exhausted model
    does not block other models on the same provider.
    """
    entries = (routes or {}).get(activity)
    if not entries:
        return list(providers)
    out: list[Provider] = []
    seen: set[tuple[str, str]] = set()
    for token, model in entries:
        for p in _expand_token(token, providers):
            item = p
            if model:
                m = model
                if p.custom and "/" not in m:
                    m = f"{p.custom['provider_key']}/{m}"
                item = replace(p, model=m)
            key = (item.name, item.model)
            if key not in seen:
                seen.add(key)
                out.append(item)
    return out


def _subprocess_runner(cmd, cwd, env, timeout):
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout,
                           capture_output=True, text=True)
        return r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired as e:
        out = (e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")) if e.stdout else ""
        err = (e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")) if e.stderr else ""
        return None, out, err + "\n[loop] agent timed out"


def _write_custom_provider_config(cwd: Path, provider: Provider):
    """Write a temporary opencode.json registering a custom OpenAI-compatible
    provider (groq/google/openrouter/crowllm) for one agent run.

    Returns a cleanup callable. Never overwrites an existing config.
    """
    if not provider.custom:
        return lambda: None
    custom = provider.custom
    cfg_path = cwd / custom.get("config_file", "opencode.json")
    if cfg_path.exists():
        return lambda: None
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            custom["provider_key"]: {
                "npm": custom.get("npm", "@ai-sdk/openai-compatible"),
                "name": custom.get("name", provider.name),
                "options": {"baseURL": custom["base_url"],
                            "apiKey": "{env:" + custom["api_key_env"] + "}"},
                "models": custom.get("models", {}),
            }
        },
    }
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    def cleanup():
        try:
            cfg_path.unlink()
        except FileNotFoundError:
            pass

    return cleanup


def run_provider(provider: Provider, prompt: str, cwd: Path, base_env: dict,
                 timeout: int, runner=None) -> AgentResult:
    runner = runner or _subprocess_runner
    env = dict(base_env)
    env.update(provider.inject_values)
    cleanup = _write_custom_provider_config(cwd, provider)
    try:
        rc, out, err = runner(provider.command(prompt), cwd, env, timeout)
    finally:
        cleanup()
    combined = (out or "") + "\n" + (err or "")
    # A zero exit code is a successful run. Agent stdout may include the
    # project's own test output (e.g. "Ran 429 tests ... OK" or test names
    # mentioning quota/rate limits), which must not cool down the provider.
    if rc == 0:
        ok, classification = True, None
    else:
        classification = classify_failure(combined)
        ok = False
        if classification is None:
            classification = "error"
    secrets = list(provider.inject_values.values())
    # Pattern redaction catches token formats the injected env does not know
    # about (e.g. a gh token printed by a CLI); known-value scrubbing catches
    # this provider's own keys in arbitrary shapes.
    return AgentResult(ok=ok, provider_name=provider.name, returncode=rc,
                       classification=None if ok else classification,
                       output_tail=redact_text(combined, secrets)[-4000:],
                       text=redact_text(extract_reply_text(out or ""), secrets)[:8000])
