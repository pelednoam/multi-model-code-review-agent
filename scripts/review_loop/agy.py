"""agy, the Antigravity CLI, as slot 3: its model, its command, what it is sent.

agy is the second reviewer whose read-only-ness has to be shown rather than assumed,
and nothing agy offers can show it. Measured on agy 1.3.4: under --mode=accept-edits it
wrote a file OUTSIDE its workspace, by absolute path, with no denial recorded -- so the
workspace is not a boundary. Under --mode=plan it never wrote, in five tries, even when
told the write was pre-approved; but nothing was ever denied either, so that is the
model declining, not agy refusing. And there is no deny list like claude's
--disallowedTools; --sandbox restricts terminal commands only.

So the boundary is the operating system's: agy runs under bubblewrap, built and proven
in ``agy_sandbox`` and ``agy_sandbox_check``. Its stream is read in ``results``.
"""

from __future__ import annotations

import functools
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

from .agy_sandbox import agy_seed_state, agy_wrapper, scratch_dirs
from .config import AGY_MODELS_TIMEOUT, REPO_ROOT, RESULT_SCHEMA, env_flag
from .findings import REVIEW_KEYS
from .proc import run, signals_unwind

# The flags that remain once the sandbox is in place: --sandbox restricts terminal
# commands, and --disable-slash-commands keeps the contributor's diff from expanding as
# a command or skill. There is no --mode=plan: agy implements it as a slash command, so
# with expansion disabled it is a no-op -- agy says so on stderr -- and a flag that does
# nothing must not be listed as a protection.
AGY_SAFETY_ARGS: tuple[str, ...] = (
    "--sandbox",
    "--disable-slash-commands",
)

#: Prepended to the reviewer prompt for agy only. Measured: given the shared prompt, the
#: model's first act was `ls -la`; headless mode denied it, and a denied tool call ends
#: the turn with no answer -- status SUCCESS, empty response. The claude reviewers have
#: Read/Grep/Glob and use them; agy has nothing worth reading, so it is told so.
AGY_PREAMBLE = (
    "You need no tools for this review and must not call any. Everything you need is"
    " below, and your working directory is deliberately empty."
    " Do not run commands, list or read files, or write a plan: a tool call is refused"
    " here, and a refused tool call ends your turn with no answer, which discards your"
    " review. Read the material below and reply with the JSON object it asks for.\n\n"
)

#: Said whenever agy takes slot 3, by both launchers: it is on by default, and this is
#: where the scrubbed diff and audit leave for Google.
AGY_EGRESS = "agy sends diff, audit and context to Google (REVIEW_USE_AGY=0 to stop)"


def agy_enabled() -> bool:
    """Whether the agy slot is switched on: by default, wherever agy is installed.

    Unset, or a yes (``1``, ``true``, ``yes``, ``on``): on. Anything else is off --
    ``0``, ``false``, ``no``, ``off``, empty, and a value it does not know, such as a
    typo -- because the wrong reading of this one sends the diff to a provider the
    user meant to keep it from. A machine without agy, or where its sandbox cannot be
    proven, falls through to the next backend for slot 3.
    """
    return "REVIEW_USE_AGY" not in os.environ or env_flag("REVIEW_USE_AGY")


def agy_unsandboxed() -> bool:
    """Whether the host is trusted to confine agy itself (a disposable container).

    ``MMCRA_SKIP_AGY_SANDBOX_CHECK=1`` (or true, yes, on). Anything else -- ``0``,
    ``false``, a typo -- keeps the sandbox: a value that reads as "do not skip" must
    not turn it off.
    """
    return env_flag("MMCRA_SKIP_AGY_SANDBOX_CHECK")


# -- the model -----------------------------------------------------------------


def agy_model_choice(also_hide: tuple[Path, ...] = ()) -> tuple[str | None, str]:
    """The model agy runs -- ``AGY_MODEL`` if set, else Neon if this account lists it
    at an effort that is not slow, else the best Gemini model it lists -- and how it
    was chosen, in words.

    A default family, not a hard-coded slug. Which slugs exist depends on the Google
    plan behind the sign-in and changes with releases, and an unknown slug is an error
    rather than a fallback -- so a fixed slug would fail on any machine that lacks it.
    Asking ``agy models`` instead picks what this machine actually has: Neon
    (``_PREFERRED``) only where the plan lists it, else the newest Gemini model there is.
    """
    explicit = os.environ.get("AGY_MODEL")
    if explicit:
        if not _SLUG.fullmatch(explicit):
            return None, f"AGY_MODEL={explicit!r} is not a model name"
        return explicit, f"model {explicit} (AGY_MODEL)"
    if not shutil.which("agy"):
        return None, "agy is not installed"
    if _PICK:
        return _PICK[0]
    picked = _picked_agy_model(also_hide)
    # Kept for the run, whatever is hidden on a later call: it is made once, at
    # detection, with the repository under review hidden, and a launch that asked
    # again listed models with it in view. Not kept when nothing was picked: a
    # listing that failed once -- offline for a moment -- is asked again next time.
    if picked[0] is not None:
        _PICK.append(picked)
    return picked


#: The model picked this run, once there is one (``agy_model_choice``).
_PICK: list[tuple[str | None, str]] = []


#: What a model slug looks like. ``agy models`` is a network answer, printed and then
#: passed as --model: nothing else is taken from it.
_SLUG = re.compile(r"[A-Za-z0-9][A-Za-z0-9._-]{0,99}")


def _picked_agy_model(also_hide: tuple[Path, ...] = ()) -> tuple[str | None, str]:
    """The best model ``agy models`` lists, and how it was picked. Kept for the run by
    ``agy_model_choice`` (``_PICK``), whatever ``also_hide`` a later call names: the
    sandbox check and every round run the same model."""
    slugs = agy_models(also_hide)
    if not slugs:
        return None, (
            "`agy models` listed no models (signed out, offline, or it failed);"
            " set AGY_MODEL to name one"
        )
    pick = best_agy_model(slugs)
    if pick is None:
        return None, (
            f"AGY_MODEL is unset and none of the {len(slugs)} models in `agy models`"
            " is a Gemini model; set AGY_MODEL to use one anyway"
        )
    return pick, (
        f"AGY_MODEL is unset; picked {pick} (Neon, else newest Gemini;"
        f" medium effort first, of {len(slugs)} in `agy models`)"
    )


def agy_models(also_hide: tuple[Path, ...] = ()) -> list[str]:
    """The model slugs ``agy models`` lists for this sign-in, or [] if it cannot say.

    Its output is a progress line, then one ``<slug>\\t<display name>`` per model.
    It runs under the same wrapper as a review -- it is sent no diff, but it is agy,
    signed in and on the network -- in an empty directory of its own, since whatever
    agy runs in it treats as its workspace: not the repository, nor a shared /tmp.
    """
    try:
        with signals_unwind(), scratch_dirs() as (workspace, state):
            cmd = ["agy", "models"]
            if not agy_unsandboxed():
                agy_seed_state(state)
                hidden = (Path.cwd(), REPO_ROOT, *also_hide)
                cmd = [*agy_wrapper(workspace, state, hidden), *cmd]
            done = run(
                cmd,
                cwd=workspace,
                stdin=subprocess.DEVNULL,
                timeout=AGY_MODELS_TIMEOUT,
            )
    except (subprocess.TimeoutExpired, OSError):
        return []
    if done.returncode != 0:
        # A listing that failed is no listing, whatever it printed before failing.
        return []
    slugs = (
        line.split("\t", 1)[0].strip()
        for line in (done.stdout or "").splitlines()
        if "\t" in line
    )
    return [slug for slug in slugs if _SLUG.fullmatch(slug)]


_GEMINI_VERSION = re.compile(r"gemini-(\d+(?:\.\d+)*)")
#: Gemini models that do not answer in text: they cannot write a review, so newer is
#: not better. ``gemini-3.9-flash-image`` must not outrank ``gemini-3.8-flash-medium``.
_NOT_A_REVIEWER = re.compile(r"-(image|tts|audio|live|embedding|embed|computer-use)\b")
#: Medium first, then high, then low. Not highest first: measured on 2026-11-06, Gemini 4
#: Argon at high effort sat six to nine minutes before its first token -- on a one-line
#: prompt too -- and a review of a 136 KB diff took eleven minutes, past the 600-second
#: timeout, where medium started in six seconds and finished in two and a half minutes.
#: Low and medium answered a one-line prompt within ten seconds. AGY_MODEL can still name high.
#: Every level ``agy --effort`` takes. A last word that is none of them is no effort
#: (``gemini-4-argon``) and counts as medium: before xhigh was listed here,
#: ``gemini-4-neon-xhigh`` beat ``gemini-4-neon-medium`` on spelling.
_EFFORT = {"max": 0, "xhigh": 1, "low": 2, "high": 3, "medium": 4}
#: Slower than high, which already timed out: picked only when nothing else is listed,
#: whatever its family or version.
_SLOW = frozenset({"xhigh", "max"})
#: The default model family, named straight after the version (``gemini-4-neon-*``):
#: picked over every other Gemini model, newer ones and Pro/Argon included, wherever
#: ``agy models`` lists it at an effort that is not slow. AGY_MODEL can still name another.
_PREFERRED = "neon"


def _agy_rank(slug: str) -> tuple[bool, bool, tuple[int, ...], int, int] | None:
    """How good a reviewer ``slug`` should be, or None if it is not a Gemini model.

    Gemini only: this slot exists to add a third provider family, and the Claude and
    GPT models agy also offers duplicate what slots 1, 2 and 4 already run. Nor a
    Gemini model that makes images, speech or embeddings rather than text. Among
    Gemini models: a slow effort last (``_SLOW``); then Neon (``_PREFERRED``), of any
    tier; then newest version; then tier, with Lite below Flash below everything else
    (Pro, Argon, and whatever comes next); then reasoning effort, medium above high
    above low above xhigh above max (``_EFFORT``), a slug without one counting as medium.
    """
    match = _GEMINI_VERSION.match(slug)
    if match is None or _NOT_A_REVIEWER.search(slug):
        return None
    version = tuple(int(part) for part in match.group(1).split("."))
    # 4 and 4.0 are one version: as written, 4.0-flash-low outranked 4-pro-high.
    while len(version) > 1 and version[-1] == 0:
        version = version[:-1]
    rest = slug[match.end() :]
    tier = 0 if "lite" in rest else 1 if "flash" in rest else 2
    words = rest.split("-")
    effort = _EFFORT.get(words[-1], _EFFORT["medium"])
    return words[-1] not in _SLOW, words[1:2] == [_PREFERRED], version, tier, effort


def best_agy_model(slugs: list[str]) -> str | None:
    """The best reviewer among ``slugs`` by ``_agy_rank``, or None if none is Gemini."""
    ranked = [(rank, slug) for slug in slugs if (rank := _agy_rank(slug))]
    return max(ranked)[1] if ranked else None


# -- the command and what it is sent -------------------------------------------


def agy_command(model: str, *extra: str) -> list[str]:
    """The agy invocation for a reviewer, before the sandbox wrapper.

    The prompt goes in on stdin as one stream-json line (``agy_message``), not
    ``-p``: a single argument is capped at 128 KB on Linux, which a large diff passes
    before agy even starts. agy exits once stdin closes and the turn completes.

    ``--print-timeout 0`` is "no limit" (the default on 1.3.4; builds before 1.3
    defaulted to five minutes). The loop owns the deadline: it scales with the diff and
    REVIEWER_TIMEOUT can raise it past any ceiling fixed here.
    """
    return [
        "agy",
        *AGY_SAFETY_ARGS,
        "--model",
        model,
        "--input-format",
        "stream-json",
        "--output-format",
        "stream-json",
        "--print-timeout",
        "0",
        *extra,
    ]


@functools.cache
def agy_schema(path: Path = RESULT_SCHEMA) -> str:
    """The result schema at ``path`` as one line of JSON, for ``--json-schema``.

    Inline, not a path: the sandbox hides the home directory and /tmp, where a checkout
    usually lives, so the file would not exist for agy. Raises OSError if it is missing
    and ValueError if it is not a schema -- checked here, because agy rejects a bad one
    only after launch, when the slot can no longer go to another backend.
    """
    try:
        return _checked_schema(path)
    except RecursionError as exc:
        # Nested past the parser's limit: not a schema, and not a crash of the round.
        raise ValueError(f"{path} is nested too deeply to be a schema") from exc


def _checked_schema(path: Path) -> str:
    schema = json.loads(path.read_text(encoding="utf-8"))
    # The shape it needs, always; jsonschema, where it is installed, checks the rest.
    _check_schema_shape(schema, path)
    try:
        from jsonschema import Draft202012Validator  # type: ignore[import-untyped]
        from jsonschema.exceptions import SchemaError  # type: ignore[import-untyped]
    except ImportError:  # the loop runs without it; validate_review_results does not
        pass
    else:
        try:
            Draft202012Validator.check_schema(schema)
        except SchemaError as exc:
            raise ValueError(f"{path} is not a valid schema: {exc.message}") from exc
    return json.dumps(schema)


def _check_schema_shape(schema: object, path: Path) -> None:
    """The structure a result schema needs: an object schema whose properties are
    schemas, requiring only keys it has. A valid JSON Schema can still lack it, and
    without jsonschema a type check alone let a schema with broken parts through, for
    agy to reject only after launch."""

    def fail(why: str) -> ValueError:
        return ValueError(f"{path} is not a usable result schema: {why}")

    if not isinstance(schema, dict) or schema.get("type") != "object":
        raise fail("not an object schema")
    properties = schema.get("properties")
    if not isinstance(properties, dict) or not all(
        isinstance(value, dict) for value in properties.values()
    ):
        raise fail("its properties are not a mapping of schemas")
    required = schema.get("required", [])
    if not isinstance(required, list) or not all(
        isinstance(key, str) and key in properties for key in required
    ):
        raise fail("it requires keys it does not define")
    # And it must ask for what a review is read for (findings.validate_result):
    # agy's answer is held to this schema, and one that need not have these is one
    # the loop would then throw away.
    missing = sorted(REVIEW_KEYS - set(required))
    if missing:
        raise fail(f"it does not require {', '.join(missing)}")
    # Without jsonschema, the commonest way a part is broken: a "type" that names no
    # JSON type, anywhere in it, which agy would reject only after launch.
    bad = _bad_type(schema)
    if bad is not None:
        raise fail(f"{bad} is not a JSON type")


#: The types a JSON Schema "type" keyword may name.
_JSON_TYPES = frozenset(
    {"object", "array", "string", "number", "integer", "boolean", "null"}
)


#: The keywords whose value is a schema, a list of schemas, or a map of names to
#: schemas. Nothing else is walked: ``examples``, ``default``, ``const`` and ``enum``
#: hold data, and a property or a definition may be called "type".
_ONE_SCHEMA = frozenset({
    "items", "additionalItems", "additionalProperties", "contains", "not", "if",
    "then", "else", "propertyNames", "unevaluatedItems", "unevaluatedProperties",
})  # fmt: skip
_SCHEMA_LISTS = frozenset({"allOf", "anyOf", "oneOf", "prefixItems"})
_SCHEMA_MAPS = frozenset(
    {"properties", "patternProperties", "$defs", "definitions", "dependentSchemas"}
)


def _bad_type(schema: object) -> str | None:
    """The first "type" in ``schema`` that names no JSON type, as its repr -- null
    among them -- or None."""
    if not isinstance(schema, dict):
        return None
    if "type" in schema:
        kind = schema["type"]
        kinds = kind if isinstance(kind, list) else [kind]
        if not kinds or any(
            not isinstance(k, str) or k not in _JSON_TYPES for k in kinds
        ):
            return repr(kind)
    parts: list[object] = []
    for key, value in schema.items():
        if key in _ONE_SCHEMA:
            parts += value if isinstance(value, list) else [value]
        elif key in _SCHEMA_LISTS and isinstance(value, list):
            parts += value
        elif key in _SCHEMA_MAPS and isinstance(value, dict):
            parts += value.values()
    return next((b for b in map(_bad_type, parts) if b is not None), None)


def agy_message(prompt: str) -> str:
    """One prompt, framed the way ``--input-format stream-json`` reads it."""
    return json.dumps({"event": "user", "message": {"content": prompt}}) + "\n"
