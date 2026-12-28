# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

#
import base64
import hashlib
import hmac
import json
import logging
import os
import uuid

import boto3
from botocore.config import Config
from botocore.exceptions import ClientError, ParamValidationError

# pylint: disable=import-error
from lma_config import (  # configuration layer
    LANGUAGE_MODELS,
    knowledge_base_prompt_templates,
    read_setting,
    resolve_model_id,
)
from lma_config import (
    model_arn as bedrock_model_arn,
)

# pylint: enable=import-error

# Questions, answers and the transcript passages they cite are logged at DEBUG
# only; set LOG_LEVEL to DEBUG to see them.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

#: What a user is shown when the knowledge base cannot answer, and for an empty question.
FAILED_MESSAGE = "The knowledge base could not answer this question. Try again in a moment."
EMPTY_QUESTION_MESSAGE = "Type a question to ask the knowledge base."

KB_REGION = os.environ.get("KB_REGION") or os.environ["AWS_REGION"]
KB_ID = os.environ.get("KB_ID")
KB_ACCOUNT_ID = os.environ.get("KB_ACCOUNT_ID")


def model_arn():
    """The ARN of the model the knowledge base answers with.

    The model is the summaries' one: the Amazon Bedrock Models section's value
    on the Configuration page, else the shipped default in setting_defaults.json.
    Read per request, so a change reaches this function within the section's
    cache tier rather than at its next cold start. Run within the section's
    Model inference geography; a plain model id is addressed as a foundation
    model and any other as an inference profile.
    """
    model_id = resolve_model_id(
        read_setting(LANGUAGE_MODELS.name, "summaryModelId"), region=KB_REGION
    )
    return bedrock_model_arn(model_id, KB_REGION, KB_ACCOUNT_ID)


#: The Secrets Manager secret the chat's session ids are signed with.
SESSION_SECRET_ARN = os.environ.get("KB_SESSION_SECRET_ARN")
_SESSION_KEY: bytes | None = None


def _session_key() -> bytes:
    """The signing key, read once per container."""
    global _SESSION_KEY  # pylint: disable=global-statement
    if _SESSION_KEY is None:
        if not SESSION_SECRET_ARN:
            raise RuntimeError("KB_SESSION_SECRET_ARN is not set")
        secret = boto3.client("secretsmanager").get_secret_value(SecretId=SESSION_SECRET_ARN)
        _SESSION_KEY = secret["SecretString"].encode("utf-8")
    return _SESSION_KEY


def _signature(user_id: str, session_id: str) -> str:
    digest = hmac.new(
        _session_key(), f"{user_id}\n{session_id}".encode("utf-8"), hashlib.sha256
    ).digest()
    return base64.urlsafe_b64encode(digest).decode().rstrip("=")


def signed_session(user_id: str, session_id: str | None) -> str | None:
    """The session id the caller is given: the service's id and a signature for this caller."""
    if not session_id:
        return session_id
    return f"{session_id}.{_signature(user_id, session_id)}"


def caller_session(user_id: str, token: str | None) -> str | None:
    """The service's session id from a token signed for this caller; None for any other token.

    A conversation is continued only for the caller it was started for; any
    other value starts a new conversation.
    """
    if not isinstance(token, str) or "." not in token:
        return None
    session_id, _, given = token.rpartition(".")
    if session_id and hmac.compare_digest(_signature(user_id, session_id), given):
        return session_id
    LOGGER.info("Knowledge base session id not signed for this caller; starting a new session")
    return None


KB_CLIENT = boto3.client(
    service_name="bedrock-agent-runtime",
    region_name=KB_REGION,
    config=Config(retries={"max_attempts": 50, "mode": "adaptive"}),
)


def session_not_continued(error):
    """Whether the error is the service refusing the session id given.

    An id the service does not know, or one that has ended, is refused as a
    ValidationException; a malformed one is refused by the SDK before sending.
    """
    if isinstance(error, ParamValidationError):
        return True
    return (
        isinstance(error, ClientError)
        and error.response.get("Error", {}).get("Code") == "ValidationException"
    )


def get_kb_response(query, userId, isAdminUser, sessionId):
    if not isinstance(query, str) or not query.strip():
        return {"systemMessage": EMPTY_QUESTION_MESSAGE}
    input = {
        "input": {"text": query},
        "retrieveAndGenerateConfiguration": {
            "knowledgeBaseConfiguration": {
                "knowledgeBaseId": KB_ID,
                "modelArn": model_arn(),
                **knowledge_base_prompt_templates(),
                "retrievalConfiguration": {
                    "vectorSearchConfiguration": {
                        "filter": {"equals": {"key": "Owner", "value": userId}}
                    }
                },
            },
            "type": "KNOWLEDGE_BASE",
        },
    }
    if isAdminUser:
        LOGGER.info("Admin user, no retrieval filters")
        input["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"].pop(
            "retrievalConfiguration", None
        )
    if sessionId:
        input["sessionId"] = sessionId
    LOGGER.debug("Amazon Bedrock KB Request: %s", input)
    try:
        resp = KB_CLIENT.retrieve_and_generate(**input)
    except Exception as e:  # pylint: disable=broad-except
        if not sessionId or not session_not_continued(e):
            return failed_response(e)
        # A session that has ended, or an id that names none, starts a new one.
        LOGGER.info("Amazon Bedrock KB session not continued, starting a new one: %s", e)
        input.pop("sessionId", None)
        try:
            resp = KB_CLIENT.retrieve_and_generate(**input)
        except Exception as again:  # pylint: disable=broad-except
            return failed_response(again)
    resp.pop("ResponseMetadata", None)
    LOGGER.debug("Amazon Bedrock KB Response: %s", json.dumps(resp))
    return resp


def failed_response(error):
    """The fixed answer to a question the knowledge base could not answer.

    The error itself is logged with a reference that the answer carries.
    """
    reference = uuid.uuid4().hex
    LOGGER.warning("Amazon Bedrock KB Exception (reference %s): %s", reference, error)
    return {"systemMessage": f"{FAILED_MESSAGE} (Reference: {reference})"}


def markdown_response(kb_response):
    showContextText = True
    message = (
        kb_response.get("output", {}).get("text", {})
        or kb_response.get("systemMessage")
        or "No answer found"
    )
    markdown = message
    if showContextText:
        contextText = ""
        sourceLinks = []
        for source in kb_response.get("citations", []):
            for reference in source.get("retrievedReferences", []):
                snippet = reference.get("content", {}).get("text", "no reference text")
                callId = reference.get("metadata", {}).get("CallId")
                url = f"{callId}"
                title = callId
                contextText = (
                    f'{contextText}<br><callid href="{url}">{title}</callid><br>{snippet}\n'
                )
                sourceLinks.append(f'<callid href="{url}">{title}</callid>')
        if contextText:
            markdown = f'{markdown}\n<details><summary>Context</summary><p style="white-space: pre-line;">{contextText}</p></details>'
        if len(sourceLinks):
            markdown = f"{markdown}<br>Sources: " + ", ".join(sourceLinks)
    return markdown


def handler(event, context):
    LOGGER.debug("Received event: %s", json.dumps(event))
    query = event["arguments"]["input"]
    sessionId = event["arguments"].get("sessionId") or None
    userId = event["identity"]["username"]
    isAdminUser = False
    groups = event["identity"].get("groups")
    if groups:
        isAdminUser = "Admin" in groups
    try:
        # Read before any model call, so a key that cannot be read costs none and is
        # answered as every other failure is.
        _session_key()
    except Exception as e:  # pylint: disable=broad-except
        kb_response = failed_response(e)
        kb_response["markdown"] = markdown_response(kb_response)
        return json.dumps(kb_response)
    kb_response = get_kb_response(query, userId, isAdminUser, caller_session(userId, sessionId))
    if kb_response.get("sessionId"):
        kb_response["sessionId"] = signed_session(userId, kb_response["sessionId"])
    kb_response["markdown"] = markdown_response(kb_response)
    LOGGER.debug("Returning response: %s", json.dumps(kb_response))
    return json.dumps(kb_response)
