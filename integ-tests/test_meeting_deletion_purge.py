# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Deleting a meeting removes its knowledge base entry and its consents given in advance.

A meeting is stored through the CallDataStream (START, then the recording link
the transcriber sends). Its summary file is written to the recordings bucket
under the name the summary step gives it and ingested straight into the
transcript knowledge base, so the entry is there without waiting for the
scheduled sync. Beside it, written to the meetings table as the advance consent
resolver writes them: a person's consent to the meeting, another person's
request to be added to its participant list with the pointer under their
address, and a third person's consent for every meeting, which the meeting
counted: the consent names the meeting in ``AppliedAt``, and the meeting's
consent record has the event a Virtual Participant records for it
(``PreMeeting.ConsentId``), as meeting_consent_resolver writes them. The third
person is on no list and made no request, so the record is the only way to
them. The meeting is then deleted with the meeting controls function's
``deleteMeetings``, as the meetings list deletes it (meeting_cleanup.py), and
the test reads back:

- the knowledge base no longer holds the summary, well inside the scheduled
  sync's 15 minutes, and the transcript deletion function logged removing it;
- the consent to the meeting, the request and its pointer are gone;
- the consent for every meeting is kept, without the meeting among those it
  counted in.

A second test invokes the transcript deletion function as its schedule does
for another synthetic meeting whose transcript and summary files are indexed:
the transcript's entry is gone and the summary's is kept.

See docs/privacy-and-data-handling.md (Deleting data) and
docs/transcript-deletion.md. Runs by default when the stack has a transcript
knowledge base: no Cognito user, no model call beyond the knowledge base's
embedding of one short file; a few minutes, most of it the ingestion. The
meeting, the rows and the file are removed whatever happens.

    AWS_PROFILE=default .venv/bin/python -m pytest \
        integ-tests/test_meeting_deletion_purge.py --stack-name <stack> -s
"""

from __future__ import annotations

import contextlib
import json
import time
import uuid
from datetime import UTC, datetime, timedelta

import meeting_cleanup
import pytest
from botocore.exceptions import ClientError
from kds_pipeline_probe import _stream_name
from meeting_consent_probe import Stack
from test_meeting_deletion_files import _posix, _remove, _store_meeting

MEETING_CONTROLS_FUNCTION = "{stack}-MeetingControlsLambda-img"
#: How long the ingestion of the summary may take before the test gives up.
INDEX_TIMEOUT_S = 300
#: How long the entry may take to go once the meeting is deleted: well inside
#: the scheduled sync's 15 minutes, with room for a sync that is running.
REMOVAL_TIMEOUT_S = 240
#: How long TypeDateIndex may take to list a consent just written.
INDEX_LAG_TIMEOUT_S = 30
SUMMARY = "Retention probe summary: the team agreed the launch plan.\n"


@pytest.fixture(scope="module")
def stack(stack_name, region):
    return Stack.find(stack_name, region)


@pytest.fixture(scope="module")
def deployment(stack) -> dict[str, str]:
    """The meeting controls function's settings: the transcript prefix and the knowledge base."""
    function = MEETING_CONTROLS_FUNCTION.format(stack=stack.name)
    env = stack.session.client("lambda").get_function_configuration(
        FunctionName=function
    )["Environment"]["Variables"]
    if "TRANSCRIPT_DELETION_FUNCTION_ARN" not in env:
        pytest.fail(
            f"{function} is not told the transcript deletion function: the stack runs a "
            "version that does not remove a deleted meeting from the knowledge base"
        )
    if not env.get("TRANSCRIPT_KB_ID"):
        pytest.skip("the stack has no transcript knowledge base")
    return {
        "transcripts": env["S3_TRANSCRIPTS_PREFIX"],
        "recordings": env["S3_RECORDINGS_PREFIX"],
        "kb": env["TRANSCRIPT_KB_ID"],
        "deletion_function": env["TRANSCRIPT_DELETION_FUNCTION_ARN"],
    }


@pytest.fixture(scope="module")
def data_source(stack, deployment) -> str:
    agent = stack.session.client("bedrock-agent")
    for summary in agent.list_data_sources(knowledgeBaseId=deployment["kb"])[
        "dataSourceSummaries"
    ]:
        source = agent.get_data_source(
            knowledgeBaseId=deployment["kb"], dataSourceId=summary["dataSourceId"]
        )["dataSource"]
        if source["dataSourceConfiguration"]["type"] == "S3":
            return summary["dataSourceId"]
    pytest.fail("the transcript knowledge base has no S3 data source")


def _syncing(error: ClientError) -> bool:
    message = str(error.response.get("Error", {}).get("Message", "")).lower()
    return (
        error.response["Error"]["Code"] == "ConflictException"
        or "ingestion job" in message
    )


def _kb_call(operation, **kwargs):
    """Call the knowledge base, waiting out a sync of the data source that is running."""
    deadline = time.monotonic() + 120
    while True:
        try:
            return operation(**kwargs)
        except ClientError as error:
            if not _syncing(error) or time.monotonic() > deadline:
                raise
            time.sleep(5)


def _status(agent, kb: str, source: str, uri: str) -> str:
    details = _kb_call(
        agent.get_knowledge_base_documents,
        knowledgeBaseId=kb,
        dataSourceId=source,
        documentIdentifiers=[{"dataSourceType": "S3", "s3": {"uri": uri}}],
    )["documentDetails"]
    return details[0]["status"] if details else "NOT_FOUND"


def _wait_for(check, timeout_s: float, every_s: float = 5):
    deadline = time.monotonic() + timeout_s
    while True:
        value = check()
        if value or time.monotonic() > deadline:
            return value
        time.sleep(every_s)


def _item(stack, pk: str, sk: str) -> dict | None:
    return (
        stack.session.client("dynamodb")
        .get_item(
            TableName=stack.event_table,
            Key={"PK": {"S": pk}, "SK": {"S": sk}},
            ConsistentRead=True,
        )
        .get("Item")
    )


def _listed_by_call_id(stack, call_id: str) -> bool:
    """Whether TypeDateIndex lists a consent given in advance naming the meeting."""
    pages = (
        stack.session.client("dynamodb")
        .get_paginator("query")
        .paginate(
            TableName=stack.event_table,
            IndexName="TypeDateIndex",
            KeyConditionExpression="ItemType = :t",
            FilterExpression="CallId = :c",
            ExpressionAttributeValues={
                ":t": {"S": "advance_consent"},
                ":c": {"S": call_id},
            },
        )
    )
    return any(page.get("Items") for page in pages)


def _consent_rows(call_id: str, tag: str) -> dict[str, dict]:
    """The rows the advance consent resolver would write for three people, by role."""
    now = datetime.now(UTC)
    later = int((now + timedelta(days=1)).timestamp())
    giver, asker, standing = (
        f"retention-{tag}-{who}@example.com" for who in ("a", "b", "c")
    )
    request_key = f"pmr#c#{call_id}"

    def consent(address: str, consent_id: str, scope: str, **extra) -> dict:
        return {
            "PK": {"S": f"pmc#{address}"},
            "SK": {"S": f"ac#{consent_id}"},
            "ItemType": {"S": "advance_consent"},
            "ConsentId": {"S": consent_id},
            "Email": {"S": address},
            "Scope": {"S": scope},
            "GrantedAt": {"S": now.isoformat()},
            "ExpiresAfter": {"N": str(later)},
            **extra,
        }

    return {
        "meeting consent": consent(
            giver,
            f"{tag}-1",
            "meeting",
            CallId={"S": call_id},
            MeetingName={"S": call_id},
        ),
        "request": {
            "PK": {"S": request_key},
            "SK": {"S": asker},
            "Name": {"S": "Retention probe"},
            "ExpiresAfter": {"N": str(later)},
        },
        "request pointer": {
            "PK": {"S": f"pmc#{asker}"},
            "SK": {"S": request_key},
            "RequestKey": {"S": request_key},
            "ExpiresAfter": {"N": str(later)},
        },
        "standing consent": consent(
            standing,
            f"{tag}-2",
            "deployment",
            AppliedAt={
                "M": {call_id: {"S": now.isoformat()}, "Another meeting": {"S": "x"}}
            },
        ),
    }


def test_deleting_a_meeting_removes_its_knowledge_base_entry_and_consents_given_in_advance(
    stack, deployment, data_source
) -> None:
    stream = _stream_name(stack.session.client("cloudformation"), stack.name)
    tag = uuid.uuid4().hex[:8]
    call_id = f"LMA integ purge {tag}"
    name = _posix(call_id)
    recording = f"{deployment['recordings']}{name}.wav"
    summary_key = f"{deployment['transcripts']}{name}-SUMMARY.txt"
    uri = f"s3://{stack.recordings_bucket}/{summary_key}"
    agent = stack.session.client("bedrock-agent")
    dynamodb = stack.session.client("dynamodb")
    s3 = stack.session.client("s3")
    rows = _consent_rows(call_id, tag)
    try:
        s3.put_object(
            Bucket=stack.recordings_bucket, Key=recording, Body=b"RIFF" + b"\x00" * 40
        )
        s3.put_object(
            Bucket=stack.recordings_bucket, Key=summary_key, Body=SUMMARY.encode()
        )
        _store_meeting(stack, stream, call_id, recording)
        for row in rows.values():
            dynamodb.put_item(TableName=stack.event_table, Item=row)
        counted = rows["standing consent"]["ConsentId"]["S"]
        dynamodb.update_item(
            TableName=stack.event_table,
            Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
            UpdateExpression="SET #c = :c",
            ExpressionAttributeNames={"#c": "Consent"},
            ExpressionAttributeValues={
                ":c": {
                    "M": {
                        "Events": {
                            "L": [
                                {
                                    "M": {
                                        "EventId": {"S": tag},
                                        "ParticipantName": {"S": "Retention probe"},
                                        "Decision": {"S": "consent"},
                                        "Source": {"S": "pre_meeting"},
                                        "PreMeeting": {
                                            "M": {"ConsentId": {"S": counted}}
                                        },
                                    }
                                }
                            ]
                        }
                    }
                }
            },
        )

        _kb_call(
            agent.ingest_knowledge_base_documents,
            knowledgeBaseId=deployment["kb"],
            dataSourceId=data_source,
            documents=[
                {
                    "content": {
                        "dataSourceType": "S3",
                        "s3": {"s3Location": {"uri": uri}},
                    }
                }
            ],
        )
        indexed = _wait_for(
            lambda: _status(agent, deployment["kb"], data_source, uri) == "INDEXED",
            INDEX_TIMEOUT_S,
        )
        assert indexed, f"the summary was not indexed within {INDEX_TIMEOUT_S} s"
        assert _wait_for(
            lambda: _listed_by_call_id(stack, call_id), INDEX_LAG_TIMEOUT_S, 2
        ), "TypeDateIndex does not list the consent to the meeting"

        deleted_at = time.time()
        meeting_cleanup.delete_meeting(
            stack.name, call_id, region=stack.region, strict=True
        )

        # The consents given in advance: what the meeting deletion does itself.
        left = {
            role: row
            for role, row in rows.items()
            if role != "standing consent"
            and _item(stack, row["PK"]["S"], row["SK"]["S"])
        }
        assert not left, f"kept after the meeting was deleted: {sorted(left)}"
        standing = rows["standing consent"]
        kept = _item(stack, standing["PK"]["S"], standing["SK"]["S"])
        assert kept is not None, (
            "a consent for every meeting was deleted with one meeting"
        )
        assert set(kept["AppliedAt"]["M"]) == {"Another meeting"}

        # The knowledge base entry: removed by the transcript deletion function.
        gone = _wait_for(
            lambda: _status(agent, deployment["kb"], data_source, uri) == "NOT_FOUND",
            REMOVAL_TIMEOUT_S,
        )
        took = time.time() - deleted_at
        assert gone, (
            f"the knowledge base still holds the deleted meeting's summary {REMOVAL_TIMEOUT_S} s "
            f"after the deletion (status {_status(agent, deployment['kb'], data_source, uri)})"
        )
        print(
            f"knowledge base entry removed {took:.0f} s after the meeting was deleted"
        )
        log_group = (
            stack.session.client("lambda")
            .get_function_configuration(FunctionName=deployment["deletion_function"])
            .get("LoggingConfig", {})
            .get("LogGroup")
        )
        logs = stack.session.client("logs")

        def logged() -> bool:
            events = logs.filter_log_events(
                logGroupName=log_group,
                startTime=int(deleted_at * 1000) - 5000,
                filterPattern=f'"removed the deleted meeting from the knowledge base" "{tag}"',
            ).get("events")
            return bool(events)

        assert _wait_for(logged, 90), (
            "the transcript deletion function did not log removing the deleted meeting"
        )
    finally:
        meeting_cleanup.delete_meeting(stack.name, call_id, region=stack.region)
        for row in rows.values():
            with contextlib.suppress(Exception):
                dynamodb.delete_item(
                    TableName=stack.event_table, Key={"PK": row["PK"], "SK": row["SK"]}
                )
        with contextlib.suppress(Exception):
            agent.delete_knowledge_base_documents(
                knowledgeBaseId=deployment["kb"],
                dataSourceId=data_source,
                documentIdentifiers=[{"dataSourceType": "S3", "s3": {"uri": uri}}],
            )
        _remove(
            stack, [recording, f"{deployment['recordings']}{name}.raw", summary_key]
        )


def _ingest(agent, deployment, data_source, uri) -> None:
    _kb_call(
        agent.ingest_knowledge_base_documents,
        knowledgeBaseId=deployment["kb"],
        dataSourceId=data_source,
        documents=[
            {
                "content": {
                    "dataSourceType": "S3",
                    "s3": {"s3Location": {"uri": uri}},
                }
            }
        ],
    )
    indexed = _wait_for(
        lambda: _status(agent, deployment["kb"], data_source, uri) == "INDEXED",
        INDEX_TIMEOUT_S,
    )
    assert indexed, f"{uri} was not indexed within {INDEX_TIMEOUT_S} s"


def test_a_transcript_deletion_removes_the_transcripts_knowledge_base_entry(
    stack, deployment, data_source
) -> None:
    """The transcript deletion after the summary takes the transcript out of the knowledge base.

    The function is invoked as its schedule invokes it (``Trigger: scheduled``)
    for a synthetic meeting, so no Retention setting is changed on the stack.
    The transcript's entry is gone when the run returns, and the summary's is
    kept, as docs/transcript-deletion.md says.
    """
    stream = _stream_name(stack.session.client("cloudformation"), stack.name)
    tag = uuid.uuid4().hex[:8]
    call_id = f"LMA integ purge td {tag}"
    name = _posix(call_id)
    recording = f"{deployment['recordings']}{name}.wav"
    transcript_key = f"{deployment['transcripts']}{name}-TRANSCRIPT.txt"
    summary_key = f"{deployment['transcripts']}{name}-SUMMARY.txt"
    uris = {
        k: f"s3://{stack.recordings_bucket}/{k}" for k in (transcript_key, summary_key)
    }
    agent = stack.session.client("bedrock-agent")
    s3 = stack.session.client("s3")
    try:
        s3.put_object(
            Bucket=stack.recordings_bucket, Key=recording, Body=b"RIFF" + b"\x00" * 40
        )
        s3.put_object(
            Bucket=stack.recordings_bucket,
            Key=transcript_key,
            Body=b"Retention probe transcript: we agreed the launch plan.\n",
        )
        s3.put_object(
            Bucket=stack.recordings_bucket, Key=summary_key, Body=SUMMARY.encode()
        )
        _store_meeting(stack, stream, call_id, recording)
        for uri in uris.values():
            _ingest(agent, deployment, data_source, uri)

        response = stack.session.client("lambda").invoke(
            FunctionName=deployment["deletion_function"],
            Payload=json.dumps({"CallId": call_id, "Trigger": "scheduled"}).encode(),
        )
        outcome = json.loads(response["Payload"].read() or b"{}")
        assert "FunctionError" not in response, outcome
        assert outcome.get("action") == "deleted", outcome

        gone = _wait_for(
            lambda: (
                _status(agent, deployment["kb"], data_source, uris[transcript_key])
                == "NOT_FOUND"
            ),
            REMOVAL_TIMEOUT_S,
        )
        assert gone, "the knowledge base still holds the deleted transcript"
        assert (
            _status(agent, deployment["kb"], data_source, uris[summary_key])
            == "INDEXED"
        ), "the summary's entry, which the transcript deletion keeps, was removed"
    finally:
        meeting_cleanup.delete_meeting(stack.name, call_id, region=stack.region)
        with contextlib.suppress(Exception):
            agent.delete_knowledge_base_documents(
                knowledgeBaseId=deployment["kb"],
                dataSourceId=data_source,
                documentIdentifiers=[
                    {"dataSourceType": "S3", "s3": {"uri": uri}}
                    for uri in uris.values()
                ],
            )
        _remove(stack, [recording, transcript_key, summary_key])
