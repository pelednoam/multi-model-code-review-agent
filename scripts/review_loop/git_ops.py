"""Commit and push after a successful round: only what the loop wrote.

This used to run ``git add -A`` and commit the whole tree. A tree is often shared:
other sessions edit it at the same time and leave their work uncommitted, so
``--auto-commit`` committed and pushed their half-finished changes under a "Round N:
apply fixes" message. Now it commits a path only if it changed while the merge agent
ran (``tree_state`` before and after) and the agent's own tools wrote it
(``merge_agent.files_written``), with ``git commit --only``, so another session's
staged files stay out too.

Left out, and named: a file that already had uncommitted changes when the agent
started (committed whole, it would carry someone else's edits), one that changed but
that the agent did not write, and one that changed again while the gate ran. With
anything left out, the commit holds only part of what the gate passed, so it stays
local; it is pushed only when it is all the branch has that its upstream lacks.
"""

from __future__ import annotations

import os
import subprocess
from pathlib import Path

from .config import GIT
from .tamper import fingerprint

#: --literal-pathspecs: a path is a name, never a glob that could widen the commit.
_GIT = [GIT, "--literal-pathspecs"]
#: The paths go in on stdin, NUL-separated, not as arguments: a large fix set
#: overflows the argument list.
_PATHS_ON_STDIN = ["--pathspec-from-file=-", "--pathspec-file-nul"]
#: Above this, a file's size, mode and mtime stand for its content: it is listed
#: twice a round, and a large untracked build artefact was hashed whole each time.
_HASHED_UP_TO = 16 << 20
#: What a path holds when git lists it as unchanged.
_CLEAN = "<clean>"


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
        # Nobody is there to answer a prompt for credentials: fail instead of waiting.
        env={**os.environ, "GIT_TERMINAL_PROMPT": "0"},
    )
    if done.returncode != 0:
        why = os.fsdecode(done.stderr).strip()
        raise GitStateError(f"git {args[0]} failed: {why}")
    return os.fsdecode(done.stdout)


def _content(path: Path) -> str:
    """What ``path`` holds, as the tamper check fingerprints it: content and mode (a
    fix that only makes a script executable is a change), a link's target, a pipe
    without opening it, a submodule by what is under it."""
    # The size of what is read: a link is fingerprinted through to its target.
    try:
        large = path.stat().st_size > _HASHED_UP_TO
    except (OSError, RuntimeError):  # dangling, a loop of links
        large = False
    return fingerprint(path, cheap=large)


def work_tree(repo: Path) -> Path:
    """The top of the work tree ``repo`` is in. Every path git lists is relative to it,
    and --repo may name a directory below it."""
    return Path(_git(["rev-parse", "--show-toplevel"], repo).strip())


def tree_state(repo: Path) -> dict[str, str]:
    """Every path git reports as changed or untracked, with what it holds.

    A rename or copy names two paths, and both are kept: a ``git mv`` by the merge
    agent changes the old path too, and committing only the new one would leave the
    old one in the commit. Git reports one in either column: staged (``R ``), or in
    the worktree, for a file added with ``git add -N`` (`` R``).
    """
    repo = work_tree(repo)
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
    before: dict[str, str],
    repo: Path,
    session: Path,
    written: set[str] | None = None,
) -> tuple[dict[str, str], list[str], list[str]]:
    """What changed in ``repo`` since ``before``: the loop's own, each with what it
    holds now; the shared; and the foreign.

    Shared: files that already had uncommitted changes in ``before``. Foreign: files
    that changed but are not in ``written``, the files the merge agent wrote (None:
    not known, and nothing is foreign). Neither is committed. None of them has the
    loop's session directory, where the merge agent's prompt and output are written
    when it sits inside the repository.
    """
    top = work_tree(repo)
    session = Path(os.path.abspath(session.resolve()))
    after = tree_state(top)
    # Compared as names, not followed: a loop of links the agent wrote raised here.
    changed = [
        p
        for p in paths_changed(before, after)
        if not Path(os.path.abspath(top / p)).is_relative_to(session)
    ]
    shared = [p for p in changed if p in before]
    foreign = [
        p
        for p in changed
        if p not in before and written is not None and p not in written
    ]
    left_out = {*shared, *foreign}
    own = {p: after.get(p, _CLEAN) for p in changed if p not in left_out}
    return own, shared, foreign


def _empty_tree(repo: Path) -> str:
    return _git(["hash-object", "-t", "tree", "/dev/null"], repo).strip()


def commit_and_push(
    round_num: int,
    n_fixes: int,
    repo: Path,
    fixed: dict[str, str],
    push: bool = True,
) -> bool:
    """Commit ``fixed`` (what the loop itself changed, with what each held then) and
    nothing else; and push it, if ``push`` and nothing more was left out here.

    A path that changed again since -- the gate's tests wrote to it -- is left out:
    what is committed is what the merge agent wrote. Each path left is staged if it
    is on disk or in the index, and committed if it is also or only in HEAD: the old
    path of a ``git mv`` is already staged as deleted, and ``git add`` refuses it. A
    file that was untracked and is now gone is in none of them, and is left out
    rather than failing the round.
    """
    try:
        top = work_tree(repo)
        paths, moved = _unchanged_since(fixed, top)
        if paths:
            has_head = _has_head(top)
            index = set(_git(["ls-files", "-z"], top).split("\0"))
            listing = ["ls-tree", "-r", "-z", "--name-only", "HEAD"]
            head = set(_git(listing, top).split("\0")) if has_head else set()
            stage = [p for p in paths if p in index or os.path.lexists(top / p)]
            staging = set(stage)
            paths = [p for p in paths if p in head or p in staging]
            if stage:
                _git(["add", "-A"], top, stage)
            # --no-renames: a rename is listed as its new path alone, and the old
            # one would be dropped here.
            base = "HEAD" if has_head else _empty_tree(top)
            listing = ["diff", "--cached", "--no-renames", "--name-only", "-z", base]
            staged = set(_git(listing, top).split("\0"))
            paths = [p for p in paths if p in staged]
        if not paths:
            print(f"  Nothing to commit after round {round_num}")
            return True
        msg = (
            f"Round {round_num}: apply {n_fixes} fixes from ensemble review\n\n"
            "Applied by merge agent (clean context).\n\n"
            "Co-Authored-By: review-loop <noreply@anthropic.com>"
        )
        _git(["commit", "-m", msg, "--only"], top, paths)
        if not push or moved:
            print(
                "  Committed, not pushed: files the fix changed were left out, so the"
                " commit holds only part of what the gate passed"
            )
            return True
        return _push(top)
    except GitStateError as e:
        print(f"  Commit failed: {e}")
        return False


def _unchanged_since(fixed: dict[str, str], top: Path) -> tuple[list[str], list[str]]:
    """The paths in ``fixed`` that still hold what they held after the fix, and those
    that do not."""
    if not fixed:
        return [], []
    now = tree_state(top)
    moved = [p for p, held in fixed.items() if now.get(p, _CLEAN) != held]
    if moved:
        print(f"  Not committed, changed again after the fix: {', '.join(moved)}")
    gone = set(moved)
    return [p for p in fixed if p not in gone], moved


def _has_head(repo: Path) -> bool:
    try:
        _git(["rev-parse", "--verify", "-q", "HEAD"], repo)
    except GitStateError:
        return False  # a repository with no commit yet
    return True


def _push(top: Path) -> bool:
    """Push the round's commit to the branch's upstream, if it is all a push would send.

    A push sends every commit the branch has that its upstream lacks, and in a shared
    tree some may be another session's, not yet meant to go. Then the commit stays
    local, and the run says so. So it does with no upstream to measure against.
    """
    try:
        branch = _git(["symbolic-ref", "--short", "HEAD"], top).strip()
        remote = _git(["config", f"branch.{branch}.remote"], top).strip()
        merge = _git(["config", f"branch.{branch}.merge"], top).strip()
        ahead = _git(["rev-list", "--count", "@{upstream}..HEAD"], top).strip()
    except GitStateError:
        print("  Committed, not pushed: the branch has no upstream to push to")
        return True
    if ahead != "1":
        print(
            f"  Committed, not pushed: the branch is {ahead} commits ahead of its"
            " upstream, and the others are not this round's"
        )
        return True
    try:
        # This branch to its upstream, by name: a bare push follows push.default,
        # which can name other branches.
        _git(["push", remote, f"HEAD:{merge}"], top)
    except GitStateError as e:
        print(f"  Push failed: {e}")
        return False
    return True
