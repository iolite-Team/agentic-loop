# Agentic Loop

**Issue → branch → agent → PR → review → merge → verify. Repeat.**

This repository holds the agentic workflow for the `iolite-Team` org: the
loop that AI agents (and their human operators) follow to change code in
the [iolite](https://github.com/iolite-Team/iolite) language repo and here. It contains the loop's
docs, templates, and environment contract — no agent runner code yet.

> **Status: Phase 0 — scaffold.** Rules, templates, and env contract are
> in place. The automated runner that drives the loop is a later phase
> (see the roadmap in the iolite repo, `docs/ROADMAP.md`).

## The loop

Canonical rules live in [CONTRIBUTING.md](CONTRIBUTING.md); the short
version:

1. **Issue** — open an issue with acceptance criteria → `#<id>`
2. **Branch** — `<type>/<id>-<slug>` off fresh `development`
3. **Agent** — works only inside the issue's scope; commits as
   `<type>(<scope>): summary (#<id>)`
4. **PR** — target `development`, `Closes #<id>`, agent attribution,
   test evidence pasted in
5. **Review** — ≥1 approval (never the author), threads resolved,
   fresh approval after new pushes
6. **Merge** — squash by a reviewer/maintainer; branch auto-deletes
7. **Verify** — issue auto-closed; loop back to 1

`development` is protected by the same PR-required ruleset on every repo
in this org: no direct pushes (org admins emergency-bypass only), no
force-push, linear history, squash/rebase merges only.

## Roles (same on every org repo)

| Team | Permission | Who |
| --- | --- | --- |
| `@iolite-Team/maintainers` | maintain | Approve/merge, manage issues & settings |
| `@iolite-Team/agent-operators` | push (write) | People who run agents; open PRs, never merge own |
| `@iolite-Team/reviewers` | triage | Review and manage issues, no code pushes |

Add people via the commands in CONTRIBUTING.md §1.

## Environment

There is exactly **one** env file: `.env` in this folder.

- `.env` — real keys, local only. **Gitignored — never commit it.**
- `.env.example` — every key name with a blank value. Committed.

Setup on a new machine:

```sh
cp .env.example .env   # then fill in real values locally
```

The keys were consolidated from the operator's earlier local env files
into this single `.env` (6 keys, no duplicates). If a future tool needs
a new key, add its name to `.env.example` in the same PR that starts
using it — example first, secret locally, never the other way around.

## Layout

```
README.md            this file — the loop at a glance
CONTRIBUTING.md      full rules: roles, branches, commits, PRs, agent rules
CODEOWNERS           maintainers auto-review every PR
.github/             PR + issue templates (blank issues disabled)
.env.example         env contract: all key names, no values
.env                 real keys — gitignored, local only, never commit
```

Sibling repo: [`https://github.com/iolite-Team/iolite`](https://github.com/iolite-Team/iolite) — the token-efficient language
this loop exists to build.

## License

MIT — see [LICENSE](LICENSE). Env values are secrets and are never part
of the repository.
