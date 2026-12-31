"""Offline tests for the platform abstraction.

Covers OS detection, scheduler selection, file locking, line endings,
path/executable handling per platform, and explicit failure on unknown OS.

Run: python3 -m unittest discover -s tests -v
"""
import os
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import agentic_loop.platform as platform_mod
from agentic_loop.platform import (
    LINUX,
    MACOS,
    WINDOWS,
    PlatformError,
    current_platform,
    default_scheduler,
    executable_ext,
    is_linux,
    is_macos,
    is_windows,
    line_ending,
    lock_command,
    scheduler_tools,
    shell_text,
)


def _platform(plat: str):
    return mock.patch.object(sys, "platform", plat)


class TestPlatformDetection(unittest.TestCase):
    def test_current_platform_linux(self):
        with _platform("linux"):
            self.assertEqual(current_platform(), LINUX)

    def test_current_platform_macos(self):
        with _platform("darwin"):
            self.assertEqual(current_platform(), MACOS)

    def test_current_platform_windows(self):
        with _platform("win32"):
            self.assertEqual(current_platform(), WINDOWS)

    def test_helpers(self):
        with _platform("win32"):
            self.assertTrue(is_windows())
            self.assertFalse(is_macos())
            self.assertFalse(is_linux())
        with _platform("darwin"):
            self.assertTrue(is_macos())
            self.assertFalse(is_windows())
        with _platform("linux"):
            self.assertTrue(is_linux())
            self.assertFalse(is_windows())
            self.assertFalse(is_macos())

    def test_unknown_platform_raises_explicitly(self):
        with _platform("plan9"), mock.patch.object(platform_mod.os, "name", "plan9"):
            with self.assertRaises(PlatformError):
                current_platform()


class TestScheduler(unittest.TestCase):
    def test_default_scheduler_per_platform(self):
        with _platform("linux"):
            self.assertEqual(default_scheduler(), "cron")
        with _platform("darwin"):
            self.assertEqual(default_scheduler(), "launchd")
        with _platform("win32"):
            self.assertEqual(default_scheduler(), "task-scheduler")

    def test_scheduler_tools_per_platform(self):
        with _platform("linux"):
            self.assertIn("flock", scheduler_tools())
            self.assertIn("crontab", scheduler_tools())
            self.assertIn("systemctl", scheduler_tools())
        with _platform("darwin"):
            self.assertIn("launchctl", scheduler_tools())
            self.assertIn("crontab", scheduler_tools())
        with _platform("win32"):
            self.assertIn("schtasks", scheduler_tools())
            self.assertIn("powershell", scheduler_tools())


class TestFileLocking(unittest.TestCase):
    def test_lock_command_linux_flock_available(self):
        with _platform("linux"), mock.patch(
            "agentic_loop.platform.shutil.which", return_value="/usr/bin/flock"
        ):
            self.assertEqual(
                lock_command("runtime/loop.lock"), ["flock", "-n", "runtime/loop.lock"]
            )

    def test_lock_command_linux_flock_missing_returns_empty(self):
        with _platform("linux"), mock.patch(
            "agentic_loop.platform.shutil.which", return_value=None
        ):
            self.assertEqual(lock_command("runtime/loop.lock"), [])

    def test_lock_command_macos_flock_available(self):
        with _platform("darwin"), mock.patch(
            "agentic_loop.platform.shutil.which", return_value="/usr/local/bin/flock"
        ):
            self.assertEqual(
                lock_command("runtime/loop.lock"), ["flock", "-n", "runtime/loop.lock"]
            )

    def test_lock_command_windows_empty(self):
        with _platform("win32"):
            self.assertEqual(lock_command("runtime/loop.lock"), [])


class TestLineEndingsAndPaths(unittest.TestCase):
    def test_line_ending_linux(self):
        with _platform("linux"):
            self.assertEqual(line_ending(), "\n")

    def test_line_ending_macos(self):
        with _platform("darwin"):
            self.assertEqual(line_ending(), "\n")

    def test_line_ending_windows(self):
        with _platform("win32"):
            self.assertEqual(line_ending(), "\r\n")

    def test_executable_ext(self):
        with _platform("win32"):
            self.assertEqual(executable_ext(), ".exe")
        with _platform("linux"):
            self.assertEqual(executable_ext(), "")

    def test_shell_text_ends_with_line_ending(self):
        with _platform("win32"):
            self.assertEqual(shell_text(["a", "b"]), "a\r\nb\r\n")
        with _platform("linux"):
            self.assertEqual(shell_text(["a", "b"]), "a\nb\n")

    def test_shell_text_empty(self):
        self.assertEqual(shell_text([]), "")

    def test_pathlib_uses_forward_slashes_posix(self):
        self.assertEqual(Path("runtime", "loop.lock").as_posix(), "runtime/loop.lock")
        self.assertEqual(Path("runtime/loop.lock").name, "loop.lock")


class TestInstallScriptSmoke(unittest.TestCase):
    def test_install_sh_has_valid_bash_syntax(self):
        install = Path(__file__).resolve().parent.parent / "install.sh"
        self.assertTrue(install.exists())
        r = subprocess.run(["bash", "-n", str(install)], capture_output=True, text=True)
        self.assertEqual(r.returncode, 0, r.stderr)


class TestCISmoke(unittest.TestCase):
    def test_ci_matrix_covers_all_platforms_and_runs_make_test(self):
        ci = (
            Path(__file__).resolve().parent.parent
            / ".github"
            / "workflows"
            / "ci.yml"
        )
        self.assertTrue(ci.exists(), "CI workflow missing")
        text = ci.read_text(encoding="utf-8")
        for os_name in ("ubuntu-latest", "macos-latest", "windows-latest"):
            self.assertIn(os_name, text, f"CI matrix missing {os_name}")
        self.assertIn("make test", text)
