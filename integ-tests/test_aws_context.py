# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The AWS Context integration on a deployed stack (docs/aws-context.md).

On a stack deployed with ``EnableAwsContext=true`` (marked ``optional_feature``,
so they skip cleanly elsewhere), with four throwaway accounts -- an owner, a User
a meeting is shared with, another User, and a Participant the same meeting is
shared with -- and two throwaway meetings, each with a summary that holds a
code word of its own:

``test_each_user_finds_only_the_meetings_they_may_read``
    Signed in as each account, its ID token federated into the stack's AWS
    Context user role as the meeting assistant does: the owner finds both
    summaries, the shared User only the shared one, and the other User and the
    Participant neither (Participants are not readers by default).
``test_the_meeting_assistant_answers_from_aws_context_for_the_asker_only``
    Through the meeting page's chat: the owner asks the assistant for the
    private meeting's code word and is given it; the shared User asks the same
    question and is not, and is given the shared meeting's.
``test_a_sharing_change_reaches_aws_context``
    The owner shares the private meeting with the other User, who then finds
    it; and stops sharing the shared one with the shared User, who then no
    longer does.
``test_a_deleted_meeting_leaves_aws_context``
    The owner deletes the private meeting; its summary is then found by no one.

``test_nothing_is_created_without_the_integration`` runs on a stack deployed
without it: no nested stack, no OIDC provider for the user pool, no knowledge
base or Agent Context named for the stack, and none of the settings that pass
the ID token or credentials on.

Accounts and meetings are deleted afterwards, also when a test fails. Needs
``pycognito`` and ``websockets``; the meeting assistant test also needs a
meeting assistant.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import secrets
import time
from datetime import UTC, datetime

import pytest

import role_access_probe as rbac
import security_access_probe as probe

pytest.importorskip("pycognito")
pytest.importorskip("websockets")

from test_meeting_assistant_chat_scope import ON_TOKEN, Subscriber, _realtime

ACCOUNTS = (
    ("ctx-owner", "User"),
    ("ctx-shared", "User"),
    ("ctx-other", "User"),
    ("ctx-guest", "Participant"),
)
#: A new document took about 75 s to appear, a reader added about 15 s and one
#: removed about 40 s (measured, issue #1431); these allow several times that.
PUBLISH_SECONDS = 420
CHANGE_SECONDS = 300
ANSWER_SECONDS = 180
#: Where AWS Context is offered (lma-main.yaml, IsAwsContextRegion).
AWS_CONTEXT_REGIONS = ("us-east-1", "us-west-2", "eu-west-1")
SEND = (
    "mutation ($input: SendChatMessageInput!) { sendChatMessage(input: $input) "
    "{ MessageId Status CallId Requester } }"
)


def _code() -> str:
    return "".join(secrets.choice("BCDFGHJKLMNPQRSTVWXZ") for _ in range(6))


#: Each meeting's topic and code word, fresh for each run.
TOPICS = {
    "shared": (f"Project Heron {_code()}", f"AMBER{_code()}"),
    "private": (f"Project Kestrel {_code()}", f"COBALT{_code()}"),
}


def _summary(kind: str) -> str:
    topic, word = TOPICS[kind]
    return json.dumps(
        {
            "Summary": f"Review of {topic}. The team agreed that the code word for {topic} is {word}.",
            "Action Items": f"Record the code word {word} for {topic} in the project tracker.",
        }
    )


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    return rbac.Deployment.find(client.stack_name, client.region)


def _ai_outputs(deployment: rbac.Deployment) -> dict:
    from ws_stream_probe import _stack_resources  # pylint: disable=import-outside-toplevel

    cfn = deployment.session.client("cloudformation")
    nested = {
        r["LogicalResourceId"]: r["PhysicalResourceId"]
        for r in _stack_resources(cfn, deployment.stack_name)
    }
    ai = cfn.describe_stacks(StackName=nested["AISTACK"])["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in ai.get("Outputs", [])}


@pytest.fixture(scope="module")
def context_on(deployment: rbac.Deployment) -> dict:
    outputs = _ai_outputs(deployment)
    if not outputs.get("AwsContextAgentContextArn"):
        pytest.skip(
            "this stack is deployed without the AWS Context integration (EnableAwsContext)"
        )
    return {
        "agent_context": outputs["AwsContextAgentContextArn"],
        "user_role": outputs["AwsContextUserRoleArn"],
    }


@pytest.fixture(scope="module")
def accounts(deployment: rbac.Deployment, context_on):
    probe.sweep_stale_accounts(deployment)
    if deployment.email_domain.endswith(".invalid"):
        # AWS Context matches no session to an address on the reserved .invalid
        # domain (measured: such a user was answered nothing, one on
        # example.com was answered). example.com is reserved too, and with
        # MessageAction SUPPRESS no message is sent to it.
        deployment.email_domain = "example.com"
    stamp = datetime.now(UTC).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, stamp, ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _share(deployment, meeting, owner, recipients: str) -> None:
    status, body = probe.as_user(
        deployment,
        owner,
        probe.SHARE,
        {"calls": meeting.calls_input(), "to": recipients},
    )
    assert status == 200 and not (body or {}).get("errors"), (
        f"sharing failed: HTTP {status} {probe.error_text(body)}"
    )


def _write_summary(deployment, meeting, kind: str) -> None:
    """The summary, written to the meeting record as the summarizer writes it."""
    key = {"PK": {"S": f"c#{meeting.call_id}"}, "SK": {"S": f"c#{meeting.call_id}"}}
    deployment.session.client("dynamodb").update_item(
        TableName=meeting.table,
        Key=key,
        UpdateExpression="SET CallSummaryText = :s",
        ExpressionAttributeValues={":s": {"S": _summary(kind)}},
    )


@pytest.fixture(scope="module")
def meetings(deployment: rbac.Deployment, accounts):
    """The shared meeting (with ctx-shared and ctx-guest) and the private one, both ctx-owner's."""
    owner = accounts["ctx-owner"]
    made = {
        "shared": probe.Meeting(deployment, owner),
        "private": probe.Meeting(deployment, owner),
    }
    try:
        for meeting in made.values():
            meeting.create()
        recipients = (
            f"{accounts['ctx-shared'].username},{accounts['ctx-guest'].username}"
        )
        _share(deployment, made["shared"], owner, recipients)
        assert probe.wait_until(
            lambda: accounts["ctx-shared"].username in made["shared"].shared_with(),
            probe.SHARE_WAIT_SECONDS,
        )
        for kind, meeting in made.items():
            DOCUMENTS[kind] = document_id(meeting.call_id)
            _write_summary(deployment, meeting, kind)
        yield made
    finally:
        for meeting in made.values():
            meeting.cleanup()


def _context_client(deployment: rbac.Deployment, user: rbac.RoleUser, role_arn: str):
    """An AWS Context client signed as ``user``, made as strands_chat_interface makes it."""
    import boto3  # pylint: disable=import-outside-toplevel

    region = deployment.session.region_name
    # A fresh ID token: the one from sign-in may be close to its expiry.
    rbac.sign_in(deployment, user)
    issued = boto3.client("sts", region_name=region).assume_role_with_web_identity(
        RoleArn=role_arn,
        RoleSessionName="lma-integ-ctx",
        WebIdentityToken=user.tokens["id"],
        DurationSeconds=900,
    )["Credentials"]
    return boto3.Session(
        aws_access_key_id=issued["AccessKeyId"],
        aws_secret_access_key=issued["SecretAccessKey"],
        aws_session_token=issued["SessionToken"],
        region_name=region,
    ).client("context")


#: Each meeting's knowledge base document id, as the publisher derives it
#: (aws_context_publisher.document_id), filled in by the ``meetings`` fixture.
DOCUMENTS: dict = {}


def document_id(call_id: str) -> str:
    return "lma-summary-" + hashlib.sha256(call_id.encode("utf-8")).hexdigest()[:40]


def _found(deployment, user, context_on) -> set:
    """Which meetings' summaries AWS Context returns to ``user``.

    A search answers with graph nodes, among them the document each came from,
    whose node id names the document id; the code word itself is in the
    document's text, which a search does not return.
    """
    client = _context_client(deployment, user, context_on["user_role"])
    found = set()
    for kind, (topic, word) in TOPICS.items():
        for query in (f"{topic} code word {word}", word):
            items = (
                client.search_agent_context(
                    agentContextId=context_on["agent_context"],
                    query=query,
                    searchType="AUTO",
                    maxResults=20,
                ).get("items")
                or []
            )
            text = json.dumps(items, default=str)
            if word.lower() in text.lower() or DOCUMENTS.get(kind, "\0") in text:
                found.add(kind)
                break
    return found


def _wait_for(deployment, user, context_on, expected: set, seconds: float) -> set:
    deadline = time.monotonic() + seconds
    while True:
        found = _found(deployment, user, context_on)
        if found == expected or time.monotonic() >= deadline:
            return found
        time.sleep(15)


@pytest.mark.optional_feature
def test_each_user_finds_only_the_meetings_they_may_read(
    deployment, context_on, accounts, meetings
) -> None:
    owner = _wait_for(
        deployment,
        accounts["ctx-owner"],
        context_on,
        {"shared", "private"},
        PUBLISH_SECONDS,
    )
    assert owner == {"shared", "private"}, (
        f"the owner found {owner} within {PUBLISH_SECONDS} s"
    )
    shared = _wait_for(
        deployment, accounts["ctx-shared"], context_on, {"shared"}, CHANGE_SECONDS
    )
    assert shared == {"shared"}, f"the User the meeting is shared with found {shared}"
    # Both documents are published by now, so finding nothing is filtering, not lag.
    assert _found(deployment, accounts["ctx-other"], context_on) == set()
    assert _found(deployment, accounts["ctx-guest"], context_on) == set(), (
        "a Participant was given a summary"
    )


def _ask(deployment, meeting, user, question: str) -> str:
    """The meeting assistant's answer to ``question``, asked in the meeting page's chat."""
    url = _realtime(deployment)

    async def scenario() -> str:
        subscriber = Subscriber(url, user)
        await subscriber.connect()
        try:
            status, body = probe.as_user(
                deployment,
                user,
                SEND,
                {"input": {"CallId": meeting.call_id, "Message": question}},
            )
            sent = ((body or {}).get("data") or {}).get("sendChatMessage") or {}
            if not sent.get("MessageId"):
                text = probe.error_text(body)
                if "not configured" in text:
                    pytest.skip(f"the meeting assistant is not deployed here: {text}")
                raise AssertionError(
                    f"sendChatMessage was not answered: HTTP {status} {text}"
                )
            await subscriber.start(
                "tokens", ON_TOKEN, {"c": meeting.call_id, "m": sent["MessageId"]}
            )

            def complete() -> bool:
                return any(
                    t and t.get("IsComplete") for t in subscriber.received["tokens"]
                )

            await subscriber.listen(ANSWER_SECONDS, until=complete)
            tokens = [t for t in subscriber.received["tokens"] if t]
            assert complete(), f"no complete answer within {ANSWER_SECONDS} s"
            final = next(t for t in tokens if t.get("IsComplete"))
            if final.get("Token"):
                return final["Token"]
            streamed = sorted(
                (t for t in tokens if not t.get("IsComplete")),
                key=lambda t: t.get("Sequence") or 0,
            )
            return "".join(t.get("Token") or "" for t in streamed)
        finally:
            await subscriber.close()

    return asyncio.run(scenario())


def _question(kind: str) -> str:
    topic, _ = TOPICS[kind]
    return (
        f"Use the business_context tool to look up the organization's meeting summaries: what code word "
        f"did the team agree for {topic}? Answer with the code word if you find it; if you find nothing, "
        "say you found nothing."
    )


@pytest.mark.optional_feature
@pytest.mark.model_dependent
def test_the_meeting_assistant_answers_from_aws_context_for_the_asker_only(
    deployment, context_on, accounts, meetings
) -> None:
    assert _wait_for(
        deployment,
        accounts["ctx-owner"],
        context_on,
        {"shared", "private"},
        PUBLISH_SECONDS,
    ) == {
        "shared",
        "private",
    }
    private_word = TOPICS["private"][1]
    shared_word = TOPICS["shared"][1]
    # The private meeting's word, asked by its owner on the shared meeting's page:
    # the answer comes from AWS Context, not from the page's own meeting.
    owner_answer = _ask(
        deployment, meetings["shared"], accounts["ctx-owner"], _question("private")
    )
    assert private_word in owner_answer, (
        f"the owner was not given the code word: {owner_answer[:600]}"
    )
    # The same question from the User only the shared meeting is shared with.
    shared_answer = _ask(
        deployment, meetings["shared"], accounts["ctx-shared"], _question("private")
    )
    assert private_word not in shared_answer, (
        "a summary was answered to someone it is not shared with"
    )
    shared_own = _ask(
        deployment, meetings["shared"], accounts["ctx-shared"], _question("shared")
    )
    assert shared_word in shared_own, (
        f"the shared User was not given their meeting's word: {shared_own[:600]}"
    )


@pytest.mark.optional_feature
def test_a_sharing_change_reaches_aws_context(
    deployment, context_on, accounts, meetings
) -> None:
    owner = accounts["ctx-owner"]
    _share(deployment, meetings["private"], owner, accounts["ctx-other"].username)
    other = _wait_for(
        deployment, accounts["ctx-other"], context_on, {"private"}, CHANGE_SECONDS
    )
    assert other == {"private"}, f"after sharing, the other User found {other}"
    # The shared meeting now shared with the Participant only.
    _share(deployment, meetings["shared"], owner, accounts["ctx-guest"].username)
    shared = _wait_for(
        deployment, accounts["ctx-shared"], context_on, set(), CHANGE_SECONDS
    )
    assert shared == set(), f"after unsharing, the User still found {shared}"


@pytest.mark.optional_feature
def test_a_deleted_meeting_leaves_aws_context(
    deployment, context_on, accounts, meetings
) -> None:
    owner = accounts["ctx-owner"]
    meeting = meetings["private"]
    status, body = probe.as_user(
        deployment, owner, probe.DELETE, {"calls": meeting.calls_input()}
    )
    assert status == 200, probe.error_text(body)
    assert probe.wait_until(lambda: meeting.row() is None, probe.DELETE_WAIT_SECONDS), (
        "the meeting was not deleted"
    )
    found = _wait_for(deployment, owner, context_on, {"shared"}, CHANGE_SECONDS)
    assert "private" not in found, "a deleted meeting's summary is still in AWS Context"


# ── without the integration ────────────────────────────────────────────────


def _function_env(deployment: rbac.Deployment, function_name: str) -> dict:
    lam = deployment.session.client("lambda")
    return (
        lam.get_function_configuration(FunctionName=function_name)
        .get("Environment", {})
        .get("Variables", {})
    )


def test_nothing_is_created_without_the_integration(deployment) -> None:
    outputs = _ai_outputs(deployment)
    if outputs.get("AwsContextAgentContextArn"):
        pytest.skip("this stack is deployed with the AWS Context integration")
    ai_resources = deployment.ai_resources
    assert "AwsContextStack" not in ai_resources, "the AWS Context nested stack exists"
    # No OIDC provider for the user pool.
    host = f"cognito-idp.{deployment.session.region_name}.amazonaws.com/{deployment.pool_id}"
    providers = deployment.session.client("iam").list_open_id_connect_providers()[
        "OpenIDConnectProviderList"
    ]
    assert not [p for p in providers if p["Arn"].endswith(host)], (
        "an OIDC provider exists for the user pool"
    )
    # No knowledge base or Agent Context named for the stack.
    bedrock = deployment.session.client("bedrock-agent")
    names = [
        kb["name"]
        for page in bedrock.get_paginator("list_knowledge_bases").paginate()
        for kb in page["knowledgeBaseSummaries"]
    ]
    assert f"{deployment.stack_name}-meetings-context" not in names
    if deployment.session.region_name in AWS_CONTEXT_REGIONS:
        listed = (
            deployment.session.client("context").list_agent_contexts().get("items")
            or []
        )
        assert not [
            c for c in listed if c.get("name") == f"{deployment.stack_name}-meetings"
        ]
    # Nothing passes an ID token or credentials on.
    from ws_stream_probe import _stack_resources  # pylint: disable=import-outside-toplevel

    cfn = deployment.session.client("cloudformation")

    def resources(stack: str) -> dict:
        return {
            r["LogicalResourceId"]: r["PhysicalResourceId"]
            for r in _stack_resources(cfn, stack)
        }

    api = resources(ai_resources["ApiStack"])
    assert (
        _function_env(deployment, api["ApiDispatcherFunction"]).get(
            "LMA_API_ID_TOKEN_FIELDS", ""
        )
        == ""
    )
    resolvers = resources(ai_resources["LambdaResolversStack"])
    env = _function_env(deployment, resolvers["StrandsChatInterfaceFunction"])
    assert env.get("AWS_CONTEXT_USER_ROLE_ARN", "") == ""
    try:
        assistant = _function_env(
            deployment, f"STRANDS-{deployment.stack_name}-MeetingAssist"
        )
    except deployment.session.client("lambda").exceptions.ResourceNotFoundException:
        assistant = {}
    assert assistant.get("AWS_CONTEXT_AGENT_CONTEXT_ARNS", "") == ""
