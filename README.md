# Multi-Model Code Review Agent

![Multi-Model Code Review Agent](docs/img/multi-model-review-agent.png)

A code review pipeline that runs multiple frontier LLMs in parallel,
each with a different review lens, preceded by a deterministic
preflight audit. Three modes:

- **Quick mode** (free): 2 Claude Code subagents with clean context.
  ~30 seconds. Use for every commit. Subagents run via the `Agent()`
  tool and use the parent Claude Code session's API allocation -- not
  the local `claude`/`codex`/`agy`/`gemini` CLIs.
- **Full mode** (free or paid): 4 parallel reviewer subprocesses
  across providers using the locally installed CLIs by default. Free
  beyond your existing subscriptions when `claude` + `codex` + `agy` (or
  `gemini`, with `REVIEW_USE_GEMINI=1`) are installed. Hermes/Bedrock
  available as an opt-in for codebases that need data-at-rest.
  ~3-5 minutes. Use for pre-merge gates.
- **Convergence loop** (free or paid): runs full mode repeatedly,
  applying fixes via a clean-context merge agent, until no blocking
  findings remain (or the same findings appear twice -- "stuck"). Each
  round enforces a mandatory four-step CI gate before commit.

All three modes run the same preflight audit and spec-contract review
lens. Designed for codebases where static diff review alone misses
contract violations between code and signed artifacts.

## Why not just ask Claude Code to review?

When you ask Claude Code to review its own work -- or spawn a subagent
to do it -- you get a fast, convenient review. But it has structural
limitations that matter for high-stakes code:

**Same model, same blind spots.** Claude Code and its subagents all run
on the same model family. Every model has systematic blind spots shaped
by its training data and RLHF tuning. Running Opus, GPT-5.5, and
Gemini on the same diff surfaces findings that no single model catches
alone. In our testing, the spec-contract reviewer (Opus) caught manifest
drift that the correctness reviewer (GPT-5.5) missed, while GPT-5.5
caught dtype coercion bugs that Opus didn't flag.

**Contaminated context.** When the dev agent reviews its own output, it
has seen the implementation rationale, the rejected alternatives, and
the conversation leading to each decision. A reviewer with a clean
context -- seeing only the diff, the spec, and the audit output --
evaluates the code as a future reader would, not as the author.

**No separation of concerns.** The dev agent has write access, tool
access, and conversational momentum. A review-only agent with read-only
file access and no terminal cannot accidentally fix what it finds,
cannot be influenced by prior conversation, and cannot be prompted into
leniency by the author's explanations.

**No artifact awareness.** A code review in the same session sees the
diff but not the repo's signed manifests, artifact SHAs, or runtime
state. This pipeline runs a deterministic preflight audit that
machine-verifies manifest counts, feature dimensions, and artifact
integrity _before_ any LLM runs. In our testing, this caught a
782-vs-662 feature count mismatch that three rounds of same-session
review missed.

### What this pipeline adds

| Capability | Same-session | Quick mode | Full: CLIs | Full: Hermes |
|---|---|---|---|---|
| Clean context | no | yes | yes | yes |
| Deterministic preflight | no | yes | yes | yes |
| Artifact/manifest audit | no | yes | yes | yes |
| Coverage-gap detection | no | yes | yes | yes |
| Per-reviewer attribution | no | 2 lenses | 4 lenses | 4 lenses |
| Write isolation | no | no | `--disallowedTools`; codex and agy sandboxed; gemini (opt-in) policy-only | none for hermes (see the backends table) |
| Structured JSON schema | no | no | yes | yes |
| Review packet persistence | no | no | yes | yes |
| Cross-provider models | no | no | with Codex + agy/Gemini | no: Anthropic on Bedrock; where Hermes is absent, OpenAI/Google only by name (`REVIEW_USE_CODEX` / `REVIEW_USE_AGY` / `REVIEW_USE_GEMINI`) |
| Mandatory CI gate before commit | no | no | yes | yes |
| Cost | free | free | free beyond subscriptions | ~$5-40 |
| Latency | instant | ~30s | ~3 min | ~5 min |

**When to use which:**
- **Quick mode**: every commit, rapid iteration (free, 30s)
- **Full mode with CLIs**: pre-merge gates when cost matters (free beyond your CLI
  subscriptions, 3min)
- **Full mode with Hermes**: high-stakes changes where Bedrock's
  data-at-rest guarantees matter

## Architecture

Each reviewer runs as a **separate OS process** with clean context --
no conversation history, no author bias.

```
Claude Code (or shell)
  |
  |  "review this" (quick), "full review" (full),
  |  or "run until converged" (loop)
  v
ensemble-review agent (docs/ensemble-review.md)
  |
  +-------- [convergence loop, repeats until converged or stuck] -------+
  |                                                                    |
  |  1. git diff | scrub_diff.py  (secrets never touch disk)            |
  |  2. review_preflight.py       (audit + coverage gaps)               |
  |  3. build context bundle      (docs, manifests, specs)              |
  |                                                                    |
  |  QUICK MODE:                         FULL MODE:                    |
  |  Agent(opus, spec-contract)          R1: claude -p    OR  hermes    |
  |  Agent(sonnet, correctness)          R2: codex exec   (GPT-5.5)    |
  |  (2 subagents, free)                 R3: agy/gemini* OR claude -p  |
  |                                      R4: claude -p    OR  hermes    |
  |                                      (4 sessions, free or paid)    |
  |                                      (* gemini only by opt-in)     |
  |                                                                    |
  |  4. synthesize convergence report                                  |
  |  5. [loop only] merge agent applies suggested_fix's (clean ctx)    |
  |  6. [loop only] mandatory gate: ruff + format + mypy + pytest      |
  |  7. [loop only] auto-commit; fingerprint findings vs prev round    |
  +--------------------------------------------------------------------+
  v
User sees: preflight audit, blocking findings, convergence analysis
```

### Full mode routing

The agent auto-detects installed CLIs and picks the best backend for
each reviewer. **Local CLIs are the default** when installed --
they're free (existing subscriptions), reliable (each CLI manages its
own OAuth), and there's no good reason to spend Bedrock money on a
routine review.

Default precedence (no Bedrock opt-in):

| Reviewer | 1st choice | 2nd choice | 3rd choice |
|---|---|---|---|
| Security (Opus) | Claude CLI opus (free) | Hermes Opus (Bedrock, paid) | -- |
| Correctness | Codex CLI GPT-5.5 (free) | Claude CLI haiku (free) | Hermes Haiku (Bedrock) |
| Readability | agy (sandboxed), else Gemini CLI with `REVIEW_USE_GEMINI=1` | Claude CLI sonnet (free) | Hermes Sonnet (Bedrock) |
| Spec-contract (Opus) | Claude CLI opus (free) | Hermes Opus (Bedrock, paid) | -- |

### Bedrock opt-in (when you actually want Hermes)

For regulated codebases (FDA-path, HIPAA, anything where the diff
content must stay in your own AWS account), Bedrock's data-at-rest
guarantee matters. Opt in three ways:

1. **Verbal trigger**: say "hermes review", "bedrock review", or
   "isolated review" in Claude Code.
2. **Project-pinned**: create an empty file at `.use-hermes` in the
   project root. Every review in that project (CLI or convergence-
   loop) auto-uses Bedrock for Anthropic reviewers. The marker lives
   at repo root (not under `.claude/`) so it survives `.claude/`
   being gitignored and can be committed to share the policy. The
   convergence loop also reads it from the base it diffs against, so a
   branch that deletes it is still reviewed as pinned.
3. **CLI flag**: `python scripts/review_until_converged.py
   --prefer-hermes` for the convergence loop.

When opted in, the precedence flips for Anthropic reviewers:

| Reviewer | 1st choice | 2nd choice | 3rd choice |
|---|---|---|---|
| Security (Opus) | Hermes Opus (Bedrock) | Claude CLI opus (free) | -- |
| Correctness | Hermes Haiku (Bedrock) | Codex CLI GPT-5.5, only with `REVIEW_USE_CODEX=1` | Claude CLI haiku (free) |
| Readability | Hermes Sonnet (Bedrock) | agy only with `REVIEW_USE_AGY=1` and only where Hermes is not installed (with Hermes installed, agy is not detected at all), else Gemini CLI only with `REVIEW_USE_GEMINI=1` (a project that pinned Bedrock never falls to Google by default) | Claude CLI sonnet (free) |
| Spec-contract (Opus) | Hermes Opus (Bedrock) | Claude CLI opus (free) | -- |

The pin covers the reviewers, not the fixing: fix mode's merge agent is the
claude CLI, whichever way the project is pinned, so the code and the findings
it applies go to Anthropic's API. A project whose code must stay on Bedrock
should run the loop with `--report-only`, which starts no merge agent.

**With all CLIs installed** (claude + codex + agy, or gemini with `REVIEW_USE_GEMINI=1`): the full review
costs nothing beyond the subscriptions the CLIs sign in with (Claude, ChatGPT,
and for agy a Google account's plan; the gemini CLI runs on AI Studio's free
tier), across 3 provider families (Anthropic + OpenAI + Google).

## Coverage-gap detection

The preflight audit runs `pytest --cov-branch` against changed source
files (anything under `src/` or `research/` in the diff) and emits a
per-file `coverage_gaps` list with the actual uncovered line numbers
and branch arcs. The correctness reviewer is instructed to turn each
gap into a concrete test-case finding with `suggested_fix` containing
the runnable test code -- not a description.

Coverage is measured in the pytest process only: code your tests run in a
subprocess (a script invoked through `subprocess.run`, say) shows as a gap
though it is tested. Configure coverage to follow subprocesses (its
`patch = ["subprocess"]` setting, coverage 7.10 or later) if your project
tests that way, or read such gaps knowing this.

The merge agent applies those test cases verbatim, so a single
convergence round closes the loop: detect uncovered code -> write the
test -> verify coverage rises -> pass the gate -> commit.

Coverage target is configurable (default 100%) via `COVERAGE_TARGET`
at the top of `scripts/review_preflight.py`. Set it to your project's
policy. Per-file opt-out is the standard `# pragma: no cover`.

## The convergence loop (external loop)

`scripts/review_until_converged.py` is an **external orchestration
loop** that wraps the inner review pipeline. Where quick and full
modes do one review pass, the convergence loop runs the full pipeline
**autonomously, round after round**, applying fixes between rounds
until no blocking findings remain. You start it once; it stops on its
own.

### What one round looks like

```
+------------------------------------------------------------------+
|  ROUND N                                                         |
|                                                                  |
|  1. preflight audit  (git state + manifests + coverage gaps)     |
|  2. 4 reviewers run IN PARALLEL on the current diff              |
|     (each in a separate OS process, clean context)               |
|  3. fingerprint findings -> compare with previous round          |
|  4. merge agent applies suggested_fix's IN A CLEAN CONTEXT       |
|     (separate Claude Code session; sees only the findings)       |
|  5. mandatory gate: ruff check + ruff format + mypy + pytest     |
|  6. auto-commit if --auto-commit: only files the merge agent     |
|     wrote; one already changed before it ran, changed by someone |
|     else meanwhile, or changed again by the gate is left out --  |
|     and then the commit stays local; pushed only when it is all  |
|     the branch has that its upstream lacks                       |
+------------------------------------------------------------------+
```

Each step writes evidence under `data/reviews/<timestamp>_<branch>/round-N/`:

- `audit.json` -- preflight output
- `prompt-{1..4}.txt` + `result-{1..4}.json` -- reviewer prompts and parsed findings
- `merge-prompt.txt` + `merge-output.jsonl` -- what the merge agent saw and did (its transcript: the files its tools wrote are the ones `--auto-commit` may commit)
- `gate-output.txt` -- combined output of all four gate steps
- `convergence.json` -- diff vs previous round (new / repeated / resolved findings)

### Stop conditions

The loop exits on the first of:

| Code | Reason | When |
|---|---|---|
| 0 | **Converged** | No blocking findings remain -- only suggestions |
| 2 | **Stuck** | The same fingerprinted blocking findings appeared two rounds in a row (the reviewers want a fix the merge agent can't or won't make) |
| 3 | Merge agent failed | The merge subprocess crashed or returned non-JSON |
| 4 | Gate failed | Lint / format / mypy / pytest failed after fixes were applied |
| 5 | Commit/push failed | `--auto-commit` was set and git refused the commit or push, or could not list the tree |
| 6 | Max rounds reached | `--max-rounds` (default 5) hit without convergence |
| 7 | No reviewer results | Zero of 4 reviewers produced parseable JSON (rare, usually a CLI auth or network failure) |
| 8 | **Secrets detected** | `scrub_diff.py` redacted at least one line. Rotate the leaked secret and re-stage the diff before re-running |

**When it was not a secret.** Exit 8 aborts the whole review, so a false positive is
expensive: `TOKEN = "token-for-tests"` in a test used to cost a round. Where ruff has already
asked the question — `S105`, `S106`, `S107`, "possible hardcoded password" — and you have
already answered it on that line, the answer is honoured:

```python
TOKEN = "token-for-tests"  # noqa: S105 - a test fixture, not a credential
```

Only for the patterns that recognise a credential by the *name* beside it. A string shaped
like a live key — `sk-ant-…`, `AKIA…`, `ghp_…`, a PEM block — is redacted whatever the comment
says, because a comment calling one a fixture is exactly what somebody would write to get a
key past a scrubber.
| 9 | **Scrubber failed** | `scrub_diff.py` aborted part-way through. The patch on disk is truncated and its tail was never scrubbed, so it is not shown to a reviewer. Nothing needs rotating; fix the input or the environment and re-run |
| 10 | **Report only** | `--report-only` was set and there are blocking findings. Nothing was changed; read them and fix them yourself |
| 11 | **Incomplete** | No blocking findings among the reviewers that answered, but at least one produced nothing (a revoked key, a network drop, a timeout). Its findings are unknown, so this is not convergence: fix what stopped it -- `stderr-N.txt` says -- and re-run. Every round with a missing reviewer also prints `INCOMPLETE:` naming it, whatever else happens |
| 12 | **Tampered** | A reviewer changed the working tree (the tamper check lists what). Fix mode stops before the merge agent, the gate and any commit, rather than build on files nobody wrote; `--report-only` reports it, and returns 12 rather than 0, 7 or 11 for a round with nothing blocking |

**Watching a round.** Four models on a large diff is fifteen minutes, and the
loop used to say nothing during it. It now prints a line every 30 seconds
naming who is still working and how much they have written:

```
  ...4m30s · R1(claude) done · R2(codex) 736K · R3(claude) done · R4(claude) 12K
```

Two signals, because neither alone covers both kinds of backend. **Output size**
works for `codex`, which streams progress to stderr while it thinks -- and both
streams count, because it writes its *result* to stdout, so stdout stays empty
until the very end and it looked hung for its whole run. **CPU time** is there
for `claude -p --output-format json`, which buffers everything and writes at the
end: its output is 0 bytes from start to finish, so size cannot tell "thinking"
from "hung". A slot burning CPU between reports is marked `busy`. If you need to
check from another terminal: while they run, the reviewers write into a private
directory (`$TMPDIR/mmcra-out-*`), whose `raw-N.txt` and `stderr-N.txt` say by their
mtimes who is moving; they are copied into the round directory once all have
stopped. The process table does not, because `pgrep claude` finds every other
session on the machine.

**A reviewer that answers in prose has still reviewed something.** The commonest
way a reviewer fails is not finding nothing -- it is finding something and
describing it in a paragraph, which the parser cannot use. That used to be
reported as `NO RESULT`, indistinguishable from a crash, and the text was left
in `raw-N.txt` for nobody to read. One slot was binned that way while carrying a
correct finding about twelve duplicated test functions. The summary now
distinguishes the two and shows what was actually said:

```
  NOT JSON   -> R3 answered in prose, so it has no findings the loop
                can act on. It still said something -- read it:
                test_app_sockets.py duplicates 12 of the 15 tests already in
                test_app.py verbatim, which doubles runtime for no added coverage
                (in full: .../round-1/raw-3.txt)
```

The prompt also now says what to do when there is nothing to report -- an empty
findings list -- and that prose is discarded unread, because a reviewer that
knows its summary will be thrown away has a reason to use the schema.

**A reviewer that found nothing has not reviewed anything.** `Results: 3/4
reviewers succeeded` used to count a valid-JSON-with-no-findings return as a
success, which hid a broken slot behind a reassuring number -- one slot returned
zero findings on eight consecutive rounds while reporting success each time. The
line now names the silent ones and, on a substantial diff, says what that means:

```
Results: 3/4 reviewers returned output; R3 found nothing on 5234 lines -- treat as no coverage, not a clean bill
```

**Slot 3 and the gemini CLI.** That slot is the one above. Its `stderr` shows
why: the gemini CLI treats the prompt as a task and goes exploring the
repository with its own tools, finishing a 200 KB diff in sixty seconds where
the Claude reviewers take six minutes on the same input. It is opt-in now, in
both modes -- `REVIEW_USE_GEMINI=1`. Slot 3 goes to agy where it is installed and its
sandbox verified, else to gemini with `REVIEW_USE_GEMINI=1`, and otherwise falls
through to Claude.

**A killed reviewer's work is not always dead.** `proc.kill()` kills the process
the loop started, which is not always the one doing the work: a CLI that shells
out to a helper leaves it running, and the review lands minutes later. Measured
on a real round: a reviewer killed at ten minutes wrote **fifteen findings, four
of them critical, at nineteen** -- and the loop had collected results nine
minutes earlier and thrown the whole review away. Reviewers now start in their
own process group so a timeout can take the tree down, and the loop keeps
looking for a late answer from codex -- the one reviewer that writes it to a file
of its own (`codex-out-N.txt`) -- for two minutes before giving up on its slot.

**The deadline scales with the diff.** A flat 600s killed exactly the reviewer
worth waiting for -- the slowest slot is consistently the one with the most to
say. It is `600 + 0.25s per line`, capped at 45 minutes, and `REVIEWER_TIMEOUT`
in the environment still overrides it outright.

**A generated file crowding out the review is named.** Reviewers are paid by the
token and read in one pass, so a lockfile left in the diff does not just waste
money, it displaces the code. When one file is 40% of a diff and over 500 lines,
the loop says so and suggests the `.gitattributes` line -- reported rather than
excluded, because what counts as generated is the project's call:

```
  NOTE: apps/mobile/package-lock.json is 69% of this diff (10598 lines). If it is
  generated, `apps/mobile/package-lock.json -diff linguist-generated=true` in
  .gitattributes keeps it out of the review.
```

**The round has one deadline, not four.** `proc.wait(timeout=...)` was called
per slot in turn, so each reviewer got a fresh budget starting when its turn
came: a reviewer behind a slow one silently got double the timeout, and
"TIMEOUT after 600s" was printed after fifteen real minutes.

**The gate is yours if you have one.** If the target repo has an executable
`tools/gate.sh`, `scripts/gate.sh` or `gate.sh`, the loop runs that and nothing
else. Otherwise it falls back to `ruff check` / `ruff format --check` /
`mypy scripts/` / `pytest`, and uses the project's own `.venv/bin/python` for
pytest when there is one -- without that, a project kept in a virtualenv fails
every collection with `ModuleNotFoundError` and no round can ever commit. The
same applies to the preflight's coverage measurement.

Exit 4 means the loop stops **without rolling back** -- the failing
diff is left in the working tree so you can inspect what went wrong.
Exit 2 is the most useful diagnostic: when two rounds produce
identical blocking findings, that's a signal that human judgment is
needed (the reviewers disagree with each other, or the fix requires
architectural changes the merge agent can't make).

### Why the merge agent runs in a clean context

The orchestrator (the convergence loop itself) has seen everything:
the prior rounds, the diff, the reviewer prompts, the failed gate
output. That context is contaminating -- if the orchestrator applied
fixes, it could be influenced by the rationale of an earlier rejected
fix or by the author's coding style from elsewhere in the diff.

The merge agent runs as a **separate Claude Code session** that sees
only:
- the current diff
- the parsed findings (file, issue, suggested_fix)
- the repo layout for navigation

It cannot see prior conversation, prior rounds, or the orchestrator's
notes. Findings either get applied verbatim or not at all -- there's
no negotiation in the loop.

It has no Bash, and it may not write the repository's git directories
(except one whose path holds whitespace, a comma, a parenthesis or a glob
character, which a permission rule cannot express; the loop warns about it) or the
shells' startup files. That does not make fix mode safe on a branch you
would not run: the findings it applies come from reviewing that branch,
the gate then runs the project's tests -- which it may have just
edited -- and a commit runs the project's hooks; with `--auto-commit` the
loop commits what the agent wrote, and usually pushes it. It may not edit CI workflow files,
but CI runs project files it can edit (a Makefile, tox.ini, package.json,
conftest.py), so a pushed fix can run in CI with CI's secrets. Run
fix mode, like the tests, only on code you trust; `--report-only` runs no
merge agent.

### Invoking the loop

From Claude Code: "run until converged".

From the shell:

```bash
python scripts/review_until_converged.py \
    --repo /path/to/repo \
    --max-rounds 5 \
    --auto-commit            # commit after each successful round
```

Common patterns:

| Goal | Flags |
|---|---|
| One-shot: review + fix + gate, then stop | `--max-rounds 1` |
| Findings only -- you do the fixing | `--report-only` (exits 10 when there are any) |
| Iterate locally without polluting git | omit `--auto-commit`, inspect each round's working tree |
| CI gate enforcement only | use the loop with `--max-rounds 1`; the gate runs unconditionally |
| Long autonomous session | `--max-rounds 10 --auto-commit` |

`REVIEW_CONTEXT=<text>` (the convergence loop only; full mode's runner does
not read it) replaces the one-line briefing every reviewer in the loop gets
("Autonomous review. Find and report all issues; a person will fix them." with
`--report-only`, "Autonomous review loop. Find and fix all issues until
convergence." without). It is read as an instruction, not as data, so the run
prints it whenever it is set and keeps it in the session's `context.txt`. It
is taken as one line of at most 1000 characters; blank counts as unset.

### When to use which mode

- **Quick mode**: every commit -- catch obvious problems, ~30s
- **Full mode**: pre-merge gate -- cross-provider diversity, ~3 min
- **Report only** (`--report-only`): when you want four models' findings and
  nothing else. The merge agent never runs and the working tree is untouched,
  so the findings arrive as findings rather than tangled up with a diff you
  did not ask for. Good for: a codebase where you do not want the merge
  agent's judgement, a milestone review you intend to fix by hand, or any
  review where the fixes need a person.
- **Convergence loop**: when you want the agent to *finish* the
  review-and-fix cycle, not just identify problems. Good for: large
  refactors, post-rebase cleanup, "make this PR mergeable", catching
  regressions after a bulk auto-edit.

## Mandatory CI gate

Step 5 of each convergence-loop round is a **four-step gate** that
must pass before commit:

1. `ruff check .`
2. `ruff format --check .`
3. `mypy scripts/` (or the project's target)
4. `pytest tests/ -x -q`

If any step fails, the loop stops without committing -- the round's
`gate-output.txt` captures which step failed and why. Missing tools
(e.g. mypy not installed in the venv) cause a graceful skip with a
note rather than a failure, so the gate works in minimal environments.

The gate closes the lint/type/test loop: no review can recommend a
fix that breaks the gate without the loop catching it on the same
round. If a review's `suggested_fix` is applied and breaks tests, the
loop halts at the broken commit so you can inspect, instead of
silently moving on.

## Why four lenses?

| Reviewer | Focus |
|---|---|
| **Security & robustness** | Injection, auth, deserialization, secrets, race conditions |
| **Correctness & edge cases** | Off-by-one, shape mismatches, contract violations, logic errors |
| **Readability & performance** | Naming, dead code, N+1 I/O, memory growth, vectorization |
| **Spec-contract compliance** | Code vs signed artifacts, manifest drift, feature count mismatches, fallback logic that silently changes cohorts |

The spec-contract reviewer is the key differentiator. It catches the
class of failures that pure code review misses: a code path using 782
features when the signed manifest says 662, a target mask rebuilt from
labels instead of using the pinned `.npy`, a test asserting current
behavior instead of specified behavior.

## Prerequisites

**Quick mode** (free): just Claude Code. No additional setup.

**Full mode**: at least `claude` or `hermes` must be installed for
Anthropic reviewers, and bash 4.4 or later for its runner (it checks, and
exits otherwise). macOS ships bash 3.2 as `/bin/bash`: `brew install bash`, and
put Homebrew's bash first on PATH -- the runner, `scripts/run_full_review.sh`, is
started as `bash scripts/run_full_review.sh`, so `command -v bash` should print `/opt/homebrew/bin/bash` (or
`/usr/local/bin/bash`). For cross-provider diversity, also install:
- [Codex CLI](https://github.com/openai/codex) for GPT-5.5
  (uses ChatGPT subscription, no API credits). The pipeline uses
  whatever model + reasoning effort your `~/.codex/config.toml` has
  (defaults to `gpt-5.5` at `medium` effort for Plus). To bump to
  the **GPT-5.5 Pro** equivalent from the web UI -- same model,
  deeper reasoning, slower, more tokens per query -- set the env var
  before running the agent:
  ```bash
  export CODEX_REASONING_EFFORT=high   # or low / medium
  # optional: also pin a specific model
  export CODEX_MODEL=gpt-5.5            # or gpt-5.5-codex
  ```
  Persist it in `~/.bashrc` / `~/.zshrc` / a project `.envrc` so
  every review picks it up.
- [Gemini CLI](https://www.npmjs.com/package/@google/gemini-cli) for
  Gemini (uses Google AI Studio, free tier available). It is opt-in: set
  `REVIEW_USE_GEMINI=1` to use it in slot 3 (agy is preferred where
  installed). The pipeline pins `gemini-2.5-flash` by default -- as of
  2026-05, the free tier does not include quota for `gemini-2.5-pro` (it
  returns HTTP 429).
  If you have paid quota and want Pro, set `GEMINI_MODEL=gemini-2.5-pro`
  in your shell before running the agent.
- [Antigravity CLI](https://antigravity.google/docs/cli/headless/) (`agy`)
  for Google's frontier models, e.g. Gemini 4 Neon, in the readability
  slot. On by default wherever it is installed, ahead of the gemini CLI;
  `REVIEW_USE_AGY` set to anything but `1`/`true`/`yes`/`on` switches it off. A project
  that pinned Bedrock (`.use-hermes`, `--prefer-hermes`, or a "hermes review" /
  "bedrock review" / "isolated review" request) gets agy only with
  `REVIEW_USE_AGY=1`, and only when Hermes is not installed to answer the slot.
  Setup is install and sign in:
  ```bash
  curl -fsSL https://antigravity.google/cli/install.sh | bash
  agy                                   # once, interactively: Google sign-in
  ```
  The model is picked for you each run: Neon, the default, if `agy models`
  lists it for your sign-in, else the best Gemini model it does list --
  newest version, then Pro/Argon over Flash over Lite. Either way medium
  effort over high over low, and the run prints which one. Medium, not
  high: Argon at high effort waited six to nine minutes before answering
  at all, and a review timed out. xhigh and max, slower still, are picked
  only when nothing else is listed, Neon's included. Claude and GPT
  models are passed over, because slots 1, 2 and 4 already cover those
  providers. Which models you get depends on your plan (Argon needs Google
  AI Ultra or an eligible Gemini Enterprise plan). `AGY_MODEL=<slug>`
  overrides the pick, e.g. to use Argon where Neon is also listed.

  **agy needs [bubblewrap](https://github.com/containers/bubblewrap)
  (`bwrap`), so Linux only.** agy cannot make itself read-only, so it runs
  under `bwrap`: the filesystem read-only outside an empty workspace; your
  home directory, `/tmp`, `/run` and the environment hidden; and nothing
  reachable that runs code outside (sockets this host lists, a session
  bus, an X server that admits you without its cookie). The wrapper is proven at startup
  with no model call and checked again before each launch, and the slot
  goes to its next backend if it fails. It is not network isolation:
  localhost services and a cloud metadata endpoint stay reachable.
  [docs/agy-sandbox.md](docs/agy-sandbox.md) has what it closes, what it
  does not, and its switches.

  **Default-on means data egress.** Wherever agy is installed and signed
  in, the scrubbed diff and audit now also go to Google, and every round
  that sends them says so. Set `REVIEW_USE_AGY=0` where that is not
  acceptable; a project pinned to Bedrock is exempt unless it opts in.
  Its answer is asked for in the result schema with `--json-schema` (an
  answer given as text instead is read as the other reviewers' are), and its
  prompt tells it to call no tools: headless agy refuses them, and a
  refused call ends its turn with no answer.
- [Hermes Agent](https://github.com/NousResearch/hermes-agent) +
  AWS Bedrock for data isolation (data stays in your AWS account)

## Quick start

### 1. Clone this repo, then run `install.sh` against your project

```bash
git clone https://github.com/pelednoam/multi-model-code-review-agent.git
cd multi-model-code-review-agent
./install.sh /path/to/your-project
```

That copies the agent definition into `your-project/.claude/agents/`
and the helper scripts into `your-project/scripts/`. Run this once per
project.

> **You must run `install.sh` yourself, not from inside Claude Code.**
> Claude Code's auto-mode classifier blocks writes into
> `.claude/agents/` because that path permanently changes how Claude
> Code behaves in every future session for that project. The block is
> correct -- agents that can modify their own startup configuration
> are exactly the threat model the classifier is meant to catch. So
> the installer is designed for the human to run from a regular
> shell, not for Claude to run on your behalf.
>
> If you ask Claude Code to set up this agent and it can't clone +
> install, it will print the exact `install.sh` command for you to
> paste into a terminal. Run it once, then every future Claude Code
> session in that project picks up the agent automatically.

### 2. Configure for your project (optional)

Put the layout in `review-config.json` at the project root, which
`install.sh` leaves alone (it overwrites `scripts/preflight/config.py`):

```json
{"source_dirs": ["backend/", "frontend/src/"], "test_dirs": ["tests/"]}
```

- `source_dirs`: directories that hold source code. Defaults to
  `["src/", "research/"]`. **Set this for any layout that isn't a "src
  layout"**. If you skip it, the coverage gate is silently inoperative:
  the audit will print "coverage gate inoperative" when it detects
  Python files outside them.
- `test_dirs`: directories that hold tests. Defaults to `["tests/"]`.

- `signed_manifests`: names to paths of your project's signed JSON
  artifacts, e.g. `{"column_manifest": "path/to/manifest.json"}`.
- `artifact_dirs`: directories of JSON artifacts to audit. Defaults to
  `["data/", "docs/"]`.

Defaults work fine for projects using the conventional `src/` /
`tests/` layout. The audit will report no signed-manifest results
rather than failing, but a `source_dirs` mismatch *is* surfaced as a
warning so you don't miss it.

### 3. Run from Claude Code

Say any of:
- "review this", "quick review" or just "ensemble review" -- quick mode (free,
  2 subagents)
- "full review" or "full ensemble review" -- full mode (4 reviewers)
- "run until converged" -- convergence loop, see [The convergence
  loop](#the-convergence-loop-external-loop) for details

## Example: input and output

To show what the loop actually consumes and produces, here's a small
end-to-end example.

### Input: the diff under review

```diff
diff --git a/src/utils/parse_duration.py b/src/utils/parse_duration.py
new file mode 100644
--- /dev/null
+++ b/src/utils/parse_duration.py
@@ -0,0 +1,12 @@
+def parse_duration(text: str) -> int:
+    """Parse a duration like '5m' or '2h' into seconds."""
+    unit = text[-1]
+    value = int(text[:-1])
+    if unit == "s":
+        return value
+    if unit == "m":
+        return value * 60
+    if unit == "h":
+        return value * 60 * 60
+    return value
```

The author added a new function but no test file.

### Step 1: preflight audit (excerpt of `audit.json`)

```json
{
  "timestamp": "2026-05-28T12:04:11Z",
  "git": {
    "branch": "feature/duration-parser",
    "commit": "a1b2c3d4e5f6",
    "changed_vs_main": ["src/utils/parse_duration.py"]
  },
  "suspicious_patterns": [],
  "coverage_target_pct": 100,
  "coverage_gaps": [
    {
      "file": "src/utils/parse_duration.py",
      "percent_covered": 0.0,
      "n_statements": 8,
      "n_missing": 8,
      "uncovered_lines": [1, 2, 3, 4, 5, 6, 7, 8],
      "uncovered_branches": [[5, 6], [7, 8], [9, 10], [11, 12]]
    }
  ],
  "coverage_warnings": [],
  "configuration_warnings": [],
  "n_warnings": 1
}
```

The audit flags `parse_duration.py` as 0% covered with eight statements
and four uncovered branch arcs. No tests exist for the new code.

### Step 2: a correctness reviewer finding (excerpt of `result-2.json`)

The correctness reviewer (GPT-5.5) reads the audit, sees the coverage
gap, and emits a finding with runnable test code:

```json
{
  "reviewer": "correctness",
  "model": "gpt-5.5",
  "findings": [
    {
      "severity": "warning",
      "confidence": "high",
      "category": "test",
      "file": "tests/utils/test_parse_duration.py",
      "line": null,
      "issue": "parse_duration has 0% test coverage; missing tests for the 4 unit branches and the fallthrough case",
      "rationale": "audit.coverage_gaps shows src/utils/parse_duration.py at 0.0% with 8 uncovered statements and uncovered branches at lines (5,6), (7,8), (9,10), (11,12). The fallthrough on line 12 silently returns the raw value for unknown units, which is almost certainly a bug rather than intended behavior.",
      "observed_or_inferred": "observed_in_audit",
      "blocking": true,
      "suggested_fix": "Create tests/utils/test_parse_duration.py:\n\nimport pytest\nfrom src.utils.parse_duration import parse_duration\n\ndef test_seconds(): assert parse_duration('5s') == 5\ndef test_minutes(): assert parse_duration('5m') == 300\ndef test_hours(): assert parse_duration('2h') == 7200\ndef test_unknown_unit_raises():\n    with pytest.raises(ValueError):\n        parse_duration('5d')\n\nAlso change parse_duration to raise ValueError on unknown units instead of silently returning the raw int.",
      "repro_command": "pytest --cov=src/utils/parse_duration --cov-branch",
      "contract_reference": null
    }
  ],
  "overall_assessment": "One blocking coverage gap. The fallthrough on line 12 also reveals a latent bug -- a corrected version should raise on unknown units."
}
```

The spec-contract reviewer and security reviewer return zero findings;
the readability reviewer suggests a minor docstring expansion (a
non-blocking `suggestion`).

### Step 3: the merge agent applies the fix

The merge agent (a separate Claude Code session, clean context) sees
the one blocking finding and applies its `suggested_fix` verbatim:

- Creates `tests/utils/test_parse_duration.py` with four tests
- Edits `src/utils/parse_duration.py` to raise `ValueError` on unknown units

Its transcript goes to `merge-output.jsonl`, one event a line. Its two
writes are in it as tool calls, which is how `--auto-commit` knows these
two files are the fix:

```json
{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Write",
  "input": {"file_path": "/repo/tests/utils/test_parse_duration.py", "...": "..."}}]}}
{"type": "assistant", "message": {"content": [{"type": "tool_use", "name": "Edit",
  "input": {"file_path": "/repo/src/utils/parse_duration.py", "...": "..."}}]}}
```

### Step 4: the mandatory gate (excerpt of `gate-output.txt`)

```
=== ruff check ===
All checks passed!

=== ruff format --check ===
2 files already formatted

=== mypy ===
Success: no issues found in 1 source file

=== pytest ===
tests/utils/test_parse_duration.py ....                              [100%]
4 passed in 0.04s
```

All four steps pass. The loop commits and proceeds to round 2.

### Step 5: round 2 confirms convergence

Round 2 re-runs the full pipeline against the new HEAD. The audit now
shows `coverage_gaps: []` (100% covered) and reviewers return only
suggestions. The loop terminates with exit code 0:

```
ROUND 2: 0 blocking, 1 suggestion
CONVERGED -- no blocking findings remain.
```

If round 2 had returned the **same** blocking finding as round 1 (e.g.
the merge agent silently failed to apply the fix), the loop would
have detected it via fingerprint matching and exited with code 2
("stuck") instead of looping forever.

## Files

| File | Purpose |
|---|---|
| `docs/ensemble-review.md` | Claude Code agent definition |
| `docs/ENSEMBLE_REVIEW.md` | Detailed usage guide |
| `docs/ensemble_review_result_schema.json` | Strict JSON schema for reviewer output |
| `scripts/scrub_diff.py` | Stdin credential scrubber |
| `scripts/review_preflight.py` | Deterministic pre-review audit (now includes coverage-gap detection) |
| `scripts/review_until_converged.py` | Convergence loop: review -> merge -> mandatory gate -> commit, until convergence |
| `scripts/validate_review_results.py` | JSON schema validator |
| `scripts/run_full_review.sh` | Full mode's runner: detects the backends, launches the four reviewers, waits for them, and checks their output |
| `scripts/review_loop/` | The convergence loop's package; also the full-mode runner's checks and extraction, through `runner_entry.py` |
| `docs/agy-sandbox.md` | What agy's bubblewrap sandbox closes, what it does not, and its switches |
| `docs/codex-sandbox.md` | Why codex's sandbox is verified before use, and how to fix a host where it is not read-only |
| `tests/` | Test suite: `test_review_scripts.py` (the scrubber, preflight, loop and gate), `test_tamper.py`, `test_merge_agent.py`, `test_git_ops.py` (what `--auto-commit` commits), `test_runner_script.py` (`run_full_review.sh`, the full-mode runner), `test_agy_*.py`, `test_reviewer_processes.py`, `test_runner_cli.py`; shared: `helpers.py` (the full-mode runner's source, and its shell functions), `agy_case.py`, `conftest.py` (switches agy off for every test unless it switches it on) |

## Key design decisions

- **Native CLIs preferred over API proxying**: `codex exec` manages
  its own ChatGPT auth reliably; `claude -p` manages Anthropic auth;
  `gemini` manages Google auth. Hermes API proxying (e.g. Codex OAuth)
  has intermittent token expiry issues. Use native CLIs by default,
  Hermes only when you need Bedrock isolation.
- **Claude Code orchestrates**: Hermes `delegate_task` cannot route
  children to different models. Claude Code spawns parallel processes.
- **Secrets are scrubbed before anything is sent**: the diff on its way in
  from git, through a pipe (a redaction stops the review). The audit and
  full mode's context bundle are written once unscrubbed -- in full mode
  to its private temporary directory, in the loop beside the round's
  `audit.json` -- scrubbed, and the raw copy removed whatever happens; a
  failed scrub stops the review.
  A redaction in the diff exits 1 and blocks the review until the secret
  is removed and rotated; in the audit or context bundle the line is
  replaced and the review goes on. The scrub covers what is put in the
  prompts: reviewers that read the repository themselves (claude's Read
  and Grep, codex, gemini) see its files as they are, so a credential
  kept in the tree is readable to them -- the credential read denies
  cover common locations, not every file. Only agy has the repository
  hidden.
- **Evidence-based convergence**: a single finding with artifact
  evidence is high-priority even if only one reviewer flags it.
- **Strict schema**: `additionalProperties: false` at both levels.
  Extracted JSON is checked for the required top-level keys and a list of
  finding objects before it is written; `validate_review_results.py` is the
  strict check against the full schema.
- **Private temp directory**: `mktemp -d`, not world-readable `/tmp/`.

## Privacy and isolation

| Backend | Data path | Isolation | Cost |
|---|---|---|---|
| Hermes+Bedrock | Your AWS account | Data: best (stays in your AWS account). Tools: the file toolset with `--yolo`, which can write; only the convergence loop's tamper check reports writes (full mode does not check) | Bedrock pricing |
| Claude CLI | Anthropic infrastructure | Writes: good (`--tools Read,Grep,Glob` + `--disallowedTools`; no MCP, no project settings). Reads: not confined to the repository -- well-known credential paths are denied (`claude_tools.SECRET_READS`), not every file | Claude subscription |
| Codex CLI | OpenAI infrastructure | Writes: good (`-s read-only`, canary-verified). Reads: not confined -- it can read your home directory, credentials included | ChatGPT subscription |
| Gemini CLI | Google infrastructure | Weak: read-only by policy (`--approval-mode plan`), not sandboxed; it can read your home directory | AI Studio free tier |
| Antigravity CLI | Google infrastructure | Good (`bwrap` read-only filesystem; home, `/tmp`, `/run` and env hidden; verified) | Google AI plan |

For sensitive/FDA-path code where data-at-rest guarantees matter, use
Hermes+Bedrock for all reviewers. Its writes are not prevented, so prefer
the convergence loop, whose tamper check reports them -- in tracked and
untracked files (by content), ignored files (by size and modification
time), the repository's git hooks and config, the home's startup files and
the directories whose files run unasked (`~/.bashrc.d`, autostart, systemd user
units), the programs the loop runs by name, and the directories on `PATH` you
can write; it does not see other writes outside the repository, and full mode
does not check. The loop's own output redirected into the repository is no
reviewer's write; one copied there through `tee` needs `--log-file PATH`.

## Customization

### Add/remove review lenses

Edit the agent definition. The JSON schema accepts any string for the
`reviewer` field -- no enum constraint.

### Add credential patterns

Edit `CREDENTIAL_PATTERNS` in `scripts/scrub_diff.py`. Current
coverage: API keys, passwords, tokens, private keys, AWS keys, OpenAI
keys, GitHub PATs, GitLab tokens, GCP service accounts, Azure
connection strings.

## License

MIT
