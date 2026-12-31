"""Platform abstraction for the agentic loop.

Centralises OS detection and the per-platform choices the loop makes:
scheduler, file locking, executable extensions, path separators and line
endings. Unix-only behaviour (``flock``, systemd, crontab) lives behind
explicit platform branches so macOS and Windows degrade *explicitly*
instead of silently failing.
"""
from __future__ import annotations

import os
import shutil
import sys
from pathlib import Path

LINUX = "linux"
MACOS = "darwin"
WINDOWS = "windows"

#: Scheduler install.sh uses by default on each OS.
DEFAULT_SCHEDULER = {
    LINUX: "cron",
    MACOS: "launchd",
    WINDOWS: "task-scheduler",
}

#: CLI tools the doctor check looks for to confirm scheduling works on each OS.
SCHEDULER_TOOLS = {
    LINUX: ["flock", "crontab", "systemctl"],
    MACOS: ["launchctl", "crontab"],
    WINDOWS: ["schtasks", "powershell", "pwsh"],
}


class PlatformError(RuntimeError):
    """Raised for platforms the loop cannot support on."""


def current_platform() -> str:
    """Return one of ``"linux"``, ``"darwin"`` or ``"windows"``.

    Raises :class:`PlatformError` for anything else so callers never guess
    at an unknown operating system.
    """
    plat = sys.platform
    if plat.startswith("win") or plat in ("cygwin", "msys"):
        return WINDOWS
    if plat == "darwin":
        return MACOS
    if plat.startswith("linux"):
        return LINUX
    if os.name == "nt":
        return WINDOWS
    if os.name == "posix":
        return LINUX  # best-effort for other Unix-like systems
    raise PlatformError(
        f"unsupported platform: sys.platform={sys.platform!r}, os.name={os.name!r}"
    )


def is_windows() -> bool:
    return current_platform() == WINDOWS


def is_macos() -> bool:
    return current_platform() == MACOS


def is_linux() -> bool:
    return current_platform() == LINUX


def default_scheduler() -> str:
    """The scheduling mechanism install.sh uses by default on this OS."""
    return DEFAULT_SCHEDULER[current_platform()]


def scheduler_tools() -> list[str]:
    """CLI tools whose presence means scheduling works on this OS."""
    return list(SCHEDULER_TOOLS[current_platform()])


def lock_command(lock_file: str | Path) -> list[str]:
    """Command to acquire an exclusive, non-blocking file lock.

    ``flock -n`` on Linux/macOS when the util-linux ``flock`` binary is
    installed.  Empty list on Windows — Git Bash does not ship ``flock``
    and there is no stdlib cross-process lock, so callers must handle the
    absence explicitly (the Windows task-scheduler serialises runs itself).
    """
    if not (is_linux() or is_macos()):
        return []
    if shutil.which("flock"):
        return ["flock", "-n", str(lock_file)]
    return []


def executable_ext() -> str:
    """Executable suffix for this OS (``.exe`` on Windows, empty otherwise)."""
    return ".exe" if is_windows() else ""


def line_ending() -> str:
    """Line ending for generated text files on this OS (CRLF on Windows)."""
    return "\r\n" if is_windows() else "\n"


def shell_text(lines: list[str]) -> str:
    """Join lines with this OS's line ending, always ending with one."""
    if not lines:
        return ""
    return line_ending().join(lines) + line_ending()
