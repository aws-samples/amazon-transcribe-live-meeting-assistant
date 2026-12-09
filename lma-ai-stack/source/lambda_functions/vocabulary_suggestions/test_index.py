# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The vocabulary suggestions function's plumbing: the pass, and the Admin's decisions.

What a caller depends on: the pass runs only while the setting is on (or when an
operator asks), makes no model call for a short meeting, makes one metered call
otherwise and stores what pure.select keeps as pending, merged by term; only an
Admin may list, accept or reject; accepting validates each phrase, refuses a
vocabulary of another language or one that is being updated, and sends Amazon
Transcribe one update whose file keeps every existing row; rejecting remembers
the pair as a digest only.

No AWS: the module's clients are built at import time and replaced here.
"""

from __future__ import annotations

import importlib.util
import io
import json
import os
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

import pytest
from botocore.exceptions import ClientError

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("EVENT_SOURCING_TABLE", "lma-call-events")
os.environ.setdefault("VOCABULARY_FILES_BUCKET", "lma-configuration-bucket")

HERE = Path(__file__).resolve().parent


def _load():
    sys.path.insert(0, str(HERE))
    sys.path.insert(0, str(HERE.parents[1] / "lambda_layers" / "configuration_layer"))
    spec = importlib.util.spec_from_file_location("vocabulary_suggestions_index", HERE / "index.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load()
pure = index.pure

CALL_ID = "meeting-1"
ADMIN = {
    "username": "admin",
    "claims": {"email": "admin@example.com", "cognito:groups": ["Admin"]},
    "groups": ["Admin"],
}
USER = {
    "username": "user",
    "claims": {"email": "user@example.com", "cognito:groups": ["User"]},
    "groups": ["User"],
}
SPEECH = (
    "We moved the billing service onto cube and eighties last quarter and it went well. " * 12
).strip()
EXISTING_FILE = (
    "Phrase\tSoundsLike\tDisplayAs\nLos-Angeles\t\tLos Angeles\nkubectl\tkube-control\t\n"
)


class FakeDynamo:
    """The meetings table, held as plain items keyed by (PK, SK)."""

    def __init__(self):
        self.items = {}
        self.puts = []
        self.deletes = []

    def add(self, item):
        self.items[(item["PK"], item["SK"])] = item

    def get_item(self, **kwargs):
        key = kwargs["Key"]
        item = self.items.get((key["PK"]["S"], key["SK"]["S"]))
        return {"Item": index._typed(item)} if item else {}

    def query(self, **kwargs):
        values = kwargs["ExpressionAttributeValues"]
        pk = values[":pk"]["S"]
        prefix = values.get(":prefix", {}).get("S", "")
        found = [
            index._typed(item)
            for (item_pk, item_sk), item in sorted(self.items.items())
            if item_pk == pk and item_sk.startswith(prefix)
        ]
        return {"Items": found}

    def put_item(self, **kwargs):
        item = index._plain(kwargs["Item"])
        condition = kwargs.get("ConditionExpression")
        if condition:
            held = self.items.get((item["PK"], item["SK"]))
            values = {
                k: index._plain({"v": v})["v"]
                for k, v in kwargs.get("ExpressionAttributeValues", {}).items()
            }
            if condition == "attribute_not_exists(PK) OR ExpiresAfter < :now":
                # Absent, or lapsed: the update lock, and a new pending row.
                ok = held is None or float(held["ExpiresAfter"]) < float(values[":now"])
            elif condition == "attribute_not_exists(PK) OR ExpiresAfter <= :now":
                # A new pending row: absent, or expired as _live reads it.
                ok = held is None or float(held["ExpiresAfter"]) <= float(values[":now"])
            elif condition == "Revision = :revision":
                ok = held is not None and held.get("Revision") == values[":revision"]
            elif condition == "attribute_exists(PK) AND attribute_not_exists(Revision)":
                ok = held is not None and "Revision" not in held
            else:
                raise AssertionError(f"unexpected condition {condition}")
            if not ok:
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "held"}},
                    "PutItem",
                )
        self.puts.append(item)
        self.add(item)
        return {}

    def delete_item(self, **kwargs):
        key = (kwargs["Key"]["PK"]["S"], kwargs["Key"]["SK"]["S"])
        condition = kwargs.get("ConditionExpression")
        if condition:
            held = self.items.get(key)
            if condition == "Revision = :revision":
                wanted = index._plain(kwargs["ExpressionAttributeValues"])[":revision"]
                ok = held is not None and held.get("Revision") == wanted
            elif condition == "attribute_not_exists(Revision)":
                ok = held is None or "Revision" not in held
            else:
                raise AssertionError(f"unexpected condition {condition}")
            if not ok:
                raise ClientError(
                    {"Error": {"Code": "ConditionalCheckFailedException", "Message": "changed"}},
                    "DeleteItem",
                )
        self.deletes.append(key)
        self.items.pop(key, None)
        return {}


class FakeBedrock:
    def __init__(self, answer):
        self.answer = answer
        self.calls = []

    def converse(self, **kwargs):
        self.calls.append(kwargs)
        return {
            "output": {"message": {"content": [{"text": json.dumps(self.answer)}]}},
            "usage": {"inputTokens": 1200, "outputTokens": 80},
        }


class FakeTranscribe:
    def __init__(self, vocabularies=None):
        self.vocabularies = vocabularies or {}
        self.updates = []

    def get_vocabulary(self, VocabularyName):  # noqa: N803 - boto3's own argument name
        if VocabularyName not in self.vocabularies:
            raise ClientError(
                {"Error": {"Code": "NotFoundException", "Message": "no"}}, "GetVocabulary"
            )
        info = dict(self.vocabularies[VocabularyName])
        info.setdefault("VocabularyName", VocabularyName)
        info.setdefault("DownloadUri", f"https://transcribe.example/{VocabularyName}.txt")
        info.setdefault("LastModifiedTime", datetime(2026, 12, 1, tzinfo=timezone.utc))
        return info

    def update_vocabulary(self, **kwargs):
        self.updates.append(kwargs)
        return {"VocabularyName": kwargs["VocabularyName"], "VocabularyState": "PENDING"}


class FakeS3:
    def __init__(self):
        self.objects = {}

    def put_object(self, **kwargs):
        self.objects[(kwargs["Bucket"], kwargs["Key"])] = kwargs["Body"].decode("utf-8")
        return {}


@pytest.fixture
def world(monkeypatch):
    settings = {
        ("transcription", "vocabularySuggestions"): True,
        ("transcription", "customVocabularyName"): "lma-terms",
        ("transcription", "languageCode"): "en-US",
        ("language_models", "meetingAssistModelId"): "global.anthropic.claude-haiku-5-5",
    }
    dynamo = FakeDynamo()
    bedrock = FakeBedrock(
        {
            "suggestions": [
                {
                    "heard": "cube and eighties",
                    "term": "Kubernetes",
                    "phrase": "Kubernetes",
                    "reason": "container platform",
                }
            ]
        }
    )
    transcribe = FakeTranscribe(
        {"lma-terms": {"LanguageCode": "en-US", "VocabularyState": "READY", "File": EXISTING_FILE}}
    )
    s3 = FakeS3()
    metered = []
    audited = []

    def read_setting(section, setting, default=None, **_kwargs):
        return settings.get((section, setting), default)

    def urlopen(uri, timeout):  # pylint: disable=unused-argument
        name = uri.rsplit("/", 1)[-1][: -len(".txt")]
        return io.BytesIO(transcribe.vocabularies[name].get("File", "").encode("utf-8"))

    monkeypatch.setattr(index, "read_setting", read_setting)
    monkeypatch.setattr(index, "resolve_model_id", lambda model_id, region=None: model_id)
    monkeypatch.setattr(index, "dynamodb", dynamo)
    monkeypatch.setattr(index, "bedrock", bedrock)
    monkeypatch.setattr(index, "transcribe", transcribe)
    monkeypatch.setattr(index, "s3", s3)
    monkeypatch.setattr(index.urllib.request, "urlopen", urlopen)
    monkeypatch.setattr(index.METERING, "record", lambda *args, **kwargs: metered.append(args))
    monkeypatch.setattr(
        index.lma_admin_audit, "record", lambda *args, **kwargs: audited.append((args, kwargs))
    )

    class World:
        pass

    w = World()
    w.settings, w.dynamo, w.bedrock, w.transcribe, w.s3 = settings, dynamo, bedrock, transcribe, s3
    w.metered, w.audited = metered, audited
    return w


def add_meeting(world, speech=SPEECH, **extra):
    world.dynamo.add({"PK": f"c#{CALL_ID}", "SK": f"c#{CALL_ID}", "CallId": CALL_ID, **extra})
    world.dynamo.add(
        {
            "PK": f"trs#{CALL_ID}",
            "SK": "0001#AGENT",
            "Channel": "AGENT",
            "Transcript": speech,
            "StartTime": 1,
            "IsPartial": False,
        }
    )


def pending(world):
    return [item for (pk, _sk), item in world.dynamo.items.items() if pk == index.PENDING_PK]


def run(world, trigger="meeting-end"):
    return index.handler({"CallId": CALL_ID, "Trigger": trigger}, None)


# ── the pass ────────────────────────────────────────────────────────────────


def test_the_pass_does_nothing_while_the_setting_is_off(world) -> None:
    world.settings[("transcription", "vocabularySuggestions")] = False
    add_meeting(world)
    result = run(world)
    assert result["Message"] == "vocabulary suggestions are off"
    assert world.bedrock.calls == [] and pending(world) == []


def test_an_operator_may_run_the_pass_whatever_the_setting(world) -> None:
    world.settings[("transcription", "vocabularySuggestions")] = False
    add_meeting(world)
    assert run(world, trigger="on-demand")["Stored"] == 1
    assert len(world.bedrock.calls) == 1


def test_a_short_meeting_is_not_read(world) -> None:
    add_meeting(world, speech="cube and eighties is great " * 5)
    result = run(world)
    assert "too short" in result["Message"]
    assert world.bedrock.calls == [] and world.metered == []


def test_one_metered_call_stores_each_kept_suggestion_as_pending(world) -> None:
    expires = int(time.time()) + 5 * 86400
    add_meeting(world, ExpiresAfter=expires)
    result = run(world)
    assert result == {"Success": True, "Message": "1 new and 0 repeated", "Stored": 1}
    assert len(world.bedrock.calls) == 1
    assert world.bedrock.calls[0]["modelId"] == "global.anthropic.claude-haiku-5-5"
    [(call_id, context, service, usage)] = world.metered
    assert (call_id, context, service) == (
        CALL_ID,
        "VocabularySuggestions",
        "bedrock/global.anthropic.claude-haiku-5-5",
    )
    assert usage["inputTokens"] == 1200
    [item] = pending(world)
    assert item["SK"] == f"en-US#{pure.term_key('Kubernetes')}"
    assert (item["Term"], item["Phrase"], item["HeardAs"], item["Meetings"]) == (
        "Kubernetes",
        "Kubernetes",
        ["cube and eighties"],
        [CALL_ID],
    )
    # Never kept past the meeting it came from.
    assert item["ExpiresAfter"] == expires


def test_a_pending_suggestion_expires_after_thirty_days_at_most(world) -> None:
    add_meeting(world)
    run(world)
    [item] = pending(world)
    assert item["ExpiresAfter"] <= time.time() + index.PENDING_DAYS * 86400 + 5


def test_a_term_another_meeting_suggests_is_merged_into_the_pending_one(world) -> None:
    suggestion_id = f"en-US#{pure.term_key('Kubernetes')}"
    world.dynamo.add(
        {
            "PK": index.PENDING_PK,
            "SK": suggestion_id,
            "SuggestionId": suggestion_id,
            "LanguageCode": "en-US",
            "Term": "Kubernetes",
            "Phrase": "Kubernetes",
            "HeardAs": ["onto cube"],
            "Meetings": ["meeting-0"],
            "SuggestedCount": 1,
        }
    )
    add_meeting(world)
    assert run(world)["Message"] == "0 new and 1 repeated"
    [item] = pending(world)
    assert item["HeardAs"] == ["onto cube", "cube and eighties"]
    assert item["Meetings"] == ["meeting-0", CALL_ID]
    assert item["SuggestedCount"] == 2
    assert item["Term"] == "Kubernetes"


def test_a_meeting_read_again_is_not_counted_twice(world) -> None:
    add_meeting(world)
    run(world)
    world.bedrock.answer = {"suggestions": [{"heard": "onto cube", "term": "kubernetes"}]}
    assert run(world, trigger="on-demand")["Message"] == "0 new and 1 repeated"
    [item] = pending(world)
    assert item["HeardAs"] == ["cube and eighties", "onto cube"]
    assert item["Meetings"] == [CALL_ID]
    assert item["SuggestedCount"] == 1


def _write_between_read_and_write(world, monkeypatch, change, times=1):
    """Make another writer change the pending row just after each of the first reads."""
    read = index.read_pending
    reads = []

    def read_then_change(suggestion_id):
        found = read(suggestion_id)
        reads.append(suggestion_id)
        if len(reads) <= times:
            change(suggestion_id)
        return found

    monkeypatch.setattr(index, "read_pending", read_then_change)
    return reads


def test_a_term_another_pass_wrote_meanwhile_keeps_both_meetings(world, monkeypatch) -> None:
    suggestion_id = f"en-US#{pure.term_key('Kubernetes')}"
    world.dynamo.add(
        {
            "PK": index.PENDING_PK,
            "SK": suggestion_id,
            "Term": "Kubernetes",
            "Phrase": "Kubernetes",
            "HeardAs": ["onto cube"],
            "Meetings": ["meeting-0"],
            "SuggestedCount": 1,
            "Revision": 1,
        }
    )

    def other_pass(key):
        row = dict(world.dynamo.items[(index.PENDING_PK, key)])
        row.update(
            HeardAs=row["HeardAs"] + ["kube ernetes"],
            Meetings=row["Meetings"] + ["meeting-2"],
            SuggestedCount=2,
            Revision=2,
        )
        world.dynamo.add(row)

    reads = _write_between_read_and_write(world, monkeypatch, other_pass)
    add_meeting(world)
    assert run(world)["Message"] == "0 new and 1 repeated"
    assert len(reads) == 2
    [item] = pending(world)
    assert item["HeardAs"] == ["onto cube", "kube ernetes", "cube and eighties"]
    assert item["Meetings"] == ["meeting-0", "meeting-2", CALL_ID]
    assert item["SuggestedCount"] == 3
    assert item["Revision"] == 3


def test_a_new_term_another_pass_added_meanwhile_is_merged_not_replaced(world, monkeypatch) -> None:
    def other_pass(key):
        world.dynamo.add(
            {
                "PK": index.PENDING_PK,
                "SK": key,
                "Term": "Kubernetes",
                "Phrase": "Kubernetes",
                "HeardAs": ["kube ernetes"],
                "Meetings": ["meeting-2"],
                "SuggestedCount": 1,
                "Revision": 1,
                "ExpiresAfter": int(time.time()) + 86400,
            }
        )

    _write_between_read_and_write(world, monkeypatch, other_pass)
    add_meeting(world)
    assert run(world)["Message"] == "0 new and 1 repeated"
    [item] = pending(world)
    assert item["HeardAs"] == ["kube ernetes", "cube and eighties"]
    assert item["Meetings"] == ["meeting-2", CALL_ID]
    assert item["SuggestedCount"] == 2


def test_a_row_expired_this_second_is_replaced_by_a_new_suggestion(world) -> None:
    suggestion_id = f"en-US#{pure.term_key('Kubernetes')}"
    world.dynamo.add(
        {
            "PK": index.PENDING_PK,
            "SK": suggestion_id,
            "Term": "Kubernetes",
            "HeardAs": ["onto cube"],
            "Meetings": ["meeting-0"],
            "Revision": 3,
            # Expired as read (whole seconds), within the current second.
            "ExpiresAfter": int(time.time()),
        }
    )
    add_meeting(world)
    assert run(world)["Message"] == "1 new and 0 repeated"
    [item] = pending(world)
    assert item["Meetings"] == [CALL_ID] and item["Revision"] == 1


def test_a_row_without_a_revision_is_updated_and_given_one(world) -> None:
    suggestion_id = f"en-US#{pure.term_key('Kubernetes')}"
    world.dynamo.add(
        {
            "PK": index.PENDING_PK,
            "SK": suggestion_id,
            "Term": "Kubernetes",
            "HeardAs": ["onto cube"],
        }
    )
    add_meeting(world)
    assert run(world)["Message"] == "0 new and 1 repeated"
    [item] = pending(world)
    assert item["Revision"] == 1 and item["HeardAs"] == ["onto cube", "cube and eighties"]


def test_a_row_that_keeps_changing_is_given_up_without_failing_the_pass(world, monkeypatch) -> None:
    counter = {"n": 0}

    def other_pass(key):
        counter["n"] += 1
        world.dynamo.add(
            {
                "PK": index.PENDING_PK,
                "SK": key,
                "Term": "Kubernetes",
                "HeardAs": ["kube ernetes"],
                "Meetings": [f"meeting-{counter['n']}"],
                "Revision": 100 + counter["n"],
                "ExpiresAfter": int(time.time()) + 86400,
            }
        )

    reads = _write_between_read_and_write(
        world, monkeypatch, other_pass, times=index.STORE_ATTEMPTS
    )
    add_meeting(world)
    result = run(world)
    assert result["Success"] is True and result["Stored"] == 0
    assert len(reads) == index.STORE_ATTEMPTS
    [item] = pending(world)
    assert CALL_ID not in item["Meetings"]


def test_a_pair_rejected_while_the_model_call_runs_is_not_written_back(world, monkeypatch) -> None:
    add_meeting(world)
    answer = index.call_bedrock

    def call_then_reject(prompt, call_id):
        text = answer(prompt, call_id)
        pair = pure.pair_key("en-US", "cube and eighties", "Kubernetes")
        world.dynamo.add({"PK": index.REJECTED_PK, "SK": f"en-US#{pair}", "PairKey": pair})
        return text

    monkeypatch.setattr(index, "call_bedrock", call_then_reject)
    assert run(world)["Stored"] == 0
    assert pending(world) == []


def test_a_term_already_in_the_configured_vocabulary_is_not_suggested(world) -> None:
    world.transcribe.vocabularies["lma-terms"]["File"] = "Phrase\tDisplayAs\nKubernetes\t\n"
    add_meeting(world)
    assert run(world)["Stored"] == 0
    assert pending(world) == []


def test_a_rejected_pair_is_not_suggested_again(world) -> None:
    add_meeting(world)
    pair = pure.pair_key("en-US", "cube and eighties", "Kubernetes")
    world.dynamo.add({"PK": index.REJECTED_PK, "SK": f"en-US#{pair}", "PairKey": pair})
    assert run(world)["Stored"] == 0


def test_no_new_term_is_added_past_the_pending_limit(world, monkeypatch) -> None:
    monkeypatch.setattr(index, "MAX_PENDING", 1)
    world.dynamo.add(
        {
            "PK": index.PENDING_PK,
            "SK": "en-US#" + "0" * 32,
            "LanguageCode": "en-US",
            "Term": "Other",
        }
    )
    add_meeting(world)
    assert run(world)["Stored"] == 0


def test_with_language_identification_the_meetings_detected_language_is_used(world) -> None:
    world.settings[("transcription", "languageCode")] = "identify-language"
    add_meeting(world, DetectedLanguages=["en-GB"])
    run(world)
    [item] = pending(world)
    assert item["LanguageCode"] == "en-GB"
    assert "en-GB" in world.bedrock.calls[0]["messages"][0]["content"][0]["text"]


def test_with_language_identification_and_no_detected_language_nothing_is_read(world) -> None:
    world.settings[("transcription", "languageCode")] = "identify-multiple-languages"
    add_meeting(world)
    assert run(world)["Message"] == "the meeting's language is not known"
    assert world.bedrock.calls == []


def test_a_failed_pass_is_reported_without_raising(world, monkeypatch) -> None:
    add_meeting(world)
    monkeypatch.setattr(
        index, "call_bedrock", lambda *_a: (_ for _ in ()).throw(RuntimeError("boom"))
    )
    assert run(world) == {
        "Success": False,
        "Message": "could not suggest vocabulary terms just now",
    }


# ── the Admin's operations ──────────────────────────────────────────────────


def appsync(field, identity=ADMIN, **arguments):
    return index.handler(
        {"info": {"fieldName": field}, "identity": identity, "arguments": arguments}, None
    )


@pytest.mark.parametrize(
    "field, arguments",
    [
        ("listVocabularySuggestions", {}),
        (
            "acceptVocabularySuggestions",
            {"input": {"Items": [{"SuggestionId": "en-US#" + "0" * 32}]}},
        ),
        ("rejectVocabularySuggestions", {"input": {"SuggestionIds": ["en-US#" + "0" * 32]}}),
    ],
)
@pytest.mark.parametrize(
    "identity", [USER, {"groups": ["Participant"]}, {}], ids=["user", "participant", "none"]
)
def test_only_an_admin_may_list_accept_or_reject(world, field, arguments, identity) -> None:
    with pytest.raises(index.Refused):
        appsync(field, identity=identity, **arguments)


def seeded(world, term="Kubernetes", phrase="Kubernetes", display="", language="en-US"):
    suggestion_id = f"{language}#{pure.term_key(term)}"
    world.dynamo.add(
        {
            "PK": index.PENDING_PK,
            "SK": suggestion_id,
            "SuggestionId": suggestion_id,
            "LanguageCode": language,
            "Term": term,
            "Phrase": phrase,
            "DisplayAs": display or None,
            "HeardAs": ["cube and eighties"],
            "SuggestedCount": 2,
            "LastSuggestedAt": "2026-12-04T10:00:00.000Z",
        }
    )
    return suggestion_id


def test_the_list_names_the_configured_vocabulary_and_the_pending_suggestions(world) -> None:
    suggestion_id = seeded(world)
    answer = appsync("listVocabularySuggestions")
    assert answer["Enabled"] is True
    assert answer["ConfiguredVocabulary"] == "lma-terms"
    assert answer["Vocabulary"]["State"] == "READY"
    assert answer["Vocabulary"]["LastModifiedTime"] == "2026-12-01T00:00:00.000Z"
    assert answer["Problem"] is None
    [suggestion] = answer["Suggestions"]
    assert suggestion["SuggestionId"] == suggestion_id
    assert suggestion["HeardAs"] == ["cube and eighties"]


def test_the_list_says_how_to_create_a_vocabulary_when_none_is_configured(world) -> None:
    world.settings[("transcription", "customVocabularyName")] = ""
    answer = appsync("listVocabularySuggestions")
    assert "Create one in Amazon Transcribe" in answer["Problem"]


def test_the_list_says_when_the_configured_vocabulary_does_not_exist(world) -> None:
    world.settings[("transcription", "customVocabularyName")] = "missing"
    assert "does not exist" in appsync("listVocabularySuggestions")["Problem"]


def accept(**input_):
    return appsync("acceptVocabularySuggestions", input=input_)


def test_accepting_adds_the_phrase_in_one_update_that_keeps_every_existing_row(world) -> None:
    kube = seeded(world)
    aws = seeded(world, term="AWS", phrase="A.W.S.", display="AWS")
    result = accept(Items=[{"SuggestionId": kube}, {"SuggestionId": aws}])
    assert result["Success"] is True
    assert result["VocabularyState"] == "PENDING"
    assert [o["Applied"] for o in result["Outcomes"]] == [True, True]
    [update] = world.transcribe.updates
    assert update == {
        "VocabularyName": "lma-terms",
        "LanguageCode": "en-US",
        "VocabularyFileUri": "s3://lma-configuration-bucket/vocabulary-files/lma-terms.txt",
    }
    text = world.s3.objects[("lma-configuration-bucket", "vocabulary-files/lma-terms.txt")]
    assert text.splitlines() == [
        "Phrase\tSoundsLike\tDisplayAs",
        "Los-Angeles\t\tLos Angeles",
        "kubectl\tkube-control\t",
        "Kubernetes\t\t",
        "A.W.S.\t\tAWS",
    ]
    assert pending(world) == []
    [(args, kwargs)] = world.audited
    assert args[:3] == ("vocabulary.accept_suggestions", "lma-terms", "admin@example.com")
    assert kwargs["details"]["Added"] == 2


def test_the_admins_edit_of_phrase_and_display_form_is_what_is_added(world) -> None:
    kube = seeded(world)
    accept(Items=[{"SuggestionId": kube, "Phrase": "Kubernetes", "DisplayAs": "K8s"}])
    text = world.s3.objects[("lma-configuration-bucket", "vocabulary-files/lma-terms.txt")]
    assert "Kubernetes\t\tK8s" in text.splitlines()


def test_a_phrase_transcribe_would_refuse_is_not_added(world) -> None:
    kube = seeded(world)
    result = accept(Items=[{"SuggestionId": kube, "Phrase": "Kuber netes"}])
    assert result["Success"] is False
    assert "spaces" in result["Outcomes"][0]["Message"]
    assert world.transcribe.updates == [] and len(pending(world)) == 1


def test_a_suggestion_for_another_language_is_not_added(world) -> None:
    german = seeded(world, language="de-DE")
    result = accept(Items=[{"SuggestionId": german}])
    assert "de-DE" in result["Outcomes"][0]["Message"] and result["Outcomes"][0]["Applied"] is False
    assert world.transcribe.updates == []


def test_only_the_configured_vocabulary_is_updated_whatever_the_request_names(world) -> None:
    world.transcribe.vocabularies["other-terms"] = {
        "LanguageCode": "en-US",
        "VocabularyState": "READY",
        "File": "",
    }
    result = accept(VocabularyName="other-terms", Items=[{"SuggestionId": seeded(world)}])
    assert result["VocabularyName"] == "lma-terms"
    assert [update["VocabularyName"] for update in world.transcribe.updates] == ["lma-terms"]


def test_the_configured_vocabulary_of_the_suggestions_language_is_updated(world) -> None:
    world.settings[("transcription", "customVocabularyName")] = "german-terms"
    world.transcribe.vocabularies["german-terms"] = {
        "LanguageCode": "de-DE",
        "VocabularyState": "READY",
        "File": "",
    }
    german = seeded(world, language="de-DE")
    result = accept(Items=[{"SuggestionId": german}])
    assert result["Success"] is True
    assert world.transcribe.updates[0]["LanguageCode"] == "de-DE"


def test_a_vocabulary_being_updated_is_not_updated_again(world) -> None:
    world.transcribe.vocabularies["lma-terms"]["VocabularyState"] = "PENDING"
    with pytest.raises(index.BadRequest, match="being updated"):
        accept(Items=[{"SuggestionId": seeded(world)}])


def test_without_a_configured_vocabulary_the_admin_is_told_how_to_make_one(world) -> None:
    world.settings[("transcription", "customVocabularyName")] = ""
    with pytest.raises(index.BadRequest, match="create one in Amazon Transcribe"):
        accept(Items=[{"SuggestionId": seeded(world)}])


def test_a_phrase_already_in_the_vocabulary_settles_the_suggestion_without_an_update(world) -> None:
    world.transcribe.vocabularies["lma-terms"]["File"] = "Phrase\tDisplayAs\nKubernetes\t\n"
    result = accept(Items=[{"SuggestionId": seeded(world)}])
    assert result["Outcomes"][0]["Message"] == "already in lma-terms"
    assert world.transcribe.updates == [] and pending(world) == []


def test_an_update_that_would_pass_the_size_limit_is_refused(world) -> None:
    world.transcribe.vocabularies["lma-terms"]["File"] = "Phrase\n" + "\n".join(
        "a" * 250 + chr(97 + i % 26) * 3 + f"-{'b' * (i % 7 + 1)}" for i in range(200)
    )
    with pytest.raises(index.BadRequest, match="limit"):
        accept(Items=[{"SuggestionId": seeded(world)}])
    assert world.transcribe.updates == []


def test_a_refused_update_keeps_the_suggestions_pending(world, monkeypatch) -> None:
    def refuse(**_kwargs):
        raise ClientError(
            {"Error": {"Code": "BadRequestException", "Message": "invalid phrase"}},
            "UpdateVocabulary",
        )

    monkeypatch.setattr(world.transcribe, "update_vocabulary", refuse)
    with pytest.raises(index.BadRequest, match="invalid phrase"):
        accept(Items=[{"SuggestionId": seeded(world)}])
    assert len(pending(world)) == 1


@pytest.mark.parametrize(
    "bad", [[], ["not-an-id"], ["en-US#" + "0" * 32] * (index.MAX_DECISIONS + 1)]
)
def test_suggestion_ids_are_checked(world, bad) -> None:
    unique = [f"en-US#{i:032x}" for i in range(len(bad))] if len(bad) > 1 else bad
    with pytest.raises(index.BadRequest):
        appsync("rejectVocabularySuggestions", input={"SuggestionIds": unique})


def test_a_configured_vocabulary_name_is_checked_before_it_reaches_transcribe(world) -> None:
    world.settings[("transcription", "customVocabularyName")] = "../etc"
    with pytest.raises(index.BadRequest, match="not an Amazon Transcribe vocabulary name"):
        accept(Items=[{"SuggestionId": seeded(world)}])


def test_a_vocabulary_whose_rows_cannot_be_read_is_left_as_it_is(world) -> None:
    """The update replaces the whole vocabulary, so without its current rows nothing is sent."""
    world.transcribe.vocabularies["lma-terms"].update(VocabularyState="FAILED", DownloadUri=None)
    kube = seeded(world)
    with pytest.raises(index.BadRequest, match="could not read the current rows of lma-terms"):
        accept(Items=[{"SuggestionId": kube}])
    assert world.transcribe.updates == [] and world.s3.objects == {}
    assert len(pending(world)) == 1


def test_a_failed_vocabulary_with_a_readable_file_is_updated_with_its_rows(world) -> None:
    world.transcribe.vocabularies["lma-terms"]["VocabularyState"] = "FAILED"
    accept(Items=[{"SuggestionId": seeded(world)}])
    text = world.s3.objects[("lma-configuration-bucket", "vocabulary-files/lma-terms.txt")]
    assert "Los-Angeles\t\tLos Angeles" in text.splitlines()


def test_an_accept_while_another_holds_the_vocabulary_changes_nothing(world) -> None:
    lock = {"PK": index.LOCK_PK, "SK": "lma-terms", "ExpiresAfter": int(time.time()) + 60}
    world.dynamo.add(lock)
    with pytest.raises(index.BadRequest, match="another accept into lma-terms is in progress"):
        accept(Items=[{"SuggestionId": seeded(world)}])
    assert world.transcribe.updates == []
    # The other accept's lock is not released by the refused one.
    assert (index.LOCK_PK, "lma-terms") in world.dynamo.items


def test_a_lapsed_lock_does_not_block_an_accept(world) -> None:
    lock = {"PK": index.LOCK_PK, "SK": "lma-terms", "ExpiresAfter": int(time.time()) - 5}
    world.dynamo.add(lock)
    assert accept(Items=[{"SuggestionId": seeded(world)}])["Success"] is True


@pytest.mark.parametrize("refused", [False, True], ids=["updated", "refused"])
def test_the_lock_is_released_after_an_accept(world, refused) -> None:
    if refused:
        world.transcribe.vocabularies["lma-terms"]["VocabularyState"] = "PENDING"
    try:
        accept(Items=[{"SuggestionId": seeded(world)}])
    except index.BadRequest:
        assert refused
    assert (index.LOCK_PK, "lma-terms") not in world.dynamo.items
    assert any(put["PK"] == index.LOCK_PK for put in world.dynamo.puts)


def test_rejecting_remembers_each_pair_as_a_digest_and_forgets_the_suggestion(world) -> None:
    kube = seeded(world)
    result = appsync("rejectVocabularySuggestions", input={"SuggestionIds": [kube]})
    assert result["Outcomes"] == [{"SuggestionId": kube, "Applied": True, "Message": "rejected"}]
    assert pending(world) == []
    [remembered] = [item for (pk, _), item in world.dynamo.items.items() if pk == index.REJECTED_PK]
    assert remembered["PairKey"] == pure.pair_key("en-US", "cube and eighties", "Kubernetes")
    assert set(remembered) == {"PK", "SK", "PairKey", "RejectedAt"}
    assert world.audited[0][0][2] == "admin@example.com"
    stored_text = json.dumps(remembered).lower()
    assert "kubernetes" not in stored_text and "cube" not in stored_text
    assert world.audited[0][0][0] == "vocabulary.reject_suggestions"


def test_a_way_of_hearing_a_pass_adds_during_a_reject_is_remembered_too(world, monkeypatch) -> None:
    kube = seeded(world)
    world.dynamo.items[(index.PENDING_PK, kube)]["Revision"] = 1

    def other_pass(key):
        row = dict(world.dynamo.items[(index.PENDING_PK, key)])
        row.update(HeardAs=row["HeardAs"] + ["kube ernetes"], Revision=2)
        world.dynamo.add(row)

    reads = _write_between_read_and_write(world, monkeypatch, other_pass)
    result = appsync("rejectVocabularySuggestions", input={"SuggestionIds": [kube]})
    assert result["Outcomes"] == [{"SuggestionId": kube, "Applied": True, "Message": "rejected"}]
    assert len(reads) == 2
    assert pending(world) == []
    remembered = {
        item["PairKey"] for (pk, _), item in world.dynamo.items.items() if pk == index.REJECTED_PK
    }
    assert pure.pair_key("en-US", "kube ernetes", "Kubernetes") in remembered
    assert pure.pair_key("en-US", "cube and eighties", "Kubernetes") in remembered


def test_a_rejected_suggestion_is_not_suggested_by_the_next_pass(world) -> None:
    appsync("rejectVocabularySuggestions", input={"SuggestionIds": [seeded(world)]})
    add_meeting(world)
    assert run(world)["Stored"] == 0
