#!/usr/bin/env python3
"""Discover repositories in the configured GitHub org and clone any missing ones."""
import json, subprocess, sys
from pathlib import Path

def main():
    org = sys.argv[1] if len(sys.argv) > 1 else "iolite-Team"
    dest = Path(sys.argv[2]) if len(sys.argv) > 2 else Path.home() / org
    dest.mkdir(parents=True, exist_ok=True)
    out = subprocess.check_output(["gh", "repo", "list", org, "--limit", "200", "--json", "name,sshUrl"], text=True)
    repos = json.loads(out)
    for r in repos:
        target = dest / r["name"]
        if not target.exists():
            subprocess.run(["git", "clone", r["sshUrl"], str(target)], check=False)
    print(f"discovered {len(repos)} repos into {dest}")

if __name__ == "__main__":
    main()
