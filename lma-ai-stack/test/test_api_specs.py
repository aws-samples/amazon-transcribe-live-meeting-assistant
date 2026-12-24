# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The REST dispatcher's specs agree with schema.graphql, the role matrix and the templates.

``scripts/api/generate_api_specs.py`` writes five JSON files into
``lma_api/specs/`` (configuration layer) from ``schema.graphql``,
``role-matrix.json`` and the resolver inventory that
``scripts/api/inventory_appsync.py`` reads from the templates. The dispatcher
and the realtime publisher read only those files, so these tests hold them to
their sources:

* the committed specs and inventory are what the generators produce now;
* the inventory has every resolver of the three templates, 196, in the
  categories the migration is planned around (until AppSync is removed);
* the group floor admits exactly the roles the role matrix lists for each
  field, and IAM callers exactly where the matrix says SigV4 is accepted;
* every Query and Mutation field has a route and every Subscription field a
  plan, and nothing is routed that the manifest does not list.
"""

from __future__ import annotations

import json
import re
import sys
from pathlib import Path

import pytest
import role_matrix

REPO = Path(__file__).resolve().parents[2]
SCRIPTS = REPO / "scripts" / "api"
sys.path.insert(0, str(SCRIPTS))

import generate_api_specs  # noqa: E402
import inventory_appsync  # noqa: E402

SPECS = generate_api_specs.SPECS_DIR
MATRIX = role_matrix.load()


def _spec(name: str) -> dict:
    return json.loads((SPECS / name).read_text(encoding="utf-8"))


MANIFEST = _spec("api_rbac_manifest.json")
ROUTES = _spec("api_routes.json")
VALIDATION = _spec("api_validation_spec.json")
TYPES = _spec("api_type_spec.json")
SUBSCRIPTIONS = _spec("subscription_map.json")
INVENTORY = json.loads(inventory_appsync.INVENTORY_OUT.read_text(encoding="utf-8"))


# ── drift ───────────────────────────────────────────────────────────────────


def test_the_committed_specs_are_what_the_generator_writes() -> None:
    built = generate_api_specs.build_all()
    for name, spec in built.items():
        committed = (SPECS / name).read_text(encoding="utf-8")
        assert committed == generate_api_specs.dump(spec), (
            f"{name} is out of date; run python3 scripts/api/inventory_appsync.py && "
            "python3 scripts/api/generate_api_specs.py"
        )


def test_the_committed_inventory_is_what_the_templates_declare() -> None:
    assert inventory_appsync.INVENTORY_OUT.read_text(encoding="utf-8") == (
        inventory_appsync.render()
    ), "appsync_inventory.json is out of date; run python3 scripts/api/inventory_appsync.py"


def test_the_check_mode_reports_no_drift(capsys) -> None:
    assert generate_api_specs.main(["--check"]) == 0, capsys.readouterr().err


# ── the inventory ───────────────────────────────────────────────────────────


def test_every_appsync_resolver_is_inventoried() -> None:
    """196 resolvers until AppSync is removed: 178 in the AI stack, 15 in its
    nested resolvers stack and 3 in the template no stack nests. A resolver
    added or removed changes this pin and the categories below, and needs a
    route (or a removal) in the REST dispatcher as well."""
    summary = INVENTORY["summary"]
    assert summary["total"] == 196
    assert summary["deployed"] == 193
    assert summary["by_template"] == {
        "lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml": 15,
        "lma-ai-stack/deployment/lma-ai-stack.yaml": 178,
        "lma-ai-stack/deployment/virtual-participant-enhancements.yaml": 3,
    }
    assert summary["by_category"] == {
        "pipeline/APPSYNC_JS": 5,
        "pipeline/VTL": 6,
        "subscription/AMAZON_DYNAMODB": 4,
        "subscription/NONE": 12,
        "unit/AMAZON_DYNAMODB/APPSYNC_JS": 2,
        "unit/AMAZON_DYNAMODB/VTL": 26,
        "unit/AWS_LAMBDA/APPSYNC_JS": 49,
        "unit/AWS_LAMBDA/VTL": 90,
        "unit/NONE/APPSYNC_JS": 1,
        "unit/NONE/VTL": 1,
    }
    assert summary["by_port"] == {
        "lambda": 136,
        "none": 3,
        "ops": 39,
        "publish": 2,
        "subscription": 16,
    }


def test_each_field_has_one_resolver() -> None:
    keys = [(row["type"], row["field"]) for row in INVENTORY["resolvers"]]
    assert len(keys) == len(set(keys))


def test_the_undeployed_resolvers_are_on_fields_the_schema_does_not_declare() -> None:
    undeployed = {row["field"] for row in INVENTORY["resolvers"] if not row["deployed"]}
    assert undeployed == {
        "getVirtualParticipantEnhanced",
        "getVirtualParticipantMetrics",
        "updateVirtualParticipantStatus",
    }
    assert not undeployed & set(MANIFEST["fields"])


def test_an_unclassified_request_template_is_an_error() -> None:
    with pytest.raises(inventory_appsync.InventoryError):
        inventory_appsync.classify_payload(
            '{"version": "2018-05-29", "operation": "Invoke", "payload": $util.toJson($ctx.source)}',
            "someField",
        )
    with pytest.raises(inventory_appsync.InventoryError):
        inventory_appsync.classify_response("$util.toJson($ctx.result.items)", "someField", None)


def test_comments_and_layout_do_not_change_a_classification() -> None:
    template = """
    ## the arguments and identity
    {
      "version" : "2018-05-29",
      "operation": "Invoke",
      "payload": {
        "arguments": $utils.toJson($context.arguments),
        "identity": $util.toJson($ctx.identity),
        "info": { "fieldName": "listUsers" }
      }
    }
    """
    assert inventory_appsync.classify_payload(template, "listUsers") == "std"


# ── the group floor and the role matrix ─────────────────────────────────────


def _matrix_operations() -> dict[str, dict]:
    roles = role_matrix.appsync_roles(MATRIX)
    iam = set(MATRIX["alsoIam"]["appsync"]) | set(MATRIX["backendOnly"]["appsync"])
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
        for operation in MATRIX["alsoIam"]["appsync"] + MATRIX["backendOnly"]["appsync"]
    }
    assert iam == listed


def test_a_backend_only_field_admits_no_signed_in_role() -> None:
    for operation in MATRIX["backendOnly"]["appsync"]:
        assert MANIFEST["fields"][operation.split(".", 1)[1]]["cognito"] == []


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
    payloads = set(inventory_appsync.PAYLOAD_PROFILES) | {"direct"}
    responses = (
        set(inventory_appsync.RESPONSE_SHAPES)
        | set(inventory_appsync.RESPONSE_SHAPE_FILES.values())
        | set(inventory_appsync.JS_RESPONSE_SHAPES.values())
    )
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
    pipelines = {row["field"] for row in INVENTORY["resolvers"] if row["kind"] == "PIPELINE"}
    assert pipelines == {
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
    }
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


def test_the_participant_transcript_carries_only_the_fields_its_resolver_allows() -> None:
    source = (
        REPO / "lma-ai-stack" / "source" / "appsync" / "participantTranscriptSubscription.js"
    ).read_text(encoding="utf-8")
    allowed = re.search(r"const ALLOWED_FIELDS = \[(.*?)\];", source, re.S).group(1)
    plan = SUBSCRIPTIONS["subscriptions"]["onAddParticipantTranscriptSegment"]
    assert plan["fields"] == [f for f in re.findall(r"'(\w+)'", allowed) if f != "__typename"]
    assert plan["family"] == "C"
    assert plan["roles"] == ["Participant"]
