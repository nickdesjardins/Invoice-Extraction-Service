"""The tested chain this project publishes, and how a service reads it.

A service that nobody uses tests nothing, and on a free host it even forgets what it
knew: the host stops it after a quarter of an hour without visitors and starts it
again with an empty disk. So after a month of silence its models may all be gone,
and the first visitor would be the one to find out.

To spare that visitor, a scheduled job on GitHub (``.github/workflows/model-check.yml``)
runs the service's own test of the free models about once a week, and the next day again
while a model of the chain is recorded as failing, and writes what it found to one small
file, ``chain.json``, on the ``tested-models`` branch of the repository. That file is the
memory that lasts. A service reads it when it starts and after a failed request: one
request, no key, no free request spent.

The file is a claim like any other. Nothing in it is used before it is checked:

* only ids that match ``vendor/model:free`` are accepted, whatever the file says, so
  no file can make this service call a model that costs money;
* it must come from the very same test: same prompt, schema, sample documents, rules
  and built-in default (:func:`fingerprint`). A file made by other code says nothing
  about this code;
* whether it is newer than what the service already has is for the caller to decide
  (:func:`app.model_chooser.read_published`).

This module holds the format, the checks, the request, the rule for when a new test
is due, and the command the scheduled job runs::

    python -m app.published_chain --previous FILE --out FILE [--force]
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import json
import os
import re
import sys
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Mapping, Optional, Sequence
from urllib.parse import urlsplit

from app import budget, config, extractors, model_catalogue, model_rules, model_testing
from app.model_catalogue import Fetch, is_free_model
from app.playground import benchmark

#: Raised when the meaning of the file changes. A file with another number is not used.
VERSION = 1
#: A real file is about ten kilobytes. Nothing larger is looked at.
MAX_BYTES = 64_000
#: A full test is due once the last one is this old: six and a half days, so that the
#: daily run of day seven is the one that tests.
RETEST_AFTER_HOURS = 156
#: After a test that showed nothing (every call turned away), or while a model of the
#: chain is recorded as failing, the next daily run tests again.
RETRY_AFTER_HOURS = 20
#: Two weekly tests missed. From here on the log and the page say how old the list is.
STALE_AFTER_DAYS = 14
#: Three weekly tests missed. The job then fails on purpose, because a failed
#: scheduled run is the one thing GitHub tells the owner about.
ALARM_AFTER_DAYS = 21
#: More calls than any test sends.
MAX_CALLS = 100

STAMP = "%Y-%m-%dT%H:%M:%SZ"  #: how a moment is written in the file (UTC)

_OUTCOMES = ("answered", "refused", "no_answer")
#: The service's own error types, by name. Anything else in a file is not shown.
_ERROR_TYPES = tuple(
    name
    for name, kind in vars(extractors).items()
    if isinstance(kind, type) and issubclass(kind, extractors.ExtractionError)
)
#: The one address a file may name for the log: the run of the job that wrote it.
#: Anything else a file says about itself could be any sentence, and the server log
#: is where this project tells its admin what to do.
_RUN_ADDRESS = re.compile(
    r"https://github\.com/[A-Za-z0-9_.-]{1,100}/[A-Za-z0-9_.-]{1,100}/actions/runs/[0-9]{1,20}"
)


class Unusable(Exception):
    """Why a published file is not used.

    The message is one clause for the server log. ``kind`` is for the page, which
    words it for visitors: ``missing`` (nothing is published), ``unreachable`` (it
    could not be fetched), ``invalid`` (it failed a check) or ``foreign`` (it was
    made by other code). ``tested`` is the file's own date when it had a readable one.
    """

    def __init__(self, message: str, kind: str = "invalid", tested: Optional[str] = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.tested = tested


@dataclass(frozen=True)
class Published:
    """A published file that passed every check in :func:`parse`."""

    chain: tuple[str, ...]
    #: When a test last saw this chain working.
    tested: datetime
    #: That test, cleaned for the page: every call, every verdict. None when unusable.
    record: Optional[dict[str, Any]] = None
    #: What the job remembers between runs: when it last tested, and what was listed then.
    job: Mapping[str, Any] = field(default_factory=dict)
    #: The address of the job's run that wrote the file, under "run". For the log only.
    by: Mapping[str, str] = field(default_factory=dict)
    #: Quality failures still belonging to the published chain, across inconclusive attempts.
    quality_failures: tuple[str, ...] = ()


def moment(written: object) -> Optional[datetime]:
    """The moment a file names, or None for anything that is not such a moment."""
    try:
        return datetime.strptime(str(written), STAMP).replace(tzinfo=timezone.utc)
    except ValueError:
        return None


# ---------------------------------------------------------------------------
# What makes two tests the same test
# ---------------------------------------------------------------------------


def fingerprint(settings: Any) -> str:
    """Changes whenever the test itself changes.

    A published chain is only worth trusting to a service that would have run the
    very same test: the same prompt and schema, the same sample documents and
    checks, the same rules, the same response format and the same built-in default
    (a new default means somebody measured again by hand, which is newer evidence
    than any file made before it). A fork that rewrites the prompt gets another
    fingerprint and so ignores this project's file by itself.

    What goes in is what a model is sent and what its answer is checked against,
    not how either is worded for people: the label the page shows beside a check, or
    a space in the default chain, changes nothing. The code that judges the calls is
    not in it either. Whoever changes that code raises :data:`VERSION`.
    """
    material = json.dumps(
        [
            extractors.SYSTEM_PROMPT,
            extractors.strict_json_schema(),
            [
                [
                    case["id"],
                    case["text"],
                    [
                        {key: value for key, value in check.items() if key != "label"}
                        for check in case["checks"]
                    ],
                ]
                for case in benchmark.live_cases()
            ],
            [model_rules.PLACES, model_rules.MAX_MISSES, model_rules.MUST_BE_RIGHT],
            [model.strip() for model in config.DEFAULT_MODEL_CHAIN.split(",") if model.strip()],
            bool(settings.openrouter_strict_json_schema),
        ],
        sort_keys=True,
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


# ---------------------------------------------------------------------------
# Reading
# ---------------------------------------------------------------------------


def fetch(url: str, get: Optional[Fetch] = None) -> str:
    """The published file as text. Raises :class:`Unusable` when there is none to read.

    The request is the catalogue's own: a named client, no key, a time limit on each
    network step and at most 1 MB read. Tests pass ``get``; nothing else does.
    """
    address = urlsplit(url)
    if address.scheme != "https" or not address.hostname:
        raise Unusable("its address is not an https address")
    try:
        status, body = (get or model_catalogue._http_get)(url)
    except Exception as exc:  # noqa: BLE001 - whatever went wrong, there is no file
        raise Unusable(f"it could not be fetched ({type(exc).__name__})", "unreachable") from exc
    if status == 404:
        raise Unusable("nothing is published at that address (HTTP 404)", "missing")
    if status != 200:
        raise Unusable(f"unexpected answer (HTTP {status})", "unreachable")
    return body


def _ids(value: object, most: Optional[int] = None) -> list[str]:
    """The free model ids in ``value``, each once, and at most ``most`` of them looked at."""
    if not isinstance(value, list):
        return []
    return list(dict.fromkeys(item for item in value[:most] if is_free_model(item)))


def _clean_call(call: object, models: Sequence[str], cases: Sequence[str]) -> Optional[dict[str, Any]]:
    """One call record with nothing in it but what the page may show, or None."""
    if not isinstance(call, dict):
        return None
    model, case, seconds = call.get("model"), call.get("case"), call.get("seconds")
    if (
        not isinstance(model, str)
        or model not in models
        or not isinstance(case, str)
        or case not in cases
        or call.get("outcome") not in _OUTCOMES
        or not (call.get("correct") is None or isinstance(call.get("correct"), bool))
        or isinstance(seconds, bool)
        or not isinstance(seconds, (int, float))
        or not 0 <= seconds <= 3600
    ):
        return None
    error = call.get("error_type")
    return {
        "model": model,
        "case": case,
        "outcome": call["outcome"],
        "correct": call.get("correct"),
        "seconds": round(float(seconds), 2),
        # The sanitised message is never published or read: it can name a setting.
        "error_type": error if isinstance(error, str) and error in _ERROR_TYPES else None,
    }


def _clean_record(test: object, chain: Sequence[str], tested: datetime) -> Optional[dict[str, Any]]:
    """The scheduled test as the page may show it, with the verdicts worked out again here.

    Only known fields survive, and the verdicts are never taken from the file: they
    are computed from its calls by this service's own rules.
    """
    if not isinstance(test, dict):
        return None
    cases = benchmark.live_cases()
    ids = [case["id"] for case in cases]
    models = _ids(test.get("tested"), model_rules.CANDIDATE_LIMIT)
    limit = test.get("timeout_seconds")
    started = moment(test.get("started"))
    if (
        not models
        or isinstance(limit, bool)
        or not isinstance(limit, (int, float))
        # Python reads 1e999 and NaN as JSON numbers, and neither is a time limit.
        # The page's route could not even send one: it would answer 500 instead.
        or not 0 < limit <= 3600
        or started is None
    ):
        return None
    raw = test.get("calls") if isinstance(test.get("calls"), list) else []
    calls = [call for call in (_clean_call(item, models, ids) for item in raw[:MAX_CALLS]) if call]
    before = _ids(test.get("chain_before"), model_rules.PLACES)
    rows = model_rules.judge(models, calls, ids, float(limit), finished=True)
    model_rules.place(rows, before, chain)
    return {
        "id": started.strftime("%Y%m%dT%H%M%SZ"),
        "by": "schedule",
        "reason": {"code": "schedule", "models": []},
        "state": "done",
        "started": started.strftime(STAMP),
        "finished": tested.strftime(STAMP),
        "found": _ids(test.get("found"), MAX_CALLS),
        "tested": models,
        "left_out": _ids(test.get("left_out"), MAX_CALLS),
        "gone": _ids(test.get("gone"), model_rules.PLACES),
        "cases": [{"id": case["id"], "title": case["title"]} for case in cases],
        "timeout_seconds": float(limit),
        "calls": calls,
        "in_flight": [],
        "models": rows,
        "provisional": [],
        "chain_before": before,
        "kept": before,
        "chain": list(chain),
        "outcome": "changed" if before and before != list(chain) else "unchanged",
        "requests": len(calls),
    }


def parse(text: str, expected: str, now: datetime) -> Published:
    """Check a published file from top to bottom. Raises :class:`Unusable` with the reason.

    ``expected`` is :func:`fingerprint` for the service that is asking. One bad id
    discards the whole file. Never raises anything but :class:`Unusable`.
    """
    try:
        if len(text.encode("utf-8", "replace")) > MAX_BYTES:
            raise Unusable(f"it is larger than {MAX_BYTES} bytes")
        try:
            data = json.loads(text)
        except (ValueError, RecursionError) as exc:
            raise Unusable("it is not valid JSON") from exc
        if not isinstance(data, dict) or data.get("version") != VERSION:
            raise Unusable(f"it is not a version {VERSION} file")
        tested = moment(data.get("tested"))
        if tested is None:
            raise Unusable("it does not say when it was tested")
        written = tested.strftime(STAMP)
        soon = now + timedelta(minutes=10)  # two clocks are never quite alike
        if tested > soon:
            # A date far ahead would make the file "the newest" for ever.
            raise Unusable("its date is in the future")
        if data.get("fingerprint") != expected:
            raise Unusable(
                f"it was made by another version of the test (it is dated {written})",
                "foreign",
                written,
            )
        chain = data.get("chain")
        if (
            not isinstance(chain, list)
            or not 1 <= len(chain) <= model_rules.PLACES
            or not all(is_free_model(model) for model in chain)
            or len(set(chain)) != len(chain)
        ):
            raise Unusable(
                f"its chain is not a list of 1 to {model_rules.PLACES} different ids ending in ':free'"
            )
        job = data.get("job") if isinstance(data.get("job"), dict) else {}
        by = data.get("by") if isinstance(data.get("by"), dict) else {}
        checked = moment(job.get("checked"))
        run = by.get("run")
        record = _clean_record(data.get("test"), chain, tested)
        failures = data.get("quality_failures")
        if not isinstance(failures, list):
            failures = [
                row["model"] for row in (record or {}).get("models", ()) if row["verdict"] == "failed"
            ]
        return Published(
            chain=tuple(chain),
            tested=tested,
            record=record,
            job={
                # A moment ahead of now would put the next test off for as long.
                "checked": job["checked"] if checked is not None and checked <= soon else written,
                # Every id, however many: the next run compares today's list with this one.
                "found": _ids(job.get("found")),
                "outcome": job.get("outcome") if job.get("outcome") in ("published", "nothing") else "published",
            },
            by={"run": run} if isinstance(run, str) and _RUN_ADDRESS.fullmatch(run) else {},
            quality_failures=tuple(model for model in _ids(failures) if model in chain),
        )
    except Unusable:
        raise
    except Exception as exc:  # noqa: BLE001 - an odd file is an unusable file, never a crash
        raise Unusable(f"it could not be read ({type(exc).__name__})") from exc


# ---------------------------------------------------------------------------
# Writing (the scheduled job only)
# ---------------------------------------------------------------------------


def build(record: Mapping[str, Any], expected: str, now: datetime, by: Mapping[str, str]) -> dict[str, Any]:
    """The file to publish for a finished test. Refuses a chain that is not free."""
    chain = list(record["chain"])
    if not chain or not all(is_free_model(model) for model in chain):
        raise ValueError("only a chain of ids ending in ':free' is ever published")
    stamp = now.strftime(STAMP)
    keep = (
        "started", "found", "tested", "left_out", "gone", "cases", "timeout_seconds",
        "calls", "models", "chain_before", "outcome", "requests",
    )
    return {
        "version": VERSION,
        "fingerprint": expected,
        "tested": stamp,
        "chain": chain,
        # For readers: the service's page, and the static front door, which has no
        # rules of its own and so reads the verdicts as they are written here.
        "test": {key: record[key] for key in keep},
        "job": {"checked": stamp, "found": sorted(record["found"]), "outcome": "published"},
        "by": dict(by),
    }


def due(
    previous: Optional[Published],
    problem: str,
    listed: Optional[Sequence[str]],
    now: datetime,
    forced: bool = False,
) -> tuple[bool, str]:
    """Whether the scheduled job should run a full test now, and why or why not.

    ``previous`` is the file published last time, or None with ``problem`` saying why
    it cannot be used. ``listed`` holds the free models OpenRouter lists today, or is
    None when the list could not be read. Asking costs nothing: the list needs no key.

    A test spends free requests, so one is due only for a reason: nothing usable is
    published; the last test is about a week old; the last test showed nothing and a
    day has passed; a model of the chain is recorded as failing and a day has passed;
    or OpenRouter's list changed in a way a test could act on. That
    is a model of the published chain leaving the list (it may have to go), or a
    model the last test did not see while the chain has a free place for it. A model
    that comes and goes outside a full chain changes nothing a test could change,
    and would otherwise cost a test at every change.
    What counts is the last *test*, not the last publication: a test that could
    publish nothing is not repeated every day, and a model that failed is tested again
    once a day, not at every run.
    """
    if forced:
        return True, "a test was asked for by hand"
    if previous is None:
        return True, f"there is no usable published list ({problem})"
    checked = moment(previous.job.get("checked")) or previous.tested
    hours = (now - checked).total_seconds() / 3600
    if hours >= RETEST_AFTER_HOURS:
        return True, f"the last test is {hours / 24:.1f} days old"
    if previous.job.get("outcome") != "published" and hours >= RETRY_AFTER_HOURS:
        return True, "the last test could confirm nothing"
    if previous.quality_failures and hours >= RETRY_AFTER_HOURS:
        # One wrong test of a free model is a warning (see _quality). The next daily run
        # finds out whether it was a bad day or a model that has to go.
        return True, (
            f"a model of the chain failed its last judged test ({', '.join(previous.quality_failures)}); "
            "testing it again"
        )
    if listed is None:
        return False, "OpenRouter's list could not be read to see whether anything changed"
    seen = set(previous.job.get("found", ()))
    left = [model for model in previous.chain if model in seen and model not in listed]
    room = len(previous.chain) < model_rules.PLACES
    changed = left + (sorted(set(listed) - seen) if room else [])
    if changed:
        return True, f"OpenRouter's list of free models changed since the last test: {', '.join(changed)}"
    return False, (
        f"the last test is {hours / 24:.1f} days old and OpenRouter's list has not changed "
        "in a way a test could act on"
    )


# ---------------------------------------------------------------------------
# The command the scheduled job runs
# ---------------------------------------------------------------------------


def _say(line: str) -> None:
    print(line)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:  # GitHub shows this file on the run's page
        with open(summary, "a", encoding="utf-8") as out:
            out.write(line + "\n\n")


def _warn(line: str) -> None:
    _say(line)
    print(f"::warning::{line}")


def _fail(why: str) -> int:
    """Say why this run fails on purpose, and return the status that turns it red.

    Failing the run is how the owner gets told: GitHub emails about failed scheduled runs.
    """
    _say(f"Failing this run on purpose: {why}")
    escaped = why.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    print(f"::error title=Model check failed::{escaped}")
    output = os.environ.get("GITHUB_OUTPUT")
    if output:
        with open(output, "a", encoding="utf-8") as out:
            out.write(f"reason={escaped}\n")
    return 1


def _words(code: object) -> str:
    return str(code).replace("_", " ")


def _run_address() -> dict[str, str]:
    server, repository, run = (
        os.environ.get(name, "") for name in ("GITHUB_SERVER_URL", "GITHUB_REPOSITORY", "GITHUB_RUN_ID")
    )
    return {
        "repository": repository,
        "commit": os.environ.get("GITHUB_SHA", ""),
        "run": f"{server}/{repository}/actions/runs/{run}" if server and repository and run else "",
    }


def _quality_failures(
    previous: Optional[Published], chain: Sequence[str], rows: Sequence[Mapping[str, Any]] = ()
) -> list[str]:
    """Only a correct retest or leaving the published chain resolves a quality failure."""
    failed = set(previous.quality_failures if previous else ())
    for row in rows:
        if row["verdict"] == "failed":
            failed.add(row["model"])
        elif row["verdict"] in ("passed", "slow"):
            failed.discard(row["model"])
    return [model for model in chain if model in failed]


def _quality(
    previous: Optional[Published],
    chain: Sequence[str],
    rows: Sequence[Mapping[str, Any]],
    recorded: Sequence[str],
) -> int:
    """After a test: whether wrong answers in ``chain`` turn the run red (1) or warn (0).

    Free models do not always answer alike, so one failed test of a model is a warning
    while another model of the chain passed that same test. The failure is recorded
    (``recorded``, from :func:`_quality_failures`), and the next daily run tests the
    model again (:func:`due`). The run is red in two cases:

    * a model of the chain failed this test and the last test that judged it before
      (a test that could not judge it in between counts neither way);
    * a model of the chain failed this test, and no other model of the chain passed
      it: visitors may have no model that answers right.

    A recorded failure that this test could not judge is a warning.
    """
    verdicts = {row["model"]: row["verdict"] for row in rows}
    failed = [model for model in chain if verdicts.get(model) == "failed"]
    again = [model for model in failed if previous is not None and model in previous.quality_failures]
    passed = [model for model in chain if verdicts.get(model) in ("passed", "slow")]
    # A model that failed did not pass, so any model that passed is another one.
    alone = [] if passed else failed
    if again or alone:
        return _quality_failure(again, alone)
    if failed:
        _warn(
            f"A model of the chain failed this test: {', '.join(failed)}. Another model of the "
            f"chain passed it ({', '.join(passed)}), so this is a warning: free models do not "
            "always answer alike. The failure is recorded, the next daily run tests the model "
            "again, and the run turns red if it fails again."
        )
    carried = [model for model in recorded if model not in failed]
    if carried:
        _still_recorded(
            carried,
            "this test could not judge it" + (", and another model of the chain passed" if passed else ""),
        )
    return 0


def _still_recorded(models: Sequence[str], why: str) -> None:
    """The warning for a recorded failure that no test judged again today."""
    _warn(
        f"Recorded as failing its last judged test: {', '.join(models)}. This is a warning, not "
        f"a red run: {why}. The next daily run tests it again once {RETRY_AFTER_HOURS} hours have "
        "passed since the last test. A pass clears the record, and the run turns red if the "
        "model fails again."
    )


def _quality_failure(again: Sequence[str], alone: Sequence[str]) -> int:
    """The red run for wrong answers: which case it is, which models, and what a person can do.

    ``again`` failed two judged tests in a row; ``alone`` failed while no other model of
    the chain passed. Every model in ``again`` is in ``alone`` when ``alone`` is not empty.
    """
    if alone:
        case = (
            f"a model of the chain failed the test, and no other model of the chain passed it: "
            f"{', '.join(alone)}. Visitors may have no model that answers right"
            + (f". For {', '.join(again)} it is the second judged test in a row" if again else "")
        )
    else:
        case = f"a model of the chain failed the test twice in a row: {', '.join(again)}"
    return _fail(
        f"{case}. A model stays recorded until it passes a test or leaves the chain; a test that "
        "could not judge it does not count. A test never changes the order of a chain: measure "
        "again and change DEFAULT_MODEL_CHAIN in app/config.py if needed (README, \"Model selection\")."
    )


async def _job(previous_path: Path, out_path: Path, forced: bool) -> int:
    settings = config.get_settings()
    now = datetime.now(timezone.utc)
    expected = fingerprint(settings)
    base_url = settings.openrouter_base_url
    default = model_testing.default_chain()

    repository = os.environ.get("GITHUB_REPOSITORY", "")
    if repository and f"/{repository}/" not in config.DEFAULT_PUBLISHED_URL:
        _warn(
            f"This job publishes to {repository}, but services read "
            f"{config.DEFAULT_PUBLISHED_URL}. Change DEFAULT_PUBLISHED_URL in app/config.py if "
            "this repository is the one to read."
        )

    previous, previous_text, problem = None, "", "nothing has been published yet"
    if previous_path.is_file():
        try:
            previous_text = previous_path.read_text(encoding="utf-8")
            previous = parse(previous_text, expected, now)
        except (OSError, ValueError, Unusable) as exc:  # ValueError: bytes that are not UTF-8
            problem = str(exc) or type(exc).__name__
    age = (now - previous.tested).days if previous else None
    stale = previous is None or (age is not None and age >= ALARM_AFTER_DAYS)
    no_list = "no tested chain younger than three weeks is published, so services are on their own."
    outstanding = _quality_failures(previous, previous.chain if previous else default)

    def deferred() -> int:
        # No test today: a recorded failure alone is a warning. A test is due again a
        # day after the last one (due()), and that test decides.
        if outstanding:
            _still_recorded(outstanding, "no test judged it today")
        return _fail(no_list) if stale else 0

    try:
        listed: Optional[list[str]] = model_catalogue.free_models(base_url)
    except Exception as exc:  # noqa: BLE001 - without the list nothing can be decided or tested
        listed = None
        _say(f"OpenRouter's list of free models could not be read ({type(exc).__name__}).")

    # What OpenRouter says about the built-in default: a notice, since the published
    # list is what services use. It is the alarm only when this job cannot test.
    listings = model_catalogue.check_chain(default, base_url)
    default_gone = [item.model for item in listings if item.status == "not_listed"]
    for item in listings:
        if item.status == "not_listed":
            _say(
                f"The built-in default: {item.model} is not listed by OpenRouter ({item.note}). "
                "To change the default, measure again and change DEFAULT_MODEL_CHAIN in "
                "app/config.py."
            )
        elif item.status != "listed" or item.expires:
            _say("The built-in default: " + model_catalogue.describe(item))

    is_due, why = due(previous, problem, listed, now, forced)
    if not is_due:
        _say(f"No test today: {why}.")
        return deferred()
    if not settings.openrouter_enabled:
        _warn(
            f"A test is due ({why}), but this job has no key, so nothing was tested and "
            "nothing was published. To let it test: add a repository secret named "
            "OPENROUTER_API_KEY (Settings, Secrets and variables, Actions)."
        )
        if default_gone or stale:
            return _fail(
                "there is no current confirmed published chain, or a built-in default is withdrawn; "
                "set OPENROUTER_API_KEY so this job can test and publish a working chain."
            )
        return deferred()
    if listed is None:
        return deferred()

    chain = list(previous.chain) if previous else default
    gone = [
        item.model
        for item in model_catalogue.check_chain(chain, base_url)
        if item.status == "not_listed"
    ]
    last = (previous.record if previous else None) or {}
    others = model_rules.in_turn(
        [model for model in listed if model not in chain],
        last.get("tested", ()),
        last.get("left_out", ()),
    )
    tested = (chain + others)[: model_rules.CANDIDATE_LIMIT]
    left_out = (chain + others)[model_rules.CANDIDATE_LIMIT :]
    cases = len(benchmark.live_cases())
    refused = await budget.why_no_test("schedule", len(tested) * cases)
    if refused:
        _warn(
            f"A test is due ({why}), but too few free requests are left today for it and for "
            "visitors, so nothing was tested."
        )
        return deferred()

    _say(f"Testing the free models: {why}. Models: {', '.join(tested)}.")
    record = model_testing.new_record(
        "schedule", {"code": "schedule", "models": []}, chain,
        [model for model in chain if model not in gone], gone, listed, tested, left_out, settings,
    )
    try:
        await model_testing.run_test(record, settings)
    finally:
        # The engines share one HTTP client; close it while the event loop is alive.
        if extractors.get_openrouter_client.cache_info().currsize:
            await extractors.get_openrouter_client().close()
            extractors.get_openrouter_client.cache_clear()

    for row in record["models"]:
        _say(
            f"- {row['model']}: {_words(row['verdict'])} ({_words(row['why'])}), "
            f"{row['correct']} of {row['calls']} right"
            + (f", {_words(row['placing'])}" if row["placing"] else "")
        )
    if record["outcome"] == "key_refused":
        return _fail(
            "OpenRouter refused the API key (401). Replace the repository secret "
            "OPENROUTER_API_KEY."
        )

    out_path.parent.mkdir(parents=True, exist_ok=True)
    if model_rules.seen_working(record["models"], record["chain"]):
        document = build(record, expected, datetime.now(timezone.utc), _run_address())
        document["quality_failures"] = _quality_failures(previous, document["chain"], record["models"])
        out_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8", newline="\n")
        if previous is None:
            was = "Nothing was published before."
        elif list(previous.chain) == document["chain"]:
            was = "Unchanged."
        else:
            was = f"Before: {', '.join(previous.chain)}."
        _say(
            f"Published chain: {', '.join(document['chain'])} "
            f"({record['requests']} free requests). {was}"
        )
        # Published all the same, wrong answers or not: services need the date, and a
        # test repairs a chain, it never reorders one. The owner is the one who can.
        return _quality(previous, document["chain"], record["models"], document["quality_failures"])

    _warn(
        "The test could not confirm a working chain (no model of it passed), so the published "
        "chain was not changed." + (f" It is {age} days old." if age is not None else "")
    )
    if previous is not None:
        # Remember that a test ran and what was listed, so that the same test is not
        # repeated every day; the chain and its date stay as they were.
        document = json.loads(previous_text)
        document["quality_failures"] = _quality_failures(previous, document["chain"], record["models"])
        document["job"] = {
            "checked": datetime.now(timezone.utc).strftime(STAMP),
            "found": sorted(listed),
            "outcome": "nothing",
        }
        out_path.write_text(json.dumps(document, indent=2) + "\n", encoding="utf-8", newline="\n")
        # No model of this chain passed, so a model of it that failed now is red. A
        # recorded failure this test could not judge is a warning, and the checks
        # below still decide.
        if _quality(previous, document["chain"], record["models"], document["quality_failures"]):
            return 1
    silent = [row["model"] for row in record["models"] if not row["answered"]]
    if all(model in gone and model in silent for model in chain):
        # Two sources agree about every model of the chain, so this is not the weather.
        return _fail(
            f"OpenRouter no longer offers any model of the chain ({', '.join(chain)}), and no "
            "other free model passed the test, so services have no model that works. The job "
            "tests again tomorrow. Until a model passes, a deployment only answers with "
            "working models named in its OPENROUTER_MODELS."
        )
    return _fail(no_list) if stale else 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m app.published_chain",
        description=(
            "Decide whether a full test of the free models is due, run it if so, and write "
            "the file to publish. Without a key it only says what is due."
        ),
    )
    parser.add_argument("--previous", type=Path, required=True, help="the file published last time (it may not exist)")
    parser.add_argument("--out", type=Path, required=True, help="where to write the new file; written only after a test")
    parser.add_argument("--force", action="store_true", help="test even when no test is due")
    args = parser.parse_args(argv)
    return asyncio.run(_job(args.previous, args.out, args.force))


if __name__ == "__main__":  # pragma: no cover - command-line entry
    sys.exit(main())
