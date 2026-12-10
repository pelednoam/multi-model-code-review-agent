"""Commit and push after a successful round: only what the loop wrote.

This used to run ``git add -A`` and commit the whole tree. A tree is often shared:
other sessions edit it at the same time and leave their work uncommitted, so
``--auto-commit`` committed and pushed their half-finished changes under a "Round N:
apply fixes" message. The loop knows what it changed -- the merge agent's edits,
measured by ``tree_state`` before and after it runs -- so it stages and commits those
paths and nothing else (``git commit --only``, so even another session's staged files
stay out of the commit).

What it cannot tell apart is two writers of one file. A file that already had
uncommitted changes when the merge agent started is left uncommitted, with a
warning, rather than committed whole with someone else's edits in it (``own_changes``).
A file another session changes while the merge agent runs looks like the agent's.
"""

from __future__ import annotations

import hashlib
import stat
from typing import TYPE_CHECKING

from .config import GIT
from .proc import run

if TYPE_CHECKING:
    from pathlib import Path

#: --literal-pathspecs: a path is a name, never a glob that could widen the commit.
_GIT = [GIT, "--literal-pathspecs"]
#: The paths go in on stdin, NUL-separated, not as arguments: a large fix set
#: overflows the argument list.
_PATHS_ON_STDIN = ["--pathspec-from-file=-", "--pathspec-file-nul"]


class GitStateError(RuntimeError):
    """git could not say what the tree holds; nothing is committed on a guess."""


def _git(args: list[str], repo: Path, paths: list[str] | None = None) -> str:
    """Run git and return its output, or raise ``GitStateError`` if it failed."""
    if paths is None:
        done = run([*_GIT, *args], cwd=repo)
    else:
        stdin = "".join(f"{p}\0" for p in paths)
        done = run([*_GIT, *args, *_PATHS_ON_STDIN], cwd=repo, input=stdin)
    if done.returncode != 0:
        raise GitStateError(f"git {args[0]} failed: {done.stderr.strip()}")
    return done.stdout


def _content(path: Path) -> str:
    """What ``path`` holds, as a string that changes when it does.

    Without following a link, and without opening anything but a regular file: an
    untracked named pipe blocked the read, and a link to /dev/zero never ended it.
    A regular file is hashed in chunks, not read whole into memory.
    """
    try:
        mode = path.lstat().st_mode
        if stat.S_ISLNK(mode):
            return f"<link {path.readlink()}>"
        if not stat.S_ISREG(mode):
            return f"<mode {stat.S_IFMT(mode):o}>"
        with path.open("rb") as f:
            return hashlib.file_digest(f, "sha256").hexdigest()
    except FileNotFoundError:
        return "<deleted>"
    except OSError:
        return "<unreadable>"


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
) -> tuple[list[str], list[str]]:
    """What changed in ``repo`` since ``before``, as (the loop's own, shared).

    Shared: files that already had uncommitted changes in ``before``. Committing one
    commits it whole, someone else's edits included, so it is not committed. Neither
    list has the loop's session directory, where the merge agent's prompt and output
    are written when it sits inside the repository.
    """
    session = session.resolve()
    changed = [
        p
        for p in paths_changed(before, tree_state(repo))
        if not (repo / p).resolve().is_relative_to(session)
    ]
    return [p for p in changed if p not in before], [p for p in changed if p in before]


def commit_and_push(round_num: int, n_fixes: int, repo: Path, paths: list[str]) -> bool:
    """Commit and push ``paths`` (what the loop itself changed) and nothing else.

    Each path is staged if it is on disk or in the index, and committed if it is also
    or only in HEAD: the old path of a ``git mv`` is already staged as deleted, and
    ``git add`` refuses it. A file that was untracked and is now gone is in none of
    them, and is left out rather than failing the round.
    """
    try:
        if paths:
            index = set(_git(["ls-files", "-z"], repo).split("\0"))
            head = set(
                _git(["ls-tree", "-r", "-z", "--name-only", "HEAD"], repo).split("\0")
            )
            stage = [p for p in paths if p in index or (repo / p).exists()]
            paths = [p for p in paths if p in head or p in stage]
            if stage:
                _git(["add", "-A"], repo, stage)
            # --no-renames: a rename is listed as its new path alone, and the old
            # one would be dropped here.
            listing = ["diff", "--cached", "--no-renames", "--name-only", "-z", "HEAD"]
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
    except GitStateError as e:
        print(f"  Commit failed: {e}")
        return False
    push = run([GIT, "push"], cwd=repo)
    if push.returncode != 0:
        print(f"  Push failed: {push.stderr}")
        return False
    return True
