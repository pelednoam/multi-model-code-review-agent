"""Commit and push after a successful round: only what the loop wrote.

This used to run ``git add -A`` and commit the whole tree. A tree is often shared:
other sessions edit it at the same time and leave their work uncommitted, so
``--auto-commit`` committed and pushed their half-finished changes under a "Round N:
apply fixes" message. The loop knows what it changed -- the merge agent's edits,
measured by ``tree_state`` before and after it runs -- so it stages and commits those
paths and nothing else (``git commit --only``, so even another session's staged files
stay out of the commit).
"""

from __future__ import annotations

import hashlib
from typing import TYPE_CHECKING

from .config import GIT
from .proc import run

if TYPE_CHECKING:
    from pathlib import Path


def _content(path: Path) -> str:
    try:
        return hashlib.sha256(path.read_bytes()).hexdigest()
    except FileNotFoundError:
        return "<deleted>"
    except OSError:
        return "<unreadable>"


def tree_state(repo: Path) -> dict[str, str]:
    """Every path git reports as changed or untracked, with a hash of its content.

    A rename or copy names two paths, and both are kept: a ``git mv`` by the merge
    agent changes the old path too, and committing only the new one would leave the
    old one in the commit.
    """
    out = run(
        [GIT, "status", "--porcelain=v1", "-z", "--untracked-files=all"], cwd=repo
    ).stdout
    fields = (out or "").split("\0")
    state: dict[str, str] = {}
    i = 0
    while i < len(fields):
        entry = fields[i]
        i += 1
        if len(entry) < 4:
            continue
        paths = [entry[3:]]
        if entry[0] in "RC" and i < len(fields):
            paths.append(fields[i])  # the source, in a field of its own
            i += 1
        for path in paths:
            state[path] = _content(repo / path)
    return state


def paths_changed(before: dict[str, str], after: dict[str, str]) -> list[str]:
    """The paths whose content differs between two ``tree_state`` snapshots."""
    return sorted(
        p for p in before.keys() | after.keys() if before.get(p) != after.get(p)
    )


def loop_changes(before: dict[str, str], repo: Path, session: Path) -> list[str]:
    """What changed in ``repo`` since ``before``, minus the loop's session directory.

    The merge agent's prompt and output are written there during the fix, when it
    sits inside the repository, and are not part of it.
    """
    session = session.resolve()
    return [
        p
        for p in paths_changed(before, tree_state(repo))
        if not (repo / p).resolve().is_relative_to(session)
    ]


def _listed(listing: list[str], repo: Path) -> set[str]:
    return set(run(listing, cwd=repo).stdout.split("\0"))


def commit_and_push(round_num: int, n_fixes: int, repo: Path, paths: list[str]) -> bool:
    """Commit and push ``paths`` (what the loop itself changed) and nothing else.

    Each path is staged if it is on disk or in the index, and committed if it is also
    or only in HEAD: the old path of a ``git mv`` is already staged as deleted, and
    ``git add`` refuses it. A file that was untracked and is now gone is in none of
    them, and is left out rather than failing the round.
    """
    # --literal-pathspecs: a path is a name, never a glob that could widen the commit.
    git = [GIT, "--literal-pathspecs"]
    stage: list[str] = []
    if paths:
        index = _listed([*git, "ls-files", "-z", "--", *paths], repo)
        head = _listed(
            [*git, "ls-tree", "-r", "-z", "--name-only", "HEAD", "--", *paths], repo
        )
        stage = [p for p in paths if p in index or (repo / p).exists()]
        paths = [p for p in paths if p in head or p in stage]
    if not paths:
        print(f"  Nothing to commit after round {round_num}")
        return True
    if stage:
        add = run([*git, "add", "-A", "--", *stage], cwd=repo)
        if add.returncode != 0:
            print(f"  Staging failed: {add.stderr}")
            return False
    unchanged = run(
        [*git, "diff", "--cached", "--quiet", "HEAD", "--", *paths], cwd=repo
    )
    if unchanged.returncode == 0:
        print(f"  Nothing to commit after round {round_num}")
        return True
    msg = (
        f"Round {round_num}: apply {n_fixes} fixes from ensemble review\n\n"
        "Applied by merge agent (clean context).\n\n"
        "Co-Authored-By: review-loop <noreply@anthropic.com>"
    )
    commit = run([*git, "commit", "-m", msg, "--only", "--", *paths], cwd=repo)
    if commit.returncode != 0:
        print(f"  Commit failed: {commit.stderr}")
        return False
    push = run([GIT, "push"], cwd=repo)
    if push.returncode != 0:
        print(f"  Push failed: {push.stderr}")
        return False
    return True
