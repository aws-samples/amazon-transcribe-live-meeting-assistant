# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Custom vocabulary suggestions on a deployed stack, end to end.

See docs/transcription-and-translation.md#custom-vocabulary-suggestions for the
behaviour asserted.

Opt-in (``LMA_TEST_VOCABULARY_SUGGESTIONS=1``): it makes one model call, creates
an Amazon Transcribe custom vocabulary for the run and waits for Amazon
Transcribe to build it twice, which takes several minutes. Needs only AWS
credentials that may invoke the stack's functions and manage Amazon Transcribe
vocabularies, plus pycognito and graphql-core (requirements.txt) for the
throwaway Admin. The pass is asked for with the operator's on-demand trigger,
which runs whatever the suggestions setting says. An accept adds only to the
vocabulary the configuration names, so for the run the active profile's Amazon
Transcribe › Custom vocabulary is set to the throwaway vocabulary (in a
temporary Custom profile on a deployment running on a Managed one) and put back
afterwards: a meeting that starts on the stack meanwhile is transcribed with
it, and one that starts while Amazon Transcribe updates it may not be. Skipped
on a deployment that identifies the language, where LMA uses no vocabulary.

``test_a_meetings_suggestion_is_accepted_into_a_throwaway_vocabulary``
    A synthetic meeting whose transcript keeps writing Kubernetes as "cube and
    eighties" (its record and final segments written straight to the meetings
    table) is read by the deployed function; the pass stores a pending
    suggestion for Kubernetes from this meeting, which a throwaway Admin lists
    with listVocabularySuggestions, which names the throwaway vocabulary as the
    configured one, and accepts with acceptVocabularySuggestions; the vocabulary goes back to READY and its file
    holds the phrase next to the row it was created with; the suggestion is no
    longer pending. *Model-dependent*: the first assertion depends on the model
    proposing the term, which the transcript makes as plain as it can.
``test_a_user_is_refused_the_suggestions``
    The same three operations, as a throwaway User, are refused at the field.

The test accepts or rejects only suggestions whose meetings are exactly this
run's meeting, so on a stack with other pending suggestions it decides none of
them; a term this meeting merged into one already pending is left undecided.

Teardown puts the configuration back, then deletes the users, the meeting (as
the product deletes one), the vocabulary, its file in the configuration bucket,
any suggestion only this meeting made and any rejection it left, and puts back
as they were the pending suggestions this meeting added to.
"""

from __future__ import annotations

import json
import os
import time
import urllib.request
from datetime import datetime, timezone
from typing import Any

import meeting_cleanup
import pytest
import role_access_probe as probe

ENABLED = os.environ.get("LMA_TEST_VOCABULARY_SUGGESTIONS", "") not in ("", "0", "false")

pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_VOCABULARY_SUGGESTIONS=1"),
]

pytest.importorskip("pycognito")
pytest.importorskip("graphql")

#: How long Amazon Transcribe may take to build or update a vocabulary.
VOCABULARY_READY_TIMEOUT_S = 900
LANGUAGE = "en-US"
PENDING_PK = "vsg#pending"
#: The function's MAX_MEETINGS: how many meeting ids a pending suggestion keeps.
MAX_MEETINGS = 10
REJECTED_PK = "vsg#rejected"

LIST = (
    "query L { listVocabularySuggestions { Enabled LanguageCode ConfiguredVocabulary Problem "
    "Vocabulary { Name LanguageCode State } "
    "Suggestions { SuggestionId LanguageCode Term Phrase DisplayAs HeardAs Meetings } } }"
)
ACCEPT = (
    "mutation A($input: AcceptVocabularySuggestionsInput!) { acceptVocabularySuggestions(input: $input) "
    "{ Success Message VocabularyName VocabularyState Outcomes { SuggestionId Applied Message } } }"
)
REJECT = (
    "mutation R($input: RejectVocabularySuggestionsInput!) { rejectVocabularySuggestions(input: $input) "
    "{ Success Message Outcomes { SuggestionId Applied Message } } }"
)

#: The meeting: a platform team that keeps saying Kubernetes, which the
#: recognizer keeps writing as "cube and eighties".
LINES = [
    "Morning everyone, the main item today is the migration of the billing service onto cube and eighties.",
    "We have three clusters running cube and eighties now, one per region, and the billing pods are next.",
    "The cube and eighties upgrade last week went fine, the control plane came back in four minutes.",
    "For the billing service we need a helm chart, a namespace, and the cube and eighties secrets set up.",
    "I would keep the database outside cube and eighties for now and run only the stateless parts in pods.",
    "Agreed. Who owns the cube and eighties ingress rules? We changed the load balancer controller in March.",
    "That is me. I will write the ingress manifest and test it in the staging cube and eighties cluster.",
    "Good. Let us also check the pod autoscaler settings, the billing jobs spike at the end of each month.",
    "The cube and eighties horizontal pod autoscaler handles that if we give it the right metrics.",
    "Then the plan is staging this week, production next week, and we review the dashboards on Friday.",
    "One more thing, the on call runbook still describes the old virtual machines and not the containers.",
    "I will update the runbook so it explains how to restart a deployment and read the pod logs.",
]


def _data(response: dict, field: str) -> Any:
    assert not response.get("errors"), response.get("errors")
    return (response.get("data") or {})[field]


def _refused(response: dict) -> bool:
    errors = response.get("errors") or []
    return bool(errors) and any(
        "Unauthorized" in str(error.get("errorType")) or "Not Authorized" in str(error.get("message"))
        for error in errors
    )


def _pure():
    """The function's own pure.py, for the digest a rejection is stored under."""
    import sys  # pylint: disable=import-outside-toplevel
    from pathlib import Path  # pylint: disable=import-outside-toplevel

    root = Path(__file__).resolve().parents[1] / "lma-ai-stack" / "source"
    for path in (root / "lambda_functions" / "vocabulary_suggestions", root / "lambda_layers" / "configuration_layer"):
        if str(path) not in sys.path:
            sys.path.insert(0, str(path))
    import importlib.util  # pylint: disable=import-outside-toplevel

    # Under a name of its own: several Lambda directories have a pure.py.
    spec = importlib.util.spec_from_file_location(
        "vocabulary_suggestions_pure", root / "lambda_functions" / "vocabulary_suggestions" / "pure.py"
    )
    module = importlib.util.module_from_spec(spec)
    # Registered first: its dataclass looks its own module up while it is made.
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _function_name(deployment: probe.Deployment) -> str:
    from ws_stream_probe import _stack_resources  # pylint: disable=import-outside-toplevel

    cfn = deployment.session.client("cloudformation")
    nested = deployment.ai_resources["LambdaResolversStack"]
    resources = {r["LogicalResourceId"]: r["PhysicalResourceId"] for r in _stack_resources(cfn, nested)}
    if "VocabularySuggestionsFunction" not in resources:
        pytest.fail("this stack has no VocabularySuggestionsFunction; deploy a release with the feature")
    return resources["VocabularySuggestionsFunction"]


def _wait_ready(transcribe, name: str) -> dict:
    deadline = time.time() + VOCABULARY_READY_TIMEOUT_S
    while True:
        info = transcribe.get_vocabulary(VocabularyName=name)
        state = info["VocabularyState"]
        if state == "READY":
            return info
        assert state != "FAILED", f"vocabulary {name} FAILED: {info.get('FailureReason')}"
        assert time.time() < deadline, f"vocabulary {name} still {state} after {VOCABULARY_READY_TIMEOUT_S}s"
        time.sleep(15)


def _vocabulary_file(info: dict) -> str:
    with urllib.request.urlopen(info["DownloadUri"], timeout=30) as response:  # nosec B310 - AWS presigned https
        return response.read().decode("utf-8-sig")


def _partition(ddb, table: str, pk: str) -> list[dict]:
    from boto3.dynamodb.types import TypeDeserializer  # pylint: disable=import-outside-toplevel

    des = TypeDeserializer()
    items = ddb.query(
        TableName=table,
        KeyConditionExpression="PK = :pk",
        ExpressionAttributeValues={":pk": {"S": pk}},
        ConsistentRead=True,
    ).get("Items", [])
    return [{k: des.deserialize(v) for k, v in item.items()} for item in items]


def _put_back_pending(ddb, table: str, call_id: str, before: dict[str, dict]) -> None:
    """Leave the pending suggestions as this run found them.

    A suggestion only this meeting made is removed. One that was already pending
    and that this meeting added to is put back as it was, unless another meeting
    has added to it meanwhile, in which case it is left alone.
    """
    from boto3.dynamodb.types import TypeSerializer  # pylint: disable=import-outside-toplevel

    ser = TypeSerializer()
    for item in _partition(ddb, table, PENDING_PK):
        meetings = list(item.get("Meetings") or [])
        if call_id not in meetings:
            continue
        key = {"PK": {"S": PENDING_PK}, "SK": {"S": item["SK"]}}
        earlier = before.get(item["SK"])
        if earlier is None:
            if meetings == [call_id]:
                ddb.delete_item(TableName=table, Key=key)
            continue
        # The merge keeps the last MAX_MEETINGS (10), dropping the oldest when full.
        kept = list(earlier.get("Meetings") or [])[-(MAX_MEETINGS - 1) :]
        if [m for m in meetings if m != call_id] == kept:
            # Only over the row just read, so a pass's write in between is kept.
            if item.get("Revision") is not None:
                condition = {
                    "ConditionExpression": "Revision = :revision",
                    "ExpressionAttributeValues": {":revision": ser.serialize(item["Revision"])},
                }
            else:
                condition = {"ConditionExpression": "attribute_not_exists(Revision)"}
            try:
                ddb.put_item(
                    TableName=table,
                    Item={k: ser.serialize(v) for k, v in earlier.items()},
                    **condition,
                )
            except ddb.exceptions.ConditionalCheckFailedException:
                print(f"pending suggestion {item['SK']} changed during teardown; left as it is")


def _only_ours(suggestions: list[dict], call_id: str) -> list[dict]:
    """The suggestions this run's meeting made on its own: no other meeting's are acted on."""
    return [s for s in suggestions if list(s.get("Meetings") or []) == [call_id]]


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    return probe.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def run(deployment, client):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    session = deployment.session
    ddb = session.client("dynamodb")
    transcribe = session.client("transcribe")
    s3 = session.client("s3")
    table = deployment.ai_resources["EventSourcingTable"]
    bucket = deployment.ai_resources["ConfigurationBucket"]
    call_id = f"integ-test-vocabulary-{stamp}"
    vocabulary = f"lma-integ-vocabulary-{stamp}"
    created_at = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.000Z")
    # Everything that can fail on a stack without the feature comes before the
    # throwaway users, so such a stack is left with nothing to clean up.
    function = _function_name(deployment)
    from meeting_consent_probe import ConsentSettingsOverride, Stack  # pylint: disable=import-outside-toplevel

    override = ConsentSettingsOverride(
        Stack.find(client.stack_name, client.region),
        section="transcription",
        updated_by="integ-tests/test_vocabulary_suggestions.py",
    )
    accounts = (("admin", "Admin"), ("user", "User"))
    made = probe.create_role_users(deployment, f"vsg-{stamp}", accounts)
    users = dict(zip((label for label, _ in accounts), made))
    state: dict[str, Any] = {
        "users": users,
        "call_id": call_id,
        "vocabulary": vocabulary,
        "table": table,
        "ddb": ddb,
        "transcribe": transcribe,
        "function": function,
        "lambda": session.client("lambda"),
        "pending_before": {},
    }
    meeting_cleanup.track(call_id)
    try:
        for user in made:
            probe.sign_in(deployment, user)
        language = str(override.resolved().get("languageCode") or "")
        if language.startswith("identify"):
            pytest.skip(f"the deployment identifies the language ({language}); LMA uses no vocabulary then")
        transcribe.create_vocabulary(VocabularyName=vocabulary, LanguageCode=LANGUAGE, Phrases=["Los-Angeles"])
        expires = int(time.time()) + 86400
        ddb.put_item(
            TableName=table,
            Item={
                "PK": {"S": f"c#{call_id}"},
                "SK": {"S": f"c#{call_id}"},
                "CallId": {"S": call_id},
                "Owner": {"S": users["admin"].username},
                "Status": {"S": "ENDED"},
                "CreatedAt": {"S": created_at},
                # Read when the deployment identifies the language.
                "DetectedLanguages": {"L": [{"S": LANGUAGE}]},
                "ExpiresAfter": {"N": str(expires)},
            },
        )
        for index, line in enumerate(LINES):
            start = 1.0 + index * 8
            ddb.put_item(
                TableName=table,
                Item={
                    "PK": {"S": f"trs#{call_id}"},
                    "SK": {"S": f"ts#{created_at}#seg#{index:03d}"},
                    "CallId": {"S": call_id},
                    "SegmentId": {"S": f"seg-{index:03d}"},
                    "Channel": {"S": "AGENT" if index % 2 else "CALLER"},
                    "Transcript": {"S": line},
                    "StartTime": {"N": str(start)},
                    "EndTime": {"N": str(start + 7)},
                    "IsPartial": {"BOOL": False},
                    "ExpiresAfter": {"N": str(expires)},
                },
            )
        _wait_ready(transcribe, vocabulary)
        if language != LANGUAGE:
            pytest.skip(f"the deployment's language is {language}; this test's meeting is {LANGUAGE}")
        override.save()
        # Immediate tier: the function reads the change on its next invocation.
        override.apply(customVocabularyName=vocabulary)
        # The suggestions already pending, as they are before this run's pass,
        # so teardown can put back any this meeting's terms were merged into.
        state["pending_before"] = {item["SK"]: item for item in _partition(ddb, table, PENDING_PK)}
        yield state
    finally:
        override.restore()
        _put_back_pending(ddb, table, call_id, state["pending_before"])
        for sk in state.get("rejected", []):
            ddb.delete_item(TableName=table, Key={"PK": {"S": REJECTED_PK}, "SK": {"S": sk}})
        meeting_cleanup.delete_meeting(client.stack_name, call_id, region=client.region, created_at=created_at)
        try:
            transcribe.delete_vocabulary(VocabularyName=vocabulary)
        except Exception as error:  # noqa: BLE001 - reported, the run goes on
            print(f"could not delete vocabulary {vocabulary}: {error}")
        key = f"vocabulary-files/{vocabulary}.txt"
        versions = s3.list_object_versions(Bucket=bucket, Prefix=key).get("Versions", [])
        for version in versions:
            if version["Key"] == key:
                s3.delete_object(Bucket=bucket, Key=key, VersionId=version["VersionId"])
        probe.delete_role_users(deployment, made)


def test_a_meetings_suggestion_is_accepted_into_a_throwaway_vocabulary(deployment, run) -> None:
    admin = run["users"]["admin"]
    answer = run["lambda"].invoke(
        FunctionName=run["function"],
        Payload=json.dumps({"CallId": run["call_id"], "Trigger": "on-demand"}).encode(),
    )
    result = json.loads(answer["Payload"].read())
    print(f"pass: {result}")
    assert result.get("Success") is True, result

    listing = _data(probe.call(deployment, admin, LIST, {}), "listVocabularySuggestions")
    mentioning = [s for s in listing["Suggestions"] if run["call_id"] in (s.get("Meetings") or [])]
    for suggestion in mentioning:
        print(f"suggested: {suggestion['HeardAs']} -> {suggestion['Term']} ({suggestion['Phrase']})")
    assert listing["ConfiguredVocabulary"] == run["vocabulary"]
    assert listing["Vocabulary"]["State"] == "READY"
    # Only suggestions this meeting made alone are accepted or rejected: one it
    # was merged into belongs to other meetings too, and is left pending.
    ours = _only_ours(mentioning, run["call_id"])
    kube = [s for s in ours if s["Term"].casefold() == "kubernetes"]
    if not kube and any(s["Term"].casefold() == "kubernetes" for s in mentioning):
        pytest.skip("Kubernetes was already pending from other meetings on this stack; this test acts only on its own")
    assert kube, f"no Kubernetes suggestion from the meeting (model-dependent); got {[s['Term'] for s in mentioning]}"
    assert kube[0]["LanguageCode"] == LANGUAGE

    decided = _data(
        probe.call(
            deployment,
            admin,
            ACCEPT,
            {"input": {"Items": [{"SuggestionId": kube[0]["SuggestionId"]}]}},
        ),
        "acceptVocabularySuggestions",
    )
    assert decided["Success"] is True, decided
    assert decided["VocabularyName"] == run["vocabulary"]
    assert decided["Outcomes"] == [
        {"SuggestionId": kube[0]["SuggestionId"], "Applied": True, "Message": f"added to {run['vocabulary']}"}
    ]
    info = _wait_ready(run["transcribe"], run["vocabulary"])
    rows = [line.split("\t")[0] for line in _vocabulary_file(info).splitlines()]
    assert kube[0]["Phrase"] in rows and "Los-Angeles" in rows, rows

    after = _data(probe.call(deployment, admin, LIST, {}), "listVocabularySuggestions")
    assert kube[0]["SuggestionId"] not in [s["SuggestionId"] for s in after["Suggestions"]]

    # Any other suggestion this meeting made is rejected, and remembered.
    others = [s for s in ours if s is not kube[0]]
    if others:
        # The keys the rejections are stored under, worked out as the function does,
        # so teardown removes this run's rows and no one else's.
        expected = {
            f"{s['LanguageCode']}#{_pure().pair_key(s['LanguageCode'], heard, s['Term'])}"
            for s in others
            for heard in s.get("HeardAs") or []
        }
        run["rejected"] = sorted(expected)
        rejected = _data(
            probe.call(
                deployment, admin, REJECT, {"input": {"SuggestionIds": [s["SuggestionId"] for s in others]}}
            ),
            "rejectVocabularySuggestions",
        )
        assert all(o["Applied"] for o in rejected["Outcomes"]), rejected
        remembered = [
            item for item in _partition(run["ddb"], run["table"], REJECTED_PK) if item["SK"] in expected
        ]
        assert {item["SK"] for item in remembered} == expected
        assert all(set(item) == {"PK", "SK", "PairKey", "RejectedAt"} for item in remembered)


def test_a_user_is_refused_the_suggestions(deployment, run) -> None:
    user = run["users"]["user"]
    some_id = f"{LANGUAGE}#{'0' * 32}"
    for document, variables in (
        (LIST, {}),
        (ACCEPT, {"input": {"Items": [{"SuggestionId": some_id}]}}),
        (REJECT, {"input": {"SuggestionIds": [some_id]}}),
    ):
        response = probe.call(deployment, user, document, variables)
        assert _refused(response), response
