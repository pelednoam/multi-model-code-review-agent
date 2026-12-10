"""--auto-commit commits only what the loop itself changed.

A tree is often shared: other sessions edit it at the same time and leave work
uncommitted, some of it staged. commit_and_push used to ``git add -A`` and commit
everything, so a review round committed and pushed another session's half-finished
changes under its own "apply fixes" message.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

from scripts.review_loop import git_ops


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path) -> Path:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    for name in ("theirs.txt", "fixed.txt", "staged.txt", "old.txt"):
        (repo / name).write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo


def _committed(repo: Path) -> list[str]:
    return sorted(_git(repo, "show", "--name-only", "--format=", "HEAD").split())


def _their_work(repo: Path) -> None:
    """Another session's work, in the tree before the merge agent runs."""
    (repo / "theirs.txt").write_text("their edit\n")
    (repo / "their-new.txt").write_text("untracked\n")
    (repo / "staged.txt").write_text("their staged edit\n")
    _git(repo, "add", "staged.txt")


def test_commits_only_the_loops_own_changes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _their_work(repo)
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").write_text("fixed\n")
    (repo / "new-fix.txt").write_text("new\n")
    paths = git_ops.paths_changed(before, git_ops.tree_state(repo))
    assert paths == ["fixed.txt", "new-fix.txt"]

    assert git_ops.commit_and_push(1, 2, repo, paths)
    assert _committed(repo) == ["fixed.txt", "new-fix.txt"]
    # The other session's work is untouched and uncommitted, its staged file staged.
    status = _git(repo, "status", "--porcelain")
    assert " M theirs.txt" in status
    assert "?? their-new.txt" in status
    assert "M  staged.txt" in status
    assert _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "origin/main")


def test_nothing_changed_commits_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _their_work(repo)
    head = _git(repo, "rev-parse", "HEAD")
    assert git_ops.commit_and_push(1, 0, repo, [])
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_rename_commits_both_paths(tmp_path: Path) -> None:
    # Only the new path was recorded, so the commit added it and kept the old one.
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    _git(repo, "mv", "old.txt", "renamed.txt")
    paths = git_ops.paths_changed(before, git_ops.tree_state(repo))
    assert paths == ["old.txt", "renamed.txt"]

    assert git_ops.commit_and_push(1, 1, repo, paths)
    assert "old.txt" not in _git(repo, "ls-tree", "--name-only", "HEAD").split()
    assert _git(repo, "status", "--porcelain") == ""


def test_a_file_made_and_deleted_does_not_stop_the_commit(tmp_path: Path) -> None:
    # Untracked before and gone after: `git add` failed on it, and the round with it.
    repo = _repo(tmp_path)
    (repo / "scratch.txt").write_text("theirs, untracked\n")
    before = git_ops.tree_state(repo)
    (repo / "scratch.txt").unlink()
    (repo / "fixed.txt").write_text("fixed\n")
    paths = git_ops.paths_changed(before, git_ops.tree_state(repo))
    assert paths == ["fixed.txt", "scratch.txt"]

    assert git_ops.commit_and_push(1, 1, repo, paths)
    assert _committed(repo) == ["fixed.txt"]


def test_the_session_directory_is_not_a_change(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    session = repo / "data" / "reviews" / "loop_1"
    session.mkdir(parents=True)
    before = git_ops.tree_state(repo)
    (session / "merge-prompt.md").write_text("prompt\n")
    (repo / "fixed.txt").write_text("fixed\n")
    assert git_ops.loop_changes(before, repo, session) == ["fixed.txt"]


def test_a_glob_character_in_a_path_is_a_name(tmp_path: Path) -> None:
    # --literal-pathspecs: `*.txt` must not stage every .txt in the tree.
    repo = _repo(tmp_path)
    _their_work(repo)
    before = git_ops.tree_state(repo)
    (repo / "*.txt").write_text("odd name\n")
    paths = git_ops.paths_changed(before, git_ops.tree_state(repo))
    assert paths == ["*.txt"]

    assert git_ops.commit_and_push(1, 1, repo, paths)
    assert _committed(repo) == ["*.txt"]
