"""--auto-commit commits only what the loop itself changed.

A tree is often shared: other sessions edit it at the same time and leave work
uncommitted, some of it staged. commit_and_push used to ``git add -A`` and commit
everything, so a review round committed and pushed another session's half-finished
changes under its own "apply fixes" message.
"""

from __future__ import annotations

import io
import json
import os
import signal
import subprocess
from contextlib import redirect_stdout
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

import scripts.review_until_converged as loop
from scripts.review_loop import git_ops
from scripts.review_loop.merge_agent import files_written


def _git(repo: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=repo, check=True, capture_output=True, text=True
    ).stdout


def _repo(tmp_path: Path, commit: bool = True) -> Path:
    remote = tmp_path / "remote.git"
    repo = tmp_path / "work"
    subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
    subprocess.run(["git", "init", "-q", "-b", "main", str(repo)], check=True)
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "t")
    _git(repo, "config", "commit.gpgsign", "false")
    if not commit:
        return repo
    for name in ("theirs.txt", "fixed.txt", "staged.txt", "old.txt"):
        (repo / name).write_text("base\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "base")
    _git(repo, "remote", "add", "origin", str(remote))
    _git(repo, "push", "-q", "-u", "origin", "main")
    return repo


def _committed(repo: Path) -> list[str]:
    return sorted(_git(repo, "show", "--name-only", "--format=", "HEAD").split())


def _pushed(repo: Path) -> bool:
    return _git(repo, "rev-parse", "HEAD") == _git(repo, "rev-parse", "origin/main")


def _their_work(repo: Path) -> None:
    """Another session's work, in the tree before the merge agent runs."""
    (repo / "theirs.txt").write_text("their edit\n")
    (repo / "their-new.txt").write_text("untracked\n")
    (repo / "staged.txt").write_text("their staged edit\n")
    _git(repo, "add", "staged.txt")


def _transcript(round_dir: Path, *wrote: Path, tool: str = "Edit") -> None:
    """The merge agent's transcript, as claude's stream-json writes it."""
    events = [
        {"type": "system", "subtype": "init"},
        *(
            {
                "type": "assistant",
                "message": {
                    "content": [
                        {"type": "text", "text": "fixing"},
                        {"type": "tool_use", "name": tool, "input": {"file_path": str(p)}},
                    ]
                },
            }
            for p in wrote
        ),
        {"type": "assistant", "message": {"content": [{"type": "tool_use",
            "name": "Read", "input": {"file_path": "/read/only.txt"}}]}},
        "not an event",
        {"type": "result", "subtype": "success"},
    ]  # fmt: skip
    (round_dir / "merge-output.jsonl").write_text(
        "\n".join(json.dumps(e) for e in events) + "\nnot json\n"
    )


def _own(repo: Path, before: dict[str, str]) -> dict[str, str]:
    """What the loop takes as the merge agent's, as it does after the fix."""
    return git_ops.own_changes(before, repo, repo.parent / "session")[0]


def test_commits_only_the_loops_own_changes(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _their_work(repo)
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").write_text("fixed\n")
    (repo / "new-fix.txt").write_text("new\n")
    fixed = _own(repo, before)
    assert sorted(fixed) == ["fixed.txt", "new-fix.txt"]

    assert git_ops.commit_and_push(1, 2, repo, fixed)
    assert _committed(repo) == ["fixed.txt", "new-fix.txt"]
    # The other session's work is untouched and uncommitted, its staged file staged.
    status = _git(repo, "status", "--porcelain")
    assert " M theirs.txt" in status
    assert "?? their-new.txt" in status
    assert "M  staged.txt" in status
    assert _pushed(repo)


def test_nothing_changed_commits_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _their_work(repo)
    head = _git(repo, "rev-parse", "HEAD")
    assert git_ops.commit_and_push(1, 0, repo, {})
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_rename_commits_both_paths(tmp_path: Path) -> None:
    # Only the new path was recorded, so the commit added it and kept the old one.
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    _git(repo, "mv", "old.txt", "renamed.txt")
    fixed = _own(repo, before)
    assert sorted(fixed) == ["old.txt", "renamed.txt"]

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert "old.txt" not in _git(repo, "ls-tree", "--name-only", "HEAD").split()
    assert _git(repo, "status", "--porcelain") == ""


def test_a_file_made_and_deleted_does_not_stop_the_commit(tmp_path: Path) -> None:
    # Untracked before and gone after: `git add` failed on it, and the round with it.
    repo = _repo(tmp_path)
    (repo / "scratch.txt").write_text("untracked\n")
    before = git_ops.tree_state(repo)
    (repo / "scratch.txt").unlink()
    (repo / "fixed.txt").write_text("fixed\n")
    fixed = _own(repo, before) | {"scratch.txt": "<clean>"}

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert _committed(repo) == ["fixed.txt"]


def test_the_session_directory_is_not_a_change(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    session = repo / "data" / "reviews" / "loop_1"
    session.mkdir(parents=True)
    before = git_ops.tree_state(repo)
    (session / "merge-prompt.md").write_text("prompt\n")
    (repo / "fixed.txt").write_text("fixed\n")
    own, shared, foreign = git_ops.own_changes(before, repo, session)
    assert (list(own), shared, foreign) == (["fixed.txt"], [], [])


def test_a_file_already_changed_is_not_committed(tmp_path: Path) -> None:
    # Committed whole, it carried the other session's edit along with the fix.
    repo = _repo(tmp_path)
    _their_work(repo)
    before = git_ops.tree_state(repo)
    (repo / "theirs.txt").write_text("their edit\nand the fix\n")
    (repo / "fixed.txt").write_text("fixed\n")
    own, shared, _ = git_ops.own_changes(before, repo, tmp_path / "session")
    assert (list(own), shared) == (["fixed.txt"], ["theirs.txt"])

    assert git_ops.commit_and_push(1, 2, repo, own)
    assert _committed(repo) == ["fixed.txt"]
    assert " M theirs.txt" in _git(repo, "status", "--porcelain")


def test_a_file_changed_again_after_the_fix_is_not_committed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # The gate runs between the fix and the commit, and its tests can write.
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").write_text("fixed\n")
    (repo / "new-fix.txt").write_text("new\n")
    fixed = _own(repo, before)
    (repo / "new-fix.txt").write_text("rewritten by a test\n")

    assert git_ops.commit_and_push(1, 2, repo, fixed)
    assert _committed(repo) == ["fixed.txt"]
    assert "new-fix.txt" in capsys.readouterr().out


def test_a_mode_change_is_a_change(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").chmod(0o755)
    fixed = _own(repo, before)
    assert list(fixed) == ["fixed.txt"]

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert _git(repo, "ls-tree", "HEAD", "fixed.txt").startswith("100755")


def test_a_new_dangling_link_is_committed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    (repo / "link").symlink_to("nowhere")
    fixed = _own(repo, before)
    assert list(fixed) == ["link"]

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert _committed(repo) == ["link"]


def test_a_name_that_is_not_utf8_is_committed(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    name = os.fsdecode(b"caf\xe9.txt")
    (repo / name).write_text("fixed\n")
    fixed = _own(repo, before)
    assert list(fixed) == [name]

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert _git(repo, "status", "--porcelain") == ""


def test_a_repository_with_no_commit_yet(tmp_path: Path) -> None:
    repo = _repo(tmp_path, commit=False)
    (repo / "fixed.txt").write_text("fixed\n")
    fixed = _own(repo, {})

    # No remote to push to: the commit is what is under test.
    git_ops.commit_and_push(1, 1, repo, fixed)
    assert _committed(repo) == ["fixed.txt"]


def test_another_sessions_unpushed_commit_is_not_pushed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # A bare push sends every commit the upstream lacks, theirs with the round's.
    repo = _repo(tmp_path)
    (repo / "theirs.txt").write_text("their commit\n")
    _git(repo, "commit", "-qam", "theirs, not yet to go")
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").write_text("fixed\n")

    assert git_ops.commit_and_push(1, 1, repo, _own(repo, before))
    assert _committed(repo) == ["fixed.txt"]
    assert not _pushed(repo)
    assert "not pushed" in capsys.readouterr().out


def test_the_loop_names_what_it_leaves_out(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    _their_work(repo)
    before = git_ops.tree_state(repo)
    (repo / "theirs.txt").write_text("both\n")
    round_dir = tmp_path / "session" / "round-1"
    round_dir.mkdir(parents=True)
    _transcript(round_dir, repo / "theirs.txt")
    assert loop._fixed_paths(before, repo, round_dir.parent, round_dir) == ({}, False)
    assert "theirs.txt" in capsys.readouterr().out


def test_a_pipe_or_a_link_is_not_read(tmp_path: Path) -> None:
    # A named pipe in place of a tracked file blocked the snapshot; a link was
    # followed to its target, /dev/zero without end.
    repo = _repo(tmp_path)
    (repo / "fixed.txt").unlink()
    os.mkfifo(repo / "fixed.txt")
    (repo / "zero").symlink_to("/dev/zero")

    def hung(*_: object) -> None:
        pytest.fail("tree_state blocked")

    old = signal.signal(signal.SIGALRM, hung)
    signal.alarm(10)
    try:
        state = git_ops.tree_state(repo)
    finally:
        signal.alarm(0)
        signal.signal(signal.SIGALRM, old)
    assert state["zero"].startswith("link:")
    assert state["fixed.txt"].startswith("special:")


def test_a_rename_in_the_worktree_column_is_parsed(tmp_path: Path) -> None:
    # `git add -N` reports a rename as " R new\0old": the old path was read as an entry.
    repo = _repo(tmp_path)
    (repo / "old.txt").write_text("a long enough line to be a rename\n" * 5)
    _git(repo, "commit", "-qam", "longer")
    (repo / "old.txt").rename(repo / "new.txt")
    _git(repo, "add", "-N", "new.txt")
    assert set(git_ops.tree_state(repo)) == {"new.txt", "old.txt"}


def test_a_path_staged_as_it_is_in_head_commits_nothing(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    head = _git(repo, "rev-parse", "HEAD")
    assert git_ops.commit_and_push(1, 1, repo, {"fixed.txt": "<clean>"})
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_refused_commit_fails_the_round(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    hook = repo / ".git" / "hooks" / "pre-commit"
    hook.write_text("#!/bin/sh\nexit 1\n")
    hook.chmod(0o755)
    (repo / "fixed.txt").write_text("fixed\n")
    head = _git(repo, "rev-parse", "HEAD")
    assert not git_ops.commit_and_push(1, 1, repo, _own(repo, {}))
    assert _git(repo, "rev-parse", "HEAD") == head


def test_a_refused_push_fails_the_round(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    _git(repo, "remote", "set-url", "origin", str(tmp_path / "gone.git"))
    (repo / "fixed.txt").write_text("fixed\n")
    assert not git_ops.commit_and_push(1, 1, repo, _own(repo, {}))


def test_a_failed_listing_is_an_error_not_an_empty_tree(tmp_path: Path) -> None:
    with pytest.raises(git_ops.GitStateError):
        git_ops.tree_state(tmp_path)  # not a repository


def test_a_failed_listing_fails_the_commit(tmp_path: Path) -> None:
    (tmp_path / "fixed.txt").write_text("fixed\n")
    assert not git_ops.commit_and_push(1, 1, tmp_path, {"fixed.txt": "x"})


def test_a_glob_character_in_a_path_is_a_name(tmp_path: Path) -> None:
    # --literal-pathspecs: `*.txt` must not stage every .txt in the tree.
    repo = _repo(tmp_path)
    _their_work(repo)
    before = git_ops.tree_state(repo)
    (repo / "*.txt").write_text("odd name\n")
    fixed = _own(repo, before)
    assert list(fixed) == ["*.txt"]

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert _committed(repo) == ["*.txt"]


def test_a_file_the_merge_agent_did_not_write_is_not_committed(
    tmp_path: Path,
) -> None:
    # Clean before, changed while the fix ran -- by another session, not the agent.
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").write_text("fixed\n")
    (repo / "theirs.txt").write_text("written meanwhile\n")
    own, shared, foreign = git_ops.own_changes(
        before, repo, tmp_path / "session", {"fixed.txt"}
    )
    assert (list(own), shared, foreign) == (["fixed.txt"], [], ["theirs.txt"])


def test_the_files_written_are_read_from_the_transcript(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    (repo / "sub").mkdir()
    _transcript(tmp_path, repo / "fixed.txt", repo / "sub" / "new.txt", tool="Write")
    assert files_written(tmp_path, repo) == {"fixed.txt", "sub/new.txt"}
    assert files_written(tmp_path / "none", repo) is None


def test_an_unreadable_transcript_commits_nothing(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    (repo / "fixed.txt").write_text("fixed\n")
    round_dir = tmp_path / "session" / "round-1"
    round_dir.mkdir(parents=True)
    assert loop._fixed_paths(before, repo, round_dir.parent, round_dir) == ({}, False)
    assert "transcript cannot be read" in capsys.readouterr().out


def test_a_repo_below_the_top_of_its_work_tree(tmp_path: Path) -> None:
    # git status names paths from the top; ls-files and pathspecs from the cwd.
    repo = _repo(tmp_path)
    (repo / "pkg").mkdir()
    (repo / "pkg" / "mod.py").write_text("x = 1\n")
    _git(repo, "add", "-A")
    _git(repo, "commit", "-qm", "pkg")
    _git(repo, "push", "-q")
    before = git_ops.tree_state(repo / "pkg")
    (repo / "pkg" / "mod.py").write_text("x = 2\n")
    fixed = _own(repo / "pkg", before)
    assert list(fixed) == ["pkg/mod.py"]

    assert git_ops.commit_and_push(1, 1, repo / "pkg", fixed)
    assert _committed(repo) == ["pkg/mod.py"]
    assert _pushed(repo)


def test_a_link_loop_does_not_stop_the_round(tmp_path: Path) -> None:
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    (repo / "a").symlink_to("b")
    (repo / "b").symlink_to("a")
    assert sorted(_own(repo, before)) == ["a", "b"]


def test_a_deletion_already_staged_is_committed(tmp_path: Path) -> None:
    # In HEAD only: not staged again, which git refuses, but committed.
    repo = _repo(tmp_path)
    before = git_ops.tree_state(repo)
    _git(repo, "rm", "-q", "old.txt")
    fixed = _own(repo, before)
    assert list(fixed) == ["old.txt"]

    assert git_ops.commit_and_push(1, 1, repo, fixed)
    assert "old.txt" not in _git(repo, "ls-tree", "--name-only", "HEAD").split()


def test_with_anything_left_out_the_commit_stays_local(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # It holds only part of what the gate passed: pushed, it is untested as a whole.
    repo = _repo(tmp_path)
    (repo / "fixed.txt").write_text("fixed\n")
    assert git_ops.commit_and_push(1, 1, repo, _own(repo, {}), push=False)
    assert _committed(repo) == ["fixed.txt"]
    assert not _pushed(repo)
    assert "not pushed" in capsys.readouterr().out


def test_a_branch_with_no_upstream_is_not_pushed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    # Nothing to measure what a push would send against.
    repo = _repo(tmp_path)
    _git(repo, "checkout", "-q", "-b", "topic")
    (repo / "fixed.txt").write_text("fixed\n")
    assert git_ops.commit_and_push(1, 1, repo, _own(repo, {}))
    assert _committed(repo) == ["fixed.txt"]
    assert "no upstream" in capsys.readouterr().out
    assert "topic" not in _git(repo, "ls-remote", "--heads", "origin")


class TestTheRound:
    """--auto-commit's place in a round: a git that cannot list the tree stops it."""

    @staticmethod
    def _round(tmp_path: Path, **patches: Any) -> tuple[int | None, str]:
        diff = tmp_path / "diff.patch"
        diff.write_text("+ a line\n")
        audit = tmp_path / "audit.json"
        audit.write_text("{}")
        blocking = {
            "reviewer": "a",
            "findings": [{"severity": "critical", "issue": "y"}],
        }
        out = io.StringIO()
        with (
            mock.patch.object(loop, "collect_diff", return_value=(diff, 1)),
            mock.patch.object(loop, "run_preflight", return_value=audit),
            mock.patch.object(loop, "launch_reviewers"),
            mock.patch.object(loop, "extract_results", return_value=[blocking] * 4),
            mock.patch.object(loop, "write_artifacts_key"),
            mock.patch.object(loop, "describe_outputs", return_value=""),
            mock.patch.object(loop.tamper, "report", return_value=[]),
            mock.patch.object(loop, "run_gate", return_value=(True, "")),
            mock.patch.multiple(loop, **patches),
            redirect_stdout(out),
        ):
            code, _ = loop._run_one_round(1, tmp_path, tmp_path, {}, "", set(), True)
        return code, out.getvalue()

    def test_no_listing_before_the_fix_stops_it_unfixed(self, tmp_path: Path) -> None:
        fix = mock.Mock(return_value=True)
        failed = mock.Mock(side_effect=git_ops.GitStateError("git status failed"))
        code, said = self._round(tmp_path, tree_state=failed, apply_fixes=fix)
        assert code == 5
        assert "Cannot record the tree" in said
        fix.assert_not_called()

    def test_no_listing_after_the_fix_stops_it_uncommitted(
        self, tmp_path: Path
    ) -> None:
        commit = mock.Mock(return_value=True)
        failed = mock.Mock(side_effect=git_ops.GitStateError("git status failed"))
        code, said = self._round(
            tmp_path,
            tree_state=mock.Mock(return_value={}),
            apply_fixes=mock.Mock(return_value=True),
            work_tree=mock.Mock(return_value=tmp_path),
            own_changes=failed,
            commit_and_push=commit,
        )
        assert code == 5
        assert "Cannot tell what the fix changed" in said
        commit.assert_not_called()
