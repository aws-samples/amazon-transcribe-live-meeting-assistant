# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Knowledge base chat sessions belong to the caller they were started for, against a live stack.

The Meetings Query page keeps a conversation with the transcript knowledge base
by sending back the ``sessionId`` of the previous answer. That id is signed for
the signed-in caller, so a conversation is continued only for that caller; any
other value starts a new one.

Two temporary Users each ask one question, and the first asks a second in their session (three model calls in all). The second
User sends the first User's session id and is answered in a new session of
their own. Skipped (as an optional feature) on a stack without the transcript
knowledge base. The users are deleted in teardown.
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import lma_api_http
import pytest
import role_access_probe as rbac

QUESTION = "What meetings are there?"


@pytest.fixture(scope="module")
def users(request, stack_name, region):
    deployment = rbac.Deployment.find(stack_name, region)
    parameters = deployment.session.client("cloudformation").describe_stacks(StackName=stack_name)[
        "Stacks"
    ][0].get("Parameters", [])
    kb = next((p["ParameterValue"] for p in parameters if p["ParameterKey"] == "TranscriptKnowledgeBase"), "")
    if not kb.startswith("BEDROCK_KNOWLEDGE_BASE"):
        request.node.add_marker(pytest.mark.optional_feature)
        pytest.skip("the stack has no transcript knowledge base")
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, stamp, (("kbchat1", "User"), ("kbchat2", "User")))
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield deployment, made
    finally:
        rbac.delete_role_users(deployment, made)


def _ask(deployment, user, session_id: str | None) -> dict:
    status, _, raw = lma_api_http.http(
        "POST",
        f"{deployment.api_base_url}/op/queryKnowledgeBase",
        {"Authorization": user.tokens["id"], "Content-Type": "application/json"},
        json.dumps({"arguments": {"input": QUESTION, "sessionId": session_id}}).encode(),
    )
    assert status == 200, raw[:300]
    return json.loads(json.loads(raw))


def test_a_chat_session_is_continued_only_for_the_caller_it_was_started_for(users) -> None:
    deployment, (first, second) = users
    started = _ask(deployment, first, None)
    token = started.get("sessionId")
    if not token:
        pytest.skip("the knowledge base answered without a session (it may hold no documents yet)")
    session, _, signature = token.rpartition(".")
    assert session and signature, "the session id carries a signature"

    answered = _ask(deployment, second, token)
    assert answered.get("sessionId"), f"the knowledge base did not answer: {answered.get('systemMessage')}"
    other = answered["sessionId"].rpartition(".")[0]
    assert other != session, "the second caller was answered in the first caller's session"

    # And the first caller's own id does continue their conversation.
    continued = _ask(deployment, first, token)
    assert continued.get("sessionId"), f"the knowledge base did not answer: {continued.get('systemMessage')}"
    assert continued["sessionId"].rpartition(".")[0] == session, "the caller's own session was not continued"
