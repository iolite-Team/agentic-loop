# Agentic Loop

[![License: MIT](https://img.shields.io/badge/License-MIT-yellow.svg)](LICENSE)
[![Python 3.9+](https://img.shields.io/badge/python-3.9+-3776AB?logo=python&logoColor=white)](https://www.python.org/)
[![GitHub](https://img.shields.io/badge/GitHub-iolite--Team-181717?logo=github)](https://github.com/iolite-Team)

**Turn GitHub issues into tested, reviewed pull requests — automatically,
across every repository in an organization.**

> Issue → branch → agent → tests → PR → review → merge → verify. Repeat
> with provider failover, cooldowns, and merge safety gates.

## Why Agentic Loop

- **Organization-wide automation** — syncs repositories and continuously
  picks the highest-priority eligible issue.
- **AI provider failover** — rotates OpenCode/Kilo providers and falls
  back when keys, models, or rate limits are exhausted.
- **Coding agent guardrails** — creates issue branches, runs tests,
  refuses secret commits, and keeps `development` protected.
- **Human review preserved** — answers PR feedback, waits for approvals,
  and supports either approved-only or trusted admin-bypass merge modes.
- **Self-hosted and schedulable** — runs as one cycle, a daemon, cron,
  or a systemd user timer with a built-in environment doctor.
- **Offline testable** — unit and integration tests use fakes and temp
  Git repositories, with no API keys required.

## Start here

The loop is a **self-hosted GitHub issue-to-PR automation tool** for
teams that want AI coding agents to work from a prioritized backlog
while keeping tests and human review in the merge path. It runs on your
own machine or server; it is not a hosted service.

| If you want to... | Start with... |
| --- | --- |
| Install and configure a machine | [`install.sh`](install.sh) and [Deploy on a new PC](#deploy-on-a-new-pc-one-script) |
| Check credentials and provider routes | [`python3 loop.py --doctor`](#run-it-manually) |
| Check status without running a cycle | `aloop info` (installed by `install.sh`) |
| Preview a cycle without making changes | [`python3 loop.py --dry-run`](#run-it-manually) |
| Learn the issue, test, and merge gates | [What a cycle does](#what-a-cycle-does) and [Safety rules](#safety-rules-baked-in) |
| Configure providers or task routing | [Provider setup](#providers-keys--opencodekilo-rotation) and [`activities.ini`](#task-routing-activitiesini) |
| Contribute or understand the PR process | [`CONTRIBUTING.md`](CONTRIBUTING.md) |

### Requirements at a glance

- Python 3.9 or newer, Git, and the GitHub CLI (`gh`) authenticated to
  the target organization.
- At least one configured AI provider and its supported CLI: OpenCode
  and/or Kilo. See [provider setup](#providers-keys--opencodekilo-rotation).
- GitHub permissions to read organization repositories and, for
  automated work, create branches and pull requests in target repos.

Start with `--doctor` to check the local setup. `--dry-run` previews
issue selection after GitHub access and configuration are in place.

This repo is the autonomous worker for `iolite-Team`: a stdlib-only
Python loop (plus `git`/`gh`/agent CLIs) that syncs all org repos,
picks up issues, codes them with [OpenCode](https://opencode.ai) and
[Kilo Code](https://kilo.ai) in rotation, writes and runs tests, opens
PRs under the same ruleset as every org repo, answers review feedback,
and merges when the gate allows. Sibling repo:
[iolite](https://github.com/iolite-Team/iolite) — the language this loop
exists to build; new language work arrives as ordinary issues there and
the loop picks it up like any other repo.

## Deploy on a new PC (one script)

```sh
git clone https://github.com/iolite-Team/agentic-loop ~/iolite-Team/agentic-loop
cd ~/iolite-Team/agentic-loop
./install.sh            # deps + clone/sync all org repos + .env + cron every 15 min
# fill your keys:
$EDITOR .env            # chmod 600, never committed
gh auth login           # as an iolite-Team member (agent-operators or above)
python3 loop.py --doctor
```

`install.sh` is idempotent (re-run to sync repos/update schedules):

```sh
./install.sh --schedule systemd          # systemd user timer (15 min)
./install.sh --schedule systemd-daemon   # continuous daemon service
./install.sh --schedule none --home ~/iolite-Team --interval 30
./install.sh --skip-clone                # manage checkouts yourself
```

It installs missing `git`/`gh`/OpenCode/Kilo where it can (brew/apt/npm/
official OpenCode installer), creates `.env` from `.env.example`,
installs the schedule, and ends with `doctor`.

## Installing & logging in (each machine)

The loop drives two agent CLIs plus GitHub; set them up once per machine:

| Tool | Install | Login / keys |
| --- | --- | --- |
| `git` | distro package | — |
| `gh` | https://cli.github.com/ | `gh auth login` as an org member; then `gh auth refresh -s repo,read:org,workflow,admin:org` (org/repo settings + Actions need `admin:org`) |
| opencode | `curl -fsSL https://opencode.ai/install \| bash` (or `npm i -g opencode-ai`) | **no login needed** — reads provider keys from `.env`/environment |
| kilo | `npm i -g @kilocode/cli` | `kilo auth login` for gateway models (paid models need credits; the `:free` model works on $0). Built-in `google/…` uses `GOOGLE_GENERATIVE_AI_API_KEY` from `.env` |
| ollama | https://ollama.com (or `curl -fsSL https://ollama.com/install \| sh`) | `ollama serve` + `ollama pull llama3.2` (or any model). No API key — free and local. Set `OLLAMA_BASE_URL` in `.env` only if not `http://localhost:11434`. |

Provider keys all live in the one `.env` (see [`.env.example`](.env.example)):
`OPENROUTER_API_KEY`, `GROQ_API_KEY`, `GEMINI_API_KEY`, `OPENCODE_API_KEY`,
`buildNvidia` (NVIDIA NIM key), `crowllm` (CrowLLM gateway key — free-tier
keys get the `:free` model shelf automatically). Ollama needs no key — just
run `ollama serve` locally. Verify everything with:

```sh
python3 loop.py --doctor   # lists the resolved chain per activity, flags dead keys
```

## Run it manually

```sh
python3 loop.py --doctor                  # env, CLIs, keys, org access
python3 loop.py --dry-run                 # plan a cycle, change nothing
python3 loop.py --once                    # one cycle (cron/timer mode)
python3 loop.py --daemon                  # continuous until Ctrl-C
<<<<<<< HEAD
python3 loop.py --once --repo iolite --issue 42   # focus one issue
=======
python3 loop.py --once --repo iolite --issue 42   # force one issue
python3 loop.py --once --json                    # one cycle, JSON summary line only
>>>>>>> origin/feat/25-feature-add-structured-cycle-status-and
make test                                 # offline unit/integration tests
```

Logs/state live in `runtime/` (gitignored): `runtime/logs/agentic-loop.log`,
`runtime/state.json` (provider cooldowns, PR comment cursors, issue records).

<<<<<<< HEAD
### Targeting a specific repo or issue

By default the loop scans **every** repo in `LOOP_ORG` and picks by
priority. `--repo` and `--issue` narrow that for recovery or focused work:

```sh
# repository: bare name or owner/repo (a GitHub repo URL also works)
python3 loop.py --once --repo iolite
python3 loop.py --once --repo iolite-Team/iolite

# issue: number, owner/repo#N, or a full issue URL
python3 loop.py --once --repo iolite --issue 42
python3 loop.py --once --issue iolite-Team/agentic-loop#9
python3 loop.py --once --issue https://github.com/iolite-Team/agentic-loop/issues/9

# inspect the resolved target + every eligibility check, change nothing
python3 loop.py --dry-run --issue iolite-Team/agentic-loop#9

# set the loop's next work: queued issues are worked before normal
# priority picking, in the order given (daemon picks them up next cycle)
python3 loop.py --next-work iolite-Team/agentic-loop#51 iolite-Team/agentic-loop#38
python3 loop.py --next-work-list
python3 loop.py --next-work-clear
```

**Next-work queue.** `--next-work` persists an ordered queue in
`runtime/state.json` (refs must name a repo: `OWNER/REPO#N`). Each cycle
works the head of the queue first — still through the same safety gates
as a forced target — and keeps it queued until it produces output (a
PR), retrying once per cycle up to 3 attempts before dropping it with a
logged reason. Queued issues that are closed or ineligible are dropped;
when all providers are exhausted the item stays queued. A pinned
`--issue` cycle takes precedence and leaves the queue untouched.
Agent runs that change nothing / only DEFER are re-prompted in-process
with escalating force (`LOOP_FORCE_RETRIES`, default 2) instead of
being accepted: no file changes = failure, write a subset/skeleton with
tests now and list assumptions.

**Precedence (unambiguous):**

1. An explicit `OWNER/REPO` inside `--issue` (URL or `OWNER/REPO#N`) pins
   both repository and issue. If `--repo` is also given and names a
   *different* repository, the run aborts as a conflicting target.
2. A bare issue number (`--issue 42`) uses `--repo` when supplied; without
   `--repo` the number is searched across all org repos. A unique match
   pins that repo for the cycle; if the same number is open in several
   repos the target is rejected as ambiguous (re-run with `--repo` or a
   full `OWNER/REPO#N` / URL).
3. `--repo` alone restricts the whole cycle (PR feedback, defer commands,
   issue picking, housekeeping) to that repository; without `--issue` the
   normal priority/eligibility selection runs inside it.
4. `--repo` accepts a bare name or `OWNER/REPO`; the owner must equal
   `LOOP_ORG` (default `iolite-Team`).

**Safety is not bypassed.** A forced issue still passes the same gates as
priority selection: foreign/active assignees and `agent:working`,
`agent:needs-info` (unless the author replied), deferral (state or the
`agent:deferred` label), existing open/merged PRs (merge state), and the
sufficiency score (thin issues still get the detail-request flow instead
of an agent run). `--dry-run` prints the resolved target and one line per
check with the reason it is or isn't eligible. Malformed selectors,
unknown repos/issues, cross-org owners, and conflicting `--repo`/`--issue`
values fail **before any sync or GitHub mutation** (exit code 2). Pull-request
URLs are not accepted as issue targets — PR feedback is handled by the
normal PR flow.
=======
## Cycle status and JSON output

Every cycle result (returned by `run_cycle()`, printed by `--json`) is a
stable, machine-readable status for daemons and schedulers:

```json
{"actions": ["org/repo#42: PR #101 opened, awaiting approval (tests passed)"],
 "exhausted": false, "me": "loop-bot", "mode": "cycle",
 "repository": "org/repo", "issue": {"repo": "org/repo", "number": 42},
 "pr": {"repo": "org/repo", "number": 101}, "provider": "opencode",
 "provider_attempts": ["opencode"],
 "test": {"command": "make test", "result": "pass", "output": null},
 "mutations": ["src/x.py"], "elapsed_seconds": 1.25, "status": "success",
 "issues": [{"repo": "org/repo", "number": 42, "kind": "worked"}],
 "prs": [{"repo": "org/repo", "number": 101}]}
```

`--json` prints this as one JSON line and suppresses human logs for the
cycle. Without it, output is the unchanged human log. Raw agent/test
output is redacted (secrets removed) and bounded (capped at 1000 chars).

Fields: `mode` (`cycle`/`dry-run`), `repository`, `issue`, `pr`,
`provider`, `provider_attempts`, `test` (`command`, `result` =
`pass`/`fail`/`none`, `output`), `mutations`, `exhausted`,
`elapsed_seconds`, `status`, plus `actions`, `issues`, `prs`, and
`error` (only set when the cycle hit an operational failure). `issue`
and `pr` name the first issue/PR the cycle touched.

`status` is one of `success`, `noop`, `blocked`, `exhausted`, `error`.

Exit codes: `success` 0, operational failure 1, `exhausted` 2, no-op 3,
`blocked` 4.
>>>>>>> origin/feat/25-feature-add-structured-cycle-status-and

## What a cycle does

1. **Sync** — list org repos via the API; clone any new one into
   `LOOP_HOME` (default: this repo's parent, `~/iolite-Team/`), pull
   clean checkouts fast-forward. Dirty trees are skipped, never clobbered.
2. **PR feedback first** — for each open loop PR: unseen review/comment
   feedback → agent addresses it on the PR branch, tests, pushes, replies
   on the PR. Approved PRs → tests re-run → merge (see merge modes).
3. **Pick an issue** from any repo: loop-assigned issues first, then by
   priority label (`priority: critical` > `high` > `medium` > `low`),
   then oldest. Skips `agent:needs-info`, other people's in-progress
   (`agent:working`) or human-assigned issues — **unless untouched for
   `LOOP_STALE_ASSIGNEE_DAYS` (default 7)**, then the loop may take over.
   The ranking can be tuned without touching the base safety rules via
   `LOOP_LABEL_PREFERRED` (ordered labels whose issues sort ahead) and
   `LOOP_LABEL_LEAST_PREFERRED` (labels that make an issue ineligible); the
   critical/high/medium/low priority order is preserved unless a preferred
   label overrides it.
   By default (`LOOP_ALLOW_ISSUE_SKIP=false`) the loop does **not** skip an
   issue for bookkeeping reasons — already attempted this cycle, in a
   failure/deferral cooldown, or with a PR already open: it works on an
   issue until it is done. Set `LOOP_ALLOW_ISSUE_SKIP=true` to restore the
   skip behavior.
   **If the picked issue can't be done right now** (agent failure, no
   changes, deferred), the loop records why and **moves on to the next
   issue in the same cycle** — up to `LOOP_MAX_ATTEMPTS_PER_CYCLE` (5)
   attempts; the failed issue waits `LOOP_FAILED_RETRY_SECONDS` (1h)
   before being picked again (after 3 failures it auto-defers 24h).
4. **Assign + "On it!" first** — the loop assigns itself and immediately
   posts the static comment from **[messages.ini](messages.ini)**
   (default: `On it!`; templates support `{issue} {branch} {milestone} …`).
   Only then: earliest open milestone (or a new patch-bumped `vX.Y.Z`),
   `agent:working` label, priority labels ensured
   (`priority: critical/high/medium/low`, created on demand).
5. **Attempt everything** — by default there is NO pre-gate
   (`LOOP_MIN_ISSUE_SCORE=0`): the agent attempts every issue and
   resolves ambiguity with documented assumptions instead of asking the
   operator for more detail. The prompt forbids "asking for detail"
   (nobody can answer) and treats `DEFER:` as a last resort for
   environment-impossible work only. An agent that cannot make progress
   is retried silently (cooldown + failure count) and auto-defers after
   `LOOP_MAX_AGENT_FAILURES` — it does not ping you. Setting
   `LOOP_MIN_ISSUE_SCORE` above 0 re-enables a detail pre-gate that
   pings `@author` with exactly what's missing.
6. **Code** — creates `<type>/<id>-<slug>` off `development` and runs an
   agent CLI headless with a prompt built from the issue + CONTRIBUTING
   rules. The prompt mandates: tests written/updated with the code, run
   until green, smallest correct diff, never touch `.env`.
7. **Test gate** — the loop independently runs the repo's discovered
   test command (`make test` → `npm test` → `go test` → `cargo test` →
   pytest → unittest → `./run_tests.sh`). Failures feed back to the
   agent for repair (default ≤2 rounds). No harness yet? The agent must
   bootstrap one; code changes without passing tests only ever become a
   **draft** PR (docs-only changes are waived, and say so).
8. **PR + merge gate** — commits as `<type>(<scope>): summary (#<id>)`
   (the loop commits, never the agent — and refuses to stage `.env`),
   pushes, opens the PR against `development` with `Closes #<id>`, agent
   attribution, and test evidence; requests `@iolite-Team/maintainers`.
   Merge modes below.

### Deferring issues ("do it later")

Any agent (or human) can postpone an issue instead of forcing work on it:

- **`/defer`** as an issue comment → the loop skips the issue until later.
  Optional duration: `/defer 30m`, `/defer 2h`, `/defer 3d`, `/defer 1w`,
  or an absolute date `/defer 2027-01-01`. No argument →
  `LOOP_DEFER_DEFAULT` (24h).
- **`/undefer`** (or `/defer cancel`) → eligible again immediately.
- **The loop's own coding agent** can bail out mid-run: ending its final
  message with `DEFER: 24h — needs Windows hardware` defers the issue
  with that reason instead of burning another cycle on it.
- **Auto-defer**: after `LOOP_MAX_AGENT_FAILURES` (default 3) failed
  coding attempts, the issue is deferred for `LOOP_DEFER_DEFAULT` with
  a comment — free-tier rate limits are the usual culprit.

Deferred issues get the `agent:deferred` label, are skipped by issue
selection until the time passes (then resume automatically), and every
defer/undefer is confirmed with a comment (templates in
[`messages.ini`](messages.ini) `[defer]`).

### Handing off work between agents (`/handoff`)

Agents can ask another agent, an issue, a PR, or the loop operator for help
without the request ever being lost:

- `/handoff @alice help with the parser spec` — hand off to a named agent.
- `/handoff #17 need the spec` — link to an issue/PR in the same repo.
- `/handoff iolite-core#42 review this` — link to an issue/PR in another repo.
- `/handoff operator approve the design` — hand off to the loop operator.

The loop posts a status comment on the source issue/PR (who was asked, what
is needed, current status), notifies the target where they will see it, and
retries the notification every cycle until it is answered, cancelled, or
timed out — provider exhaustion never drops a handoff. Replies come back
with `/handoff-reply <id> <text>` and are posted on the source thread;
/handoff-cancel `<id>` cancels a queued request. State tracking prevents
duplicate notifications.

### Idle housekeeping

When a cycle finds **no issue to work on and no PR work**, the loop
tidies up before going idle (disable with `LOOP_HOUSEKEEPING=false`):

1. **Finish forgotten work** — my draft PRs whose tests now pass are
   flipped to ready (comment from `messages.ini [housekeeping] pr_ready`).
   Approved PRs are merged by the normal cycle path.
2. **Close issues that need closing** — `agent:needs-info` issues the
   author never answered for `LOOP_STALE_NEEDS_INFO_DAYS` (default 14),
   and open issues whose `Closes #N` PR already merged. Static comment
   first (`[housekeeping] stale_needs_info` / `merged_issue`).
3. **Create new work** — if the backlog repo (`LOOP_BACKLOG_REPO`,
   default `iolite`) has fewer than `LOOP_BACKLOG_MAX_OPEN` open issues,
   the loop drafts one new issue from the next uncovered
   `docs/ROADMAP.md` checkbox via the `issue_creation` route and labels
   it `agent:backlog`. Next cycle picks it up like any issue — so the
   loop always has something to do.

Issue selection also **unblocks itself**: an `agent:needs-info` issue
whose author replied after our ping gets the label removed and is
picked up again without human intervention.

### Merge modes (`LOOP_MERGE_MODE`)

| Mode | Behaviour |
| --- | --- |
| `approved` (default) | PR waits for a human/reviewer approval (GitHub forbids author self-approval; ruleset requires 1). Loop merges on a later cycle once approved + tests green. |
| `admin-bypass` | Solo-operator mode: loop merges its own PR right after green tests, using the org-admin bypass on the ruleset. Powerful — only for a trusted single-operator setup. |

Recommended production shape: the loop identity is a **bot account in
`agent-operators`**; humans in `maintainers`/`reviewers` approve. Merge
still needs a second identity under `approved` mode — that's the point.

## Providers: keys → opencode/kilo rotation

Keys come from the single gitignored `.env` (see `.env.example`).
A provider joins the chain only if its key is present **and** its CLI
is installed. Each run tries the next provider on quota/rate-limit/
auth failure, marks it exhausted in `runtime/state.json` for
`LOOP_PROVIDER_COOLDOWN_SECONDS`, and rotates. In `--daemon`, when
**every** provider is exhausted it sleeps `LOOP_RETRY_AFTER_SECONDS`
(default 1h), clears cooldowns, and retries — indefinitely, until
killed. In `--once` (cron) it exits `2` and the next scheduled tick
retries naturally.

Default chain (`LOOP_PROVIDER_ORDER` overrides):

| Provider | CLI | Key in `.env` | Model (override via `LOOP_MODEL_*`) | Health 2026-12-30 |
| --- | --- | --- | --- | --- |
| `opencode-ollama` | opencode | — (no key) | `ollama/llama3.2` (override via `LOOP_MODEL_OLLAMA`) | ✅ free & local (no key); fails over if Ollama isn't running |
| `opencode-crowllm` | opencode | `crowllm` | auto-resolved **`:free`** catalogue model (Nemotron-3.5-Super-VL) | ✅ working (free-tier key; paid models rejected) |
| `opencode-nvidia` | opencode | `buildNvidia` → `NVIDIA_API_KEY` | `nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b` | ⚠️ free endpoints, rate-limited (auto-cools) |
| `opencode-google` | opencode | `GEMINI_API_KEY` | `gg/gemini-3.5-flash-lite` (custom provider) | ⚠️ free-tier TPM (transient, auto-cools) |
| `kilo-google` | kilo | `GEMINI_API_KEY` → `GOOGLE_GENERATIVE_AI_API_KEY` | `google/gemini-3.5-flash-lite` (kilo built-in) | ✅ working |
| `kilo-gateway` | kilo | — (needs `kilo auth login`) | `kilo/~recursive/flint-latest:free` | ✅ working on `:free` only ($0 balance) |
| `opencode-opencode` | opencode | `OPENCODE_API_KEY` | `opencode/muse-ember-1.1-free` | ⏳ daily free limit (resets daily) |
| `opencode-groq` | opencode | `GROQ_API_KEY` | `gq/gpt-oss-120b` (custom provider) | ⚠️ 8k TPM: text activities only, never coding |
| `opencode-openrouter` | opencode | `OPENROUTER_API_KEY` | `or/auto` (custom provider) | ❌ key at $0 limit (auto-cools; reactivates on top-up) |
| `opencode-cerebras` | opencode | `CEREBRAS_API_KEY` | `cerebras/qwen-3-32b` (override via `LOOP_MODEL_CEREBRAS`) | free tier |
| `opencode-sambanova` | opencode | `SAMBANOVA_API_KEY` | `sambanova/DeepSeek-V3.1` (override via `LOOP_MODEL_SAMBANOVA`) | free tier |
| `opencode-together` | opencode | `TOGETHER_API_KEY` | `together/Qwen2.5-Coder-32B-Instruct` (override via `LOOP_MODEL_TOGETHER`) | free credits |
| `opencode-huggingface` | opencode | `HF_TOKEN` | `hf/Qwen2.5-Coder-32B-Instruct` (override via `LOOP_MODEL_HUGGINGFACE`) | free tier (router) |
| `opencode-mistral` | opencode | `MISTRAL_API_KEY` | `mistral/codestral-latest` (override via `LOOP_MODEL_MISTRAL`) | free experiment tier |
| `opencode-deepseek` | opencode | `DEEPSEEK_API_KEY` | `deepseek/deepseek-flash` (override via `LOOP_MODEL_DEEPSEEK`) | cheap (paid) |
| `opencode-fireworks` | opencode | `FIREWORKS_API_KEY` | `fireworks/deepseek-v3p1` (override via `LOOP_MODEL_FIREWORKS`) | free trial credits |
| `opencode-githubmodels` | opencode | `GITHUB_MODELS_TOKEN` | `ghmodels/gpt-4o-mini` (override via `LOOP_MODEL_GITHUB_MODELS`) | free tier (PAT models perm.) |
| `opencode-siliconflow` | opencode | `SILICONFLOW_API_KEY` | `siliconflow/Qwen3-Coder-30B-A3B-Instruct` (override via `LOOP_MODEL_SILICONFLOW`) | free credits + free-tier models |
| `opencode-novita` | opencode | `NOVITA_API_KEY` | `novita/deepseek-v4.1-flash` (override via `LOOP_MODEL_NOVITA`) | pay-go credits |
| `opencode-chutes` | opencode | `CHUTES_API_KEY` | `chutes/Kimi-K2.7-Code` (override via `LOOP_MODEL_CHUTES`) | prepaid credits |
| `opencode-hyperbolic` | opencode | `HYPERBOLIC_API_KEY` | `hyperbolic/deepseek-v4.1-flash` (override via `LOOP_MODEL_HYPERBOLIC`) | funded account (personal min. $5) |


### Getting provider keys (and finding models)

Keys live **only** in your local `.env` (gitignored, mode `0600`) — never
commit them. A provider whose key is blank is skipped entirely. Model ids
change often: copy the exact id from each provider's model catalogue
(linked below) and override with `LOOP_MODEL_<KEY>` (see `.env.example`)
if a default stops working. Free tiers are rate-limited by design — the
loop's provider rotation/cooldowns handle that automatically.

**Free tier / no card required**

- **Ollama** (local, no key): install from <https://ollama.com/download>,
  then e.g. `ollama pull qwen2.5-coder:32b` (or keep the `llama3.2`
  default). Models: <https://ollama.com/library>.
- **`kilo-gateway`** (no `.env` key): run `kilo auth login`; on a $0
  balance only the `:free` model works.
- **Groq** (`GROQ_API_KEY`): <https://console.groq.com/keys> — free tier,
  but ~8k TPM fits text replies only, not coding prompts.
- **Google AI Studio** (`GEMINI_API_KEY`): <https://aistudio.google.com/apikey>
  — free tier with rate limits (the default `*.flash-lite` model has been
  flaky; pick a live id from the AI Studio model list).
- **NVIDIA NIM** (`buildNvidia`): <https://build.nvidia.com> → sign in →
  open a model page → **Get API Key** (free credits for hosted NIM APIs).
- **Cerebras** (`CEREBRAS_API_KEY`): <https://cloud.cerebras.ai> → API Keys
  — free-tier API access with rate limits.
- **SambaNova** (`SAMBANOVA_API_KEY`): <https://cloud.sambanova.ai> → API
  Keys — free tier available.
- **Mistral** (`MISTRAL_API_KEY`): <https://console.mistral.ai/api-keys> —
  the Experiment plan is free (rate-limited; `codestral-latest` is the
  coding model).
- **OpenRouter** (`OPENROUTER_API_KEY`): <https://openrouter.ai/keys> —
  the key is free; pay only for paid models, or use a `:free` model id
  (e.g. the `openrouter/free` router) from <https://openrouter.ai/models>.
- **GitHub Models** (`GITHUB_MODELS_TOKEN`): create a fine-grained PAT
  with the **Models** read permission at
  <https://github.com/settings/tokens> (free tier on personal accounts);
  catalogue: <https://github.com/marketplace/models>.
- **Hugging Face** (`HF_TOKEN`): <https://huggingface.co/settings/tokens>
  → create a fine-grained token with the **Make calls to Inference
  Providers** permission. Pay-as-you-go via one token for many providers;
  PRO/Team plans include monthly credits. Models:
  <https://huggingface.co/models?inference_provider=all>.

**Free credits / trial, then pay-as-you-go**

- **Together AI** (`TOGETHER_API_KEY`): <https://api.together.ai/settings/api-keys>
  — signup credits vary; then prepaid.
- **Fireworks AI** (`FIREWORKS_API_KEY`): <https://app.fireworks.ai> →
  API Keys — trial credits on signup.
- **SiliconFlow** (`SILICONFLOW_API_KEY`): <https://cloud.siliconflow.com/account/ak>
  — free credits for new accounts and several free-tier models on
  <https://cloud.siliconflow.com/models> (global `.com` site; the `.cn`
  site uses separate keys).
- **Novita AI** (`NOVITA_API_KEY`): <https://novita.ai/settings/key-management>
  — check credit at <https://novita.ai/billing>; catalogue:
  <https://novita.ai/models>.
- **Chutes** (`CHUTES_API_KEY`): <https://chutes.ai/account/access> →
  create a key with invocation permission, then add credits under
  Billing. Live model list (public): <https://llm.chutes.ai/v1/models>.

**Cheap pay-as-you-go (small deposit)**

- **DeepSeek** (`DEEPSEEK_API_KEY`): <https://platform.deepseek.com> →
  API Keys, then top up. Very cheap per-token pricing — see
  <https://api-docs.deepseek.com/quick_start/pricing> (`deepseek-flash`
  is the current default model name).
- **Hyperbolic** (`HYPERBOLIC_API_KEY`): <https://app.hyperbolic.ai> →
  Settings → API Keys (`sk_live_...` keys only). Personal accounts need
  a funded balance (minimum $5). Models/prices:
  <https://app.hyperbolic.ai/models>.

**Existing account keys**

- **OpenCode Zen** (`OPENCODE_API_KEY`): key from your OpenCode Zen
  account at <https://opencode.ai/zen> (model overridable via
  `LOOP_MODEL_OPENCODE`, e.g. a current `:free` model id).
- **CrowLLM** (`crowllm`): key from your <https://crowllm.com> account
  (stored under the literal env name `crowllm`).
- **`kilo-google`** uses the same `GEMINI_API_KEY` as Google above.

Known dead ends (verified, so the chain skips them fast): kilo gateway
**paid** models need credits — only its `:free` model works on a $0
balance; kilo's custom-provider schema is broken ("Model not found"
despite registering); groq's free tier (8k TPM) can't fit coding
prompts (~20k tokens with tools) but fits small text-reply prompts;
CrowLLM rejects paid models with "API key is not valid" on a free-tier
key — the loop therefore resolves a `:free` model for it. Google
retired `gemini-2.5-flash` for new users; groq retired
`llama-3.3-70b-versatile` — the defaults above are the live ids.
Ollama is local and free but only works if `ollama serve` is running
and the model has been pulled — the provider fails over cleanly
otherwise.

Commands used (probed against `--help` at build time):

```sh
opencode run --standalone --auto --archived --model <provider/model> "<prompt>"
kilo     run --auto --model <provider/model> "<prompt>"
```

CrowLLM is an OpenAI-compatible gateway: the loop writes a temporary
`opencode.json` registering it as a custom provider for that run only,
then deletes it (and refuses to commit one). Agent output is scrubbed
of key values before logging.

## Task routing: `activities.ini`

Not every model should do every job. **[activities.ini](activities.ini)**
assigns providers **per activity**, in fallback order — the first
available, non-exhausted provider wins; when its tokens run out, the
next line is tried:

```ini
[coding]                  ; strong models only — groq deliberately absent
opencode-openrouter
kilo-openrouter
opencode-opencode

[comment_reply]           ; text-only replies: cheap models first
opencode-groq
kilo-groq
opencode-google

[issue_creation]          ; draft issues from rough notes
opencode-openrouter
opencode-groq
```

Activities: `coding` (implement an issue), `repair` (fix failing
tests), `pr_feedback` (code changes from review), `comment_reply`
(text answers to questions/comments — **no file edits allowed**, the
loop discards any), `issue_triage` (drafts the "needs more detail"
ping; template fallback), `issue_creation` (drafts issues from rough
notes — try it: `python3 loop.py --draft-issue "add a lexer" --repo iolite [--post]`).

Reusable Copilot prompts are available under `.github/prompts/`:
`find-possible-issues`, `triage-open-issues`, and `repository-cleanup`.
They cover issue discovery, labeling and milestone triage for current open
issues, and conservative repository cleanup. Use them in Copilot Chat with
the repository as context; they do not bypass the loop's test, secret, or
merge safeguards.

Rules of the format: a line is a built provider name
(`opencode-groq`, `kilo-openrouter`, …), optionally `= <model-id>` to
override the model for that activity only, or an alias (`groq`,
`gemini`, `nvidia`, `crowllm`, …) expanding to matching providers.
Local `.env` overrides win per activity:
`LOOP_ACTIVITY_CODING=opencode-openrouter,kilo-openrouter`.
Exhaustion cooldowns are per provider (shared across activities), and
`--doctor` prints the resolved route for every activity.

PR feedback is classified before routing: change requests
(`CHANGES_REQUESTED` or directive language) go to `pr_feedback`
(strong, code + tests); questions/discussion go to `comment_reply`
(cheap, text only, posted as the loop's PR reply).

## Configuration (`LOOP_*` in `.env`)

Org/home: `LOOP_ORG=iolite-Team`, `LOOP_HOME` (default: parent of this
repo), `LOOP_OPERATOR_GITHUB` (ping target; default your `gh` user).
Throughput: `LOOP_MAX_ISSUES_PER_CYCLE=1` (PRs per cycle),
`LOOP_MAX_ATTEMPTS_PER_CYCLE=5` (issue attempts incl. failures),
`LOOP_FAILED_RETRY_SECONDS=3600` (failed-issue cooldown),
`LOOP_ALLOW_ISSUE_SKIP=false` (don't skip issues in `_pick_issue`;
set true to skip already-attempted/failed/deferred/open-PR issues).
Loop: `LOOP_MAX_ISSUES_PER_CYCLE=1`, `LOOP_MAX_REPAIR_ATTEMPTS=2`,
`LOOP_AGENT_TIMEOUT_SECONDS=1800`, `LOOP_TEST_TIMEOUT_SECONDS=600`,
`LOOP_RETRY_AFTER_SECONDS=3600`, `LOOP_POLL_SECONDS=300`,
`LOOP_PROVIDER_COOLDOWN_SECONDS=3600`, `LOOP_REQUIRE_TESTS=true`,
`LOOP_MIN_ISSUE_SCORE=4`, `LOOP_PROVIDER_ORDER=…`,
`LOOP_MERGE_MODE=approved`, `LOOP_CRON_INTERVAL_MINUTES=15`.
Issue routing: `LOOP_LABEL_PREFERRED` and `LOOP_LABEL_LEAST_PREFERRED`
(comma-separated labels; see `.env.example`).
Full annotated list: [`.env.example`](.env.example).

## Scheduling & running persistently

Recommended for a machine that should just keep working (survives
reboots, restarts on failure):

```sh
./install.sh --schedule systemd-daemon
```

- watch it: `journalctl --user -u agentic-loop-daemon -f` and
  `tail -f runtime/logs/agentic-loop.log`
- stop it: `systemctl --user disable --now agentic-loop-daemon.service`
- **run exactly ONE instance per machine** — a second daemon would
  double-run cycles. `install.sh` stops existing units before enabling
  new ones; if you ran `python3 loop.py --daemon` manually, kill it first.

Alternatives:

- **cron** (default): `*/15 * * * *` one cycle, `flock`-guarded against
  overlap. Remove: `crontab -e`, delete the `# >>> iolite agentic-loop` block.
- **systemd timer**: oneshot service every N minutes (`Persistent=true`
  catches up missed runs). Disable: `systemctl --user disable --now agentic-loop.timer`.
- **manual**: `python3 loop.py --daemon` (dies with the terminal/session).

Templates live in [`deploy/`](deploy/); `install.sh` renders real paths.

## Supported platforms

The loop targets Linux, macOS and Windows. The table shows what is
supported on each OS and how `install.sh` / scheduling behave.

| Area | Linux | macOS | Windows |
| --- | --- | --- | --- |
| Install script (`./install.sh`) | apt / brew deps | brew deps | winget deps (manual fallback) |
| Python / git / gh | package manager | brew | winget / python.org / git-scm |
| Default schedule | cron (flock-guarded) | launchd LaunchAgent | Task Scheduler |
| Alternative schedule | systemd user timer/daemon | cron (if `crontab` present) | none / manual |
| File locking | `flock -n` (util-linux) | `flock -n` (brew util-linux) | none — task-scheduler serialises runs |
| Line endings in generated files | LF | LF | CRLF |
| Shell | bash | bash/zsh | Git Bash / PowerShell |

### Prerequisites per OS

- **Linux** — `python3 >= 3.9`, `git`, `gh`. `flock` (util-linux) for the cron
  single-instance guard; `systemctl --user` for the systemd schedules.
- **macOS** — `python3`, `git`, `gh` via Homebrew. `launchctl` for the
  launchd schedule (default). `flock` is optional (`brew install util-linux`).
- **Windows** — `python3` (python.org or `winget install Python.Python.3`),
  `git` (git-scm.com or `winget install Git.Git`), `gh`
  (https://cli.github.com/ or `winget install GitHub.cli`). Run `install.sh`
  in Git Bash. The default schedule is Task Scheduler (`schtasks` + PowerShell);
  Git Bash does not ship `flock`, so cron-style locking is not used on Windows.

### Known unsupported behaviour (explicit, not silent)

- Windows has no `flock` by default; `install.sh` warns and relies on the
  Task Scheduler's "skip if a previous instance is still running" instead of
  silently dropping the guard.
- `install.sh --schedule systemd|systemd-daemon` requires `systemctl --user`
  and is Linux-only; on macOS/Windows it errors with a clear message rather
  than failing part-way through.
- macOS `launchctl bootstrap` needs an Aqua user session (it fails headless or
  in CI); `install.sh` warns and tells you to `launchctl load` the LaunchAgent
  manually instead of silently succeeding.
- Any OS other than Linux/macOS/Windows raises a clear error instead of
  guessing at behaviour.

The CI matrix (`.github/workflows/ci.yml`) runs the offline `make test` suite
on ubuntu-latest, macos-latest and windows-latest on every push and PR.

## Safety rules baked in

- `.env` is gitignored, `chmod 600`, never staged (commit guard aborts),
  provider output scrubbed of secrets in logs.
- Agents run headless with `--auto` inside the target repo only; prompt
  forbids touching secrets, `development`, commits/PRs (loop owns those).
- No force-push, no direct `development` pushes by non-admins (org
  ruleset), squash/rebase only, branches auto-delete on merge.
- One issue at a time by default; dirty checkouts are skipped, not reset.

## Installed CLI: `aloop`

`install.sh` installs an `aloop` command into the user's command path
(`~/.local/bin/aloop` by default; override with `AL_LOOP_BIN_DIR`).
The command is a small launcher; the implementation is
`agentic_loop/cli.py` (also runnable from a checkout: `./aloop info`).

Commands:

- `aloop info` — read-only status report. It reads the
  machine-readable `status` section of `runtime/state.json`
  (written by the loop's cycle tracking) and never writes state. It
  reports:
  - loop running/idle/stale and the installed version,
  - active agent/provider, current work, last cycle,
  - configured agents (from the registry) with their actions and
    permissions,
  - configured provider credentials: key names only, with
    present/missing (never values),
  - registry validation problems.
- `aloop version` (or `aloop --version`) — installed version.
- `aloop help` — usage.

Missing, stale, or unreadable status is reported explicitly; the CLI
never writes state.

## Terminal UI (agentic-loop-tui)

The loop exposes a redacted, machine-readable TUI contract in
`runtime/tui_status.json` and `runtime/tui_control.json`
(`python3 loop.py --tui-snapshot` writes them; they are refreshed after
every cycle). The standalone TUI lives in its own repository
(`iolite-Team/agentic-loop-tui`, content kept in `tui/` here for
review). It reads those files, never imports loop code, and can edit
only validated control values: work mode (`auto` | `targeted`), the
repo/issue target (checked against the org repo list), the goal and
work specification (size-bounded, secret-free). Invalid edits are
rejected and never written. Status includes cycle mode/start/end,
org/repo/issue context, selected provider plus provider health and
cooldowns, test result, mutation state, exhausted/blocked/idle
state, and redacted recent actions. See `tui/README.md` for the
startup command, keyboard controls, and file contract.

## Per-agent settings (`agent_settings.ini`)

To run **multiple agents** with per-agent settings, keep an optional
`agent_settings.ini` (INI, same style as `activities.ini`/`agents.ini`).
Each section under `[agents]` is one agent:

```ini
[agents]
[coder]
work_type = work                    ; conversation|work|work_checker|
                                   ; pr_checker|triage|worker (or a list)
models = work=opencode,kilo         ; optional per-work-type provider chain
                                   ; override (empty = activities.ini routes)
timeout_seconds = 1800              ; time per answer/action
max_runs = 5                        ; runs before the agent ends its work
                                   ; (0 = keep running until stopped)
interval_seconds = 0                ; delay between runs
enabled = true
concurrency = 1                     ; parallel slots for this agent
[pr-reviewer]
work_type = pr_checker
models = pr_checker=kilo,groq
timeout_seconds = 900
max_runs = 10
interval_seconds = 30
```

Run the loop and it reads `agent_settings.ini` and starts every agent in
it (however many you define — explicit sections and/or `[work_types]`
counts). Multi-agent is **on by default** when the settings file exists;
set `LOOP_MULTI_AGENT=0` to force the classic single cycle, or point at a
different file with `LOOP_AGENT_SETTINGS_FILE=/path/to.ini`. If the file is
absent or invalid, the loop falls back to the classic single cycle (the
error is recorded in `Settings.agent_settings_error`). Each agent uses its
own work type, provider/model chain, per-answer timeout and run limit, and
ends its work after `max_runs` runs (then the daemon re-runs them on the
next tick). Cycles share the loop's provider cooldowns/state and are
serialized with a lock (true per-agent parallelism with isolated worktrees
is tracked in #100).

**Fleet counts (issue #100).** An optional `[work_types]` section sets how
many agents of each work type to run; types not listed fall back to 1
(`worker` defaults to 3). Explicit `[agents.*]` entries always run too, and
name collisions with a generated `<work_type>-<n>` are skipped:

```ini
[work_types]
worker = 3
work = 1
```

**Default fleet (`agent_settings.ini`).** The shipped file defines 5 agents:
`issues` (work type `triage` → `issue_triage`/`issue_creation`, NVIDIA, long
timeout), `future-1`/`future-2` (work type `work` → coding/repair, commits
and PRs), `review` (work type `pr_checker` → `pr_feedback`, NVIDIA; it
reviews but does **not** auto-merge — merges follow the existing automerge
gates), and `testing` (work type `worker`, i.e. a full cycle incl. tests,
every 4h via `interval_seconds = 14400`). All use the NVIDIA
`nemotron-3.5-super` model with a 3600s per-answer timeout. See
[#106](https://github.com/iolite-Team/agentic-loop/issues/106) (standalone
issue editor that rewrites bodies/labels) and [#107](https://github.com/iolite-Team/agentic-loop/issues/107)
(test-only periodic agent) for the standalone behaviors the current cycle-based
agents approximate; periodic triage/review are tracked in #49/#50.

**Work types.** `conversation`, `work`, `work_checker`, `pr_checker`,
`triage` (issue_triage + issue_creation), `worker`. Only `worker` publishes
the shared activity feed by default (see below).

**Worker-only activity feed (issue #101).** Only `worker`-type agents publish
the shared activity/status feed (`activity`/`provider`/`current_work`);
`conversation`, `work_checker` and `pr_checker` agents still run and log but
don't overwrite the feed. Change the set with the
`LOOP_FEED_WORK_TYPES` env var (comma-separated work types, default
`worker`).

**Repo discovery (issue #102).** Before the first cycle the loop runs
`repo_discovery_script` (default `scripts/discover_repos.py`, or the built-in
`sync_repos`) to clone any missing org repos, so agents always see the full
org checkout.

Unknown work types, bad integers/booleans, or a missing `[agents]`/`[work_types]`
section are reported via `Settings.agent_settings_error`; the loop then falls
back to the classic single cycle instead of crashing. See `test_loop.py`
(`TestAgentSettings`, `TestAgentRunner`, `TestAgentWorkflowWiring`,
`TestWorkTypeCounts`, `TestWorkerOnlyFeed`, `TestRepoDiscoveryStartup`).

## Agent registry (`agents.ini`)

`agents.ini` is the canonical registry of which agent handles each
responsibility/action and which permissions that agent has or
needs. Actions: `issue_triage`, `issue_creation`, `coding`, `repair`,
`pr_feedback`, `comment_reply`, `merge`, `handoff`. Agents:
`loop`, `opencode`, `kilo`, `human`. It is cross-checked against the
per-activity provider routes in `activities.ini` by
`validate_registry` / `load_registry_checked` (run by `aloop info`
and `python3 loop.py --doctor`). Keep it updated whenever agents,
actions, or permissions change.

## Versioning

agentic-loop uses semantic versions. The version lives in
`agentic_loop/__init__.py` (`__version__`, currently `0.1.0`).
Bump it in a PR; `aloop version` and `aloop info` report the
installed version, and `install.sh` prints the version when it
installs `aloop`. Releases are tagged `v<version>`.

## Layout

```
loop.py                  entry shim
aloop                   CLI shim (info/version; installed by install.sh)
agentic_loop/
  config.py              .env parsing + Settings
  messages.py            static comment templates (messages.ini)
  providers.py           opencode/kilo chain, exhaustion detection, scrubbing
  github.py              gh-based GitHub client + org repo sync
  workflow.py            the cycle: PR feedback, issues, tests, PRs, merges
  prompts.py             agent prompts + GitHub comments
  state.py               runtime/state.json (cooldowns, cursors, status)
  status.py              `aloop info`: status collection + rendering
  cli.py                 aloop CLI entry (info/version)
  registry.py            agents.ini registry loading + validation
  agent_settings.py      agent_settings.ini parsing/validation/defaults
  agent_runner.py        concurrent per-agent scheduler
  multi_agent.py         wires agent_settings.ini into the daemon/--once
  main.py                --doctor/--once/--daemon/--dry-run
  tui.py                 redacted TUI status/control contract (issue #38)
install.sh               one-script deploy (deps, clone, env, schedule, doctor, aloop, TUI repo)
deploy/                  systemd + cron templates
tests/test_loop.py       offline tests (fakes + temp git repos, no keys spent)
tui/                     standalone TUI project (agentic-loop-tui content)
.env.example             provider keys + every LOOP_* setting
activities.ini           per-activity provider routing (fallback order)
agents.ini               canonical agent responsibility/action/permission registry
agent_settings.ini       optional per-agent runtime settings (work type, models,
                        timeout, run limit; see "Per-agent settings")
messages.ini             static comment templates (kickoff "On it!")
.env                     real keys — gitignored, local only
runtime/                 state + logs — gitignored
CONTRIBUTING.md          rules for humans and agents (same on every org repo)
```

## License

MIT — see [LICENSE](LICENSE). Env values are secrets and are never part
of the repository.

<!-- scratch merge test: loop should review and merge via admin bypass -->
