# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The REST dispatcher's specs agree with schema.graphql and the role matrix.

``scripts/api/generate_api_specs.py`` writes four JSON files into
``lma_api/specs/`` (configuration layer) from
``lma-ai-stack/source/api/schema.graphql`` and ``role-matrix.json``, and holds
the fifth, the hand-maintained ``api_routes.json``, to the schema. The
dispatcher and the realtime publisher read only those files, so these tests
hold them to their sources:

* the committed specs are what the generator produces now, and the routes
  pass its check (and a broken route table fails it);
* the group floor admits exactly the roles the role matrix lists for each
  field, and IAM callers exactly where the matrix says SigV4 is accepted;
* every Query and Mutation field has a route and every Subscription field a
  plan, and nothing is routed that the manifest does not list.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import role_matrix

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts" / "api"
sys.path.insert(0, str(SCRIPTS))

import generate_api_specs  # noqa: E402

sys.path.insert(0, str(REPO / "lma-ai-stack" / "source" / "lambda_layers" / "configuration_layer"))
from lma_api import payloads as lma_payloads  # noqa: E402

SPECS = generate_api_specs.SPECS_DIR
MATRIX = role_matrix.load()


def _spec(name: str) -> dict:
    return json.loads((SPECS / name).read_text(encoding="utf-8"))


MANIFEST = _spec("api_rbac_manifest.json")
ROUTES = _spec("api_routes.json")
VALIDATION = _spec("api_validation_spec.json")
TYPES = _spec("api_type_spec.json")
SUBSCRIPTIONS = _spec("subscription_map.json")


# ── drift ───────────────────────────────────────────────────────────────────


def test_the_committed_specs_are_what_the_generator_writes() -> None:
    built = generate_api_specs.build_all()
    for name, spec in built.items():
        committed = (SPECS / name).read_text(encoding="utf-8")
        assert committed == generate_api_specs.dump(spec), (
            f"{name} is out of date; run python3 scripts/api/generate_api_specs.py"
        )


def test_the_check_mode_reports_no_drift(capsys) -> None:
    assert generate_api_specs.main(["--check"]) == 0, capsys.readouterr().err


# ── the route table's check ─────────────────────────────────────────────────


def _broken(mutate) -> dict:
    routes = json.loads(json.dumps(ROUTES))
    mutate(routes)
    return routes


@pytest.mark.parametrize(
    "mutate",
    [
        pytest.param(lambda r: r["fields"].pop("getCall"), id="field-without-route"),
        pytest.param(
            lambda r: r["fields"].__setitem__("notInTheSchema", dict(r["fields"]["getCall"])),
            id="route-without-field",
        ),
        pytest.param(
            lambda r: r["fields"]["getCall"].__setitem__("type", "Mutation"), id="wrong-type"
        ),
        pytest.param(
            lambda r: r["fields"]["listUsers"].__setitem__("function", "NoSuchFunction"),
            id="unknown-function",
        ),
        pytest.param(
            lambda r: r["fields"]["getCall"].__setitem__("route", "native"), id="not-native"
        ),
        pytest.param(lambda r: r["fields"]["getCall"].__setitem__("route", "x"), id="bad-kind"),
    ],
)
def test_a_route_table_that_does_not_match_the_schema_is_refused(mutate) -> None:
    _, schema = generate_api_specs.load_schema()
    generate_api_specs.check_routes(schema, ROUTES)
    with pytest.raises(generate_api_specs.SpecError):
        generate_api_specs.check_routes(schema, _broken(mutate))


# ── the group floor and the role matrix ─────────────────────────────────────


def _matrix_operations() -> dict[str, dict]:
    roles = role_matrix.api_roles(MATRIX)
    iam = set(MATRIX["alsoIam"]["api"]) | set(MATRIX["backendOnly"]["api"])
    return {
        operation.split(".", 1)[1]: {
            "type": operation.split(".", 1)[0],
            "cognito": sorted(admitted),
            "iam": operation in iam,
        }
        for operation, admitted in roles.items()
    }


def test_the_manifest_lists_every_root_field_of_the_schema() -> None:
    document, schema = generate_api_specs.load_schema()
    declared = {
        name
        for type_name in ("Query", "Mutation", "Subscription")
        for name in schema.get_type(type_name).fields
    }
    assert set(MANIFEST["fields"]) == declared
    assert MANIFEST["version"] == 1


def test_the_manifest_admits_exactly_the_roles_the_matrix_lists() -> None:
    expected = _matrix_operations()
    assert set(MANIFEST["fields"]) == set(expected)
    for field, entry in MANIFEST["fields"].items():
        assert entry == expected[field], field


def test_iam_callers_are_admitted_exactly_where_the_matrix_accepts_sigv4() -> None:
    iam = {name for name, entry in MANIFEST["fields"].items() if entry["iam"]}
    listed = {
        operation.split(".", 1)[1]
        for operation in MATRIX["alsoIam"]["api"] + MATRIX["backendOnly"]["api"]
    }
    assert iam == listed


def test_a_backend_only_field_admits_no_signed_in_role() -> None:
    for operation in MATRIX["backendOnly"]["api"]:
        assert MANIFEST["fields"][operation.split(".", 1)[1]]["cognito"] == []


@pytest.mark.parametrize("field", ["recordMeetingConsentNotice", "addMeetingConsentEvidence"])
def test_consent_fields_the_resolver_serves_to_backend_roles_only_admit_no_signed_in_role(
    field: str,
) -> None:
    """The consent resolver answers these only to a backend role, and the API admits no one else."""
    assert MANIFEST["fields"][field] == {"type": "Mutation", "cognito": [], "iam": True}
    assert f"Mutation.{field}" in MATRIX["backendOnly"]["api"]
    assert not any(f"Mutation.{field}" in c["api"] for c in MATRIX["capabilities"])


def test_a_field_level_directive_replaces_the_types() -> None:
    """The root types carry @aws_iam; a field naming only user pool roles is
    not reachable with SigV4, as in AppSync."""
    document, _ = generate_api_specs.load_schema(
        """
        type Query @aws_iam {
          a: String @aws_cognito_user_pools(cognito_groups: ["Admin"])
          b: String @aws_cognito_user_pools(cognito_groups: ["Admin"]) @aws_iam
          c: String
        }
        type Mutation @aws_iam { m: String }
        type Subscription @aws_iam { s: String }
        """
    )
    fields = generate_api_specs.build_rbac_manifest(document, MATRIX)["fields"]
    assert fields["a"] == {"type": "Query", "cognito": ["Admin"], "iam": False}
    assert fields["b"] == {"type": "Query", "cognito": ["Admin"], "iam": True}
    assert fields["c"] == {"type": "Query", "cognito": [], "iam": True}


def test_a_field_admitting_every_signed_in_user_without_naming_roles_is_an_error() -> None:
    document, _ = generate_api_specs.load_schema(
        """
        type Query @aws_iam { a: String @aws_cognito_user_pools }
        type Mutation @aws_iam { m: String }
        type Subscription @aws_iam { s: String }
        """
    )
    with pytest.raises(generate_api_specs.SpecError):
        generate_api_specs.build_rbac_manifest(document, MATRIX)


# ── routes, validation, types and subscriptions ─────────────────────────────


def test_every_query_and_mutation_field_has_a_route_and_nothing_else_does() -> None:
    operations = {
        name for name, entry in MANIFEST["fields"].items() if entry["type"] != "Subscription"
    }
    assert set(ROUTES["fields"]) == operations


def test_every_lambda_route_names_a_known_function_payload_and_response() -> None:
    payloads = {
        "std",
        "args_identity",
        "std_user_agent",
        "field_args_identity",
        "vp_operation",
        "context",
        "direct",
    }
    responses = set(lma_payloads.SHAPES)
    for field, route in ROUTES["fields"].items():
        if route["route"] != "lambda":
            continue
        assert route["function"] in ROUTES["functions"], field
        assert field in ROUTES["functions"][route["function"]]["fields"], field
        assert route["payload"] in payloads, field
        assert route["response"] in responses, field


def test_the_python_ports_and_publish_only_fields_are_the_planned_set() -> None:
    """The fields the dispatcher serves itself: 28 DynamoDB resolvers and 11
    pipelines (lma_api.ops), and the two NONE resolvers, which publish only."""
    ops = sorted(f for f, r in ROUTES["fields"].items() if r["route"] == "ops")
    publish = sorted(f for f, r in ROUTES["fields"].items() if r["route"] == "publish")
    assert len(ops) == 39
    assert publish == ["addChatToken", "unshareCall"]
    assert {
        "createVirtualParticipant",
        "listMeetingNotifications",
        "getMyMeetingNotificationState",
        "publishMeetingNotification",
        "toggleVNCPreview",
        "unshareVirtualParticipant",
        "updateCallAgenda",
        "updateCallSummaryText",
        "updateMyMeetingNotificationState",
        "updateScheduledVirtualParticipant",
        "updateSpeakerIdentities",
    } <= set(ops)
    assert ROUTES["fields"]["createVirtualParticipant"]["invokes"] == [
        "MeetingPreparationResolverFunction"
    ]


def test_every_root_field_has_a_validation_entry_and_a_return_type() -> None:
    assert set(VALIDATION["fields"]) == set(MANIFEST["fields"])
    assert set(TYPES["roots"]) == set(MANIFEST["fields"])
    for field, entry in VALIDATION["fields"].items():
        for arg in entry["args"]:
            base = arg["type"].strip("[]!")
            assert (
                base in VALIDATION["scalars"]
                or base in VALIDATION["enums"]
                or base in VALIDATION["inputs"]
            ), (field, arg)


def test_every_return_type_is_described() -> None:
    known = set(TYPES["types"]) | set(TYPES["scalars"]) | set(TYPES["enums"])
    for field, ref in TYPES["roots"].items():
        assert ref.replace("[", "").replace("]", "").replace("!", "") in known, field
    for name, entry in TYPES["types"].items():
        for field, ref in entry["fields"].items():
            assert ref.replace("[", "").replace("]", "").replace("!", "") in known, (name, field)


def test_types_without_auth_directives_take_the_user_pool_default() -> None:
    # The API's default mode is the user pool; a type with no directive is
    # readable by every signed-in caller and by no IAM caller.
    assert TYPES["types"]["ShareMeetingsOutput"]["auth"] == {"cognito": True, "iam": False}
    assert TYPES["types"]["CreateCallOutput"]["auth"] == {"cognito": False, "iam": True}
    assert TYPES["types"]["Call"]["auth"] == {"cognito": True, "iam": True}


def test_every_subscription_has_a_plan_fed_by_declared_mutations() -> None:
    subscriptions = SUBSCRIPTIONS["subscriptions"]
    assert set(subscriptions) == {
        name for name, entry in MANIFEST["fields"].items() if entry["type"] == "Subscription"
    }
    for name, plan in subscriptions.items():
        assert plan["family"] in {"A", "B", "C", "D"}, name
        assert plan["roles"] == MANIFEST["fields"][name]["cognito"], name
        for mutation in plan["mutations"]:
            assert MANIFEST["fields"][mutation]["type"] == "Mutation", (name, mutation)
            assert name in SUBSCRIPTIONS["mutations"][mutation]
    fed = {m for plan in subscriptions.values() for m in plan["mutations"]}
    assert set(SUBSCRIPTIONS["mutations"]) == fed


def test_the_participant_transcript_carries_only_the_fields_its_view_allows() -> None:
    """The Participant view of a transcript: these fields and no others (the
    list participantTranscriptSubscription.js allowed when AppSync served it)."""
    plan = SUBSCRIPTIONS["subscriptions"]["onAddParticipantTranscriptSegment"]
    assert plan["fields"] == [
        "CallId",
        "SegmentId",
        "StartTime",
        "EndTime",
        "Transcript",
        "IsPartial",
        "Channel",
        "Speaker",
        "LanguageCode",
        "CreatedAt",
    ]
    assert plan["family"] == "C"
    assert plan["roles"] == ["Participant"]
