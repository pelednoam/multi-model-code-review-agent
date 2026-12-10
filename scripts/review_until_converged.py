"""Run the ensemble review in a loop until convergence.

Each round: preflight audit + 4 parallel reviewers + merge agent + tests.
Stops when:
  - Only suggestions remain (converged) -- from every reviewer: a round in
    which one produced nothing is incomplete, not converged (exit 11)
  - Same blocking findings appear twice in a row (stuck)
  - Tests fail after fixes (regression -- stops without rollback)
  - Max rounds reached
  - A reviewer changed the working tree (exit 12; --report-only reports it and
    goes on, to 10 when something is blocking and to 12 otherwise)

Usage:
    python scripts/review_until_converged.py \\
        --repo /path/to/repo \\
        --max-rounds 5 \\
        --auto-commit

Loop pieces live in ``scripts/review_loop/``. This file is the CLI
entry point and a back-compat re-export shim so existing imports like
``from scripts.review_until_converged import run_gate`` keep working.
"""

from __future__ import annotations

import argparse
import os
import sys
import time
from datetime import UTC, datetime
from typing import Any
from pathlib import Path

# When invoked as `python scripts/review_until_converged.py`, the repo
# root isn't on sys.path yet -- the sub-package import needs it.
_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

# Re-export the public API so existing imports keep working.
from scripts.review_loop import (  # noqa: E402
    MERGE_TIMEOUT,
    REPO_ROOT,
    REVIEWER_TIMEOUT,
    reviewer_timeout,
    SCRIPTS_DIR,
    TEST_TIMEOUT,
    FindingKey,
    ScrubberFailedError,
    SecretsDetectedError,
    apply_fixes,
    build_reviewer_prompt,
    collect_blocking_findings,
    DEFAULT_BASE,
    collect_diff,
    commit_and_push,
    describe_outputs,
    detect_backends,
    extract_results,
    missing_reviewers,
    fingerprint,
    write_artifacts_key,
    launch_reviewers,
    run_gate,
    run_preflight,
    run_tests,
    tamper,
    validate_result,
)
# As _run: the name this shim has always exported, which importers of it still use.
from scripts.review_loop.config import GIT  # noqa: E402
from scripts.review_loop.git_ops import (  # noqa: E402
    GitStateError,
    own_changes,
    tree_state,
    work_tree,
)
from scripts.review_loop.merge_agent import files_written  # noqa: E402
from scripts.review_loop.proc import run as _run  # noqa: E402

__all__ = [
    "MERGE_TIMEOUT",
    "REPO_ROOT",
    "REVIEWER_TIMEOUT",
    "reviewer_timeout",
    "SCRIPTS_DIR",
    "TEST_TIMEOUT",
    "FindingKey",
    "ScrubberFailedError",
    "SecretsDetectedError",
    "_run",
    "apply_fixes",
    "build_reviewer_prompt",
    "collect_blocking_findings",
    "collect_diff",
    "commit_and_push",
    "detect_backends",
    "extract_results",
    "fingerprint",
    "launch_reviewers",
    "run_gate",
    "run_preflight",
    "run_tests",
    "validate_result",
]


#: Below this many lines, a review with no findings is unremarkable.
_SUBSTANTIAL_DIFF = 200


def _describe_results(results: list[dict[str, Any] | None], n_lines: int) -> str:
    """Say how many reviewers worked, and how many of those said anything.

    A reviewer that returns valid JSON with an empty findings list has not
    reviewed anything; counting it as a success hides a broken slot behind a
    reassuring number. One slot in this agent returned zero findings on every
    round for eight rounds while reporting success each time.
    """
    parsed = [r for r in results if r is not None]
    spoke = [r for r in parsed if r.get("findings")]
    line = f"Results: {len(parsed)}/4 reviewers returned output"
    if len(spoke) == len(parsed):
        return line
    silent = [
        f"R{i}" for i, r in enumerate(results, 1) if r is not None and not r.get("findings")
    ]
    note = f"; {', '.join(silent)} found nothing"
    if n_lines >= _SUBSTANTIAL_DIFF:
        note += f" on {n_lines} lines -- treat as no coverage, not a clean bill"
    return line + note


def _fixed_paths(
    before: dict[str, str], repo: Path, session_dir: Path, round_dir: Path
) -> tuple[dict[str, str], bool] | None:
    """What the merge agent changed that --auto-commit may commit, each with what it
    holds now, and whether that is all the fix changed; or None if git could not say.

    Only files its own tools wrote: one that changed while it ran but that it did not
    write is someone else's, and so is one that had already changed before. Each left
    out is named. With its transcript unreadable, nothing is known to be its doing.
    """
    try:
        top = work_tree(repo)
        written = files_written(round_dir, top)
        own, shared, foreign = own_changes(before, repo, session_dir, written or set())
    except GitStateError as e:
        print(f"\nCannot tell what the fix changed ({e}) -- stopping.")
        return None
    if written is None:
        print("  Not to be committed: the merge agent's transcript cannot be read")
    if shared:
        # Committed whole, each would carry another writer's uncommitted edits.
        print(f"  Not to be committed: changed before the fix too: {', '.join(shared)}")
    if foreign:
        print(
            "  Not to be committed: changed while the fix ran, not by the merge"
            f" agent: {', '.join(foreign)}"
        )
    return own, not (shared or foreign)


def _run_one_round(
    round_num: int,
    session_dir: Path,
    repo: Path,
    backends: dict[str, bool],
    context: str,
    previous_fp: set[FindingKey],
    auto_commit: bool,
    prefer_hermes: bool = False,
    report_only: bool = False,
    base: str = DEFAULT_BASE,
) -> tuple[int | None, set[FindingKey]]:
    """Execute a single round. Return (exit_code or None, new_fingerprint).

    exit_code is None when the round completed and the loop should continue.
    """
    print(f"\n=== Round {round_num} ===")
    round_dir = session_dir / f"round-{round_num}"
    round_dir.mkdir(exist_ok=True)

    try:
        diff_path, n_lines = collect_diff(round_dir, repo, base)
    except SecretsDetectedError as e:
        print(f"\nABORT: secrets detected in diff.\n\n{e}")
        return 8, previous_fp
    except ScrubberFailedError as e:
        print(f"\nABORT: the scrubber failed; the diff is incomplete.\n\n{e}")
        return 9, previous_fp
    print(f"Diff: {n_lines} lines")
    if n_lines == 0:
        print("No changes -- nothing to review.")
        return 0, previous_fp

    audit_path = run_preflight(round_dir, repo)
    diff_text = diff_path.read_text(encoding="utf-8", errors="replace")
    audit_text = audit_path.read_text(encoding="utf-8", errors="replace")

    t0 = time.time()
    # Reviewers read and report. Some backends are only *asked* to -- hermes
    # runs --yolo with the file toolset -- so the outcome is checked rather
    # than the permissions, which covers a backend added tomorrow too.
    untouched = tamper.snapshot(repo, round_dir)
    answered_by = launch_reviewers(
        round_dir, diff_text, audit_text, context, backends, prefer_hermes, repo
    )
    print(f"Reviewers finished in {time.time() - t0:.0f}s")
    touched = tamper.report(repo, untouched, round_dir)

    results = extract_results(round_dir, answered_by)
    print(_describe_results(results, n_lines))
    # Say where the findings are, every round, whatever the outcome -- the
    # round directory is not self-explanatory and `raw-N.txt` is a trap.
    write_artifacts_key(round_dir)
    print(describe_outputs(round_dir, answered_by))
    if touched and not report_only:
        # Before anything else ends the round -- converged, incomplete, stuck -- as well
        # as before the fixes: a round in which a reviewer wrote to the tree is not a
        # clean bill, and the merge agent, the gate and --auto-commit (which commits
        # what changed while the merge agent ran) would have built on, run and pushed
        # what it wrote. Its findings and outputs
        # are written all the same, above.
        print(
            "\nABORT: the reviewers changed the working tree; not converging, applying "
            "fixes, running the gate or committing. Inspect the files listed above."
        )
        return 12, previous_fp
    # A tampered round is said as one under --report-only too, with no result or none
    # blocking (below): a script keyed on 12 is not told 7 instead.
    if not any(results) and not touched:
        print(
            "\nERROR: no reviewer results could be parsed; cannot determine convergence."
        )
        return 7, previous_fp

    # A reviewer that produced nothing is a hole in the round, not a pass: its
    # findings are unknown. Said every round, and it stops a round with no
    # blocking findings from calling itself converged -- which is exactly the
    # round a failed reviewer produces most often, since it contributes none.
    missing = missing_reviewers(results)
    if missing:
        slots = ", ".join(f"R{slot}" for slot in missing)
        print(
            f"\nINCOMPLETE: {slots} produced no result, so this round heard from "
            f"{len(results) - len(missing)} of {len(results)} reviewers."
        )

    blocking = collect_blocking_findings(results)
    print(f"Blocking findings: {len(blocking)} (blocking=true or critical)")
    if not blocking:
        if touched:
            # --report-only goes on past a write, to report; but a round a reviewer
            # wrote in is no clean bill, whatever it found -- nor one merely partial.
            print(
                "\nNOT CONVERGED: nothing blocking, but the reviewers changed the "
                "working tree. Inspect the files listed above."
            )
            return 12, previous_fp
        if missing:
            print(
                "\nNOT CONVERGED: nothing blocking among the reviewers that answered, "
                "but a missing reviewer's findings are unknown. Fix what stopped it "
                "(see its stderr file) and re-run."
            )
            return 11, previous_fp
        print("\nCONVERGED: only suggestions remain.")
        return 0, previous_fp

    current_fp = fingerprint(blocking)
    if current_fp == previous_fp:
        print("\nSTUCK: same findings as previous round. Manual review needed.")
        return 2, current_fp
    if previous_fp:
        new = current_fp - previous_fp
        repeat = current_fp & previous_fp
        print(f"  New: {len(new)}, Repeated: {len(repeat)}")

    if report_only:
        # The reviewers have been paid for and their findings are written out.
        # Stopping here is the whole point of the flag: the person who asked
        # for the review is going to fix these by hand, and a merge agent
        # editing the tree underneath them is not help, it is a second diff to
        # disentangle. Exit 10 so a script can tell "findings, untouched"
        # from "converged" (0), from "the merge agent failed" (3), and from
        # "max rounds without convergence" (6), which already owned 6.
        print("\nREPORT ONLY: findings written, nothing changed.")
        return 10, current_fp

    # What the merge agent changes is all --auto-commit may commit: other sessions'
    # uncommitted work in the same tree must not ride along (git_ops.py). Measured
    # before the gate, whose tests may write files of their own.
    try:
        before_fix = tree_state(repo) if auto_commit else {}
    except GitStateError as e:
        print(f"\nCannot record the tree before the fix ({e}) -- stopping.")
        return 5, current_fp
    if not apply_fixes(blocking, round_dir, backends, repo):
        print("\nMerge agent failed -- stopping.")
        return 3, current_fp
    fixed = (
        _fixed_paths(before_fix, repo, session_dir, round_dir)
        if auto_commit
        else ({}, True)
    )
    if fixed is None:
        return 5, current_fp
    fixed_paths, all_of_it = fixed

    gate_ok, gate_output = run_gate(repo)
    (round_dir / "gate-output.txt").write_text(gate_output)
    if not gate_ok:
        print(
            "\nGate failed (lint/format/mypy/tests) after fixes -- "
            "stopping without destructive reset."
        )
        return 4, current_fp
    print("Gate (lint + format + mypy + tests) pass.")

    if auto_commit and not commit_and_push(
        round_num, len(blocking), repo, fixed_paths, push=all_of_it
    ):
        print("Commit/push failed -- stopping.")
        return 5, current_fp

    return None, current_fp


#: The longest REVIEW_CONTEXT taken.
_CONTEXT_MAX = 1000


def round_context(report_only: bool) -> str:
    """The one-line briefing every reviewer gets, outside the data markers.

    ``REVIEW_CONTEXT`` replaces it, so a caller can brief a round without editing this
    file. It is trusted text in every prompt, so the run prints it when it is used: a
    stale export would otherwise change the reviews unseen. Blank counts as unset. One
    line, as the briefing it replaces, and no longer than ``_CONTEXT_MAX``: a pasted
    document is not a briefing.
    """
    override = " ".join(os.environ.get("REVIEW_CONTEXT", "").split())
    if len(override) > _CONTEXT_MAX:
        print(f"REVIEW_CONTEXT cut to its first {_CONTEXT_MAX} characters")
        override = override[:_CONTEXT_MAX]
    if override:
        print(f"REVIEW_CONTEXT replaces the round briefing: {override!r}")
        return override
    if report_only:
        return "Autonomous review. Find and report all issues; a person will fix them."
    return "Autonomous review loop. Find and fix all issues until convergence."


def main() -> int:
    """CLI entry point."""
    # Force line-buffered stdout so progress is visible when output
    # is redirected to a file or pipe (e.g. background invocations).
    # mypy doesn't know sys.stdout is always a TextIOWrapper here.
    sys.stdout.reconfigure(line_buffering=True)  # type: ignore[union-attr]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--repo", type=Path, default=REPO_ROOT)
    parser.add_argument("--max-rounds", type=int, default=5)
    parser.add_argument(
        "--auto-commit",
        action="store_true",
        help="Commit and push what the merge agent changed, after each round",
    )
    parser.add_argument("--review-dir", type=Path, default=None)
    parser.add_argument(
        "--base",
        default=DEFAULT_BASE,
        metavar="REF",
        help=(
            "what to diff against (default: origin/main). Give a commit, tag or "
            "branch to review a range that is already on the trunk -- after a "
            "merge, or before a release. A base that names nothing is an error "
            "rather than a fallback."
        ),
    )
    parser.add_argument(
        "--report-only",
        action="store_true",
        help=(
            "Run the reviewers and write their findings, then stop. Does not "
            "run the merge agent and does not touch the working tree. Exits "
            "10 when there are blocking findings (whether or not every reviewer "
            "answered), 0 when every reviewer answered and none is blocking, 11 "
            "when nothing is blocking but one produced nothing, 12 when nothing is "
            "but a reviewer changed the working tree, 7 when none did; 8 "
            "or 9 when the diff could not be scrubbed safely, as without the flag."
        ),
    )
    parser.add_argument(
        "--log-file",
        type=Path,
        action="append",
        default=[],
        metavar="PATH",
        help=(
            "A file this run's output is copied into inside the repository "
            "(`| tee data/reviews/run.log`): not a reviewer's write. Output "
            "redirected into one with > is told apart without it."
        ),
    )
    parser.add_argument(
        "--prefer-hermes",
        action="store_true",
        help=(
            "Route Anthropic reviewers through Hermes/Bedrock (paid API) "
            "instead of the local claude CLI, and send nothing to OpenAI (codex) "
            "or Google (agy, gemini) unless asked for by name: REVIEW_USE_CODEX=1, "
            "REVIEW_USE_AGY=1, REVIEW_USE_GEMINI=1. Also triggered automatically "
            "when .use-hermes exists in the project root."
        ),
    )
    args = parser.parse_args()

    repo = args.repo.resolve()
    tamper.LOG_FILES.update(path.resolve() for path in args.log_file)
    review_dir = (
        args.review_dir if args.review_dir is not None else repo / "data" / "reviews"
    )

    # Bedrock opt-in: explicit flag OR project-pinned via .use-hermes
    # at repo root. (Marker lives outside .claude/ so it can be committed
    # even when .claude/ is gitignored.) Default is the free local CLI
    # path so casual users aren't surprised by Bedrock charges. Decided
    # before detection: a project pinned to Bedrock does not run agy.
    # From the base as well as the tree under review: a branch that deletes the pin
    # would otherwise send its own code to OpenAI and Google by default. Every base the
    # diff may be taken against -- the one named, its merge-base, and HEAD~1, which the
    # diff falls back on -- and HEAD: any of them pinned is pinned.
    merge_base = _run([GIT, "merge-base", args.base, "HEAD"], cwd=repo).stdout.strip()
    pinned_in_base = any(
        _run([GIT, "cat-file", "-e", f"{ref}:.use-hermes"], cwd=repo).returncode == 0
        for ref in (args.base, merge_base, "HEAD~1", "HEAD")
        if ref
    )
    prefer_hermes = (
        args.prefer_hermes or pinned_in_base or (repo / ".use-hermes").exists()
    )
    if prefer_hermes:
        print(
            "Bedrock opt-in: routing Anthropic reviewers via Hermes; OpenAI and"
            " Google only if asked for by name"
        )

    backends = detect_backends(prefer_hermes=prefer_hermes, repo=repo)
    print(f"Backends: {backends}")
    if not backends["claude"] and not backends["hermes"]:
        print("ERROR: need claude or hermes for Anthropic reviewers")
        return 1

    session_id = datetime.now(tz=UTC).strftime("%Y%m%d_%H%M%S")
    session_dir = review_dir / f"loop_{session_id}"
    session_dir.mkdir(parents=True, exist_ok=True)
    print(f"Session: {session_dir}")

    previous_fp: set[FindingKey] = set()
    context = round_context(args.report_only)
    # What every reviewer was told, kept with what they answered.
    (session_dir / "context.txt").write_text(context + "\n")

    for round_num in range(1, args.max_rounds + 1):
        exit_code, previous_fp = _run_one_round(
            round_num,
            session_dir,
            repo,
            backends,
            context,
            previous_fp,
            args.auto_commit,
            prefer_hermes,
            args.report_only,
            args.base,
        )
        if exit_code is not None:
            return exit_code

    print(f"\nMAX ROUNDS ({args.max_rounds}) reached without convergence.")
    return 6


if __name__ == "__main__":
    sys.exit(main())
