"""Worktree lifecycle: a reset must undo a previously applied candidate patch."""

from __future__ import annotations

import subprocess

from repoforge.generator.worktree import reset_worktree


def _git(cwd, *args: str) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True, text=True)


def test_reset_worktree_reverts_patch_and_removes_untracked(tmp_path):
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    (repo / "core.py").write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "core.py")
    _git(repo, "commit", "-m", "base")

    # Simulate a candidate patch and a copied feature test left behind.
    (repo / "core.py").write_text("x = 2\n", encoding="utf-8")
    (repo / "tests").mkdir()
    (repo / "tests" / "test_feature.py").write_text("def test_x(): pass\n", encoding="utf-8")

    reset_worktree(repo)

    assert (repo / "core.py").read_text(encoding="utf-8") == "x = 1\n"
    assert not (repo / "tests" / "test_feature.py").exists()
