# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A file attached to a meeting assistant conversation is read for its uploader only, on a
deployed stack.

See docs/meeting-assistant.md, "Attaching files". Two throwaway Users who may both
open one throwaway meeting -- its owner and a User it is shared with -- and then:

``test_the_attached_files_are_deleted_a_day_after_they_are_written``
    Read-only: the recordings bucket's ``AssistantAttachmentCleanup`` rule expires
    ``lma-assistant-attachments/`` after one day. The real lifetime is not waited for.
``test_an_attached_file_is_found_for_its_uploader_only``
    The owner attaches a small text file (createAssistantAttachmentUpload, then a
    PUT to the signed link, which refuses a body of another size). Over IAM, as the
    meeting assistant reads it, getAssistantAttachment finds it for the owner and
    not for the shared User, even with the same ids; the shared User calling the
    query directly is refused.
``test_the_assistant_answers_from_the_file_for_its_uploader_only``
    The owner asks the meeting assistant about the file and the answer carries the
    codeword the file holds; the shared User asks the same question naming the same
    conversation and file, and the answer does not. Skips where the deployment has
    no meeting assistant.
``test_an_answer_from_an_attached_file_is_not_added_to_the_meetings_transcript``
    After the owner's question about the file, the meeting's transcript, as the
    shared User reads it, holds no chat assistant answer and not the codeword.
``test_an_answer_is_not_written_to_the_meeting_assistants_log``
    After the owner's question about the file, the meeting assistant's log group
    holds no line with the codeword (skipped at LogLevel DEBUG).

The users, the meeting and the uploaded file are deleted afterwards, also when a
test fails. Needs ``pycognito`` and ``websockets``.
"""

from __future__ import annotations

import asyncio
import hashlib
import time
import uuid
from datetime import datetime, timezone

import pytest
import role_access_probe as rbac
import security_access_probe as probe

pytest.importorskip("pycognito")
pytest.importorskip("websockets")

from test_meeting_assistant_chat_scope import ON_TOKEN, Subscriber, _realtime  # noqa: E402

ACCOUNTS = (("files-owner", "User"), ("files-shared", "User"))
PREFIX = "lma-assistant-attachments/"
CODEWORD = "MAGENTA-4417"
CONTENT = f"Project notes.\nThe project codeword is {CODEWORD}.\nThe launch is on a Tuesday.\n".encode()
QUESTION = (
    "Read the text file I attached to this conversation and tell me the project codeword it "
    "gives. If you cannot read it, say so."
)
ANSWER_SECONDS = 180

UPLOAD = (
    "mutation ($input: CreateAssistantAttachmentUploadInput!) { createAssistantAttachmentUpload(input: $input) "
    "{ AttachmentId ConversationId UploadUrl ContentType Size ExpiresAt } }"
)
READ = (
    "query ($c: ID!, $v: ID!, $a: ID!, $r: String!) { getAssistantAttachment(callId: $c, "
    "conversationId: $v, attachmentId: $a, requester: $r) { AttachmentId ContentType Size DownloadUrl } }"
)
SEND = (
    "mutation ($input: SendChatMessageInput!) { sendChatMessage(input: $input) "
    "{ MessageId Status CallId Requester } }"
)


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    return rbac.Deployment.find(client.stack_name, client.region)


@pytest.fixture(scope="module")
def accounts(deployment: rbac.Deployment):
    probe.sweep_stale_accounts(deployment)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, stamp, ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def meeting(deployment: rbac.Deployment, accounts):
    """Owned by files-owner and shared with files-shared."""
    created = probe.Meeting(deployment, accounts["files-owner"])
    try:
        created.create()
        shared = accounts["files-shared"].username
        probe.as_user(deployment, created.owner, probe.SHARE, {"calls": created.calls_input(), "to": shared})
        if not probe.wait_until(lambda: shared in created.shared_with(), probe.SHARE_WAIT_SECONDS):
            raise probe.ProbeError("the owner could not share the throwaway meeting")
        yield created
    finally:
        _delete_folder(deployment, created.call_id)
        created.cleanup()


def _delete_folder(deployment: rbac.Deployment, call_id: str) -> None:
    """Every version of every file attached for the meeting, as meeting deletion removes them."""
    if not call_id:
        return
    s3 = deployment.session.client("s3")
    folder = f"{PREFIX}{probe.posixify(call_id)}/"
    for page in s3.get_paginator("list_object_versions").paginate(Bucket=deployment.recordings_bucket, Prefix=folder):
        entries = [
            {"Key": e["Key"], "VersionId": e["VersionId"]}
            for e in page.get("Versions", []) + page.get("DeleteMarkers", [])
        ]
        if entries:
            s3.delete_objects(Bucket=deployment.recordings_bucket, Delete={"Objects": entries, "Quiet": True})


@pytest.fixture(scope="module")
def attached(deployment: rbac.Deployment, accounts, meeting) -> dict:
    """The owner's text file, attached to a conversation about the meeting."""
    conversation = str(uuid.uuid4())
    status, body = probe.as_user(
        deployment,
        accounts["files-owner"],
        UPLOAD,
        {
            "input": {
                "CallId": meeting.call_id,
                "ConversationId": conversation,
                "ContentType": "text/plain",
                "Size": len(CONTENT),
            }
        },
    )
    if "FieldUndefined" in probe.error_text(body) or "not defined" in probe.error_text(body):
        pytest.skip(f"the deployed API has no createAssistantAttachmentUpload yet: {probe.error_text(body)}")
    upload = ((body or {}).get("data") or {}).get("createAssistantAttachmentUpload") or {}
    assert upload.get("UploadUrl"), f"createAssistantAttachmentUpload was refused: HTTP {status} {probe.error_text(body)}"
    # The size is signed into the link: a body of another size is refused.
    longer, _, _ = probe.http("PUT", upload["UploadUrl"], {"Content-Type": "text/plain"}, CONTENT + b"!")
    assert longer >= 400, f"a body larger than the signed size was accepted (HTTP {longer})"
    put, _, _ = probe.http("PUT", upload["UploadUrl"], {"Content-Type": "text/plain"}, CONTENT)
    assert put == 200, f"the signed upload was refused (HTTP {put})"
    return {"conversation": conversation, "id": upload["AttachmentId"], "expires": upload.get("ExpiresAt")}


def _read_as_backend(deployment, meeting, attached, requester: str) -> dict | None:
    arn = deployment.session.client("sts").get_caller_identity().get("Arn", "")
    if ":assumed-role/" not in arn:
        pytest.skip("getAssistantAttachment answers an assumed role over IAM; these credentials are an IAM user's")
    status, body = probe.sigv4_graphql(
        deployment.session,
        deployment.graphql_url,
        READ,
        {"c": meeting.call_id, "v": attached["conversation"], "a": attached["id"], "r": requester},
    )
    assert status == 200 and not body.get("errors"), f"getAssistantAttachment failed: HTTP {status} {body}"
    return body["data"]["getAssistantAttachment"]


# ── the tests ───────────────────────────────────────────────────────────────


def test_the_attached_files_are_deleted_a_day_after_they_are_written(deployment) -> None:
    s3 = deployment.session.client("s3")
    rules = s3.get_bucket_lifecycle_configuration(Bucket=deployment.recordings_bucket)["Rules"]
    rule = next((r for r in rules if r.get("ID") == "AssistantAttachmentCleanup"), None)
    assert rule, f"the recordings bucket has no AssistantAttachmentCleanup rule: {[r.get('ID') for r in rules]}"
    assert rule["Status"] == "Enabled", rule
    prefix = rule.get("Prefix", (rule.get("Filter") or {}).get("Prefix"))
    assert prefix == PREFIX, rule
    assert rule["Expiration"]["Days"] == 1, rule


def test_an_attached_file_is_found_for_its_uploader_only(deployment, accounts, meeting, attached) -> None:
    owner, shared = accounts["files-owner"], accounts["files-shared"]
    found = _read_as_backend(deployment, meeting, attached, owner.username)
    assert found and found["AttachmentId"] == attached["id"], found
    assert found["ContentType"] == "text/plain" and int(found["Size"]) == len(CONTENT), found
    assert found["DownloadUrl"], found
    status, _, content = probe.http("GET", found["DownloadUrl"])
    assert status == 200 and content == CONTENT
    # The same ids, for the shared User, name nothing of theirs.
    assert _read_as_backend(deployment, meeting, attached, shared.username) is None
    # And no signed-in user may call the read.
    status, body = probe.as_user(
        deployment,
        shared,
        READ,
        {"c": meeting.call_id, "v": attached["conversation"], "a": attached["id"], "r": owner.username},
    )
    outcome = probe.outcome_of(status, body, "Query.getAssistantAttachment")
    assert outcome == "refused", f"a signed-in user was answered the read: {body}"
    # The key holds a hash of the uploader's username, not the name itself.
    person = hashlib.sha256(owner.username.encode()).hexdigest()[:32]
    key = f"{PREFIX}{probe.posixify(meeting.call_id)}/{person}/{attached['conversation']}/{attached['id']}"
    head = deployment.session.client("s3").head_object(Bucket=deployment.recordings_bucket, Key=key)
    assert head["ContentLength"] == len(CONTENT)


def _ask(deployment, meeting, user, attached) -> str:
    """The meeting assistant's answer to QUESTION for ``user``, naming the attached file."""
    url = _realtime(deployment)

    async def scenario() -> str:
        subscriber = Subscriber(url, user)
        await subscriber.connect()
        try:
            variables = {
                "input": {
                    "CallId": meeting.call_id,
                    "Message": QUESTION,
                    "ConversationId": attached["conversation"],
                    "Attachments": [{"AttachmentId": attached["id"], "FileName": "project-notes.txt"}],
                }
            }
            status, body = probe.as_user(deployment, user, SEND, variables)
            sent = ((body or {}).get("data") or {}).get("sendChatMessage") or {}
            if not sent.get("MessageId"):
                text = probe.error_text(body)
                if "not configured" in text:
                    pytest.skip(f"the meeting assistant is not deployed here: {text}")
                raise AssertionError(f"sendChatMessage was not answered: HTTP {status} {text}")
            await subscriber.start("tokens", ON_TOKEN, {"c": meeting.call_id, "m": sent["MessageId"]})

            def complete() -> bool:
                return any(t and t.get("IsComplete") for t in subscriber.received["tokens"])

            await subscriber.listen(ANSWER_SECONDS, until=complete)
            tokens = [t for t in subscriber.received["tokens"] if t]
            assert complete(), f"no complete answer within {ANSWER_SECONDS} s for {user.username}"
            final = next(t for t in tokens if t.get("IsComplete"))
            if final.get("Token"):
                return final["Token"]
            streamed = sorted((t for t in tokens if not t.get("IsComplete")), key=lambda t: t.get("Sequence") or 0)
            return "".join(t.get("Token") or "" for t in streamed)
        finally:
            await subscriber.close()

    return asyncio.run(scenario())


def test_the_assistant_answers_from_the_file_for_its_uploader_only(deployment, accounts, meeting, attached) -> None:
    owner_answer = _ask(deployment, meeting, accounts["files-owner"], attached)
    assert CODEWORD in owner_answer, f"the uploader's answer did not come from the file: {owner_answer[:400]}"
    shared_answer = _ask(deployment, meeting, accounts["files-shared"], attached)
    assert CODEWORD not in shared_answer, "the file was read for someone other than its uploader"


TRANSCRIPT = (
    "query ($id: ID!) { getTranscriptSegments(callId: $id) "
    "{ TranscriptSegments { SegmentId Channel Transcript } } }"
)


def test_an_answer_from_an_attached_file_is_not_added_to_the_meetings_transcript(
    deployment, accounts, meeting, attached
) -> None:
    """The answer is streamed to the uploader only; the meeting's other readers do not see it."""
    _ask(deployment, meeting, accounts["files-owner"], attached)

    def rows() -> list:
        status, body = probe.as_user(deployment, accounts["files-shared"], TRANSCRIPT, {"id": meeting.call_id})
        assert status == 200 and not body.get("errors"), (status, (body.get("errors") or [])[:1])
        found = (body.get("data") or {}).get("getTranscriptSegments")
        assert found is not None, "the transcript could not be read"
        return found.get("TranscriptSegments") or []

    # The answer would reach the transcript a few seconds after it streamed.
    deadline = time.monotonic() + 30
    while time.monotonic() < deadline:
        found = rows()
        assert not any(CODEWORD in (r.get("Transcript") or "") for r in found), "the answer is in the transcript"
        assert not any(r.get("Channel") == "CHAT_ASSISTANT" for r in found), "an assistant answer is in the transcript"
        time.sleep(5)


def _assistant_log_group(deployment) -> str:
    """The meeting assistant function's log group, from the nested stack's physical name."""
    cfn = deployment.session.client("cloudformation")
    nested = next(
        r["PhysicalResourceId"]
        for r in cfn.describe_stack_resources(StackName=deployment.stack_name)["StackResources"]
        if r["LogicalResourceId"] == "MEETINGASSISTSETUP"
    )
    name = nested.split("/")[1] if nested.startswith("arn:") else nested
    return f"/{name}/lambda/StrandsMeetingAssistFunction"


def _log_lines(logs, group: str, started: int, pattern: str) -> int:
    count = 0
    for page in logs.get_paginator("filter_log_events").paginate(
        logGroupName=group, startTime=started, filterPattern=pattern
    ):
        count += len(page.get("events") or [])
    return count


def test_an_answer_is_not_written_to_the_meeting_assistants_log(deployment, accounts, meeting, attached) -> None:
    """At LogLevel INFO the assistant's log records identifiers, sizes and outcomes, not its answers."""
    parameters = deployment.session.client("cloudformation").describe_stacks(StackName=deployment.stack_name)[
        "Stacks"
    ][0].get("Parameters", [])
    level = next((p["ParameterValue"] for p in parameters if p["ParameterKey"] == "LogLevel"), "INFO")
    if level.upper() == "DEBUG":
        pytest.skip("the stack logs at DEBUG, which records meeting content by design")
    started = int(time.time() * 1000)
    answer = _ask(deployment, meeting, accounts["files-owner"], attached)
    assert CODEWORD in answer, "the answer did not come from the file, so the log check proves nothing"
    logs = deployment.session.client("logs")
    group = _assistant_log_group(deployment)
    # Wait until the invocation that answered has reached the log, so the right window is read.
    deadline = time.monotonic() + 120
    while time.monotonic() < deadline and not _log_lines(logs, group, started, '"END RequestId"'):
        time.sleep(10)
    assert _log_lines(logs, group, started, '"END RequestId"'), "the assistant's invocation is not in its log"
    found = _log_lines(logs, group, started, f'"{CODEWORD}"')
    assert not found, f"{found} log lines hold the answer's text"
