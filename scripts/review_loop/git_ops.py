"""Commit and push after a successful round: only what the loop wrote.

This used to run ``git add -A`` and commit the whole tree. A tree is often shared:
other sessions edit it at the same time and leave their work uncommitted, so
``--auto-commit`` committed and pushed their half-finished changes under a "Round N:
apply fixes" message. The loop knows what it changed -- the merge agent's edits,
measured by ``tree_state`` before and after it runs -- so it stages and commits those
paths and nothing else (``git commit --only``, so even another session's staged files
stay out of the commit), and pushes only when that commit is all there is to push.

What it cannot tell apart is two writers of one file. A file that already had
uncommitted changes when the merge agent started is left uncommitted, with a warning,
rather than committed whole with someone else's edits in it (``own_changes``); so is
one that changed again after the fix, while the gate ran (``commit_and_push``). A
file another session changes while the merge agent runs looks like the agent's.
"""

from __future__ import annotations

import os
import subprocess
from typing import TYPE_CHECKING

from .config import GIT
from .tamper import fingerprint

if TYPE_CHECKING:
    from pathlib import Path

#: --literal-pathspecs: a path is a name, never a glob that could widen the commit.
_GIT = [GIT, "--literal-pathspecs"]
#: The paths go in on stdin, NUL-separated, not as arguments: a large fix set
#: overflows the argument list.
_PATHS_ON_STDIN = ["--pathspec-from-file=-", "--pathspec-file-nul"]
#: Above this, a file's size, mode and mtime stand for its content: it is listed
#: twice a round, and a large untracked build artefact was hashed whole each time.
_HASHED_UP_TO = 16 << 20


class GitStateError(RuntimeError):
    """git could not say what the tree holds; nothing is committed on a guess."""


def _git(args: list[str], repo: Path, paths: list[str] | None = None) -> str:
    """Run git and return its output, or raise ``GitStateError`` if it failed.

    In the filesystem's encoding both ways: decoded as UTF-8 with replacement, a name
    that is not UTF-8 came back as one no file has, and could not be staged.
    """
    stdin = None if paths is None else b"".join(os.fsencode(p) + b"\0" for p in paths)
    done = subprocess.run(
        [*_GIT, *args, *([] if paths is None else _PATHS_ON_STDIN)],
        cwd=repo,
        input=stdin,
        stdin=subprocess.DEVNULL if stdin is None else None,
        capture_output=True,
        check=False,
    )
    if done.returncode != 0:
        why = os.fsdecode(done.stderr).strip()
        raise GitStateError(f"git {args[0]} failed: {why}")
    return os.fsdecode(done.stdout)


def _content(path: Path) -> str:
    """What ``path`` holds, as the tamper check fingerprints it: content and mode (a
    fix that only makes a script executable is a change), a link's target, a pipe
    without opening it, a submodule by what is under it."""
    try:
        large = path.lstat().st_size > _HASHED_UP_TO
    except OSError:
        large = False
    return fingerprint(path, cheap=large)


def tree_state(repo: Path) -> dict[str, str]:
    """Every path git reports as changed or untracked, with what it holds.

    A rename or copy names two paths, and both are kept: a ``git mv`` by the merge
    agent changes the old path too, and committing only the new one would leave the
    old one in the commit. Git reports one in either column: staged (``R ``), or in
    the worktree, for a file added with ``git add -N`` (`` R``).
    """
    out = _git(["status", "--porcelain=v1", "-z", "--untracked-files=all"], repo)
    entries = out.split("\0")
    state: dict[str, str] = {}
    i = 0
    while i < len(entries):
        entry = entries[i]
        i += 1
        if len(entry) < 4:
            continue
        paths = [entry[3:]]
        if (entry[0] in "RC" or entry[1] in "RC") and i < len(entries):
            paths.append(entries[i])  # the source, in a field of its own
            i += 1
        for path in paths:
            state[path] = _content(repo / path)
    return state


def paths_changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """The paths whose content differs between two ``tree_state`` snapshots."""
    return sorted(
        p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
    )


def own_changes(
    before: dict[str, str], repo: Path, session: Path
) -> tuple[dict[str, str], list[str]]:
    """What changed in ``repo`` since ``before``: the loop's own, each with what it
    holds now, and the shared.

    Shared: files that already had uncommitted changes in ``before``. Committing one
    commits it whole, someone else's edits included, so it is not committed. Neither
    has the loop's session directory, where the merge agent's prompt and output are
    written when it sits inside the repository.
    """
    session = session.resolve()
    after = tree_state(repo)
    changed = [
        p
        for p in paths_changed(before, after)
        if not (repo / p).resolve().is_relative_to(session)
    ]
    own = {p: after.get(p, "<clean>") for p in changed if p not in before}
    return own, [p for p in changed if p in before]


def _empty_tree(repo: Path) -> str:
    return _git(["hash-object", "-t", "tree", "/dev/null"], repo).strip()


def commit_and_push(
    round_num: int, n_fixes: int, repo: Path, fixed: dict[str, str]
) -> bool:
    """Commit and push ``fixed`` (what the loop itself changed, with what each held
    then) and nothing else.

    A path that changed again since -- the gate's tests wrote to it -- is left out:
    what is committed is what the merge agent wrote. Each path left is staged if it
    is on disk or in the index, and committed if it is also or only in HEAD: the old
    path of a ``git mv`` is already staged as deleted, and ``git add`` refuses it. A
    file that was untracked and is now gone is in none of them, and is left out
    rather than failing the round.
    """
    try:
        paths = _unchanged_since(fixed, repo)
        if paths:
            has_head = _has_head(repo)
            index = set(_git(["ls-files", "-z"], repo).split("\0"))
            head = (
                set(
                    _git(["ls-tree", "-r", "-z", "--name-only", "HEAD"], repo).split(
                        "\0"
                    )
                )
                if has_head
                else set()
            )
            stage = [p for p in paths if p in index or os.path.lexists(repo / p)]
            paths = [p for p in paths if p in head or p in stage]
            if stage:
                _git(["add", "-A"], repo, stage)
            # --no-renames: a rename is listed as its new path alone, and the old
            # one would be dropped here.
            base = "HEAD" if has_head else _empty_tree(repo)
            listing = ["diff", "--cached", "--no-renames", "--name-only", "-z", base]
            staged = set(_git(listing, repo).split("\0"))
            paths = [p for p in paths if p in staged]
        if not paths:
            print(f"  Nothing to commit after round {round_num}")
            return True
        msg = (
            f"Round {round_num}: apply {n_fixes} fixes from ensemble review\n\n"
            "Applied by merge agent (clean context).\n\n"
            "Co-Authored-By: review-loop <noreply@anthropic.com>"
        )
        _git(["commit", "-m", msg, "--only"], repo, paths)
        return _push(repo)
    except GitStateError as e:
        print(f"  Commit failed: {e}")
        return False


def _unchanged_since(fixed: dict[str, str], repo: Path) -> list[str]:
    """The paths in ``fixed`` that still hold what they held after the fix."""
    if not fixed:
        return []
    now = tree_state(repo)
    moved = [p for p, held in fixed.items() if now.get(p, "<clean>") != held]
    if moved:
        print(f"  Not committed, changed again after the fix: {', '.join(moved)}")
    return [p for p in fixed if p not in moved]


def _has_head(repo: Path) -> bool:
    try:
        _git(["rev-parse", "--verify", "-q", "HEAD"], repo)
    except GitStateError:
        return False  # a repository with no commit yet
    return True


def _push(repo: Path) -> bool:
    """Push the round's commit, if it is all a push would send.

    A bare push sends every commit the branch has that its upstream lacks, and in a
    shared tree some may be another session's, not yet meant to go. Then the commit
    stays local, and the run says so. A branch with no upstream is pushed as before.
    """
    try:
        ahead = _git(["rev-list", "--count", "@{upstream}..HEAD"], repo).strip()
    except GitStateError:
        ahead = "1"
    if ahead != "1":
        print(
            f"  Committed, not pushed: the branch is {ahead} commits ahead of its"
            " upstream, and the others are not this round's"
        )
        return True
    push = subprocess.run(
        [GIT, "push"],
        cwd=repo,
        capture_output=True,
        stdin=subprocess.DEVNULL,
        check=False,
    )
    if push.returncode != 0:
        print(f"  Push failed: {os.fsdecode(push.stderr)}")
        return False
    return True
