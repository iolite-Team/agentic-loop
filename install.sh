#!/usr/bin/env bash
# iolite-Team agentic loop — one-script deploy for a fresh PC.
#
#   git clone https://github.com/iolite-Team/agentic-loop ~/iolite-Team/agentic-loop
#   cd ~/iolite-Team/agentic-loop
#   ./install.sh                      # deps + clone org repos + .env + cron (every 15 min)
#   ./install.sh --schedule systemd   # systemd user timer instead of cron
#   ./install.sh --schedule systemd-daemon   # continuous daemon service
#   ./install.sh --schedule none      # no schedule; run manually only
#
# Safe parts: installs missing tools it can (git/python3/gh/opencode/kilo),
# clones/pulls every repo in the org into LOOP_HOME, creates .env from
# .env.example if missing (chmod 600), installs the schedule, runs doctor.
# Never prints or commits secrets. Re-running is idempotent.
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
ORG="${LOOP_ORG:-iolite-Team}"
SCHEDULE="cron"
INTERVAL="${LOOP_CRON_INTERVAL_MINUTES:-15}"
SKIP_DEPS=0
SKIP_CLONE=0
if [ "$(basename "$REPO_DIR")" = "agentic-loop" ]; then
  LOOP_HOME="${LOOP_HOME:-$(dirname "$REPO_DIR")}"
else
  LOOP_HOME="${LOOP_HOME:-$HOME/iolite-Team}"
fi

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
case "$SCHEDULE" in cron|systemd|systemd-daemon|none) ;; *) echo "bad --schedule: $SCHEDULE" >&2; exit 2 ;; esac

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
if ! have python3 || ! python3 -c 'import sys; raise SystemExit(0 if sys.version_info>=(3,9) else 1)'; then
  [ "$SKIP_DEPS" = 0 ] && try_install_pkg python3 python3 python3
  have python3 || die "python3 >= 3.9 is required"
fi
PYTHON="$(command -v python3)"
[ "$SKIP_DEPS" = 0 ] && { have git || try_install_pkg git git git; have gh || try_install_pkg gh gh gh; }
have git || die "git is required"
if ! have gh; then warn "gh missing — loop needs it for GitHub ops. Install: https://cli.github.com/"; fi
have flock || warn "flock missing (cron single-instance guard) — apt: util-linux / brew: util-linux"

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

Manual runs:
  cd "$REPO_DIR" && python3 loop.py --doctor     # check everything
  cd "$REPO_DIR" && python3 loop.py --dry-run    # plan a cycle, change nothing
  cd "$REPO_DIR" && python3 loop.py --once       # one cycle now
  cd "$REPO_DIR" && python3 loop.py --daemon     # continuous until killed

Before it can code: fill API keys in $REPO_DIR/.env and run 'gh auth login' as an
iolite-Team member if doctor says gh is unauthenticated.

Disable schedule:
  cron:    crontab -e   (delete the iolite agentic-loop block)
  systemd: systemctl --user disable --now agentic-loop.timer agentic-loop-daemon.service
EOF
