# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the function that manages the "LMA" custom vocabularies (no AWS calls).

What matters: a Virtual Participant's request creates only the stack's own
vocabularies and reports each one's state, nothing it does fails a stack
operation, and deleting the stack removes every vocabulary it made and nothing
else.
"""

from __future__ import annotations

import importlib.util
import re
from pathlib import Path
from unittest import mock

import pytest
import yaml
from botocore.exceptions import ClientError

ROOT = Path(__file__).resolve().parents[1]
MODULE = ROOT / "lambda_functions" / "microvm_launcher" / "addressee_vocabulary.py"


def _load():
    spec = importlib.util.spec_from_file_location("addressee_vocabulary", MODULE)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


av = _load()


def _error(code: str, message: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "op")


class FakeTranscribe:
    """In-memory vocabularies keyed by name, with Amazon Transcribe's error shapes."""

    def __init__(self, existing: dict[str, str] | None = None, refuse: set[str] | None = None):
        self.vocabularies = dict(existing or {})
        self.refuse = refuse or set()
        self.created: list[dict] = []
        self.deleted: list[str] = []

    def get_vocabulary(self, VocabularyName):
        if VocabularyName not in self.vocabularies:
            raise _error("BadRequestException", "The requested vocabulary couldn't be found.")
        return {"VocabularyState": self.vocabularies[VocabularyName]}

    def create_vocabulary(self, **request):
        if request["LanguageCode"] in self.refuse:
            raise _error("BadRequestException", "Phrase is not valid for this language.")
        self.created.append(request)
        self.vocabularies[request["VocabularyName"]] = "PENDING"
        return {"VocabularyState": "PENDING"}

    def list_vocabularies(self, NameContains, MaxResults, NextToken=None):
        names = sorted(name for name in self.vocabularies if NameContains in name)
        start = int(NextToken or 0)
        page = names[start : start + 2]
        result = {"Vocabularies": [{"VocabularyName": name} for name in page]}
        if start + 2 < len(names):
            result["NextToken"] = str(start + 2)
        return result

    def delete_vocabulary(self, VocabularyName):
        self.deleted.append(VocabularyName)
        del self.vocabularies[VocabularyName]


@pytest.fixture(autouse=True)
def _env(monkeypatch):
    monkeypatch.setenv("VOCABULARY_PREFIX", "LMA-Dev")
    monkeypatch.setenv("LMA_STACK_NAME", "LMA-Dev")


def test_a_request_creates_missing_vocabularies_with_the_acronym_and_reports_states():
    transcribe = FakeTranscribe({"LMA-Dev-addressee-en-US": "READY"})
    answer = av.lambda_handler({"languages": ["en-US", "es-US"]}, None, transcribe=transcribe)
    assert answer == {
        "vocabularies": {
            "en-US": {"name": "LMA-Dev-addressee-en-US", "state": "READY"},
            "es-US": {"name": "LMA-Dev-addressee-es-US", "state": "PENDING"},
        }
    }
    assert transcribe.created == [
        {
            "VocabularyName": "LMA-Dev-addressee-es-US",
            "LanguageCode": "es-US",
            "Phrases": ["L.M.A."],
            "Tags": [{"Key": "lma:stack-name", "Value": "LMA-Dev"}],
        }
    ]


def test_a_request_names_only_valid_language_codes():
    transcribe = FakeTranscribe()
    answer = av.lambda_handler(
        {"languages": ["en-US", "../x", "en-US", 7, "identify-language", "x" * 300]}, None, transcribe=transcribe
    )
    assert list(answer["vocabularies"]) == ["en-US"]
    assert [request["VocabularyName"] for request in transcribe.created] == ["LMA-Dev-addressee-en-US"]
    assert av.lambda_handler({"languages": "en-US"}, None, transcribe=transcribe) == {"vocabularies": {}}
    assert len(av.valid_languages([f"en-{chr(65 + i)}{chr(65 + i)}" for i in range(20)])) == av.MAX_LANGUAGES


def test_a_language_that_refuses_the_phrase_is_reported_unsupported():
    transcribe = FakeTranscribe(refuse={"ja-JP"})
    answer = av.lambda_handler({"languages": ["ja-JP"]}, None, transcribe=transcribe)
    assert answer["vocabularies"]["ja-JP"]["state"] == "UNSUPPORTED"


def test_a_concurrent_create_is_reported_pending():
    transcribe = FakeTranscribe()
    transcribe.create_vocabulary = mock.Mock(side_effect=_error("ConflictException", "already exists"))
    assert av.ensure(transcribe, "LMA-Dev", ["en-US"])["en-US"]["state"] == "PENDING"


def test_a_vocabulary_that_cannot_be_read_is_left_out():
    transcribe = FakeTranscribe()
    transcribe.get_vocabulary = mock.Mock(side_effect=_error("ThrottlingException", "slow down"))
    assert av.ensure(transcribe, "LMA-Dev", ["en-US"]) == {}


@pytest.mark.parametrize(
    ("code", "options", "languages"),
    [
        ("en-US", "", ["en-US"]),
        ("identify-language", "en-US, es-US", ["en-US", "es-US"]),
        ("identify-multiple-languages", "fr-FR,de-DE", ["fr-FR", "de-DE"]),
        ("", "", []),
    ],
)
def test_the_stack_languages_follow_its_transcribe_settings(code, options, languages):
    assert av.stack_languages(code, options) == languages


def _cfn_event(request_type: str, **properties) -> dict:
    return {
        "RequestType": request_type,
        "ResponseURL": "https://example.invalid/response",
        "StackId": "stack",
        "RequestId": "request",
        "LogicalResourceId": "AddresseeVocabularies",
        "PhysicalResourceId": "addressee-vocabularies",
        "ResourceProperties": properties,
    }


def test_the_custom_resource_prepares_the_stack_languages_on_create():
    transcribe = FakeTranscribe()
    with mock.patch.object(av, "_send_response") as send:
        av.lambda_handler(
            _cfn_event("Create", LanguageCode="identify-language", LanguageOptions="en-US,es-US"),
            None,
            transcribe=transcribe,
        )
    assert sorted(transcribe.vocabularies) == ["LMA-Dev-addressee-en-US", "LMA-Dev-addressee-es-US"]
    send.assert_called_once()


def test_the_custom_resource_deletes_every_stack_vocabulary_and_nothing_else():
    transcribe = FakeTranscribe(
        {
            "LMA-Dev-addressee-en-US": "READY",
            "LMA-Dev-addressee-es-US": "PENDING",
            "LMA-Dev-addressee-fr-FR": "FAILED",
            "customer-terms": "READY",
            "LMA-Dev2-addressee-en-US": "READY",
            "x-LMA-Dev-addressee-en-US": "READY",
        }
    )
    with mock.patch.object(av, "_send_response"):
        av.lambda_handler(_cfn_event("Delete"), None, transcribe=transcribe)
    assert sorted(transcribe.deleted) == [
        "LMA-Dev-addressee-en-US",
        "LMA-Dev-addressee-es-US",
        "LMA-Dev-addressee-fr-FR",
    ]
    assert sorted(transcribe.vocabularies) == [
        "LMA-Dev2-addressee-en-US",
        "customer-terms",
        "x-LMA-Dev-addressee-en-US",
    ]


def test_the_custom_resource_reports_success_whatever_happens():
    transcribe = FakeTranscribe()
    transcribe.list_vocabularies = mock.Mock(side_effect=_error("AccessDeniedException", "no"))
    with mock.patch.object(av, "_send_response") as send:
        av.lambda_handler(_cfn_event("Delete"), None, transcribe=transcribe)
    assert "skipped" in send.call_args.args[2]


def _template() -> dict:
    class Loader(yaml.SafeLoader):
        pass

    Loader.add_multi_constructor("!", lambda loader, suffix, node: None)
    return yaml.load((ROOT / "template.yaml").read_text(), Loader=Loader)  # noqa: S506 - SafeLoader subclass


def test_the_function_may_touch_only_the_stack_vocabularies():
    text = (ROOT / "template.yaml").read_text()
    start = text.index("  AddresseeVocabularyRole:")
    role = text[start : text.index("  AddresseeVocabularyLogGroup:")]
    assert (
        'Resource: !Sub "arn:${AWS::Partition}:transcribe:${AWS::Region}:${AWS::AccountId}'
        ':vocabulary/${LMAStackName}-addressee-*"' in role
    )
    # Only listing, which has no resource-level permission, is granted on "*".
    wildcard = role[role.index("Action: transcribe:ListVocabularies") :]
    assert wildcard.splitlines()[1].strip() == 'Resource: "*"'
    assert role.count('Resource: "*"') == 1
    resources = _template()["Resources"]
    for name in ("AddresseeVocabularyRole", "AddresseeVocabularyFunction", "AddresseeVocabularies"):
        assert resources[name]["Condition"] == "HasLauncherPackage"


def test_the_virtual_participant_may_only_invoke_the_function():
    text = (ROOT / "template.yaml").read_text()
    policy = text[text.index("PolicyName: AddresseeVocabularyPolicy") :][:400]
    assert "Action: lambda:InvokeFunction" in policy
    assert "Resource: !GetAtt AddresseeVocabularyFunction.Arn" in policy
    start = text.index("  TaskRole:")
    following = re.search(r"\n  [A-Za-z0-9]+:\n    Type:", text[start + 1 :])
    task_role = text[start : start + 1 + following.start()]
    assert "AddresseeVocabularyPolicy" in task_role
    assert "transcribe:CreateVocabulary" not in task_role
