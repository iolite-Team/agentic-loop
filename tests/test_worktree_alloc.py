"""Offline tests for per-agent worktree allocation (issue #68 Phase A).

Run: python3 -m unittest discover -s tests -k worktree -v
"""
import json
import shutil
import subprocess
import tempfile
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from agentic_loop.worktree_alloc import (
    ACTIVE,
    RELEASED,
    AllocationRegistry,
    WorktreeAllocError,
)


def git(cwd, *args, check=True):
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if check and r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {(r.stdout + r.stderr).strip()}")
    return (r.stdout or "").strip()


def make_repo(root: Path, name: str = "repo") -> Path:
    repo = root / name
    repo.mkdir(parents=True)
    git(repo, "init", "-b", "main")
    git(repo, "config", "user.name", "Tester")
    git(repo, "config", "user.email", "tester@example.test")
    git(repo, "config", "commit.gpgsign", "false")
    (repo / "README.md").write_text("seed\n", encoding="utf-8")
    (repo / "shared.txt").write_text("base\n", encoding="utf-8")
    git(repo, "add", "-A")
    git(repo, "commit", "-m", "seed")
    return repo


class TestWorktreeAlloc(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(self.tmp, ignore_errors=True))
        self.repo = make_repo(self.tmp, "myrepo")
        self.registry = AllocationRegistry()

    def _status(self, repo: Path) -> str:
        return git(repo, "status", "--porcelain")

    def test_simultaneous_agents_same_repo_get_isolated_worktrees(self):
        a1 = self.registry.allocate(self.repo, "agent-a", "issue-1")
        a2 = self.registry.allocate(self.repo, "agent-b", "issue-2")

        self.assertNotEqual(a1.worktree_path, a2.worktree_path)
        self.assertNotEqual(a1.branch, a2.branch)
        self.assertTrue(Path(a1.worktree_path).is_dir())
        self.assertTrue(Path(a2.worktree_path).is_dir())
        self.assertEqual(a1.state, ACTIVE)
        self.assertEqual(a2.state, ACTIVE)
        self.assertEqual(a1.agent_id, "agent-a")
        self.assertEqual(a2.agent_id, "agent-b")

        # Each worktree is a real checkout on its own branch.
        self.assertEqual(git(Path(a1.worktree_path), "branch", "--show-current"), a1.branch)
        self.assertEqual(git(Path(a2.worktree_path), "branch", "--show-current"), a2.branch)

        # Changes in one worktree do not appear in the other or in main.
        (Path(a1.worktree_path) / "a1.txt").write_text("from-a1\n", encoding="utf-8")
        (Path(a2.worktree_path) / "a2.txt").write_text("from-a2\n", encoding="utf-8")
        git(Path(a1.worktree_path), "add", "a1.txt")
        git(Path(a1.worktree_path), "commit", "-m", "a1 change")
        git(Path(a2.worktree_path), "add", "a2.txt")
        git(Path(a2.worktree_path), "commit", "-m", "a2 change")

        self.assertFalse((Path(a2.worktree_path) / "a1.txt").exists())
        self.assertFalse((Path(a1.worktree_path) / "a2.txt").exists())
        self.assertFalse((self.repo / "a1.txt").exists())
        self.assertFalse((self.repo / "a2.txt").exists())
        self.assertEqual(self._status(self.repo), "")

    def test_main_checkout_untouched_after_allocate_and_release(self):
        before_head = git(self.repo, "rev-parse", "HEAD")
        before_status = self._status(self.repo)
        alloc = self.registry.allocate(self.repo, "agent-a", "issue-1")
        (Path(alloc.worktree_path) / "shared.txt").write_text("changed\n", encoding="utf-8")
        git(Path(alloc.worktree_path), "add", "shared.txt")
        git(Path(alloc.worktree_path), "commit", "-m", "change in worktree")

        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before_head)
        self.assertEqual(self._status(self.repo), before_status)
        self.assertEqual((self.repo / "shared.txt").read_text(encoding="utf-8"), "base\n")

        # Unmerged work: safe default refuses branch deletion; force cleans up.
        with self.assertRaises(WorktreeAllocError):
            self.registry.release(alloc, force=False)
        # Worktree is gone but branch may remain; force completes cleanup.
        self.registry.release(alloc, force=True)
        self.assertEqual(git(self.repo, "rev-parse", "HEAD"), before_head)
        self.assertEqual(self._status(self.repo), before_status)
        self.assertEqual((self.repo / "shared.txt").read_text(encoding="utf-8"), "base\n")

    def test_duplicate_task_key_refused_while_active(self):
        self.registry.allocate(self.repo, "agent-a", "issue-1")
        with self.assertRaises(WorktreeAllocError) as ctx:
            self.registry.allocate(self.repo, "agent-b", "issue-1")
        self.assertIn("already has an active allocation", str(ctx.exception))

    def test_same_task_key_allowed_after_release(self):
        a1 = self.registry.allocate(self.repo, "agent-a", "issue-1")
        self.registry.release(a1)
        a2 = self.registry.allocate(self.repo, "agent-a", "issue-1")
        self.assertEqual(a2.state, ACTIVE)
        self.assertTrue(Path(a2.worktree_path).is_dir())

    def test_release_refuses_wrong_owner(self):
        alloc = self.registry.allocate(self.repo, "agent-a", "issue-1")
        forged = type(alloc)(
            agent_id="agent-b",
            task_key=alloc.task_key,
            repo=alloc.repo,
            branch=alloc.branch,
            worktree_path=alloc.worktree_path,
            state=alloc.state,
        )
        with self.assertRaises(WorktreeAllocError) as ctx:
            self.registry.release(forged)
        self.assertIn("owned by", str(ctx.exception))
        # Original allocation still active and worktree still present.
        self.assertTrue(Path(alloc.worktree_path).exists())
        self.assertEqual(self.registry.active_for_task(alloc.repo, alloc.task_key).agent_id, "agent-a")

    def test_double_release_is_idempotent(self):
        alloc = self.registry.allocate(self.repo, "agent-a", "issue-1")
        first = self.registry.release(alloc)
        self.assertEqual(first.state, RELEASED)
        second = self.registry.release(alloc)
        self.assertEqual(second.state, RELEASED)
        # worktree is gone, branch is gone
        self.assertFalse(Path(alloc.worktree_path).exists())
        r = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{alloc.branch}"],
                           cwd=self.repo, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)

    def test_release_after_manual_worktree_deletion(self):
        alloc = self.registry.allocate(self.repo, "agent-a", "issue-1")
        wt = Path(alloc.worktree_path)
        self.assertTrue(wt.exists())
        # Simulate crash / manual cleanup of the directory.
        shutil.rmtree(wt)
        self.assertFalse(wt.exists())

        released = self.registry.release(alloc)
        self.assertEqual(released.state, RELEASED)
        # Branch cleaned up too.
        r = subprocess.run(["git", "show-ref", "--verify", "--quiet", f"refs/heads/{alloc.branch}"],
                           cwd=self.repo, capture_output=True, text=True)
        self.assertNotEqual(r.returncode, 0)
        # Registry can allocate again cleanly.
        again = self.registry.allocate(self.repo, "agent-a", "issue-1")
        self.assertEqual(again.state, ACTIVE)

    def test_refuses_when_branch_already_exists(self):
        git(self.repo, "branch", "agent/agent-a/issue-1")
        with self.assertRaises(WorktreeAllocError) as ctx:
            self.registry.allocate(self.repo, "agent-a", "issue-1")
        self.assertIn("branch already exists", str(ctx.exception))

    def test_refuses_when_worktree_path_exists(self):
        # Pre-create the deterministic target path as a plain dir.
        target = self.registry.worktree_path_for(self.repo, "agent-a", "issue-1")
        target.mkdir(parents=True)
        with self.assertRaises(WorktreeAllocError) as ctx:
            self.registry.allocate(self.repo, "agent-a", "issue-1")
        self.assertIn("worktree path already exists", str(ctx.exception))

    def test_registry_json_roundtrip(self):
        a1 = self.registry.allocate(self.repo, "agent-a", "issue-1")
        a2 = self.registry.allocate(self.repo, "agent-b", "issue-2")
        payload = self.registry.to_dict()
        # Must be JSON-serializable.
        encoded = json.dumps(payload)
        loaded = AllocationRegistry.from_dict(json.loads(encoded))
        self.assertEqual(set(loaded.allocations.keys()), set(self.registry.allocations.keys()))
        got = loaded.active_for_task(a1.repo, a1.task_key)
        self.assertIsNotNone(got)
        self.assertEqual(got.agent_id, "agent-a")
        self.assertEqual(got.branch, a1.branch)
        self.assertEqual(got.worktree_path, a1.worktree_path)
        # Loaded registry can release.
        loaded.release(got)
        self.assertEqual(loaded.active_for_task(a1.repo, a1.task_key), None)
        # Original a2 still active in loaded copy.
        self.assertIsNotNone(loaded.active_for_task(a2.repo, a2.task_key))

    def test_registry_save_load(self):
        self.registry.allocate(self.repo, "agent-a", "issue-1")
        path = self.tmp / "state" / "allocations.json"
        self.registry.save(path)
        loaded = AllocationRegistry.load(path)
        self.assertIsNotNone(loaded.active_for_task(str(self.repo.resolve()), "issue-1"))

    def test_different_repos_same_task_key_are_independent(self):
        other = make_repo(self.tmp, "otherrepo")
        a1 = self.registry.allocate(self.repo, "agent-a", "issue-1")
        a2 = self.registry.allocate(other, "agent-a", "issue-1")
        self.assertNotEqual(a1.worktree_path, a2.worktree_path)
        self.assertEqual(Path(a1.worktree_path).joinpath("README.md").read_text(), "seed\n")
        self.assertEqual(Path(a2.worktree_path).joinpath("README.md").read_text(), "seed\n")

    def test_release_rejects_mismatched_record(self):
        alloc = self.registry.allocate(self.repo, "agent-a", "issue-1")
        bad = type(alloc)(
            agent_id=alloc.agent_id,
            task_key=alloc.task_key,
            repo=alloc.repo,
            branch=alloc.branch,
            worktree_path=alloc.worktree_path + "-other",
            state=alloc.state,
        )
        with self.assertRaises(WorktreeAllocError) as ctx:
            self.registry.release(bad)
        self.assertIn("does not match registry", str(ctx.exception))


class TestBackendIntegration(unittest.TestCase):
    """Issue #68: the workflow's allocation helpers integrate with the registry."""

    def _make_workflow(self, tmp: Path):
        import subprocess
        from agentic_loop.config import Settings
        from agentic_loop.state import State
        from agentic_loop.workflow import Workflow

        repo = make_repo(tmp, "myrepo")
        loop_repo = tmp / "home" / "myrepo"
        loop_repo.mkdir(parents=True, exist_ok=True)
        subprocess.run(["git", "clone", "-q", str(repo), str(loop_repo)],
                       check=True, capture_output=True)
        alloc_path = tmp / "worktree_allocations.json"
        settings = Settings(repo_root=tmp, env={}, home=tmp / "home",
                           operator="loop-bot", worktree_allocation=True,
                           worktree_allocations=alloc_path)
        state = State(tmp / "state.json")
        wf = Workflow(settings, None, [], state,
                      agent_runner=lambda prompt, cwd: None,
                      log=lambda *a: None)
        return wf

    def test_allocate_and_release_through_workflow(self):
        import shutil
        import tempfile
        tmp = Path(tempfile.mkdtemp())
        self.addCleanup(lambda: shutil.rmtree(tmp, ignore_errors=True))
        wf = self._make_workflow(tmp)
        alloc_path = wf._allocate_worktree("myrepo", "agent-a", "myrepo#1", "main")
        self.assertIsNotNone(alloc_path)
        self.assertTrue(alloc_path.is_dir())
        self.assertTrue(wf._alloc_path.exists())
        wf._release_worktree(alloc_path)
        self.assertFalse(alloc_path.exists())
        reg = AllocationRegistry.load(wf._alloc_path)
        self.assertTrue(any(a.state == RELEASED for a in reg.allocations.values()))


if __name__ == "__main__":
    unittest.main()
