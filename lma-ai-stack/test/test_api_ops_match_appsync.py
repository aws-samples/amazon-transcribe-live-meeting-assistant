# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Python ports of the AppSync resolvers render what AppSync rendered.

``fixtures/appsync_evaluated/<family>.json`` holds, for each recorded case,
what AppSync's evaluate API rendered for one resolver template on one context
(recorded before AppSync was removed from the stack; the templates and the
recorder are gone, so the fixtures are the record). These tests run the port of that
template (``lma_api.ops``, the Lambda payload profiles of ``lma_api.payloads``
and the subscription filters of ``lma_realtime``) on the same context, offline,
and compare:

* the output, as JSON, with values the template took from the clock or
  ``autoId`` (timestamps, epoch numbers, UUIDs the context does not hold)
  compared by kind rather than by value;
* or the error: the same message, and the same type where AppSync reported
  one;
* and the stash, where the template wrote one.

They also hold the coverage both ways: every recorded template has a port, and
every port of a template has at least one recorded case.

The fixtures outlive AppSync: they are the record of its behaviour that the
ports are held to after it is removed.
"""

from __future__ import annotations

import copy
import json
import re
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
LAYER = REPO / "lma-ai-stack" / "source" / "lambda_layers" / "configuration_layer"
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "appsync_evaluated"
sys.path.insert(0, str(LAYER))

from lma_api import errors, ops, payloads  # noqa: E402
from lma_api.appsync import AppSyncError, Context, EarlyReturn, util  # noqa: E402
from lma_realtime import filters, subscribe  # noqa: E402

#: The instant the ports' clock is fixed at.
FIXED_NOW = 1_798_000_000.123

_ISO = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})")
_UUID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def _families() -> dict:
    return {
        path.stem: json.loads(path.read_text(encoding="utf-8"))
        for path in sorted(FIXTURES.glob("*.json"))
    }


FAMILIES = _families()
CASES = [
    (family, case)
    for family, document in FAMILIES.items()
    for case in document["cases"]
    if case.get("port", {}).get("kind", "step") == "step"
]


def _context_values(context) -> set:
    found = set()

    def walk(value):
        if isinstance(value, dict):
            for v in value.values():
                walk(v)
        elif isinstance(value, list):
            for v in value:
                walk(v)
        elif isinstance(value, (str, int, float)) and not isinstance(value, bool):
            found.add(value)
            if isinstance(value, str):
                found.update(_ISO.findall(value))
                found.update(_UUID.findall(value))

    walk(context)
    return found


def normalize(value, known: set):
    """``value`` with clock and autoId values the context does not hold replaced by
    their kind."""
    if isinstance(value, dict):
        return {k: normalize(v, known) for k, v in value.items()}
    if isinstance(value, list):
        return [normalize(v, known) for v in value]
    if isinstance(value, bool) or value is None:
        return value
    if isinstance(value, (int, float)) and value not in known:
        if 1.5e9 <= value <= 2.6e9:
            return "<epoch-seconds>"
        if 1.5e12 <= value <= 2.6e12:
            return "<epoch-millis>"
        return value
    if isinstance(value, str) and value not in known:
        value = _ISO.sub(lambda m: m.group(0) if m.group(0) in known else "<iso8601>", value)
        value = _UUID.sub(lambda m: m.group(0) if m.group(0) in known else "<uuid>", value)
        value = re.sub(
            r"(?<!\d)(1[5-9]|2[0-5])\d{8}(?!\d)",
            lambda m: (
                m.group(0) if int(m.group(0)) in known or m.group(0) in known else "<epoch-seconds>"
            ),
            value,
        )
    return value


def _clock(case: dict) -> float:
    """The port's clock: FIXED_NOW, or for a case whose output depends on the
    instant AppSync evaluated in (``clock_from``), that instant, read back from
    the recorded output."""
    source = case.get("clock_from")
    if not source:
        return FIXED_NOW
    value = case["evaluated"]["output"]
    for key in source["path"]:
        value = value[key]
    return float(value) + source.get("offset", 0)


def run_port(case: dict, sub_values: dict):
    """(output, error, stash) of the port of the case's template."""
    port = ops.steps().get((case["template"], case["function"]))
    assert port is not None, f"no port of {case['template']} ({case['function']})"
    ctx = Context.from_dict(copy.deepcopy(case["context"]))
    ctx.env = dict(sub_values)
    util.fix_clock(_clock(case))
    try:
        output, error = port(ctx), None
    except EarlyReturn as early:
        output, error = early.value, None
    except AppSyncError as raised:
        output, error = None, {"message": raised.message, "type": raised.error_type}
    finally:
        util.fix_clock(None)
    return output, error, ctx.stash


@pytest.mark.parametrize(
    "family,case", CASES, ids=[f"{family}::{case['id']}" for family, case in CASES]
)
def test_the_port_renders_what_appsync_rendered(family: str, case: dict) -> None:
    sub_values = FAMILIES[family]["sub_values"]
    expected = case["evaluated"]
    output, error, stash = run_port(case, sub_values)
    known = _context_values(case["context"]) | _context_values(sub_values)
    if "error" in expected:
        assert error is not None, (
            f"AppSync refused ({expected['error']}); the port answered {output!r}"
        )
        assert error["message"] == expected["error"]["message"]
        if expected["error"].get("type") is not None:
            assert error["type"] == expected["error"]["type"]
        elif expected["error"]["message"] == "Unauthorized":
            assert error["type"] in (None, "Unauthorized")
        else:
            assert error["type"] is None, error
    else:
        assert error is None, f"the port refused ({error}); AppSync answered {expected['output']!r}"
        assert (
            "__raw__" not in (expected["output"] or {})
            if isinstance(expected["output"], dict)
            else True
        )
        assert normalize(output, known) == normalize(expected["output"], known)
    if expected.get("stash"):
        assert normalize(stash, known) == normalize(expected["stash"], known)


LAMBDA_CASES = [
    (family, case)
    for family, document in FAMILIES.items()
    for case in document["cases"]
    if case.get("port", {}).get("kind") in ("payload", "response_shape")
]


def _without_nulls(value):
    """APPSYNC_JS serializes an identity with every key AppSync knows, null where
    unset; a VTL template, as given. Compared without the null-valued keys."""
    if isinstance(value, dict):
        return {k: _without_nulls(v) for k, v in value.items() if v is not None}
    if isinstance(value, list):
        return [_without_nulls(v) for v in value]
    return value


#: A fault of AppSync's JavaScript runtime itself (a result shape the template
#: did not expect): the port must refuse too, in its own words.
_JS_RUNTIME_FAULT = re.compile(r"^code\.js:\d+:\d+: (Uncaught )?(TypeError|ReferenceError)")


def _check_error(expected: dict, error: dict | None, output) -> None:
    assert error is not None, f"AppSync refused ({expected['error']}); the port answered {output!r}"
    if _JS_RUNTIME_FAULT.match(expected["error"]["message"] or ""):
        return
    assert error["message"] == expected["error"]["message"]
    assert error["type"] == expected["error"].get("type")


def _first_json_value(output):
    """A rendered response that is not one JSON document (updateMCPServer renders
    its result twice) is read as AppSync's JSON reader reads it: the first value."""
    if isinstance(output, dict) and set(output) == {"__raw__"}:
        value, _ = json.JSONDecoder().raw_decode(output["__raw__"].lstrip())
        return value
    return output


@pytest.mark.parametrize(
    "family,case", LAMBDA_CASES, ids=[f"{family}::{case['id']}" for family, case in LAMBDA_CASES]
)
def test_the_lambda_payloads_and_response_shapes_are_appsyncs(family: str, case: dict) -> None:
    port = case["port"]
    context = copy.deepcopy(case["context"])
    expected = case["evaluated"]
    if port["kind"] == "payload":
        assert "error" not in expected, expected
        rendered = expected["output"]
        assert rendered["operation"] == "Invoke"
        built = payloads.build(
            port["profile"],
            field=port["field"],
            parent_type=port["type"],
            arguments=context["arguments"],
            identity=context["identity"],
            headers=(context.get("request") or {}).get("headers"),
            source=context.get("source"),
        )
        assert _without_nulls(built) == _without_nulls(rendered["payload"])
        return
    try:
        output, error = (
            payloads.shape(port["shape"], context.get("result"), context.get("error")),
            None,
        )
    except AppSyncError as raised:
        output, error = None, {"message": raised.message, "type": raised.error_type}
    if "error" in expected:
        _check_error(expected, error, output)
    else:
        assert error is None, (
            f"the shaper refused ({error}); AppSync answered {expected['output']!r}"
        )
        assert output == _first_json_value(expected["output"])


REALTIME_CASES = [
    (family, case)
    for family, document in FAMILIES.items()
    for case in document["cases"]
    if case.get("port", {}).get("kind") in ("subscription_filter", "subscription_admission")
]


def _logged_filter(evaluated: dict):
    marker = "subscription filter: "
    for line in evaluated.get("logs") or []:
        if marker in line:
            logged = json.loads(line[line.index('"', line.index(": ")) :])
            return json.loads(logged[len(marker) :])
    return None


@pytest.mark.parametrize(
    "family,case",
    REALTIME_CASES,
    ids=[f"{family}::{case['id']}" for family, case in REALTIME_CASES],
)
def test_the_subscription_checks_are_appsyncs(family: str, case: dict) -> None:
    context = copy.deepcopy(case["context"])
    expected = case["evaluated"]
    if case["port"]["kind"] == "subscription_filter":
        assert "error" not in expected, expected
        assert filters.appsync_filter(context["identity"]) == _logged_filter(expected)
        return
    identity = context["identity"]
    groups = identity.get("groups") or []
    role = "Admin" if "Admin" in groups else "Participant" if "Participant" in groups else "User"
    try:
        subscribe.check(
            case["port"]["field"],
            identity,
            role,
            context["arguments"],
            lambda call_id: context.get("result"),
        )
        admitted = True
    except errors.ApiError:
        admitted = False
    # The role floor refuses an Admin or a User before the meeting is read; the
    # resolver refused them on the meeting: both refuse.
    assert admitted is ("error" not in expected), expected


def test_every_lambda_field_has_its_payload_recorded() -> None:
    routes = json.loads((LAYER / "lma_api" / "specs" / "api_routes.json").read_text())["fields"]
    lambda_fields = {
        name
        for name, route in routes.items()
        if route["route"] == "lambda" and route["payload"] != "direct"
    }
    recorded = {
        case["port"]["field"] for _, case in LAMBDA_CASES if case["port"]["kind"] == "payload"
    }
    assert lambda_fields <= recorded, sorted(lambda_fields - recorded)
    for _, case in LAMBDA_CASES:
        if case["port"]["kind"] == "payload":
            assert routes[case["port"]["field"]]["payload"] == case["port"]["profile"]


def test_every_recorded_template_has_a_port_and_every_port_a_case() -> None:
    recorded = {(case["template"], case["function"]) for _, case in CASES}
    ported = set(ops.steps())
    assert recorded <= ported, f"recorded but not ported: {sorted(recorded - ported)}"
    assert ported <= recorded, f"ported but never recorded: {sorted(ported - recorded)}"


def test_the_fixed_clock_is_what_the_normalizer_reads_as_a_clock_value() -> None:
    assert normalize(int(FIXED_NOW), set()) == "<epoch-seconds>"
    assert normalize(util.epoch_millis_to_iso(int(FIXED_NOW * 1000)), set()) == "<iso8601>"
    assert normalize("c1", {"c1"}) == "c1"


DYNAMODB_OPERATIONS = (
    "GetItem",
    "PutItem",
    "UpdateItem",
    "DeleteItem",
    "Query",
    "Scan",
    "TransactWriteItems",
    "BatchGetItem",
)


def test_every_recorded_dynamodb_request_is_a_valid_dynamodb_call() -> None:
    """Each DynamoDB request AppSync rendered, run through lma_api.dynamodb,
    becomes a call DynamoDB's API model accepts (checked by botocore's
    parameter validator; nothing is sent)."""
    import boto3
    from botocore.validate import ParamValidator
    from lma_api.dynamodb import DataSourceError, execute

    model = boto3.client("dynamodb", region_name="us-east-1").meta.service_model
    validator = ParamValidator()
    problems: list = []

    class Validating:
        def __getattr__(self, name):
            operation = model.operation_model("".join(p.capitalize() for p in name.split("_")))

            def call(**params):
                report = validator.validate(params, operation.input_shape)
                if report.has_errors():
                    problems.append((name, report.generate_report()))
                return {}

            return call

    checked = 0
    for _, case in CASES:
        output = case["evaluated"].get("output")
        if case["function"] != "request" or not isinstance(output, dict):
            continue
        if output.get("operation") not in DYNAMODB_OPERATIONS:
            continue
        if output.get("nextToken"):
            # A cursor of the case's own making, not one this API issued.
            output = {**output, "nextToken": None}
        try:
            execute(output, "Table", Validating())
        except DataSourceError as error:
            problems.append((case["id"], str(error)))
        checked += 1
    assert checked >= 400, checked
    assert not problems, problems[:5]
