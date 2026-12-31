#!/usr/bin/env bash
# iolite-Team agentic loop — one-script deploy for a fresh PC.
#
#   git clone https://github.com/iolite-Team/agentic-loop ~/iolite-Team/agentic-loop
#   cd ~/iolite-Team/agentic-loop
#   ./install.sh                      # deps + clone org repos + .env + cron (every 15 min)
#   ./install.sh --schedule systemd   # systemd user timer instead of cron
#   ./install.sh --schedule systemd-daemon   # continuous daemon service
#   ./install.sh --schedule launchd   # macOS LaunchAgent (every 15 min)
#   ./install.sh --schedule task-scheduler   # Windows Task Scheduler
#   ./install.sh --schedule none      # no schedule; run manually only
#
# Safe parts: installs missing tools it can (git/python3/gh/opencode/kilo),
# clones/pulls every repo in the org into LOOP_HOME, creates .env from
# .env.example if missing (chmod 600), installs the schedule, installs
# the aloop CLI, runs doctor.
# Never prints or commits secrets. Re-running is idempotent.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORG="${LOOP_ORG:-iolite-Team}"
INTERVAL="${LOOP_CRON_INTERVAL_MINUTES:-15}"
SKIP_DEPS=0
SKIP_CLONE=0
if [ "$(basename "$REPO_DIR")" = "agentic-loop" ]; then
  LOOP_HOME="${LOOP_HOME:-$(dirname "$REPO_DIR")}"
else
  LOOP_HOME="${LOOP_HOME:-$HOME/iolite-Team}"
fi

# --- platform -----------------------------------------------------------------
# Git Bash / MSYS / Cygwin on Windows report uname like MINGW64_NT-10.0...
case "$(uname)" in
  *NT*|MINGW*|MSYS*|CYGWIN*) PLATFORM=windows ;;
  Darwin*) PLATFORM=macos ;;
  Linux*) PLATFORM=linux ;;
  *) PLATFORM=linux ;;   # best guess for other Unix-like systems
esac
# Default schedule per OS; --schedule overrides.
case "$PLATFORM" in
  macos)      SCHEDULE="launchd" ;;
  windows)    SCHEDULE="task-scheduler" ;;
  linux|*)    SCHEDULE="cron" ;;
esac

usage() { grep '^#' "${BASH_SOURCE[0]}" | sed 's/^# //'; }
while [ $# -gt 0 ]; do
  case "$1" in
    --schedule) SCHEDULE="$2"; shift 2 ;;
    --interval) INTERVAL="$2"; shift 2 ;;
    --home) LOOP_HOME="$2"; shift 2 ;;
    --org) ORG="$2"; shift 2 ;;
    --skip-deps) SKIP_DEPS=1; shift ;;
    --skip-clone) SKIP_CLONE=1; shift ;;
    -h|--help) usage; exit 0 ;;
    *) echo "unknown flag: $1" >&2; usage >&2; exit 2 ;;
  esac
done
case "$SCHEDULE" in cron|systemd|systemd-daemon|launchd|task-scheduler|none) ;; *) echo "bad --schedule: $SCHEDULE" >&2; exit 2 ;; esac

info() { printf '\033[1;34m>>>\033[0m %s\n' "$*"; }
warn() { printf '\033[1;33m!!!\033[0m %s\n' "$*" >&2; }
die()  { printf '\033[1;31mERR\033[0m %s\n' "$*" >&2; exit 1; }
have() { command -v "$1" >/dev/null 2>&1; }

try_install_pkg() { # $1=brew pkg, $2=apt pkg, $3=binary to re-check
  if have brew; then brew install "$1" >/dev/null 2>&1 || warn "brew install $1 failed"; return; fi
  if have apt-get; then
    if [ -t 0 ]; then sudo apt-get install -y "$2" || warn "apt install $2 failed"; else
      sudo -n apt-get install -y "$2" >/dev/null 2>&1 || warn "cannot apt install $2 non-interactively — install manually"; fi
    return
  fi
  warn "no brew/apt found — install $3 manually"
}

info "Agentic loop deploy: org=$ORG home=$LOOP_HOME schedule=$SCHEDULE interval=${INTERVAL}min repo=$REPO_DIR"

# --- 1. core deps -------------------------------------------------------------
if [ "$PLATFORM" = windows ] && [ "$SKIP_DEPS" = 0 ]; then
  have python3 || winget install -e --id Python.Python.3 >/dev/null 2>&1 || true
  have git    || winget install -e --id Git.Git >/dev/null 2>&1 || true
  have gh     || winget install -e --id GitHub.cli >/dev/null 2>&1 || true
fi
if ! have python3 || ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info>=(3,9) else 1)'; then
  [ "$SKIP_DEPS" = 0 ] && try_install_pkg python3 python3 python3
  have python3 || die "python3 >= 3.9 is required (python.org, or 'winget install Python.Python.3' on Windows)"
fi
PYTHON="$(command -v python3)"
[ "$SKIP_DEPS" = 0 ] && { have git || try_install_pkg git git git; have gh || try_install_pkg gh gh gh; }
have git || die "git is required (git-scm.com, or 'winget install Git.Git' on Windows)"
if ! have gh; then warn "gh missing — loop needs it for GitHub ops. Install: https://cli.github.com/ (or 'winget install GitHub.cli' on Windows)"; fi
if [ "$PLATFORM" = windows ]; then
  have flock || warn "flock missing on Windows (normal) — task-scheduler serialises runs instead of flock"
elif ! have flock; then
  warn "flock missing (cron single-instance guard) — apt: util-linux / brew: util-linux"
fi

# agent CLIs (optional individually; chain uses whichever exist)
if ! have opencode && [ "$SKIP_DEPS" = 0 ]; then
  info "opencode missing — trying official installer"
  if have curl; then curl -fsSL https://opencode.ai/install | bash >/dev/null 2>&1 || warn "opencode install failed — try: npm i -g opencode-ai"
  elif have npm; then npm install -g opencode-ai >/dev/null 2>&1 || warn "opencode install failed"; fi
  export PATH="$HOME/.opencode/bin:$PATH"
fi
if ! have kilo && ! have kilocode && [ "$SKIP_DEPS" = 0 ]; then
  info "kilo missing — trying npm @kilocode/cli"
  have npm && { npm install -g @kilocode/cli >/dev/null 2>&1 || warn "kilo install failed — see https://kilo.ai/docs/code-with-ai/platforms/cli"; }
fi

# --- 1b. aloop CLI (info/version) into the user's command path -------------
AL_LOOP_BIN_DIR="${AL_LOOP_BIN_DIR:-${HOME}/.local/bin}"
mkdir -p "$AL_LOOP_BIN_DIR"
AL_LOOP_BIN="$AL_LOOP_BIN_DIR/aloop"
if ln -sf "$REPO_DIR/aloop" "$AL_LOOP_BIN" 2>/dev/null; then
  :
else
  printf '#!/usr/bin/env python3\nimport sys\nsys.path.insert(0, "%s")\nfrom agentic_loop.cli import main\nraise SystemExit(main())\n' "$REPO_DIR" > "$AL_LOOP_BIN"
  chmod +x "$AL_LOOP_BIN"
fi
info "aloop CLI installed: $AL_LOOP_BIN (version $(cd "$REPO_DIR" && "$PYTHON" -c 'import agentic_loop; print(agentic_loop.__version__)'))"

# --- 2. clone / sync every org repo -------------------------------------------
mkdir -p "$LOOP_HOME" "$REPO_DIR/runtime/logs"
if [ "$SKIP_CLONE" = 0 ] && have gh; then
  if gh api user >/dev/null 2>&1; then
    info "syncing all $ORG repos into $LOOP_HOME"
    gh api --paginate "orgs/$ORG/repos" --jq '.[].name' | while read -r name; do
      [ -n "$name" ] || continue
      dest="$LOOP_HOME/$name"
      if [ -d "$dest/.git" ]; then
        if [ -z "$(git -C "$dest" status --porcelain 2>/dev/null)" ]; then
          git -C "$dest" fetch -q origin 2>/dev/null || true
          git -C "$dest" pull -q --ff-only >/dev/null 2>&1 || warn "pull $name failed (dirty or diverged?) — skipped"
          info "  updated $name"
        else warn "  $name has local changes — skipped pull"; fi
      elif [ -e "$dest" ]; then
        warn "$LOOP_HOME/$name exists but is not a git repo — skipped"
      else
        gh repo clone "$ORG/$name" "$dest" >/dev/null 2>&1 && info "  cloned $name" || warn "clone $name failed"
      fi
    done
  else
    warn "gh is not authenticated — after 'gh auth login' re-run ./install.sh to clone org repos"
  fi
fi

# --- 2b. TUI repo (agentic-loop-tui) ----------------------------------------
TUI_NAME="agentic-loop-tui"
TUI_DIR="$LOOP_HOME/$TUI_NAME"
if [ ! -d "$TUI_DIR/.git" ]; then
  if have gh; then
    info "TUI repo $TUI_NAME missing at $TUI_DIR — cloning"
    gh repo clone "$ORG/$TUI_NAME" "$TUI_DIR" >/dev/null 2>&1 && info "  cloned $TUI_NAME" || warn "clone $TUI_NAME failed"
  else
    warn "gh missing — install $TUI_NAME manually (see its README)"
  fi
elif [ -z "$(git -C "$TUI_DIR" status --porcelain 2>/dev/null)" ]; then
  git -C "$TUI_DIR" fetch -q origin 2>/dev/null || true
  git -C "$TUI_DIR" pull -q --ff-only >/dev/null 2>&1 || warn "pull $TUI_NAME failed (dirty or diverged?) — skipped"
else
  warn "  $TUI_NAME has local changes — skipped pull"
fi

# --- 3. env ---------------------------------------------------------------------
if [ ! -f "$REPO_DIR/.env" ]; then
  cp "$REPO_DIR/.env.example" "$REPO_DIR/.env"
  info "created .env from .env.example — NOW FILL IN YOUR API KEYS in $REPO_DIR/.env"
else
  info "keeping existing .env"
fi
chmod 600 "$REPO_DIR/.env" || true

# --- 4. schedule ------------------------------------------------------------------
case "$SCHEDULE" in
  none)
    info "no schedule installed (manual mode)"
    ;;
  cron)
    have crontab || die "crontab not found — use --schedule systemd or install cron"
    CRON_LINE="*/$INTERVAL * * * * cd \"$REPO_DIR\" && flock -n \"$REPO_DIR/runtime/loop.lock\" \"$PYTHON\" \"$REPO_DIR/loop.py\" --once >> \"$REPO_DIR/runtime/logs/cron.log\" 2>&1"
    tmp="$(mktemp)"
    { crontab -l 2>/dev/null || true; } | sed '/# >>> iolite agentic-loop/,/# <<< iolite agentic-loop/d' > "$tmp"
    { echo "# >>> iolite agentic-loop (managed by install.sh; remove with: crontab -e)"; echo "$CRON_LINE"; echo "# <<< iolite agentic-loop <<<"; } >> "$tmp"
    crontab "$tmp"; rm -f "$tmp"
    info "cron installed every ${INTERVAL} min (one cycle per run, flock-guarded)"
    ;;
  systemd|systemd-daemon)
    have systemctl || die "systemctl not found — use --schedule cron"
    units_dir="${XDG_CONFIG_HOME:-$HOME/.config}/systemd/user"
    mkdir -p "$units_dir"
    render() { sed -e "s#__REPO_DIR__#$REPO_DIR#g" -e "s#__PYTHON__#$PYTHON#g" -e "s#__INTERVAL_MINUTES__#$INTERVAL#g" "$1" > "$units_dir/$2"; }
    systemctl --user stop agentic-loop.service agentic-loop.timer agentic-loop-daemon.service >/dev/null 2>&1 || true
    if [ "$SCHEDULE" = systemd ]; then
      render "$REPO_DIR/deploy/agentic-loop.service" agentic-loop.service
      render "$REPO_DIR/deploy/agentic-loop.timer" agentic-loop.timer
      rm -f "$units_dir/agentic-loop-daemon.service"
      systemctl --user daemon-reload
      systemctl --user enable --now agentic-loop.timer
      info "systemd timer enabled (every ${INTERVAL} min, one cycle per run)"
    else
      render "$REPO_DIR/deploy/agentic-loop-daemon.service" agentic-loop-daemon.service
      rm -f "$units_dir/agentic-loop.service" "$units_dir/agentic-loop.timer"
      systemctl --user daemon-reload
      systemctl --user enable --now agentic-loop-daemon.service
      info "systemd daemon enabled (continuous; sleeps LOOP_RETRY_AFTER_SECONDS when all providers exhausted)"
    fi
    ;;
  launchd)
    have launchctl || die "launchctl not found — use --schedule cron on macOS, or install manually"
    units_dir="$HOME/Library/LaunchAgents"
    mkdir -p "$units_dir" "$REPO_DIR/runtime/logs"
    render() { sed -e "s#__REPO_DIR__#$REPO_DIR#g" -e "s#__PYTHON__#$PYTHON#g" -e "s#__INTERVAL_SECONDS__#$((INTERVAL * 60))#g" "$1" > "$units_dir/$2"; }
    render "$REPO_DIR/deploy/agentic-loop.plist" team.iolite.agentic-loop.plist
    # Best effort: launchctl bootstrap needs an Aqua user session (fails headless/in CI).
    if launchctl bootstrap "gui/$(id -u)" "$units_dir/team.iolite.agentic-loop.plist" 2>/dev/null; then
      launchctl enable "gui/$(id -u)/team.iolite.agentic-loop" 2>/dev/null || true
      info "launchd agent enabled (every ${INTERVAL} min, one cycle per run)"
    else
      warn "launchctl bootstrap needs a user session — load manually with:"
      warn "  launchctl load $units_dir/team.iolite.agentic-loop.plist"
    fi
    ;;
  task-scheduler)
    if have pwsh; then PSH=pwsh; elif have powershell; then PSH=powershell; else
      die "powershell/pwsh not found — cannot register a Windows task; use --schedule none"
    fi
    "$PSH" -NoProfile -ExecutionPolicy Bypass -File "$REPO_DIR/deploy/agentic-loop-windows.ps1" \
      -RepoDir "$REPO_DIR" -Python "$PYTHON" -IntervalMinutes "$INTERVAL" >/dev/null 2>&1 \
      || warn "task-scheduler registration failed — register manually with deploy/agentic-loop-windows.ps1"
    info "Windows task 'AgenticLoop' registered (every ${INTERVAL} min; skips if already running)"
    ;;
esac

# --- 5. doctor + summary ------------------------------------------------------------
info "running doctor..."
(cd "$REPO_DIR" && "$PYTHON" loop.py --doctor) || warn "doctor reported problems above — fix them, then re-run: python3 loop.py --doctor"

cat <<EOF

=== Agentic loop deployed ===
Loop home : $LOOP_HOME
Repo      : $REPO_DIR
Schedule  : $SCHEDULE ($INTERVAL min)
Logs      : $REPO_DIR/runtime/logs/agentic-loop.log
State     : $REPO_DIR/runtime/state.json
TUI       : $TUI_DIR (if cloned)
Launch    : agentic-loop-tui (from $TUI_DIR) — see $TUI_DIR/README.md

Manual runs:
  cd "$REPO_DIR" && python3 loop.py --doctor     # check everything
  aloop info                                     # installed CLI status (read-only)
  cd "$REPO_DIR" && python3 loop.py --dry-run    # plan a cycle, change nothing
  cd "$REPO_DIR" && python3 loop.py --once       # one cycle now
  cd "$REPO_DIR" && python3 loop.py --daemon     # continuous until killed

Before it can code: fill API keys in $REPO_DIR/.env and run 'gh auth login' as an
iolite-Team member if doctor says gh is unauthenticated.

Disable schedule:
  cron:    crontab -e   (delete the iolite agentic-loop block)
  systemd: systemctl --user disable --now agentic-loop.timer agentic-loop-daemon.service
EOF
