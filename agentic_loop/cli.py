"""Installed CLI: `aloop info`, `aloop version` (#51).

Read-only: `info` reports loop status from the machine-readable
status source (runtime/state.json) plus configuration; it never
changes loop state.
"""
from __future__ import annotations

import sys
from pathlib import Path

USAGE = """usage: aloop <command>

commands:
  info    report loop status (read-only)
  version print the installed version
  help    this help
"""


def main(argv: list[str] | None = None, repo_root=None, env=None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    if not argv or argv[0] in ("help", "--help", "-h"):
        print(USAGE)
        return 0
    cmd = argv[0]
    if cmd in ("version", "--version", "-v"):
        from . import __version__
        print(__version__)
        return 0
    if cmd in ("info", "status"):
        from .config import Settings
        from .status import collect_status, redact, render_status
        if repo_root is None:
            repo_root = Path(__file__).resolve().parent.parent
        if env is not None:
            settings = Settings(repo_root=Path(repo_root), env=env)
        else:
            settings = Settings.from_env(Path(repo_root))
        status = collect_status(settings)
        text = render_status(status)
        secrets = [v for v in settings.env.values() if isinstance(v, str) and v.strip()]
        print(redact(text, secrets))
        return 0
    print(USAGE, file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
