# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the transcript knowledge-base query resolver's choice of model.

The model is read per request from the Amazon Bedrock Models section, and is the
shipped default in ``setting_defaults.json`` when the section does not name one.
"""

from __future__ import annotations

import importlib.util
import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("KB_ACCOUNT_ID", "123456789012")

HERE = Path(__file__).resolve().parent
LAYER = HERE.parents[1] / "lambda_layers" / "configuration_layer"
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))

from lma_config import parameters  # noqa: E402


def _load_module():
    spec = importlib.util.spec_from_file_location("query_kb_index", HERE / "index.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load_module()


@pytest.fixture(autouse=True)
def session_key(monkeypatch):
    """The signing key, without Secrets Manager."""
    monkeypatch.setattr(index, "_SESSION_KEY", b"test-signing-key")


class _Store:
    def __init__(self, values):
        self.values = values

    def get_section(self, _name):
        return SimpleNamespace(values=self.values)


@pytest.fixture()
def store(monkeypatch):
    def install(values):
        monkeypatch.setattr(parameters, "_SHARED_STORE", _Store(values))

    return install


def test_the_configured_model_is_used(store) -> None:
    store({"summaryModelId": "global.anthropic.claude-sonnet-4-6"})
    assert index.model_arn() == (
        f"arn:aws:bedrock:{index.KB_REGION}:123456789012:inference-profile/"
        "global.anthropic.claude-sonnet-4-6"
    )


def test_without_a_configured_model_the_shipped_default_is_used(store) -> None:
    store({})
    shipped = parameters.shipped_setting_defaults()["language_models"]["summaryModelId"]
    assert index.model_arn().endswith(f"inference-profile/{shipped}")


def test_the_model_is_read_for_each_request(store) -> None:
    store({"summaryModelId": "us.anthropic.claude-opus-4-6-v1"})
    first = index.model_arn()
    store({"summaryModelId": "us.anthropic.claude-sonnet-4-6"})
    assert first != index.model_arn()


def test_the_query_sends_generation_and_orchestration_prompts(store, monkeypatch) -> None:
    """Claude 5.5 models are refused by RetrieveAndGenerate without both prompts."""
    store({"summaryModelId": "global.anthropic.claude-sonnet-5-5"})
    sent = {}

    class _KB:
        def retrieve_and_generate(self, **kwargs):
            sent.update(kwargs)
            return {"output": {"text": "ok"}, "citations": []}

    monkeypatch.setattr(index, "KB_CLIENT", _KB())
    index.get_kb_response("what was decided?", "u1", True, None)
    kb = sent["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"]
    assert (
        "$search_results$" in kb["generationConfiguration"]["promptTemplate"]["textPromptTemplate"]
    )
    assert "$query$" in kb["orchestrationConfiguration"]["promptTemplate"]["textPromptTemplate"]


def _sent_by(handler_identity, store, monkeypatch) -> dict:
    store({})
    sent = {}

    class _KB:
        def retrieve_and_generate(self, **kwargs):
            sent.update(kwargs)
            return {"output": {"text": "ok"}, "citations": []}

    monkeypatch.setattr(index, "KB_CLIENT", _KB())
    index.handler({"arguments": {"input": "what was decided?"}, "identity": handler_identity}, None)
    return sent["retrieveAndGenerateConfiguration"]["knowledgeBaseConfiguration"]


def test_a_user_searches_only_the_meetings_they_own(store, monkeypatch) -> None:
    """The Owner key the summary step writes on each document (getKBMetadata)."""
    kb = _sent_by({"username": "user-1", "groups": []}, store, monkeypatch)
    assert kb["retrievalConfiguration"]["vectorSearchConfiguration"]["filter"] == {
        "equals": {"key": "Owner", "value": "user-1"}
    }


def test_a_user_in_another_group_still_searches_only_their_own(store, monkeypatch) -> None:
    kb = _sent_by({"username": "user-1", "groups": ["Readers"]}, store, monkeypatch)
    assert kb["retrievalConfiguration"]["vectorSearchConfiguration"]["filter"] == {
        "equals": {"key": "Owner", "value": "user-1"}
    }


def test_an_admin_searches_every_meeting(store, monkeypatch) -> None:
    """As an Admin reads every meeting on the meetings list."""
    kb = _sent_by({"username": "admin-1", "groups": ["Admin"]}, store, monkeypatch)
    assert "retrievalConfiguration" not in kb


class _FailingKB:
    """A knowledge base that refuses requests with the error given."""

    def __init__(self, error, refuse_sessions_only=False):
        self.error = error
        self.refuse_sessions_only = refuse_sessions_only
        self.requests = []

    def retrieve_and_generate(self, **kwargs):
        self.requests.append(kwargs)
        if self.refuse_sessions_only and "sessionId" not in kwargs:
            return {
                "output": {"text": "ok"},
                "citations": [],
                "sessionId": "new-session",
                "ResponseMetadata": {"RequestId": "r-1", "HTTPStatusCode": 200},
            }
        raise self.error


def _answer(monkeypatch, store, kb, query="what was decided?", session_id=None) -> dict:
    store({})
    monkeypatch.setattr(index, "KB_CLIENT", kb)
    arguments = {"input": query, "sessionId": session_id}
    identity = {"username": "user-1", "groups": []}
    return json.loads(index.handler({"arguments": arguments, "identity": identity}, None))


def test_a_failed_query_returns_a_fixed_message_without_the_error_text(store, monkeypatch) -> None:
    kb = _FailingKB(RuntimeError("detail from the service, request id r-123"))
    answer = _answer(monkeypatch, store, kb)
    assert answer["systemMessage"].startswith(index.FAILED_MESSAGE)
    assert "detail from the service" not in answer["markdown"]
    assert "r-123" not in answer["markdown"]


def _client_error(code):
    from botocore.exceptions import ClientError

    return ClientError({"Error": {"Code": code, "Message": "m"}}, "RetrieveAndGenerate")


def test_a_session_that_is_not_continued_starts_a_new_one(store, monkeypatch) -> None:
    from botocore.exceptions import ParamValidationError

    for error in (_client_error("ValidationException"), ParamValidationError(report="short")):
        kb = _FailingKB(error, refuse_sessions_only=True)
        answer = _answer(
            monkeypatch, store, kb, session_id=index.signed_session("user-1", "ended-session")
        )
        assert answer["markdown"] == "ok"
        assert answer["sessionId"] == index.signed_session("user-1", "new-session")
        assert "ResponseMetadata" not in answer
        assert [r.get("sessionId") for r in kb.requests] == ["ended-session", None]


def test_a_failure_other_than_the_session_is_not_retried_without_it(store, monkeypatch) -> None:
    for error in (_client_error("ThrottlingException"), RuntimeError("other")):
        kb = _FailingKB(error, refuse_sessions_only=True)
        answer = _answer(
            monkeypatch, store, kb, session_id=index.signed_session("user-1", "live-session")
        )
        assert answer["systemMessage"].startswith(index.FAILED_MESSAGE)
        assert [r.get("sessionId") for r in kb.requests] == ["live-session"]


def test_an_empty_question_is_not_sent(store, monkeypatch) -> None:
    kb = _FailingKB(RuntimeError("not sent"))
    answer = _answer(monkeypatch, store, kb, query="   ")
    assert answer["systemMessage"] == index.EMPTY_QUESTION_MESSAGE
    assert kb.requests == []


class _AnsweringKB:
    def __init__(self):
        self.requests = []

    def retrieve_and_generate(self, **kwargs):
        self.requests.append(kwargs)
        return {
            "output": {"text": "ok"},
            "citations": [],
            "sessionId": kwargs.get("sessionId") or "s-new",
        }


def test_the_session_id_returned_is_signed_for_the_caller(store, monkeypatch) -> None:
    kb = _AnsweringKB()
    answer = _answer(monkeypatch, store, kb)
    assert answer["sessionId"] == index.signed_session("user-1", "s-new")
    assert index.caller_session("user-1", answer["sessionId"]) == "s-new"
    assert index.caller_session("user-2", answer["sessionId"]) is None


def test_a_session_is_continued_only_with_the_callers_own_signed_id(store, monkeypatch) -> None:
    kb = _AnsweringKB()
    _answer(monkeypatch, store, kb, session_id=index.signed_session("user-1", "s-1"))
    assert kb.requests[-1].get("sessionId") == "s-1"
    for token in (
        index.signed_session("user-2", "s-1"),  # issued to someone else
        "s-1",  # the service's id alone
        "s-1.not-a-signature",
        "",
        None,
    ):
        _answer(monkeypatch, store, kb, session_id=token)
        assert "sessionId" not in kb.requests[-1], token


def test_the_signature_covers_the_caller_and_the_session() -> None:
    assert index.signed_session("a", "s") != index.signed_session("b", "s")
    assert index.signed_session("a", "s") != index.signed_session("a", "t")
    assert index.signed_session("a", None) is None


def test_the_key_is_read_once_and_a_missing_key_costs_no_model_call(store, monkeypatch) -> None:
    reads = []

    class _Secrets:
        def get_secret_value(self, SecretId):
            reads.append(SecretId)
            return {"SecretString": "k"}

    monkeypatch.setattr(index, "_SESSION_KEY", None)
    monkeypatch.setattr(index, "SESSION_SECRET_ARN", "arn:secret")
    monkeypatch.setattr(index.boto3, "client", lambda name, **_: _Secrets())
    assert index._session_key() == b"k" and index._session_key() == b"k"
    assert reads == ["arn:secret"]

    monkeypatch.setattr(index, "_SESSION_KEY", None)
    monkeypatch.setattr(index, "SESSION_SECRET_ARN", None)
    kb = _AnsweringKB()
    answer = _answer(monkeypatch, store, kb)
    assert answer["systemMessage"].startswith(index.FAILED_MESSAGE)
    assert kb.requests == []
