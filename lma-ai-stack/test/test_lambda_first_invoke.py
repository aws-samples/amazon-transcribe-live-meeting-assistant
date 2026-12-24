# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every container image function's timeout covers its first invocation on a new image.

The first invocation of a container image function after its image is new (a
stack create, or an update to a release whose image differs) is slower than any
later cold start: Lambda reads the image's files from its storage rather than
from a cache. If that makes the initialization run past Lambda's 10-second
init limit, Lambda runs the initialization again inside the invocation, where it
counts against the function's timeout. So a function whose timeout is short
compared with its first invocation could time out on the first call after a
release.

`fixtures/lambda_first_invoke.json` holds the first invocations measured on a
deployed stack, each one on an image no function had run before (see the file's
`method`). This test holds every image function the templates declare to a
timeout of at least its slowest measured first invocation, as the caller saw it
(the client's wall time, which includes the initialization and any second run
of it), plus a margin: as much again, and at least `margin_floor_seconds`. The
first invocations of one function varied by up to twice between measurements,
so the margin covers one twice as slow as the slowest seen. A new image function
needs a measurement before it can pass; record one with the method the fixture
describes.

The wall time is the conservative reading: an initialization that finishes
within Lambda's limit does not count against the timeout at all. Where a caller
waits less than the function's timeout, that wait is the deadline that matters,
and is checked here too.
"""

from __future__ import annotations

import json
import re
from datetime import date, datetime, timezone
from pathlib import Path

import pytest
from ai_stack_templates import all_template_paths, load

FIXTURE = Path(__file__).resolve().parent / "fixtures" / "lambda_first_invoke.json"
REPO = Path(__file__).resolve().parents[2]
#: The transcriber's wait for the voice enrollment seeds, which buffers a
#: meeting's first audio meanwhile (and gives up on names, not the transcript).
VOICE_ENROLLMENT_CLIENT = (
    REPO / "lma-websocket-transcriber-stack/source/app/src/calleventdata/voice-enrollment.ts"
)
MEASURED = json.loads(FIXTURE.read_text(encoding="utf-8"))
#: Lambda's limit on a function's initialization outside an invocation.
INIT_LIMIT_MS = 10_000


def _image_functions() -> dict:
    found = {}
    for path in all_template_paths():
        template = load(path)
        defaults = ((template.get("Globals") or {}).get("Function")) or {}
        for name, resource in (template.get("Resources") or {}).items():
            if resource.get("Type") not in ("AWS::Serverless::Function", "AWS::Lambda::Function"):
                continue
            properties = resource.get("Properties") or {}
            if properties.get("PackageType") != "Image":
                continue
            timeout = properties.get("Timeout", defaults.get("Timeout", 3))
            assert isinstance(timeout, int), f"{path.name} {name}: Timeout must be a number"
            found[f"{path.name}:{name}"] = timeout
    return found


FUNCTIONS = _image_functions()


def test_the_fixture_is_dated_and_says_how_it_was_measured() -> None:
    assert date.fromisoformat(MEASURED["measured"]) <= datetime.now(timezone.utc).date()
    assert MEASURED["method"] and MEASURED["stack"]
    for name, record in MEASURED["functions"].items():
        slowest = max(s["wall_ms"] for s in record["samples"])
        assert record["slowest_wall_ms"] == slowest, name
    assert MEASURED["margin_floor_seconds"] >= 0


def test_every_image_function_has_a_measured_first_invocation() -> None:
    missing = sorted(set(FUNCTIONS) - set(MEASURED["functions"]))
    assert not missing, f"no first invocation measured for {missing}; see {FIXTURE.name}"
    stale = sorted(set(MEASURED["functions"]) - set(FUNCTIONS))
    assert not stale, f"{FIXTURE.name} names functions that are not image functions: {stale}"


@pytest.mark.parametrize("function", sorted(FUNCTIONS))
def test_the_timeout_covers_the_slowest_first_invocation(function: str) -> None:
    record = MEASURED["functions"].get(function)
    if record is None:
        pytest.skip("no measurement (reported by the test above)")
    samples = record["samples"]
    assert samples, f"{function}: no samples"
    assert not any(s.get("timed_out") for s in samples), f"{function} timed out on a first invocation"
    slowest_s = max(s["wall_ms"] for s in samples) / 1000
    needed_s = slowest_s + max(slowest_s, MEASURED["margin_floor_seconds"])
    timeout = FUNCTIONS[function]
    assert timeout >= needed_s, (
        f"{function}: timeout {timeout} s is below {needed_s:.1f} s (slowest measured "
        f"first invocation {slowest_s:.1f} s, plus as much again or "
        f"{MEASURED['margin_floor_seconds']} s)"
    )


def test_the_transcriber_waits_longer_than_the_seeds_first_invocation() -> None:
    """The voice enrollment seeds function's real deadline is the transcriber's wait,
    which is shorter than the function's timeout: past it a meeting starts without
    names. Its slowest measured first invocation must fit in that wait."""
    text = VOICE_ENROLLMENT_CLIENT.read_text(encoding="utf-8")
    match = re.search(r"VOICE_ENROLLMENT_SEEDS_TIMEOUT_MS'\] \|\| '(\d+)'", text)
    assert match, "the transcriber's default wait for the seeds is not where this test reads it"
    wait_ms = int(match.group(1))
    record = MEASURED["functions"]["lma-ai-stack.yaml:VoiceEnrollmentSeedsFunction"]
    slowest_ms = max(s["wall_ms"] for s in record["samples"])
    assert wait_ms > slowest_ms, (wait_ms, slowest_ms)


def test_the_measured_timeouts_are_the_templates() -> None:
    """A changed timeout is still covered by the measurement it was checked against."""
    changed = {
        name: (record["timeout_s"], FUNCTIONS[name])
        for name, record in MEASURED["functions"].items()
        if name in FUNCTIONS and record["timeout_s"] != FUNCTIONS[name]
    }
    for name, (measured_with, now) in changed.items():
        assert now >= measured_with, f"{name}: timeout lowered from {measured_with} s to {now} s"


def test_an_initialization_past_the_init_limit_is_one_the_fixture_records() -> None:
    """Which functions have been seen to run their initialization twice. A first
    invocation that ran past the limit is kept in the fixture as measured, so the
    timeout check above includes the second initialization."""
    over = sorted(
        name
        for name, record in MEASURED["functions"].items()
        for s in record["samples"]
        if s.get("init_timed_out") or (s.get("init_ms") or 0) >= INIT_LIMIT_MS
    )
    assert set(over) <= set(MEASURED.get("init_past_limit_seen", [])), over
