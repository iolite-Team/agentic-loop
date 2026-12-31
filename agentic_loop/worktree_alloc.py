"""Per-agent git worktree allocation for isolated concurrent work.

Tracks allocations in a JSON-able registry so a future backend can persist
and coordinate them. Stdlib only; no scheduler/policy decisions live here.
"""
from __future__ import annotations

import json
import re
import subprocess
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

ACTIVE = "active"
RELEASED = "released"


class WorktreeAllocError(RuntimeError):
    """Raised when an allocation or release cannot be completed safely."""


def _slug(value: str, max_len: int = 40) -> str:
    slug = re.sub(r"[^a-z0-9]+", "-", (value or "").lower()).strip("-")
    slug = slug[:max_len].rstrip("-")
    return slug or "task"


def _git(repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
    r = subprocess.run(["git", *args], cwd=repo, capture_output=True, text=True)
    if check and r.returncode != 0:
        out = ((r.stdout or "") + (r.stderr or "")).strip()
        raise WorktreeAllocError(f"git {' '.join(args[:3])} failed: {out[-500:]}")
    return r


def _branch_exists(repo: Path, branch: str) -> bool:
    r = _git(repo, "show-ref", "--verify", "--quiet", f"refs/heads/{branch}", check=False)
    return r.returncode == 0


def _worktree_registered(repo: Path, wt_path: Path) -> bool:
    r = _git(repo, "worktree", "list", "--porcelain", check=False)
    target = str(wt_path.resolve())
    for line in (r.stdout or "").splitlines():
        if line.startswith("worktree "):
            if str(Path(line[len("worktree "):]).resolve()) == target:
                return True
    return False


def _canonical(path: Path) -> str:
    return str(path.resolve())


@dataclass
class Allocation:
    agent_id: str
    task_key: str
    repo: str
    branch: str
    worktree_path: str
    state: str = ACTIVE

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "Allocation":
        return cls(
            agent_id=str(data["agent_id"]),
            task_key=str(data["task_key"]),
            repo=str(data["repo"]),
            branch=str(data["branch"]),
            worktree_path=str(data["worktree_path"]),
            state=str(data.get("state", ACTIVE)),
        )


@dataclass
class AllocationRegistry:
    """JSON-able registry of per-agent worktree allocations."""

    allocations: dict[str, Allocation] = field(default_factory=dict)

    @staticmethod
    def _key(repo: str, task_key: str) -> str:
        return f"{repo}::{task_key}"

    def get(self, repo: str, task_key: str) -> Allocation | None:
        return self.allocations.get(self._key(repo, task_key))

    def active_for_task(self, repo: str, task_key: str) -> Allocation | None:
        alloc = self.get(repo, task_key)
        if alloc and alloc.state == ACTIVE:
            return alloc
        return None

    def to_dict(self) -> dict[str, Any]:
        return {
            "allocations": {
                k: v.to_dict() for k, v in sorted(self.allocations.items())
            }
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> "AllocationRegistry":
        raw = data.get("allocations", {}) if isinstance(data, dict) else {}
        allocs: dict[str, Allocation] = {}
        if isinstance(raw, dict):
            for k, v in raw.items():
                if isinstance(v, dict):
                    allocs[str(k)] = Allocation.from_dict(v)
        return cls(allocations=allocs)

    def save(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_suffix(path.suffix + ".tmp")
        tmp.write_text(json.dumps(self.to_dict(), indent=2, sort_keys=True) + "\n",
                       encoding="utf-8")
        tmp.replace(path)

    @classmethod
    def load(cls, path: Path) -> "AllocationRegistry":
        if not path.exists():
            return cls()
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (ValueError, OSError):
            return cls()
        if not isinstance(data, dict):
            return cls()
        return cls.from_dict(data)

    def _record(self, alloc: Allocation) -> None:
        self.allocations[self._key(alloc.repo, alloc.task_key)] = alloc

    def worktree_path_for(self, repo_path: Path, agent_id: str, task_key: str) -> Path:
        agent_slug = _slug(agent_id, max_len=24)
        task_slug = _slug(task_key, max_len=32)
        base = repo_path.resolve().parent
        name = f"{repo_path.name}-wt-{agent_slug}-{task_slug}"
        return base / name

    def branch_for(self, agent_id: str, task_key: str) -> str:
        return f"agent/{_slug(agent_id, max_len=24)}/{_slug(task_key, max_len=48)}"

    def allocate(self, repo_path: Path, agent_id: str, task_key: str, *,
                 base_ref: str | None = None) -> Allocation:
        """Create a unique worktree + branch for (agent_id, task_key).

        Refuses if the same task_key already has an active allocation in this
        registry, or if the target worktree path / branch already exists.
        """
        if not agent_id or not str(agent_id).strip():
            raise WorktreeAllocError("agent_id is required")
        if not task_key or not str(task_key).strip():
            raise WorktreeAllocError("task_key is required")
        repo_path = Path(repo_path).resolve()
        if not (repo_path / ".git").exists():
            raise WorktreeAllocError(f"not a git repository: {repo_path}")

        repo_key = _canonical(repo_path)
        existing = self.active_for_task(repo_key, task_key)
        if existing is not None:
            raise WorktreeAllocError(
                f"task {task_key!r} already has an active allocation for agent "
                f"{existing.agent_id!r} at {existing.worktree_path}")

        branch = self.branch_for(agent_id, task_key)
        wt_path = self.worktree_path_for(repo_path, agent_id, task_key)

        # Refuse when another allocation record (even released) owns the same
        # live path/branch for a different agent to avoid clobbering.
        for other in self.allocations.values():
            if other.repo != repo_key or other.state != ACTIVE:
                continue
            if _canonical(Path(other.worktree_path)) == _canonical(wt_path) and other.agent_id != agent_id:
                raise WorktreeAllocError(
                    f"worktree path already allocated to agent {other.agent_id!r}: {wt_path}")
            if other.branch == branch and other.agent_id != agent_id:
                raise WorktreeAllocError(
                    f"branch already allocated to agent {other.agent_id!r}: {branch}")

        if wt_path.exists():
            raise WorktreeAllocError(f"worktree path already exists: {wt_path}")
        if _branch_exists(repo_path, branch):
            raise WorktreeAllocError(f"branch already exists: {branch}")
        if _worktree_registered(repo_path, wt_path):
            raise WorktreeAllocError(f"worktree already registered: {wt_path}")

        if base_ref is None:
            head = _git(repo_path, "rev-parse", "--verify", "HEAD", check=False)
            base_ref = "HEAD" if head.returncode == 0 else None
        wt_path.parent.mkdir(parents=True, exist_ok=True)
        args = ["worktree", "add", "-b", branch, str(wt_path)]
        if base_ref:
            args.append(base_ref)
        _git(repo_path, *args)

        alloc = Allocation(
            agent_id=str(agent_id),
            task_key=str(task_key),
            repo=repo_key,
            branch=branch,
            worktree_path=_canonical(wt_path),
            state=ACTIVE,
        )
        self._record(alloc)
        return alloc

    def release(self, allocation: Allocation, *, force: bool = False) -> Allocation:
        """Remove a worktree + branch safely. Idempotent.

        Refuses to remove another agent's workspace. Safe after the worktree
        directory was manually deleted.
        """
        repo_key = _canonical(Path(allocation.repo))
        key = self._key(repo_key, allocation.task_key)
        current = self.allocations.get(key)
        if current is None:
            # Unknown allocation: only allow if it is already marked released and
            # carries no live resources we can identify as someone else's.
            if allocation.state == RELEASED:
                return allocation
            raise WorktreeAllocError(
                f"allocation not found in registry for task {allocation.task_key!r}")

        if current.agent_id != allocation.agent_id:
            raise WorktreeAllocError(
                f"refusing to release task {allocation.task_key!r}: owned by "
                f"{current.agent_id!r}, not {allocation.agent_id!r}")
        if current.worktree_path != allocation.worktree_path or current.branch != allocation.branch:
            raise WorktreeAllocError(
                f"refusing to release task {allocation.task_key!r}: allocation does not match registry")

        if current.state == RELEASED:
            return current

        repo_path = Path(current.repo)
        wt_path = Path(current.worktree_path)

        # Remove worktree registration/dir. Tolerate manual deletion.
        if _worktree_registered(repo_path, wt_path):
            if wt_path.exists():
                args = ["worktree", "remove"]
                if force:
                    args.append("--force")
                args.append(str(wt_path))
                r = _git(repo_path, *args, check=False)
                if r.returncode != 0:
                    # A stale/missing-dir race can leave removal failing; fall
                    # back to prune when the directory is already gone.
                    if not wt_path.exists():
                        _git(repo_path, "worktree", "prune", check=False)
                    else:
                        out = ((r.stdout or "") + (r.stderr or "")).strip()
                        raise WorktreeAllocError(
                            f"failed to remove worktree {wt_path}: {out[-500:]}")
            else:
                # Directory was manually deleted; prune stale registration.
                _git(repo_path, "worktree", "prune", check=False)
        elif wt_path.exists():
            # Directory exists but not registered (broken state) — do not delete
            # blindly unless force is explicit; require force to avoid data loss.
            if not force:
                raise WorktreeAllocError(
                    f"worktree path exists but is not registered (use force to remove): {wt_path}")
            import shutil
            shutil.rmtree(wt_path)

        # If git left a stale admin dir, prune.
        _git(repo_path, "worktree", "prune", check=False)

        # Delete branch if it still exists. Safe if already gone.
        if _branch_exists(repo_path, current.branch):
            flag = "-D" if force else "-d"
            r = _git(repo_path, "branch", flag, current.branch, check=False)
            if r.returncode != 0:
                # If not force, refuse to leave an owned-but-unremovable branch
                # silently; surface the error.
                if not force:
                    out = ((r.stdout or "") + (r.stderr or "")).strip()
                    raise WorktreeAllocError(
                        f"failed to delete branch {current.branch}: {out[-500:]}")
                # force path: branch deletion failed but we already removed worktree;
                # fall through to mark released to keep idempotent cleanup possible.

        current.state = RELEASED
        self._record(current)
        return current
