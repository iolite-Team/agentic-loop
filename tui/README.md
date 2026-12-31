# agentic-loop-tui

Standalone terminal UI for monitoring and controlling an Agentic Loop
deployment (issue #38). This is the content of the `iolite-Team/agentic-loop-tui`
repository; it is kept in this repo under `tui/` for review and installed by
the loop's `install.sh`.

## Dependencies

Python 3.9+, standard library only (`json`, `pathlib`, `argparse`, ...).
No third-party packages.

## Startup command

With the loop checked out (default loop root: `$LOOP_ROOT` or
`~/iolite-Team/agentic-loop`):

```sh
python3 -m agentic_loop_tui tui --loop-root <loop-root>
```

Keys:

- `r` — refresh status/control from the loop files
- `q` — quit
- `h`, `?` — help
- `g` — edit the controlled goal (prompts for the new text)
- `w` — edit the work specification (prompts for the new text)
- `m` — cycle mode: prompt for `auto` or `targeted`
- `t` — set the target: prompts for a repo and an issue number
- `l` — show the last cycle result and the tail of the loop log

## Local file contract

The loop writes (redacted, secret-free):

- `<loop-root>/runtime/tui_status.json` — status snapshot
- `<loop_root>/runtime/tui_control.json` — validated control

### Status fields

`version`, `loop` (state, phase, pid, started_at, updated_at, finished_at,
current_work, activity, provider), `cycle` (mode, started_at, ended_at,
elapsed_seconds), `context` (org, repos, repo, issue), `provider`
(selected, health per provider, cooldown per provider), `test`
(result, command), `mutation` (state), `state` (exhausted, blocked, idle),
`actions` (redacted recent actions), `last_cycle`.

### Control fields

`work_mode` (`auto` or `targeted`), `repo`, `issue`, `goal`, `work_spec`,
and `read_only` flags (`edit_goal`, `edit_work_spec`, `change_target`).

### Validation

Edits are validated before anything is written: unknown/missing keys,
invalid work mode, unknown repository, non-positive issue number,
oversized goal/work specification, and secret values in goal/work_spec
are all rejected and never applied. The TUI never displays or writes
secret values; the loop redacts as well.
