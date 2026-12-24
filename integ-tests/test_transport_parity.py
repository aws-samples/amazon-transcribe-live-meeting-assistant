# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The LMA REST API answers every caller as AppSync does, on a deployed stack.

The REST API (``ApiBaseUrl``) serves the same fields as AppSync, which is still
deployed (unused) until it is removed, with the same roles and resolvers. While both exist, each call here is
made over both and the answers compared:

* every Query and Mutation, as each role the role matrix refuses it, with
  placeholder arguments: both refuse, in the same words, with the same
  ``errorType``;
* every Query as each role the matrix admits (as test_role_access.py calls
  them): both admit it, and a resolver's error has the same ``errorType`` and
  message on both (which settles how a Lambda resolver's error type reaches the
  client);
* the meeting reads (every Query whose only required argument is the meeting's
  ID) on a meeting owned by one User and shared with a second User and a
  Participant, as an Admin, the owner, the second User, a User it is not shared
  with, the Participant, a Participant it is not shared with, and an IAM
  backend role: the same outcome and, when answered, the same value for every
  field AppSync selects (the REST value reduced to the same selection);
* the meeting list of the date range holding the meeting (served by a Lambda
  that receives AppSync's whole context);
* no token, a token of another app client of the pool, and a token whose
  payload was changed after signing: both refuse;
* an argument that is not a valid AWSDateTime, and an AWSJSON argument that is
  not JSON: both refuse;
* the CORS preflight answers the web UI's origin and no other.

A throwaway Admin, three Users and two Participants are created for the run and
deleted afterwards, with the meeting. Mutations are called only as roles they
refuse, except the meeting's sharing, which sets up the fixture.
"""

from __future__ import annotations

import json
import re
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path

import jwt_tampering
import lma_api_http as api
import pytest
import role_access_probe as rbac
import security_access_probe as sec

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

ACCOUNTS = (
    ("admin", "Admin"),
    ("owner", "User"),
    ("shared", "User"),
    ("stranger", "User"),
    ("participant", "Participant"),
    ("outsider", "Participant"),
)
ARN = re.compile(r"\barn:aws[a-zA-Z-]*:[a-z0-9-]*:[a-z0-9-]*:\d{12}:[^\s\"',)]+")
PRESIGNED = re.compile(r"\?[^\s\"]*X-Amz-[^\s\"]*")


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    return rbac.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def transports(deployment) -> api.Transports:
    base = deployment.outputs.get("ApiBaseUrl")
    if not base:
        pytest.fail("the stack has no ApiBaseUrl output: it predates the REST API")
    return api.Transports(deployment.appsync_url, base.rstrip("/"), deployment.session)


@pytest.fixture(scope="module")
def schema():
    return rbac.load_schema()


@pytest.fixture(scope="module")
def users(deployment):
    stamp = datetime.now(UTC).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, f"parity-{stamp}", ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def meeting(deployment, users):
    """A meeting owned by ``owner``, shared with ``shared`` and ``participant``."""
    made = sec.Meeting(deployment, users["owner"])
    try:
        made.create()
        made.seed()
        status, body = sec.as_user(
            deployment,
            users["owner"],
            sec.SHARE,
            {
                "calls": made.calls_input(),
                "to": f"{users['shared'].username}, {users['participant'].username}",
            },
        )
        assert status == 200 and not body.get("errors"), sec.error_text(body)
        assert sec.wait_until(
            lambda: users["participant"].username in made.shared_with(),
            sec.SHARE_WAIT_SECONDS,
        ), "the meeting was not shared"
        yield made
    finally:
        made.cleanup()


# ── comparing ───────────────────────────────────────────────────────────────


def _text(message: str | None) -> str:
    return ARN.sub("<arn>", message or "")


#: Fields a resolver computes afresh on every call (the time of the
#: computation), which two calls a second apart answer differently.
VOLATILE_FIELDS = {"ComputedAt"}

#: Fields only the REST API serves (route ``native`` in api_routes.json), which
#: AppSync answers null by design: there is nothing to compare.
REST_ONLY_FIELDS = {
    name
    for name, route in json.loads(
        (
            Path(__file__).resolve().parents[1]
            / "lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json"
        ).read_text()
    )["fields"].items()
    if route.get("route") == "native"
}


def _comparable(value):
    """A value with presigned URL signatures, AWSJSON serialization and the
    fields of ``VOLATILE_FIELDS`` set aside."""
    value = api.normalized(value)
    if isinstance(value, dict):
        return {k: _comparable(v) for k, v in value.items() if k not in VOLATILE_FIELDS}
    if isinstance(value, list):
        return [_comparable(v) for v in value]
    if isinstance(value, str):
        return PRESIGNED.sub("?<signed>", value)
    return value


def _first_difference(left, right, path: str = "") -> str:
    """Where two values first differ, and how (AppSync's first)."""
    if isinstance(left, dict) and isinstance(right, dict):
        for key in sorted(set(left) | set(right)):
            if left.get(key, "<absent>") != right.get(key, "<absent>"):
                return _first_difference(
                    left.get(key, "<absent>"),
                    right.get(key, "<absent>"),
                    f"{path}.{key}",
                )
    if isinstance(left, list) and isinstance(right, list) and len(left) == len(right):
        for index, (a, b) in enumerate(zip(left, right, strict=True)):
            if a != b:
                return _first_difference(a, b, f"{path}[{index}]")
    return f"{path or '<root>'}: AppSync {left!r:.200}, REST {right!r:.200}"


def _differences(
    appsync: api.Outcome, rest: api.Outcome, compare_values: bool
) -> list[str]:
    found = []
    if appsync.refused != rest.refused:
        found.append(f"refused: AppSync {appsync.refused}, REST {rest.refused}")
    if (appsync.error_type or None) != (rest.error_type or None):
        found.append(
            f"errorType: AppSync {appsync.error_type!r}, REST {rest.error_type!r}"
        )
    elif _text(appsync.message) != _text(rest.message):
        found.append(f"message: AppSync {appsync.message!r}, REST {rest.message!r}")
    if (
        compare_values
        and not appsync.error_type
        and not rest.error_type
        and _comparable(appsync.value) != _comparable(rest.value)
    ):
        found.append(
            "value: "
            + _first_difference(_comparable(appsync.value), _comparable(rest.value))
        )
    return found


def _type_of(operation: str) -> tuple[str, str]:
    type_name, field = operation.split(".", 1)
    return type_name, field


def _both(transports, schema, operation, variables, token, selection=None):
    """(AppSync outcome, REST outcome) of one field called with a user pool token."""
    type_name, field = _type_of(operation)
    document = _document(schema, operation, variables, selection)
    status, body = transports.appsync(document, variables, token)
    left = api.appsync_outcome(status, body, field, type_name)
    status, body, _ = transports.rest(field, variables, token)
    right = api.rest_outcome(status, body, field, type_name)
    if selection is not None and right.value is not None:
        right.value = api.select(right.value, selection)
    return left, right


def _both_iam(transports, schema, operation, variables, selection=None):
    type_name, field = _type_of(operation)
    document = _document(schema, operation, variables, selection)
    status, body = transports.appsync_iam(document, variables)
    left = api.appsync_outcome(status, body, field, type_name)
    status, body = transports.rest_iam(field, variables)
    right = api.rest_outcome(status, body, field, type_name)
    if selection is not None and right.value is not None:
        right.value = api.select(right.value, selection)
    return left, right


def _document(schema, operation: str, variables: dict, selection: dict | None) -> str:
    """A document calling the field with ``variables`` (named as its arguments)."""
    type_name, field_name = _type_of(operation)
    target = schema.get_type(type_name).fields[field_name]
    definitions = ", ".join(f"${name}: {target.args[name].type}" for name in variables)
    arguments = ", ".join(f"{name}: ${name}" for name in variables)
    from graphql import get_named_type, is_composite_type  # pylint: disable=import-outside-toplevel

    named = get_named_type(target.type)
    if selection is not None:
        body = f" {{ {api.selection_text(selection)} }}"
    elif is_composite_type(named):
        body = " { __typename }"
    else:
        body = ""
    return (
        f"{type_name.lower()} Parity{f'({definitions})' if definitions else ''} "
        f"{{ {field_name}{f'({arguments})' if arguments else ''}{body} }}"
    )


def _fail(title: str, wrong: list[str]) -> None:
    if wrong:
        shown = "\n".join(wrong[:60])
        more = f"\n... and {len(wrong) - 60} more" if len(wrong) > 60 else ""
        pytest.fail(f"{title} ({len(wrong)}):\n{shown}{more}", pytrace=False)


# ── the role matrix ─────────────────────────────────────────────────────────


def _role_user(users, role: str):
    return {
        "Admin": users["admin"],
        "User": users["owner"],
        "Participant": users["participant"],
    }[role]


def test_every_refusal_of_the_role_matrix_is_the_same_on_both(
    transports, schema, users
) -> None:
    matrix, wrong = rbac.load_matrix(), []
    for operation, role, expect_refused in rbac.plan_calls(matrix, schema).calls:
        if not expect_refused:
            continue
        _, variables = rbac.build_operation(schema, operation)
        appsync, rest = _both(
            transports,
            schema,
            operation,
            variables,
            _role_user(users, role).tokens["id"],
        )
        if not appsync.refused:
            wrong.append(
                f"{operation} as {role}: AppSync did not refuse ({appsync.summary()})"
            )
        wrong += [
            f"{operation} as {role}: {d}" for d in _differences(appsync, rest, False)
        ]
    _fail("refusals that differ between AppSync and the REST API", wrong)


def test_every_admitted_query_is_answered_alike_on_both(
    transports, schema, users
) -> None:
    """Placeholder arguments name nothing, so most answers are a resolver's
    error or an empty value: their type and wording must agree."""
    matrix, wrong = rbac.load_matrix(), []
    for operation, role, expect_refused in rbac.plan_calls(matrix, schema).calls:
        if expect_refused or operation.split(".", 1)[1] in REST_ONLY_FIELDS:
            continue
        _, variables = rbac.build_operation(schema, operation)
        appsync, rest = _both(
            transports,
            schema,
            operation,
            variables,
            _role_user(users, role).tokens["id"],
        )
        wrong += [
            f"{operation} as {role}: {d}" for d in _differences(appsync, rest, False)
        ]
    _fail("admitted queries answered differently", wrong)


# ── one meeting, seen by each relationship ──────────────────────────────────


def _meeting_reads(schema, matrix) -> list[tuple[str, str]]:
    """(Query field, the name of its meeting ID argument) for every Query whose
    only required argument is the meeting's ID; the model-calling ones aside."""
    from graphql import GraphQLNonNull  # pylint: disable=import-outside-toplevel

    skipped = set(matrix["probe"]["skipAllowed"])
    found = []
    for name, field in schema.query_type.fields.items():
        required = [
            a for a, arg in field.args.items() if isinstance(arg.type, GraphQLNonNull)
        ]
        if (
            len(required) == 1
            and required[0].lower() == "callid"
            and f"Query.{name}" not in skipped
        ):
            found.append((name, required[0]))
    return sorted(found)


def _selection(schema, field_name: str) -> dict | None:
    from graphql import get_named_type, is_object_type  # pylint: disable=import-outside-toplevel

    named = get_named_type(schema.query_type.fields[field_name].type)
    return api.full_selection(schema, named.name) if is_object_type(named) else None


RELATIONSHIPS = ("admin", "owner", "shared", "stranger", "participant", "outsider")


def test_the_meeting_reads_are_the_same_for_every_relationship(
    transports, schema, users, meeting
) -> None:
    reads = _meeting_reads(schema, rbac.load_matrix())
    assert {"getCall", "getTranscriptSegments", "getParticipantMeeting"} <= {
        r for r, _ in reads
    }
    wrong, answered = [], 0
    for field_name, argument in reads:
        selection = _selection(schema, field_name)
        variables = {argument: meeting.call_id}
        for label in RELATIONSHIPS:
            for attempt in (1, 2):
                appsync, rest = _both(
                    transports,
                    schema,
                    f"Query.{field_name}",
                    variables,
                    users[label].tokens["id"],
                    selection,
                )
                found = _differences(appsync, rest, True)
                # A value can change between the two calls (the meeting pipeline
                # writes to the meeting); a difference that persists is real.
                if not found or attempt == 2:
                    break
                time.sleep(2)
            answered += appsync.value is not None
            wrong += [f"{field_name} as {label}: {d}" for d in found]
    assert answered, "no meeting read answered a value on either transport"
    _fail("meeting reads that differ", wrong)


def test_the_meeting_reads_are_the_same_for_a_backend_role(
    transports, schema, meeting
) -> None:
    matrix = rbac.load_matrix()
    iam = set(matrix["alsoIam"]["appsync"]) | set(matrix["backendOnly"]["appsync"])
    wrong = []
    for field_name, argument in _meeting_reads(schema, matrix):
        selection = _selection(schema, field_name)
        appsync, rest = _both_iam(
            transports,
            schema,
            f"Query.{field_name}",
            {argument: meeting.call_id},
            selection,
        )
        if f"Query.{field_name}" not in iam and not appsync.refused:
            wrong.append(
                f"{field_name}: AppSync admitted an IAM caller the matrix does not list"
            )
        wrong += [
            f"{field_name} as IAM: {d}" for d in _differences(appsync, rest, True)
        ]
    _fail("meeting reads that differ for a backend role", wrong)


def test_the_meeting_list_is_the_same_for_its_owner_and_an_admin(
    transports, schema, users, meeting
) -> None:
    """listCallsDateRange's Lambda receives AppSync's whole context (no template)."""
    created = datetime.fromisoformat(meeting.created_at)
    variables = {
        "startDateTime": (created - timedelta(minutes=5)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        ),
        "endDateTime": (created + timedelta(minutes=5)).strftime(
            "%Y-%m-%dT%H:%M:%S.000Z"
        ),
    }
    selection = _selection(schema, "listCallsDateRange")
    wrong = []
    for label in ("owner", "admin", "stranger"):
        appsync, rest = _both(
            transports,
            schema,
            "Query.listCallsDateRange",
            variables,
            users[label].tokens["id"],
            selection,
        )
        wrong += [
            f"listCallsDateRange as {label}: {d}"
            for d in _differences(appsync, rest, True)
        ]
        ids = [c.get("CallId") for c in ((rest.value or {}).get("Calls") or [])]
        assert (meeting.call_id in ids) == (label != "stranger"), (label, ids)
    _fail("meeting lists that differ", wrong)


# ── who may call at all ─────────────────────────────────────────────────────


def _get_call(transports, schema, meeting, token):
    return _both(
        transports, schema, "Query.getCall", {"CallId": meeting.call_id}, token
    )


def test_a_call_without_a_token_is_refused_by_both(transports, schema, meeting) -> None:
    appsync, rest = _get_call(transports, schema, meeting, None)
    assert appsync.refused and rest.refused, (appsync.summary(), rest.summary())
    assert rest.status == 401 and rest.error_type == "UnauthorizedException", (
        rest.summary()
    )


def test_a_token_of_another_app_client_is_refused_by_both(
    deployment, transports, schema, users, meeting
) -> None:
    with sec.TemporaryAppClient(deployment) as other:
        token = other.sign_in(users["owner"])["id"]
        assert rbac.claims(token)["aud"] == other.client_id
        appsync, rest = _get_call(transports, schema, meeting, token)
    assert appsync.refused and rest.refused, (appsync.summary(), rest.summary())
    assert rest.status == 401, rest.summary()


@pytest.mark.parametrize(
    "tamper",
    [
        lambda token: jwt_tampering.with_claims(
            token, **{"cognito:groups": ["Admin"], "lma_role": "Admin"}
        ),
        jwt_tampering.with_altered_signature,
        jwt_tampering.unsigned,
    ],
    ids=["claims-changed", "signature-changed", "unsigned"],
)
def test_an_altered_token_is_refused_by_both(
    transports, schema, users, meeting, tamper
) -> None:
    token = tamper(users["stranger"].tokens["id"])
    appsync, rest = _get_call(transports, schema, meeting, token)
    assert appsync.refused and rest.refused, (appsync.summary(), rest.summary())


def test_an_access_token_is_refused_by_the_rest_api(
    transports, schema, users, meeting
) -> None:
    """The web UI sends its ID token; an access token names no client in aud."""
    _, rest = _get_call(transports, schema, meeting, users["owner"].tokens["access"])
    assert rest.refused and rest.status == 401, rest.summary()


# ── argument formats ────────────────────────────────────────────────────────


def _refused_as_invalid(appsync: api.Outcome, rest: api.Outcome) -> None:
    """AppSync refuses an invalid variable before the resolver, with a message
    and no errorType; the REST API with a 400 ValidationError."""
    assert appsync.message and appsync.value is None, appsync.summary()
    assert rest.status == 400 and rest.error_type == "ValidationError", rest.summary()


def test_an_invalid_date_time_argument_is_refused_by_both(
    transports, schema, users
) -> None:
    variables = {
        "startDateTime": "yesterday",
        "endDateTime": "2000-01-01T00:00:00.000Z",
    }
    _refused_as_invalid(
        *_both(
            transports,
            schema,
            "Query.listCallsDateRange",
            variables,
            users["owner"].tokens["id"],
        )
    )


def test_an_awsjson_argument_that_is_not_json_is_refused_by_both(
    transports, schema, users
) -> None:
    variables = {"library": "{not json"}
    _refused_as_invalid(
        *_both(
            transports,
            schema,
            "Mutation.importSkillLibrary",
            variables,
            users["admin"].tokens["id"],
        )
    )


# ── the browser ─────────────────────────────────────────────────────────────


def test_the_preflight_names_the_web_uis_origin_only(deployment, transports) -> None:
    web = deployment.outputs["ApplicationCloudfrontEndpoint"].rstrip("/")
    for origin in (web, "https://elsewhere.example"):
        status, headers = transports.preflight("getCall", origin)
        assert status == 200 and headers.get("access-control-allow-origin") == web, (
            headers
        )
        assert (
            "authorization" in headers.get("access-control-allow-headers", "").lower()
        )


def test_an_answer_carries_the_security_headers_and_no_wildcard_origin(
    transports, users, meeting
) -> None:
    status, _, headers = transports.rest(
        "getCall",
        {"CallId": meeting.call_id},
        users["owner"].tokens["id"],
        {"Origin": "https://elsewhere.example"},
    )
    lowered = {k.lower(): v for k, v in headers.items()}
    assert status == 200
    assert lowered.get("cache-control") == "no-store"
    assert lowered.get("x-content-type-options") == "nosniff"
    assert "max-age" in lowered.get("strict-transport-security", "")
    assert "access-control-allow-origin" not in lowered, lowered
