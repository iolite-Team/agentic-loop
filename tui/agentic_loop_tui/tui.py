"""Terminal UI driver: key handling for the TUI.

Keys (see tui/README.md):
  r       refresh status/control from the loop files
  q       quit
  h, ?    help
  g       edit the controlled goal (prompts for the new text)
  w       edit the work specification (prompts for the new text)
  m       cycle mode: prompt for "auto" or "targeted"
  t       set target: prompts for a repo and an issue number
  l       show the last cycle result and the tail of the loop log
"""
from __future__ import annotations

import sys
from pathlib import Path

from . import contract, status as status_mod
from .render import redact_value

HELP = """keys:
  r       refresh status/control from the loop files
  q       quit
  h, ?    help
  g       edit the controlled goal
  w       edit the work specification
  m       cycle mode (auto|targeted)
  t       set target (repo, issue)
  l       show last cycle result and loop log tail
"""


def control_path(loop_root) -> Path:
    return Path(loop_root) / "runtime" / "tui_control.json"


class Terminal:
    def __init__(self, loop_root=None, prompt=None, answers=None, secrets=()):
        self.loop_root = loop_root if loop_root is not None else status_mod.default_loop_root()
        self._prompt = prompt if prompt is not None else (lambda msg: input(msg))
        self.answers = list(answers or [])
        self.secrets = list(secrets)
        self.status = None
        self.control = None
        self.error = None

    # -- helpers ------------------------------------------------------------
    def _ask(self, msg: str) -> str:
        if self.answers:
            return self.answers.pop(0)
        return self._prompt(msg)

    def _org_repos(self):
        if self.status is not None:
            repos = ((self.status.get("context") or {}).get("repos")) or []
            if isinstance(repos, list):
                return [str(r) for r in repos]
        return []

    def refresh(self):
        self.status, self.control, self.error = status_mod.fetch_snapshot(self.loop_root)
        return self.status, self.control, self.error

    def _current_control(self):
        if self.control is not None:
            return dict(self.control)
        return contract.default_control()

    def apply_control(self, updates: dict) -> bool:
        """Merge updates into the current control, validate, and write the
        control file. Invalid values are never applied."""
        control = self._current_control()
        control.update(updates)
        try:
            control = contract.validate_control(control, org_repos=self._org_repos())
        except contract.ControlError as exc:
            self.error = str(exc)
            return False
        if self.loop_root is None:
            return False
        contract.save_control(control_path(self.loop_root), control)
        self.control = control
        return True

    # -- key handling --------------------------------------------------------
    def handle_key(self, key: str) -> bool:
        if key in ("r", "R"):
            self.refresh()
            return False
        if key in ("q", "Q"):
            return True
        if key in ("h", "?"):
            print(HELP)
            return False
        if key == "g":
            if not self._editable("edit_goal"):
                self.error = "refused: read_only.edit_goal is false"
                return False
            new = self._ask("new goal: ")
            self.apply_control({"goal": new})
            return False
        if key == "w":
            if not self._editable("edit_work_spec"):
                self.error = "refused: read_only.edit_work_spec is false"
                return False
            new = self._ask("new work specification: ")
            self.apply_control({"work_spec": new})
            return False
        if key == "m":
            mode = self._ask("work mode (auto|targeted): ").strip()
            self.apply_control({"work_mode": mode})
            return False
        if key == "t":
            repo = self._ask("repo (blank to clear): ").strip()
            issue = self._ask("issue number (blank to clear): ").strip()
            updates = {"repo": repo if repo else None, "issue": None}
            if issue:
                if not issue.isdigit():
                    self.error = f"invalid issue number: {issue!r}"
                    return False
                updates["issue"] = int(issue)
            self.apply_control(updates)
            return False
        if key == "l":
            self.show_last_cycle()
            return False
        return False

    def _editable(self, flag: str) -> bool:
        ro = (self._current_control().get("read_only") or {})
        return bool(ro.get(flag, True))

    def show_last_cycle(self):
        if self.status is None:
            print("No loop status (missing or unreadable loop state).")
            return
        out = redact_value(self.status, self.secrets)
        last = out.get("last_cycle")
        if last is None:
            print("Last cycle: none")
            return
        print(f"Last cycle: outcome={last.get('outcome')} finished_at={last.get('finished_at')}")
        for a in last.get("actions") or []:
            print(f"  - {a}")
        log_path = None
        if self.loop_root is not None:
            cand = Path(self.loop_root) / "runtime" / "logs" / "agentic-loop.log"
            if cand.exists():
                log_path = cand
        if log_path is not None:
            try:
                lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                lines = []
            print(f"Loop log tail ({len(lines)} lines):")
            for ln in lines[-10:]:
                print(f"  {ln}")


def main(argv=None) -> int:
    import argparse

    parser = argparse.ArgumentParser(prog="agentic-loop-tui", description=__doc__)
    parser.add_argument("--loop-root", default=None,
                        help="loop repo root (default: $LOOP_ROOT or ~/iolite-Team/agentic-loop)")
    args = parser.parse_args(sys.argv[1:] if argv is None else argv)

    term = Terminal(loop_root=args.loop_root)
    term.refresh()
    if argv is None:
        for line in sys.stdin:
            key = line.strip()[:1]
            if not key:
                continue
            if term.handle_key(key):
                break
    else:
        for a in argv:
            if a in ("-h", "--help"):
                print(HELP)
                return 0
            if term.handle_key(a[:1]):
                break
    return 0
