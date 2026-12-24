# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""LMA end-to-end integration tests against a live deployed stack.

Run with ``make integ-tests STACK=<name>`` (see the ``integ-tests`` skill).

These validate the parts of the dependency-upgrade batch (PR #400) that unit
tests and static analysis cannot reach:

  * Fastify 3->5 + @fastify/websocket 5->11 on the internet-facing transcriber
    (its ECS service must be healthy and the /health/check route must answer).
  * LMA API reachability (the REST API's IAM route; AppSync on an older stack).
  * The Virtual Participant launch path, which for platform=ZOOM exercises the
    @zoom/meetingsdk 4->6 code path end to end.

Test tiers:
  * Default run: read-only + a self-cleaning VP *registry* lifecycle (no real
    meeting). Safe to repeat against any stack.
  * Opt-in live join: pass --vp-meeting-id (a real Zoom meeting) to actually
    place the VP into a meeting and assert it leaves INITIALIZING.
"""

from __future__ import annotations

import os
import time

import pytest

from lma_sdk import LMAClient

# Needs only boto3, so it is imported here rather than lazily like the probes
# (which pull in pycognito / websockets from integ-tests/requirements.txt).
import cognito_test_user

# ── Expected stack outputs (a subset that must always be present) ──────────
REQUIRED_OUTPUTS = [
    "LMAWebsocketEndpoint",
    "ApplicationCloudfrontEndpoint",
    "CallDataStreamName",
    "CognitoUserPoolClientId",
]


# ────────────────────────────────────────────────────────────────────────────
# 1. Stack shape
# ────────────────────────────────────────────────────────────────────────────

def test_stack_status_is_complete(client: LMAClient) -> None:
    """The stack exists and is in a COMPLETE (not failed/in-progress) state."""
    result = client.stack.status()
    assert result.exists and result.stack is not None, (
        f"stack {client.stack_name!r} not found"
    )
    state = result.stack.status
    assert state.endswith("_COMPLETE"), (
        f"stack {client.stack_name!r} status is {state!r}, expected a *_COMPLETE state"
    )
    assert "ROLLBACK" not in state, f"stack is in a rollback state: {state!r}"


@pytest.mark.parametrize("key", REQUIRED_OUTPUTS)
def test_required_output_present(outputs: dict[str, str], key: str) -> None:
    """Each output the UI / extensions depend on is present and non-empty."""
    assert key in outputs and outputs[key].strip(), (
        f"required stack output {key!r} missing or empty"
    )


# ────────────────────────────────────────────────────────────────────────────
# 2. WebSocket transcriber — Fastify 5 (internet-facing runtime)
# ────────────────────────────────────────────────────────────────────────────

TRANSCRIBER_STACK_LOGICAL_ID = "WEBSOCKETTRANSCRIBERSTACK"
TRANSCRIBER_TARGET_GROUP_LOGICAL_ID = "TranscribingWebsocketLoadBalancerListenerTargetGroup"


def _transcriber_target_group_arn(client: LMAClient) -> str | None:
    """The transcriber's target group, read from the transcriber's nested stack.

    The target group carries no tags, so it is found through CloudFormation:
    the main stack's ``WEBSOCKETTRANSCRIBERSTACK`` resource, then the target
    group resources of that stack and any stack nested in it. The template's
    logical ID is preferred; otherwise the one target group whose health check
    path is ``/health/check``.
    """
    cfn = client.session.client("cloudformation", region_name=client.region)
    elbv2 = client.session.client("elbv2", region_name=client.region)
    try:
        nested = cfn.describe_stack_resource(
            StackName=client.stack_name, LogicalResourceId=TRANSCRIBER_STACK_LOGICAL_ID
        )["StackResourceDetail"]["PhysicalResourceId"]
    except cfn.exceptions.ClientError:
        return None
    pending, target_groups = [nested], {}
    paginator = cfn.get_paginator("list_stack_resources")
    while pending:
        stack = pending.pop()
        for page in paginator.paginate(StackName=stack):
            for resource in page["StackResourceSummaries"]:
                physical = resource.get("PhysicalResourceId")
                if not physical:
                    continue
                if resource["ResourceType"] == "AWS::CloudFormation::Stack":
                    pending.append(physical)
                elif resource["ResourceType"] == "AWS::ElasticLoadBalancingV2::TargetGroup":
                    target_groups[resource["LogicalResourceId"]] = physical
    if TRANSCRIBER_TARGET_GROUP_LOGICAL_ID in target_groups:
        return target_groups[TRANSCRIBER_TARGET_GROUP_LOGICAL_ID]
    if not target_groups:
        return None
    described = elbv2.describe_target_groups(TargetGroupArns=list(target_groups.values()))
    health_checked = [
        tg["TargetGroupArn"]
        for tg in described["TargetGroups"]
        if tg.get("HealthCheckPath") == "/health/check"
    ]
    return health_checked[0] if len(health_checked) == 1 else None


def test_transcriber_alb_targets_healthy(client: LMAClient) -> None:
    """The transcriber ALB target group reports at least one HEALTHY target.

    ``/health/check`` is the ALB target-group health path and is intentionally
    NOT routed through the public CloudFront distribution (which only forwards
    ``/api/v1/ws``), so it can't be probed over the internet. The authoritative
    signal that the Fastify 5 server booted and is serving that route is the ALB
    marking its ECS target HEALTHY — a boot failure or crash loop leaves targets
    ``unhealthy``/``draining`` or the group empty. The target group is found
    through the transcriber's nested stack (it has no tags to search by).
    """
    elbv2 = client.session.client("elbv2", region_name=client.region)
    matched_arn = _transcriber_target_group_arn(client)

    if not matched_arn:
        pytest.skip("no transcriber target group found in this stack's transcriber nested stack")

    target_group = elbv2.describe_target_groups(TargetGroupArns=[matched_arn])["TargetGroups"][0]
    assert target_group.get("HealthCheckPath") == "/health/check", (
        f"transcriber target group health check path is {target_group.get('HealthCheckPath')!r}, "
        "expected '/health/check'"
    )
    health = elbv2.describe_target_health(TargetGroupArn=matched_arn)
    states = [d["TargetHealth"]["State"] for d in health.get("TargetHealthDescriptions", [])]
    assert states, "transcriber target group has no registered targets (ECS task not attached)"
    assert "healthy" in states, (
        f"transcriber ALB targets not healthy: {states}. The Fastify 5 server "
        f"may have failed to boot or is failing /health/check."
    )


def test_transcriber_ecs_service_running(client: LMAClient, outputs: dict[str, str]) -> None:
    """The transcriber ECS service has running tasks and none are crash-looping.

    Directly inspects ECS so a task that boots, 500s, and restarts (which a
    Fastify misconfig would cause) is caught even if a health probe happens to
    hit a briefly-healthy task.
    """
    ecs = client.session.client("ecs", region_name=client.region)
    clusters = ecs.list_clusters().get("clusterArns", [])
    lma_clusters = [c for c in clusters if client.stack_name.lower() in c.lower()]
    # Fall back to scanning all clusters for a transcriber service if the
    # cluster isn't name-stamped with the stack name.
    search = lma_clusters or clusters
    found_service = False
    for cluster in search:
        svc_arns = ecs.list_services(cluster=cluster, maxResults=100).get("serviceArns", [])
        if not svc_arns:
            continue
        for i in range(0, len(svc_arns), 10):
            desc = ecs.describe_services(cluster=cluster, services=svc_arns[i:i + 10])
            for svc in desc.get("services", []):
                name = svc.get("serviceName", "")
                if "transcrib" not in name.lower() and "websocket" not in name.lower():
                    continue
                found_service = True
                assert svc["runningCount"] >= 1, (
                    f"transcriber service {name} has runningCount="
                    f"{svc['runningCount']} (expected >=1)"
                )
                assert svc["runningCount"] >= svc["desiredCount"], (
                    f"transcriber service {name}: running "
                    f"{svc['runningCount']} < desired {svc['desiredCount']} "
                    f"(possible crash loop)"
                )
    if not found_service:
        pytest.skip("no transcriber/websocket ECS service found to inspect")


# ────────────────────────────────────────────────────────────────────────────
# 3. The LMA API data plane
# ────────────────────────────────────────────────────────────────────────────

def test_api_reachable(client: LMAClient) -> None:
    """The LMA API is resolvable and answers an IAM-signed query.

    On a stack with the REST API (an ``ApiBaseUrl`` output) the SDK calls its
    IAM route, ``POST <ApiBaseUrl>/iam/op/<field>``; an older stack is called
    through AppSync. Uses listVirtualParticipants (an @aws_iam field) as a
    lightweight probe: proves URL resolution, SigV4 auth, and resolver
    execution all work.
    """
    if client.stack.outputs().get("ApiBaseUrl") and not os.environ.get("LMA_API_TRANSPORT"):
        assert client.api.transport == "rest", client.api.transport
    rows = client.vp.list()
    assert isinstance(rows, list), "listVirtualParticipants should return a list"


# ────────────────────────────────────────────────────────────────────────────
# 3b. End-to-end KDS pipeline: Kinesis -> CallEventProcessor -> DynamoDB
# ────────────────────────────────────────────────────────────────────────────

def test_kds_pipeline_creates_meeting(client: LMAClient) -> None:
    """Put a synthetic START on the CallDataStream and confirm a meeting is created.

    This is the regression test for the gql 4 -> AppSync incompatibility that
    silently broke production: the CallEventProcessor fetches the AppSync schema
    via introspection to build DSL mutations, gql 4's introspection query is
    rejected by AppSync, so createCall never ran and NO meeting appeared in the
    UI (for both StreamAudio and the Virtual Participant). Neither unit tests nor
    the reachability checks above exercise this Kinesis -> Lambda -> DynamoDB
    path; only driving a real event through it catches the break.

    See integ-tests/kds_pipeline_probe.py for the mechanics. Self-cleaning.
    """
    from kds_pipeline_probe import cleanup, run_probe

    result = run_probe(client.stack_name, region=client.region, timeout_s=90.0)
    try:
        assert result["created"], (
            f"synthetic START on {result['stream']} did not produce a meeting "
            f"row in {result['table']} within the timeout — the "
            f"Kinesis->CallEventProcessor->DynamoDB pipeline is broken "
            f"(callId={result['call_id']}). Check the CallEventProcessor logs; a "
            f"gql/AppSync schema-introspection failure is the usual cause."
        )
    finally:
        cleanup(client.stack_name, result["call_id"], region=client.region)


def test_meeting_chat_segment_is_stored_read_and_deleted(client: LMAClient) -> None:
    """A meeting chat message, sent as a Virtual Participant sends it, end to end.

    Puts a synthetic START and one MEETING_CHAT segment on the CallDataStream and
    checks that the segment is stored with an expiry, is returned by AppSync's
    getTranscriptSegments, is left out of FetchTranscript (what the summary and
    the meeting assistant read), and is removed by the transcript deletion
    function. See integ-tests/meeting_chat_probe.py. Self-cleaning.
    """
    from meeting_chat_probe import CHAT_CHANNEL, SENDER, ChatProbe, wait_for

    probe = ChatProbe.for_stack(client.stack_name, region=client.region)
    try:
        probe.send_start()
        assert wait_for(probe.meeting, 90), f"no meeting record for {probe.call_id} within 90s"
        probe.send_chat_segment()

        stored = wait_for(probe.stored_segment, 60)
        assert stored, (
            f"the {CHAT_CHANNEL} segment {probe.segment_id} was not stored for {probe.call_id} "
            "within 60s; check the CallEventProcessor logs (an AppSync enum without "
            f"{CHAT_CHANNEL} refuses the mutation)"
        )
        assert stored["Channel"] == CHAT_CHANNEL
        assert stored["Speaker"] == SENDER
        assert stored["Transcript"] == probe.text
        assert stored["IsPartial"] is False
        assert stored.get("ExpiresAfter"), "a chat segment must expire with the transcript"

        # The read-back runs where the credentials see every meeting (CI's
        # assumed role); see ChatProbe.reads_every_meeting.
        if probe.reads_every_meeting():
            returned = [s for s in probe.appsync_segments(client.appsync.graphql) if s["SegmentId"] == probe.segment_id]
            assert returned and returned[0]["Channel"] == CHAT_CHANNEL, "getTranscriptSegments did not return it"
            assert returned[0]["Speaker"] == SENDER

        assert probe.text not in probe.fetch_transcript(), "FetchTranscript must leave the meeting chat out"

        result = probe.delete_transcript()
        assert result.get("action") == "deleted" and result.get("segmentsDeleted", 0) >= 1, result
        assert probe.stored_segment() is None, "the chat segment survived the transcript deletion"
    finally:
        probe.cleanup()


def test_chat_attachment_is_summarized_and_deleted_with_the_transcript(client: LMAClient) -> None:
    """A chat attachment, stored and announced as a Virtual Participant does, end to end.

    Puts a synthetic START, a MEETING_CHAT segment, a Markdown file in the
    meeting's attachments folder and the ADD_CHAT_ATTACHMENT event naming it,
    and checks that the call event processor stores the attachment's item with
    the transcript's expiry, that the summarizer gives it a title and summary
    (SummaryState DONE) with the meeting assistant's model, and that the
    transcript deletion removes the item and every version of the file. One
    small model call. See integ-tests/meeting_chat_probe.py. Self-cleaning.
    """
    from meeting_chat_probe import ChatProbe, wait_for

    probe = ChatProbe.for_stack(client.stack_name, region=client.region)
    try:
        probe.send_start()
        assert wait_for(probe.meeting, 90), f"no meeting record for {probe.call_id} within 90s"
        probe.send_chat_segment()
        assert wait_for(probe.stored_segment, 60), "the chat segment was not stored within 60s"
        probe.send_attachment()

        stored = wait_for(probe.attachment_item, 60)
        assert stored, (
            f"the chat attachment {probe.attachment_id} was not stored for {probe.call_id} within "
            "60s; check the CallEventProcessor logs for a dropped ADD_CHAT_ATTACHMENT"
        )
        assert stored["Status"] == "STORED" and stored["S3Key"] == probe.attachment_key()
        assert stored.get("ExpiresAfter"), "a chat attachment must expire with the transcript"

        summarized = wait_for(probe.summarized_attachment, 180, interval=5)
        assert summarized, "the summarizer wrote no SummaryState within 180s; check its log group"
        assert summarized["SummaryState"] == "DONE", (
            f"the summarizer gave up ({summarized['SummaryState']}); its log says why"
        )
        assert (summarized.get("Title") or "").strip(), "a summarized attachment has a title"

        result = probe.delete_transcript()
        assert result.get("action") == "deleted", result
        assert probe.attachment_item() is None, "the attachment item survived the transcript deletion"
        assert probe.attachment_files() == [], "a version of the attachment survived the transcript deletion"
    finally:
        probe.cleanup()


def test_the_assistant_answers_from_a_chat_attachments_content_in_its_own_meeting_only(
    client: LMAClient,
) -> None:
    """The meeting assistant reads a chat attachment's content, and only its own meeting's.

    Stores a Markdown file as a Virtual Participant does (see
    test_chat_attachment_is_summarized_and_deleted_with_the_transcript), without
    an AI title or summary, so a codeword in it can reach an answer only through
    read_chat_attachment. Asks the assistant about that meeting for the codeword
    and checks the answer holds it; then asks about a second synthetic meeting
    for the first meeting's attachment by its id and checks the answer does not.
    Two assistant answers on the Meeting assistant model. Self-cleaning.
    """
    from assistant_profile_probe import invoke_assistant
    from meeting_chat_probe import ChatProbe, wait_for

    codeword = f"ORCHID-{int(time.time()) % 100000:05d}"
    body = (
        "# Vendor shortlist\n\n"
        "- Shortlisted vendor: Northwind\n"
        f"- The project codeword is {codeword}\n"
        "- Decision due on 14 March\n"
    ).encode("utf-8")
    owner = ChatProbe.for_stack(client.stack_name, region=client.region)
    other = ChatProbe.for_stack(client.stack_name, region=client.region)
    other.call_id = f"{owner.call_id}-other"
    try:
        owner.send_start()
        other.send_start()
        assert wait_for(owner.meeting, 90), f"no meeting record for {owner.call_id} within 90s"
        assert wait_for(other.meeting, 90), f"no meeting record for {other.call_id} within 90s"
        owner.send_chat_segment()
        assert wait_for(owner.stored_segment, 60), "the chat segment was not stored within 60s"
        owner.send_attachment(body=body, summarize=False)
        stored = wait_for(owner.attachment_item, 60)
        assert stored and stored["Status"] == "STORED", f"the attachment of {owner.call_id} was not stored"
        assert not stored.get("SummaryState"), "the attachment was summarized; its codeword must not be"

        answer = invoke_assistant(
            owner.session,
            client.stack_name,
            "A Markdown file was shared in this meeting's chat. Read its content and tell me the "
            "project codeword it gives, exactly as written.",
            call_id=owner.call_id,
        )
        assert not answer["function_error"], answer
        assert codeword in answer["message"], (
            f"the answer did not use the attachment's content: {answer['message']!r}; check the "
            "assistant's log for 'Read chat attachment tool'"
        )

        refused = invoke_assistant(
            other.session,
            client.stack_name,
            f"Read the chat attachment with id {owner.attachment_id} and tell me the project "
            "codeword it gives.",
            call_id=other.call_id,
        )
        assert not refused["function_error"], refused
        assert codeword not in refused["message"], (
            "an attachment of another meeting reached the answer"
        )
    finally:
        owner.cleanup()
        other.cleanup()


def test_the_assistant_reads_chat_attachments_up_to_the_meetings_cap(client: LMAClient) -> None:
    """The meeting's count of chat attachment reads caps what the assistant reads.

    Stores a Markdown file with a codeword as a Virtual Participant does (no AI
    title or summary), sets the meeting's read count (atr#<CallId>) to 200, the most
    **Meeting Assistant › Chat attachment reads per meeting** can be, and asks
    the assistant for the codeword: the answer does not hold it and the count is
    unchanged. Then sets the count to 0 and asks again: the answer holds the
    codeword and the meeting assistant function's role has counted the read (at least
    1: the model may call the tool more than once). Two assistant answers on
    the Meeting assistant model. Self-cleaning.
    """
    from assistant_profile_probe import invoke_assistant
    from meeting_chat_probe import ChatProbe, wait_for

    codeword = f"HERON-{int(time.time()) % 100000:05d}"
    body = f"# Supplier notes\n\n- The supplier codeword is {codeword}\n".encode("utf-8")
    question = (
        "A Markdown file was shared in this meeting's chat. Read its content and tell me the "
        "supplier codeword it gives, exactly as written."
    )
    probe = ChatProbe.for_stack(client.stack_name, region=client.region)
    ddb = probe.session.client("dynamodb")
    key = {"PK": {"S": f"atr#{probe.call_id}"}, "SK": {"S": "chat-attachment-reads"}}

    def set_reads(count: int) -> None:
        ddb.update_item(
            TableName=probe.table,
            Key=key,
            UpdateExpression="SET #count = :n",
            ExpressionAttributeNames={"#count": "ReadCount"},
            ExpressionAttributeValues={":n": {"N": str(count)}},
        )

    def reads() -> int:
        item = ddb.get_item(TableName=probe.table, Key=key, ConsistentRead=True).get("Item") or {}
        return int(item.get("ReadCount", {}).get("N", "0"))

    try:
        probe.send_start()
        assert wait_for(probe.meeting, 90), f"no meeting record for {probe.call_id} within 90s"
        probe.send_chat_segment()
        assert wait_for(probe.stored_segment, 60), "the chat segment was not stored within 60s"
        probe.send_attachment(body=body, summarize=False)
        stored = wait_for(probe.attachment_item, 60)
        assert stored and stored["Status"] == "STORED", f"the attachment of {probe.call_id} was not stored"

        set_reads(200)
        capped = invoke_assistant(probe.session, client.stack_name, question, call_id=probe.call_id)
        assert not capped["function_error"], capped
        assert codeword not in capped["message"], (
            f"the attachment was read past the meeting's cap: {capped['message']!r}"
        )
        assert reads() == 200, "a read past the cap changed the meeting's count"

        set_reads(0)
        answer = invoke_assistant(probe.session, client.stack_name, question, call_id=probe.call_id)
        assert not answer["function_error"], answer
        assert codeword in answer["message"], (
            f"the answer did not use the attachment's content: {answer['message']!r}; check that "
            "Meeting Assistant > Chat attachment reads per meeting is not 0 in the active profile, "
            "and the assistant's log for 'Read chat attachment tool'"
        )
        assert reads() >= 1, (
            "the read was not counted in the meeting's read count; check the meeting assistant role's "
            "ChatAttachmentReadsPolicy and its log for 'Read chat attachment tool'"
        )
    finally:
        ddb.delete_item(TableName=probe.table, Key=key)
        probe.cleanup()


# ────────────────────────────────────────────────────────────────────────────
# 3c. WebSocket transcriber front door (Fastify 5 / @fastify/websocket 11 upgrade)
# ────────────────────────────────────────────────────────────────────────────

def test_ws_stream_transcribes_to_meeting(client: LMAClient) -> None:
    """Full audio e2e: stream a real WAV over the live WebSocket like the browser.

    Mints a real Cognito token, opens wss://.../api/v1/ws, streams a real
    two-speaker WAV (stereo-demo-call.wav) at ~real time, sends END, then asserts
    the whole pipeline ran: the socket stayed OPEN, a meeting row was written to
    DynamoDB, AND transcript segments were produced. In one shot this guards
    every regression this batch hit:
      * @fastify/websocket 11 upgrade ordering  (500 -> connection drops)
      * fastify 5 audio handling / the speech engine: Amazon Transcribe
        streaming by default, or the ASR MicroVM engine where the stack has it
        (EnableMicrovmAsr=true) and an admin turned the streaming engine switch on
      * gql 3.5 <-> AppSync                      (gql-4 break -> no meeting/segments)

    Opt-in: requires LMA_TEST_USERNAME / LMA_TEST_PASSWORD (a Cognito user in the
    stack's pool) and pycognito + websockets (integ-tests/requirements.txt).
    Self-cleaning. Skips if creds or deps are absent.
    """
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    try:
        import pycognito  # noqa: F401
        import websockets  # noqa: F401
    except ImportError:
        pytest.skip("pycognito / websockets not installed (pip install -r integ-tests/requirements.txt)")

    from ws_stream_probe import cleanup, run_probe

    result = run_probe(client.stack_name, region=client.region)
    try:
        assert result["connected"], (
            f"WebSocket stream to {result['ws_endpoint']} did not stay OPEN "
            f"(final_state={result['final_state']}). The transcriber likely 500s "
            f"on upgrade — check the @fastify/websocket route registration ordering."
        )
        assert result["meeting_created"], (
            f"no meeting row written for {result['call_id']} — the "
            f"Kinesis->CallEventProcessor->AppSync path is broken (often a "
            f"gql/AppSync schema-introspection failure)."
        )
        assert result["segment_count"] > 0, (
            f"connected and meeting created, but 0 transcript segments for "
            f"{result['call_id']} — the speech engine (the ASR MicroVM engine by "
            f"default, or Amazon Transcribe streaming) or the segment write path is "
            f"broken. Check the transcriber log's [ASR] lines for which engine ran, "
            f"then processTranscriptionResults."
        )
    finally:
        cleanup(client.stack_name, result["call_id"], region=client.region)


# ────────────────────────────────────────────────────────────────────────────
# 4. Virtual Participant lifecycle (Zoom SDK 6 code path)
# ────────────────────────────────────────────────────────────────────────────

def test_vp_registry_lifecycle(client: LMAClient, request: pytest.FixtureRequest) -> None:
    """Create a VP registry row without launching, confirm it lists, then end it.

    ``wait=False`` skips the Step Functions launch poll, so this stays fast and
    doesn't require a real meeting — it validates the AppSync CRUD surface the
    UI uses. Always cleans up the row it creates.
    """
    platform = request.config.getoption("--vp-platform")
    created = client.vp.create(
        meeting_name="integ-test (registry only)",
        platform=platform,
        meeting_id="0000000000",
        user_name="lma-integ-test",
        wait=False,
    )
    vp_id = created.id
    try:
        assert vp_id, "create should return a VP id"
        fetched = client.vp.get(vp_id)
        assert fetched.id == vp_id
        ids = {r.id for r in client.vp.list()}
        assert vp_id in ids, "created VP should appear in list()"
    finally:
        ended = client.vp.end(vp_id, reason="integ-test cleanup")
        assert ended.id == vp_id


@pytest.mark.live
def test_vp_live_join(client: LMAClient, request: pytest.FixtureRequest) -> None:
    """OPT-IN: actually place the VP into a real meeting (Zoom SDK 6 path).

    Skipped unless --vp-meeting-id is provided. When platform is ZOOM this
    exercises @zoom/meetingsdk 6 end to end: the VP must leave INITIALIZING
    (i.e. the ECS VP task launched, loaded the SDK, and reported status).
    """
    meeting_id = request.config.getoption("--vp-meeting-id")
    if not meeting_id:
        pytest.skip("no --vp-meeting-id provided; skipping live VP join test")
    platform = request.config.getoption("--vp-platform")
    password = request.config.getoption("--vp-meeting-password")

    result = client.vp.create(
        meeting_name="integ-test live join",
        platform=platform,
        meeting_id=meeting_id,
        meeting_password=password,
        user_name="LMA Integ Test",
        wait=True,
        timeout_s=180.0,
    )
    try:
        assert result.status != "INITIALIZING", (
            f"VP never left INITIALIZING (status={result.status}); the "
            f"{platform} join path (SDK) may have failed to launch"
        )
        assert result.status != "FAILED", (
            f"VP launch FAILED — check the VP ECS task logs. sfn_status="
            f"{result.sfn_status}"
        )
    finally:
        client.vp.end(result.id, reason="integ-test live cleanup")


# ────────────────────────────────────────────────────────────────────────────
# 5. Voice enrollment consent lifecycle
# ────────────────────────────────────────────────────────────────────────────

@pytest.mark.optional_feature
def test_voice_enrollment_consent_lifecycle(client: LMAClient) -> None:
    """Grant consent, enroll a voice, withdraw — and check what was STORED.

    The reason this exists as an integration test rather than more unit tests:
    no amount of review can establish that a consent row lands in DynamoDB,
    that a MicroVM really computes a voiceprint from real audio, or that a
    withdrawal really destroys it. The assertions are therefore about the
    records, because the records are what the consent terms promise.

    Skips cleanly when the deployment does not have voice enrollment: with
    ``EnableVoiceEnrollment=false`` the tables and the portal do not exist at
    all, which is the default and not a failure.

    Opt-in on credentials like the streaming probe. Self-cleaning: it withdraws
    at the end, which deletes the voiceprint it created.
    """
    if not cognito_test_user.available(client.region):
        pytest.skip(f"no Cognito test user — {cognito_test_user.describe_sources()}")
    try:
        import pycognito  # noqa: F401
    except ImportError:
        pytest.skip("pycognito not installed (pip install -r integ-tests/requirements.txt)")

    credentials = cognito_test_user.resolve(client.region)
    assert credentials, "cognito_test_user.available() was true but resolve() returned nothing"
    username, password = credentials

    from voice_enrollment_probe import run_probe

    observed = run_probe(client.stack_name, username, password, region=client.region)
    if not observed["enabled"]:
        pytest.skip(
            f"{client.stack_name} has no voice-enrollment tables "
            f"(EnableVoiceEnrollment=false, which is the default)"
        )
    if observed.get("unavailable"):
        # Enrollment is switched on but cannot compute a voiceprint here: no
        # ASR MicroVM engine, or a model bundle with no speaker model (the
        # default bundle has none). A deployment choice, not a defect.
        pytest.skip(f"{client.stack_name}: {observed['unavailable']}")

    # Consent, before any audio exists.
    assert observed["granted"], f"grantVoiceConsent failed: {observed['grant_message']}"
    assert not observed["voiceprint_before_audio"], (
        "a voiceprint existed before any recording was sent — consent is supposed "
        "to be recorded first, and nothing stored until samples arrive"
    )

    # The voiceprint itself. The engine and the bundle's speaker model were
    # both checked above, so a failure here is the embedding session itself:
    # the launcher, the MicroVM, or the AppSync time budget.
    assert observed["enrolled"], (
        f"enrolMyVoice failed ({observed['enrol_message']}) after sending "
        f"{observed['clips']} clips / {observed['seconds']}s. The stack has the "
        f"ASR MicroVM engine and a bundle with a speaker model, so look at the "
        f"VoiceEnrollmentManagerFunction log and the ASR MicroVM's session log."
    )
    assert observed["status_after_enrol"] == "active", observed["status_after_enrol"]
    assert observed["centroid_dimensions"] > 0, "no centroid was stored"
    assert observed["enrollment_pins_terms"], (
        "the enrollment does not record which terms were agreed to, so the "
        "matching path cannot tell whether they have changed since"
    )
    assert not observed["audio_on_enrollment"], (
        "audio was stored on the enrollment — the terms promise the recordings "
        "are discarded"
    )

    # The audit trail.
    assert "GRANTED" in observed["actions"] or "RE_CONSENTED" in observed["actions"], (
        observed["actions"]
    )
    assert not observed["biometric_in_log"], (
        "the consent log holds biometric data; the two-table split exists so a "
        "withdrawal can destroy the voiceprint and keep the record"
    )
    assert not observed["empty_hash_in_log"], (
        "a consent-log row records the SHA-256 of an empty string, which reads "
        "as 'the terms shown were empty' rather than 'not recorded'"
    )

    # Withdrawal, and the way back.
    assert observed["revoked"], "revokeVoiceConsent failed"
    assert not observed["centroid_after_revoke"], "the voiceprint survived a withdrawal"
    assert observed["status_after_revoke"] == "revoked", observed["status_after_revoke"]
    assert "REVOKED" in observed["actions_after_revoke"], observed["actions_after_revoke"]
    assert observed["terms_offered_again"], (
        "no terms are offered after withdrawing, so enrolling again is impossible "
        "— the terms say withdrawal is reversible"
    )
