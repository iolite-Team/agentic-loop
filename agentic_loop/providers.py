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
from dataclasses import dataclass, field
from pathlib import Path

from .config import Settings

EXHAUSTION_RE = re.compile(
    r"rate.?limit|too many requests|\b429\b|quota|insufficient (credit|balance|funds|tokens?)|"
    r"exceeded your current quota|billing|payment required|\b402\b|free (usage )?limit|"
    r"usage limit|tokens? exhausted|no credits?|out of (credits|tokens|quota)",
    re.IGNORECASE,
)
DEAD_RE = re.compile(
    r"invalid (api )?key|invalid_api_key|unauthorized|\b401\b|\b403\b|authentication failed|"
    r"provider not found|model not found|no such (provider|model)",
    re.IGNORECASE,
)


def classify_failure(text: str) -> str | None:
    """Return 'exhausted', 'dead', or None for agent output text."""
    if EXHAUSTION_RE.search(text):
        return "exhausted"
    if DEAD_RE.search(text):
        return "dead"
    return None


def scrub(text: str, secrets) -> str:
    out = text
    for s in sorted({s for s in secrets if s and len(s) >= 6}, key=len, reverse=True):
        out = out.replace(s, "***")
    return out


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


def resolve_crowllm_model(base_url: str, fetcher=None) -> str:
    """Pick a sensible chat model id from CrowLLM's anonymous catalogue."""
    try:
        raw = (fetcher or _fetch_crowllm_models)(base_url)
        ids = [str(x.get("id")) if isinstance(x, dict) else str(x) for x in raw if x]
    except Exception:
        return ""
    if not ids:
        return ""
    hints = ("claude-sonnet", "gpt-5", "gemini", "deepseek", "llama", "qwen", "kimi")
    for hint in hints:
        for mid in ids:
            if hint in mid.lower():
                return mid
    return ids[0]


# name, cli, source key in .env, env vars to inject {target: source_key},
# model-settings key, default model, needs custom provider config file
_SPECS = [
    ("opencode-openrouter", "opencode", "OPENROUTER_API_KEY",
     {"OPENROUTER_API_KEY": "OPENROUTER_API_KEY"}, "OPENROUTER", "openrouter/auto", False),
    ("kilo-openrouter", "kilo", "OPENROUTER_API_KEY",
     {"OPENROUTER_API_KEY": "OPENROUTER_API_KEY"}, "OPENROUTER", "openrouter/auto", False),
    ("opencode-groq", "opencode", "GROQ_API_KEY",
     {"GROQ_API_KEY": "GROQ_API_KEY"}, "GROQ", "groq/llama-3.3-70b-versatile", False),
    ("opencode-google", "opencode", "GEMINI_API_KEY",
     {"GEMINI_API_KEY": "GEMINI_API_KEY", "GOOGLE_API_KEY": "GEMINI_API_KEY",
      "GOOGLE_GENERATIVE_AI_API_KEY": "GEMINI_API_KEY"}, "GOOGLE", "google/gemini-2.5-flash", False),
    ("opencode-opencode", "opencode", "OPENCODE_API_KEY",
     {"OPENCODE_API_KEY": "OPENCODE_API_KEY"}, "OPENCODE", "opencode/claude-sonnet-5", False),
    ("opencode-nvidia", "opencode", "buildNvidia",
     {"NVIDIA_API_KEY": "buildNvidia"}, "NVIDIA",
     "nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b", False),
    ("kilo-groq", "kilo", "GROQ_API_KEY",
     {"GROQ_API_KEY": "GROQ_API_KEY"}, "GROQ", "groq/llama-3.3-70b-versatile", False),
    ("kilo-google", "kilo", "GEMINI_API_KEY",
     {"GEMINI_API_KEY": "GEMINI_API_KEY", "GOOGLE_API_KEY": "GEMINI_API_KEY",
      "GOOGLE_GENERATIVE_AI_API_KEY": "GEMINI_API_KEY"}, "GOOGLE", "google/gemini-2.5-flash", False),
    ("opencode-crowllm", "opencode", "crowllm",
     {"CROWLLM_API_KEY": "crowllm"}, "CROWLLM", "", True),
]


@dataclass
class Provider:
    name: str
    cli: str
    cli_path: str
    model: str
    inject_values: dict[str, str] = field(default_factory=dict)  # env var -> secret value
    custom_config: bool = False
    supports_standalone: bool = False
    crowllm_base_url: str = "https://crowllm.com/v1"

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

    crowllm_model = settings.models.get("CROWLLM", "")
    crowllm_resolved = False
    providers: list[Provider] = []
    for name, cli, key_source, inject, model_key, default_model, custom in _SPECS:
        if cli not in cli_paths:
            continue
        secret = env.get(key_source, "").strip()
        if not secret:
            continue
        model = settings.models.get(model_key, "") or default_model
        if custom and not model:
            if not crowllm_resolved:
                base = settings.env.get("LOOP_CROWLLM_BASE_URL", "").strip() or "https://crowllm.com/v1"
                resolved = resolve_crowllm_model(base, crowllm_fetcher)
                if resolved:
                    crowllm_model = f"crowllm/{resolved}"
                crowllm_resolved = True
            model = crowllm_model
            if not model:
                continue  # cannot resolve a CrowLLM model; provider unavailable
        providers.append(Provider(
            name=name, cli=cli, cli_path=cli_paths[cli], model=model,
            inject_values={tgt: env.get(src, "") for tgt, src in inject.items()},
            custom_config=custom,
            supports_standalone=supports_standalone(cli),
            crowllm_base_url=settings.env.get("LOOP_CROWLLM_BASE_URL", "").strip() or "https://crowllm.com/v1",
        ))
    order = {name: i for i, name in enumerate(settings.provider_order)}
    providers.sort(key=lambda p: (order.get(p.name, 1000), p.name))
    return providers


def _subprocess_runner(cmd, cwd, env, timeout):
    try:
        r = subprocess.run(cmd, cwd=cwd, env=env, timeout=timeout,
                           capture_output=True, text=True)
        return r.returncode, r.stdout or "", r.stderr or ""
    except subprocess.TimeoutExpired as e:
        out = (e.stdout.decode() if isinstance(e.stdout, bytes) else (e.stdout or "")) if e.stdout else ""
        err = (e.stderr.decode() if isinstance(e.stderr, bytes) else (e.stderr or "")) if e.stderr else ""
        return None, out, err + "\n[loop] agent timed out"


def _write_crowllm_config(cwd: Path, provider: Provider):
    """Write a temporary opencode.json registering the CrowLLM provider.

    Returns a cleanup callable. Never overwrites an existing config.
    """
    cfg_path = cwd / "opencode.json"
    if cfg_path.exists():
        return lambda: None
    bare = provider.model.split("/", 1)[1] if "/" in provider.model else provider.model
    cfg = {
        "$schema": "https://opencode.ai/config.json",
        "provider": {
            "crowllm": {
                "npm": "@ai-sdk/openai-compatible",
                "name": "CrowLLM",
                "options": {"baseURL": provider.crowllm_base_url,
                            "apiKey": "{env:CROWLLM_API_KEY}"},
                "models": {bare: {"name": bare}},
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
    cleanup = _write_crowllm_config(cwd, provider) if provider.custom_config else (lambda: None)
    try:
        rc, out, err = runner(provider.command(prompt), cwd, env, timeout)
    finally:
        cleanup()
    combined = (out or "") + "\n" + (err or "")
    classification = classify_failure(combined)
    ok = (rc == 0 and classification is None)
    if not ok and classification is None:
        classification = "error"
    secrets = list(provider.inject_values.values())
    return AgentResult(ok=ok, provider_name=provider.name, returncode=rc,
                       classification=None if ok else classification,
                       output_tail=scrub(combined, secrets)[-4000:])
