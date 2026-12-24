# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for on-demand summary regeneration.

What a caller depends on, and what is tested here: that a user who may not edit
a meeting is refused, that a failing run leaves the stored summary standing,
that the run goes through the configured summary function with no prompt
override (which is what refreshes the Knowledge Base snapshot), and that the
result is written through AppSync rather than straight to the table -- which is
what makes an open meeting page show the new summary without being reloaded.

No AWS: the module's clients are built at import time and replaced here.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from botocore.credentials import Credentials
from botocore.exceptions import ClientError

TABLE = "lma-call-events"
API_URL = "https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod"
SUMMARY_ARN = "arn:aws:lambda:us-east-1:123456789012:function:test-BedrockSummaryLambda"
SELF_ARN = "arn:aws:lambda:us-east-1:123456789012:function:test-SummaryRegenerator"

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")
os.environ.setdefault("AWS_REGION", "us-east-1")
os.environ.setdefault("EVENT_SOURCING_TABLE", TABLE)
os.environ.setdefault("LMA_API_URL", API_URL)
os.environ.setdefault("TRANSCRIPT_SUMMARY_FUNCTION_ARN", SUMMARY_ARN)

HERE = Path(__file__).resolve().parent


def _load():
    """Import this directory's index.py under a name of its own.

    Several Lambda source directories in this tree have an ``index.py``, so a
    plain ``import index`` resolves to whichever directory comes first on
    sys.path.
    """
    sys.path.insert(0, str(HERE))
    # The configuration layer, for lma_events.
    layer = HERE.parents[1] / "lambda_layers" / "configuration_layer"
    if str(layer) not in sys.path:
        sys.path.insert(0, str(layer))
    spec = importlib.util.spec_from_file_location("summary_regenerator_index", HERE / "index.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


index = _load()

# Captured before any test replaces it, for the one test that wants the real
# write under a stubbed transport rather than the stub install() puts in.
REAL_WRITE_SUMMARY = index.write_summary

CALL_ID = "meeting-1"
OWNER = "owner@example.com"
NEW_SUMMARY = '{"Summary": "Sarah Lee walked through the migration plan."}'

MEETING_ROW = {
    "PK": {"S": f"c#{CALL_ID}"},
    "SK": {"S": f"c#{CALL_ID}"},
    "CallId": {"S": CALL_ID},
    "Owner": {"S": OWNER},
}


class FakeContext:
    invoked_function_arn = SELF_ARN


class FakeDynamo:
    def __init__(self, meeting=None, then=None):
        self.meeting = MEETING_ROW if meeting is None else meeting
        # What a read after the first one returns, for the case where the
        # meeting changes while a run is going. None means it does not change.
        self.then = then
        self.reads = 0
        # The daily request counts (lma_request_limits), by (PK, SK).
        self.counts = {}

    def get_item(self, **kwargs):  # noqa: D102
        self.reads += 1
        row = self.then if self.then is not None and self.reads > 1 else self.meeting
        return {"Item": row} if row else {}

    def update_item(self, **kwargs):  # noqa: D102
        key = (kwargs["Key"]["PK"]["S"], kwargs["Key"]["SK"]["S"])
        assert key[0].startswith("usr#") and key[1].startswith("assistant-requests#")
        values = kwargs["ExpressionAttributeValues"]
        count = self.counts.get(key, 0)
        if ":limit" in values:
            if count >= int(values[":limit"]["N"]):
                raise ClientError({"Error": {"Code": "ConditionalCheckFailedException"}}, "Update")
            self.counts[key] = count + 1
        else:
            self.counts[key] = count - 1
        return {}


class FakeLambda:
    """Stands in for the invoke of the configured summary function."""

    def __init__(self, summary=NEW_SUMMARY, error=None, body=None):
        self.summary = summary
        self.error = error
        self.body = body
        self.payloads = []

    def invoke(self, **kwargs):  # noqa: D102
        self.payloads.append(json.loads(kwargs["Payload"]))
        if self.error:
            raise self.error
        body = self.body if self.body is not None else {"summary": self.summary}

        class _Payload:
            @staticmethod
            def read():
                return json.dumps(body).encode("utf-8")

        return {"Payload": _Payload()}


class FakeStarter:
    def __init__(self, error=None):
        self.error = error
        self.calls = []

    def invoke(self, **kwargs):  # noqa: D102
        self.calls.append(kwargs)
        if self.error:
            raise self.error
        return {"StatusCode": 202}


def install(
    monkeypatch, meeting=None, summary=NEW_SUMMARY, error=None, body=None, starter=None, then=None
):
    ddb = FakeDynamo(meeting=meeting, then=then)
    fake_lambda = FakeLambda(summary=summary, error=error, body=body)
    fake_starter = starter or FakeStarter()
    written = []
    monkeypatch.setattr(index, "dynamodb", ddb)
    monkeypatch.setattr(index, "lambda_client", fake_lambda)
    monkeypatch.setattr(index, "starter_client", fake_starter)
    monkeypatch.setattr(
        index,
        "write_summary",
        lambda call_id, text=None, state=None, action_items=None: written.append(
            {
                "call_id": call_id,
                "text": text,
                "state": state,
                **({"action_items": action_items} if action_items is not None else {}),
            }
        ),
    )
    return ddb, fake_lambda, fake_starter, written


# ── summary profiles ────────────────────────────────────────────────────────


def test_a_chosen_profile_reaches_the_second_leg_and_the_summariser(monkeypatch) -> None:
    _, fake_lambda, starter, _ = install(monkeypatch)
    event = start_event({"username": OWNER})
    event["arguments"]["input"]["SummaryProfile"] = "discovery-session"
    assert index.handler(event, FakeContext())["Success"] is True
    queued = json.loads(starter.calls[0]["Payload"])
    assert queued["SummaryProfile"] == "discovery-session"
    index.handler(queued, FakeContext())
    assert fake_lambda.payloads[-1]["SummaryProfile"] == "discovery-session"


def test_no_choice_leaves_the_summariser_to_the_meetings_profile(monkeypatch) -> None:
    _, fake_lambda, starter, _ = install(monkeypatch)
    index.handler(start_event({"username": OWNER}), FakeContext())
    queued = json.loads(starter.calls[0]["Payload"])
    assert "SummaryProfile" not in queued
    index.handler(queued, FakeContext())
    assert "SummaryProfile" not in fake_lambda.payloads[-1]


def test_a_malformed_profile_choice_is_refused_before_anything_runs(monkeypatch) -> None:
    _, _, starter, written = install(monkeypatch)
    event = start_event({"username": OWNER})
    event["arguments"]["input"]["SummaryProfile"] = "Not A Profile"
    result = index.handler(event, FakeContext())
    assert result["Success"] is False
    assert not starter.calls and not written


def test_a_profiles_action_items_and_profile_are_written_with_the_text(monkeypatch) -> None:
    items = [{"Text": "Send the plan", "Owner": None, "StartTime": 1.0, "SegmentId": "s"}]
    body = {
        "summary": NEW_SUMMARY,
        "summaryProfile": "discovery-session",
        "actionItemsStatus": "generated",
        "actionItems": items,
    }
    _, _, _, written = install(monkeypatch, body=body)
    index.handler(RUN_EVENT, FakeContext())
    assert written[-1]["action_items"] == [
        {
            "Text": "Send the plan",
            "Owner": None,
            "DueDate": None,
            "DueText": None,
            "SegmentId": "s",
            "StartTime": 1.0,
        }
    ]
    assert written[-1]["state"]["profile"] == "discovery-session"
    assert written[-1]["state"]["actionItems"] == "generated"


def test_a_hooks_junk_action_items_are_dropped_and_the_summary_still_written(monkeypatch) -> None:
    body = {
        "summary": NEW_SUMMARY,
        "actionItems": [
            {"Text": "Send the plan", "StartTime": 3, "Unknown": "field"},
            {"Text": None},
            42,
        ],
    }
    _, _, _, written = install(monkeypatch, body=body)
    index.handler(RUN_EVENT, FakeContext())
    assert written[-1]["text"] == NEW_SUMMARY
    assert written[-1]["action_items"] == [
        {
            "Text": "Send the plan",
            "Owner": None,
            "DueDate": None,
            "DueText": None,
            "SegmentId": None,
            "StartTime": 3.0,
        }
    ]


def test_a_summary_without_action_items_clears_ones_a_previous_summary_left(monkeypatch) -> None:
    meeting = {**MEETING_ROW, "ActionItems": {"L": [{"M": {"Text": {"S": "old"}}}]}}
    _, _, _, written = install(monkeypatch, meeting=meeting)
    index.handler(RUN_EVENT, FakeContext())
    assert written[-1]["action_items"] == []


def test_a_default_summary_of_a_meeting_without_action_items_writes_none(monkeypatch) -> None:
    _, _, _, written = install(monkeypatch)
    index.handler(RUN_EVENT, FakeContext())
    assert "action_items" not in written[-1]
    assert set(written[-1]["state"]) == {"source", "status", "updatedAt"}


def test_a_failed_action_item_list_does_not_keep_the_previous_one(monkeypatch) -> None:
    meeting = {**MEETING_ROW, "ActionItems": {"L": [{"M": {"Text": {"S": "old"}}}]}}
    body = {
        "summary": NEW_SUMMARY,
        "summaryProfile": "discovery-session",
        "actionItemsStatus": "failed",
    }
    _, _, _, written = install(monkeypatch, meeting=meeting, body=body)
    index.handler(RUN_EVENT, FakeContext())
    assert written[-1]["action_items"] == []
    assert written[-1]["state"]["actionItems"] == "failed"


def row_with_state(state, **extra):
    return {**MEETING_ROW, "CallSummaryState": {"S": json.dumps(state)}, **extra}


def start_event(identity=None, call_id=CALL_ID):
    return {"arguments": {"input": {"CallId": call_id}}, "identity": identity}


RUN_EVENT = {"CallId": CALL_ID, "Trigger": "regenerate"}


# ── access ──────────────────────────────────────────────────────────────────


def test_the_owner_may_regenerate(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, starter, written = install(monkeypatch)
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is True
    assert starter.calls
    assert written


def test_a_user_who_does_not_own_the_meeting_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A Lambda resolver has no DynamoDB condition to lean on, so the rule the
    direct summary write enforces has to be applied here instead."""
    _, fake_lambda, starter, written = install(monkeypatch)
    result = index.handler(
        start_event({"username": "stranger@example.com", "groups": []}), FakeContext()
    )
    assert result["Success"] is False
    assert result["Message"] == "not permitted"
    assert starter.calls == []
    assert fake_lambda.payloads == []
    assert written == []


def test_an_admin_may_regenerate_any_meeting(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, starter, _ = install(monkeypatch)
    result = index.handler(
        start_event({"username": "admin@example.com", "groups": ["Admin"]}), FakeContext()
    )
    assert result["Success"] is True
    assert starter.calls


def test_a_user_the_meeting_is_shared_with_may_regenerate(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Both shapes SharedWith is stored in: a DynamoDB List from shareCall, and
    the older comma-separated String."""
    for shared_with in ({"L": [{"S": "friend@example.com"}]}, {"S": "a@b.com,friend@example.com"}):
        _, _, starter, _ = install(monkeypatch, meeting={**MEETING_ROW, "SharedWith": shared_with})
        result = index.handler(
            start_event({"username": "friend@example.com", "groups": []}), FakeContext()
        )
        assert result["Success"] is True, shared_with
        assert starter.calls


def test_a_user_a_different_meeting_is_shared_with_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, starter, written = install(
        monkeypatch,
        meeting={**MEETING_ROW, "SharedWith": {"L": [{"S": "friend@example.com"}]}},
    )
    result = index.handler(
        start_event({"username": "stranger@example.com", "groups": []}), FakeContext()
    )
    assert result["Success"] is False
    assert result["Message"] == "not permitted"
    assert starter.calls == []
    assert written == []


def test_an_identity_with_no_username_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """An identity dict is present for every AppSync caller. One without a
    username is not the backend -- the backend's own leg sends no identity at
    all -- so it must not inherit the backend's access."""
    _, _, starter, written = install(monkeypatch)
    result = index.handler(start_event({"accountId": "123456789012"}), FakeContext())
    assert result["Success"] is False
    assert result["Message"] == "not permitted"
    assert starter.calls == []
    assert written == []


def test_an_identity_with_no_username_is_refused_on_a_meeting_with_no_owner(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A meeting row carries no Owner attribute until somebody owns it, and an
    absent attribute reads as None. Access is a match between two names, so a
    caller with no name matches nothing -- including a row with no owner."""
    ownerless = {key: value for key, value in MEETING_ROW.items() if key != "Owner"}
    _, _, starter, written = install(monkeypatch, meeting=ownerless)
    result = index.handler(start_event({"accountId": "123456789012"}), FakeContext())
    assert result["Success"] is False
    assert result["Message"] == "not permitted"
    assert starter.calls == []
    assert written == []


# Every shape `SharedWith` is stored in, against one caller, with the answer
# `caller_may_edit` gives. authorizeCallWrite.response.vtl and the write
# condition after it give the same answers for the direct summary write;
# lma-ai-stack/test/test_shared_with_access_evaluated.py evaluates the templates
# against equivalent cases of its own.
SHARED_WITH_CASES = [
    # (stored SharedWith, caller, allowed)
    ({"L": [{"S": "friend@example.com"}]}, "friend@example.com", True),
    ({"L": [{"S": "friend@example.com"}]}, "friend@example.co", False),
    ({"L": [{"S": "a@b.com"}, {"S": "friend@example.com"}]}, "friend@example.com", True),
    ({"SS": ["a@b.com", "friend@example.com"]}, "friend@example.com", True),
    ({"SS": ["a@b.com", "friend@example.com"]}, "friend@example.co", False),
    ({"S": "friend@example.com"}, "friend@example.com", True),
    ({"S": "a@b.com,friend@example.com"}, "friend@example.com", True),
    ({"S": "a@b.com, friend@example.com"}, "friend@example.com", True),
    ({"S": "[a@b.com, friend@example.com]"}, "friend@example.com", True),
    ({"S": "[friend@example.com]"}, "friend@example.com", True),
    ({"S": "friend@example.com,other@example.com"}, "friend@example.co", False),
    ({"S": "[a@b.com, xfriend@example.com]"}, "friend@example.com", False),
]


@pytest.mark.parametrize("stored,caller,allowed", SHARED_WITH_CASES)
def test_the_share_list_is_read_entry_by_entry(
    monkeypatch: pytest.MonkeyPatch,
    stored: dict,
    caller: str,
    allowed: bool,
) -> None:
    """The table above, through the handler."""
    _, _, starter, _ = install(monkeypatch, meeting={**MEETING_ROW, "SharedWith": stored})
    result = index.handler(start_event({"username": caller, "groups": []}), FakeContext())
    assert result["Success"] is allowed, (stored, caller)
    assert bool(starter.calls) is allowed


def test_the_second_leg_has_no_identity_and_is_allowed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """This function invoking itself is the backend calling itself."""
    _, fake_lambda, _, written = install(monkeypatch)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is True
    assert fake_lambda.payloads == [{"CallId": CALL_ID, "RefreshConfiguration": True}]
    assert written[-1]["text"] == NEW_SUMMARY


def test_refusal_is_the_same_for_missing_and_foreign_meeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A caller who may not change a meeting cannot tell from the answer whether it exists."""
    stranger = {"username": "stranger@example.com", "groups": []}
    install(monkeypatch)
    foreign = index.handler(start_event(stranger), FakeContext())
    _, _, starter, written = install(monkeypatch, meeting={})
    missing = index.handler(start_event(stranger), FakeContext())
    assert missing == foreign == {"Success": False, "Message": "not permitted"}
    assert starter.calls == []
    assert written == []


def test_a_missing_meeting_is_named_to_an_admin(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, starter, written = install(monkeypatch, meeting={})
    admin = {"username": "admin@example.com", "groups": ["Admin"]}
    result = index.handler(start_event(admin), FakeContext())
    assert result == {"Success": False, "Message": "no such meeting"}
    assert starter.calls == []
    assert written == []


def test_a_request_with_no_call_id_is_rejected(monkeypatch: pytest.MonkeyPatch) -> None:
    install(monkeypatch)
    with pytest.raises(ValueError):
        index.handler({"arguments": {"input": {}}, "identity": {"username": OWNER}}, FakeContext())


# ── starting a run ──────────────────────────────────────────────────────────


def test_starting_a_run_queues_the_work_and_marks_the_meeting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, fake_lambda, starter, written = install(monkeypatch)
    index.handler(start_event({"username": OWNER}), FakeContext())
    # The first leg must not summarise: AppSync gives a resolver 30 seconds and
    # a model call per prompt template routinely outlasts that.
    assert fake_lambda.payloads == []
    assert starter.calls[0]["FunctionName"] == SELF_ARN
    assert starter.calls[0]["InvocationType"] == "Event"
    assert json.loads(starter.calls[0]["Payload"]) == {
        "CallId": CALL_ID,
        "Trigger": "regenerate",
        "RequestedBy": OWNER,
    }
    assert written[0]["text"] is None
    assert written[0]["state"]["status"] == index.STATUS_RUNNING
    assert written[0]["state"]["startedAt"]


def test_the_work_is_queued_before_the_meeting_is_marked(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Marking first and then failing to queue would leave the meeting looking
    busy, and the button disabled in every open page, until the mark went
    stale."""
    starter = FakeStarter(error=RuntimeError("throttled"))
    _, _, _, written = install(monkeypatch, starter=starter)
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert written == []


def test_a_hand_edited_summary_still_reads_as_edited_while_a_run_is_going(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """So that a run which then fails does not quietly relabel somebody's own
    text as generated."""
    _, _, _, written = install(monkeypatch, meeting=row_with_state({"source": index.SOURCE_MANUAL}))
    index.handler(start_event({"username": OWNER}), FakeContext())
    assert written[0]["state"]["source"] == index.SOURCE_MANUAL


def test_a_second_request_while_one_is_running_is_declined(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    started = datetime.now(timezone.utc).isoformat()
    _, _, starter, written = install(
        monkeypatch,
        meeting=row_with_state({"status": index.STATUS_RUNNING, "startedAt": started}),
    )
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert result["Message"] == "a summary is already being regenerated"
    assert starter.calls == []
    assert written == []


def test_a_run_whose_mark_went_stale_does_not_block_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run whose Lambda was killed would otherwise disable the button for
    ever."""
    started = (
        datetime.now(timezone.utc) - timedelta(seconds=index.STALE_RUN_SECONDS + 60)
    ).isoformat()
    _, _, starter, _ = install(
        monkeypatch,
        meeting=row_with_state({"status": index.STATUS_RUNNING, "startedAt": started}),
    )
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is True
    assert starter.calls


def _ahead(seconds: int) -> str:
    return (datetime.now(timezone.utc) + timedelta(seconds=seconds)).isoformat()


@pytest.mark.parametrize(
    "stamp",
    [
        None,
        "",
        "yesterday",
        # Dated further ahead than the clock-skew allowance: nothing here wrote
        # it, and the window could not be read its way out of.
        _ahead(index.CLOCK_SKEW_ALLOWANCE_SECONDS + 600),
        _ahead(86400),
    ],
)
def test_a_mark_with_an_unusable_stamp_does_not_block_a_new_run(
    monkeypatch: pytest.MonkeyPatch, stamp: str | None
) -> None:
    """The in-flight window is measured from the stamp, so a running mark whose
    stamp falls outside what this can read would block the meeting with nothing
    able to clear it. `updateCallSummaryText` stores whatever state string it is
    given, so a reader cannot take the shape of this field for granted."""
    state = {"status": index.STATUS_RUNNING}
    if stamp is not None:
        state["startedAt"] = stamp
    _, _, starter, _ = install(monkeypatch, meeting=row_with_state(state))
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is True
    assert starter.calls


def test_a_stamp_inside_the_clock_skew_allowance_is_still_believed(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A stamp a little ahead of this clock is two clocks disagreeing, not a
    value to throw away: a run really is in flight."""
    _, _, starter, written = install(
        monkeypatch,
        meeting=row_with_state(
            {
                "status": index.STATUS_RUNNING,
                "startedAt": _ahead(index.CLOCK_SKEW_ALLOWANCE_SECONDS - 10),
            }
        ),
    )
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert result["Message"] == "a summary is already being regenerated"
    assert starter.calls == []
    assert written == []


def test_a_failed_previous_run_does_not_block_a_new_one(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, starter, _ = install(monkeypatch, meeting=row_with_state({"status": index.STATUS_FAILED}))
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is True
    assert starter.calls


def test_a_deployment_with_no_summariser_says_so(monkeypatch: pytest.MonkeyPatch) -> None:
    _, _, starter, written = install(monkeypatch)
    monkeypatch.setattr(index, "TRANSCRIPT_SUMMARY_FUNCTION_ARN", "")
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert "not configured" in result["Message"]
    assert starter.calls == []
    assert written == []


def test_an_unparseable_stored_state_is_treated_as_nothing_running(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, starter, _ = install(
        monkeypatch, meeting={**MEETING_ROW, "CallSummaryState": {"S": "not json"}}
    )
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is True
    assert starter.calls


# ── doing the run ───────────────────────────────────────────────────────────


def test_the_run_passes_no_prompt_override(monkeypatch: pytest.MonkeyPatch) -> None:
    """A prompt override would bypass the stored prompt templates and, in the
    Bedrock summariser, skip the snapshot of the transcript and summary written
    to S3 for the Bedrock Knowledge Base. Refreshing that snapshot is one of the
    reasons to regenerate."""
    _, fake_lambda, _, _ = install(monkeypatch)
    index.handler(RUN_EVENT, FakeContext())
    assert fake_lambda.payloads == [{"CallId": CALL_ID, "RefreshConfiguration": True}]
    assert "Prompt" not in fake_lambda.payloads[0]


def test_the_run_asks_the_summariser_to_re_read_its_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The Meeting Summary panel promises the prompt templates "as they are now".

    The summariser caches them for a few minutes, which is right for the
    end-of-meeting runs it does unattended and wrong for a button somebody
    pressed straight after saving a prompt. Without this field an administrator
    would get a summary from the prompt they had just replaced, with nothing on
    the page saying so.
    """
    _, fake_lambda, _, _ = install(monkeypatch)
    index.handler(RUN_EVENT, FakeContext())
    assert fake_lambda.payloads[0]["RefreshConfiguration"] is True


def test_the_run_waits_for_the_summariser(monkeypatch: pytest.MonkeyPatch) -> None:
    _, fake_lambda, _, _ = install(monkeypatch)
    index.handler(RUN_EVENT, FakeContext())
    assert fake_lambda.payloads


def test_a_successful_run_stores_the_text_and_marks_it_generated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, written = install(monkeypatch)
    index.handler(RUN_EVENT, FakeContext())
    assert written[-1]["text"] == NEW_SUMMARY
    assert written[-1]["state"]["source"] == index.SOURCE_GENERATED
    assert written[-1]["state"]["status"] == index.STATUS_IDLE


def test_a_run_the_meeting_outlived_is_discarded_rather_than_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A run started while a meeting was going summarised part of a transcript
    the end-of-meeting summary covers in full, so its result is dropped: the two
    writes are unordered, and the fuller summary is the one wanted."""
    live = {**MEETING_ROW, "Status": {"S": "STARTED"}}
    ended = {**MEETING_ROW, "Status": {"S": "ENDED"}}
    _, _, _, written = install(monkeypatch, meeting=live, then=ended)
    result = index.handler(RUN_EVENT, FakeContext())
    assert result == {"ok": False, "reason": "superseded"}
    # The state is written, so the panel stops showing a run in progress, but no
    # text: the end-of-meeting summary is what the meeting keeps.
    assert written[-1]["text"] is None
    assert written[-1]["state"]["status"] == index.STATUS_IDLE
    assert all(entry["text"] is None for entry in written)


def test_a_run_on_a_meeting_that_was_already_over_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The ordinary case: regenerating a finished meeting. Nothing follows it
    from the pipeline, so there is nothing for it to lose a race with."""
    ended = {**MEETING_ROW, "Status": {"S": "ENDED"}}
    _, _, _, written = install(monkeypatch, meeting=ended)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is True
    assert written[-1]["text"] == NEW_SUMMARY


def test_a_run_that_finishes_while_the_meeting_is_still_going_is_stored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Regenerating during a meeting is one of the documented reasons to press
    the button, so a run that outlives nothing is stored as usual."""
    live = {**MEETING_ROW, "Status": {"S": "STARTED"}}
    _, _, _, written = install(monkeypatch, meeting=live)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is True
    assert written[-1]["text"] == NEW_SUMMARY


def test_a_successful_run_clears_a_manual_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """Regenerating replaces the text, so the meeting is no longer hand-edited."""
    _, _, _, written = install(monkeypatch, meeting=row_with_state({"source": index.SOURCE_MANUAL}))
    index.handler(RUN_EVENT, FakeContext())
    assert written[-1]["state"]["source"] == index.SOURCE_GENERATED


@pytest.mark.parametrize(
    "summary",
    ["An error occurred.", "an error occurred", "No summary available", "", "   ", None, 7],
)
def test_a_run_that_produced_nothing_leaves_the_stored_summary_alone(
    monkeypatch: pytest.MonkeyPatch, summary
) -> None:
    """A summary that was there and is now "An error occurred." is worse than a
    stale one. The configured summariser never raises -- it catches everything
    and returns a fixed string -- so that string is the only signal there is."""
    _, _, _, written = install(monkeypatch, summary=summary)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is False
    assert len(written) == 1
    assert written[0]["text"] is None
    assert written[0]["state"]["status"] == index.STATUS_FAILED
    assert written[0]["state"]["message"]


@pytest.mark.parametrize(
    "summary",
    [
        "Nothing to summarise: the meeting has no transcript",
        " nothing to summarise: the meeting has no transcript. ",
    ],
)
def test_a_meeting_with_nothing_to_summarise_is_recorded_as_empty_not_failed(
    monkeypatch: pytest.MonkeyPatch, summary
) -> None:
    """The summariser's answer for a meeting with no transcript is its own
    outcome: the stored summary and its source are kept, and the state says
    there was nothing to summarise rather than that the run failed."""
    ended = row_with_state({"source": index.SOURCE_MANUAL}, Status={"S": "ENDED"})
    _, _, _, written = install(monkeypatch, meeting=ended, summary=summary)
    assert index.handler(RUN_EVENT, FakeContext()) == {"ok": False, "reason": "empty"}
    assert len(written) == 1
    assert written[0]["text"] is None
    assert written[0]["state"]["status"] == index.STATUS_EMPTY == "empty"
    assert written[0]["state"]["message"] == "Nothing to summarise: the meeting has no transcript"
    assert written[0]["state"]["source"] == index.SOURCE_MANUAL
    assert written[0]["state"]["updatedAt"]


def test_an_empty_run_the_meeting_outlived_leaves_the_end_of_meeting_state_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """As for a failed run: once the meeting has ended, its own summary owns the state."""
    live = {**MEETING_ROW, "Status": {"S": "STARTED"}}
    ended = row_with_state(
        {"status": "running", "trigger": "meeting-end", "startedAt": "2026-11-19T19:00:00Z"},
        Status={"S": "ENDED"},
    )
    _, _, _, written = install(
        monkeypatch,
        meeting=live,
        then=ended,
        summary="Nothing to summarise: the meeting has no transcript",
    )
    assert index.handler(RUN_EVENT, FakeContext()) == {"ok": False, "reason": "superseded"}
    assert written == []


def test_a_summariser_that_raises_leaves_the_stored_summary_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, written = install(monkeypatch, error=RuntimeError("timed out"))
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is False
    assert written[0]["text"] is None
    assert written[0]["state"]["status"] == index.STATUS_FAILED


def test_a_summariser_returning_something_that_is_not_an_object_is_a_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, _, written = install(monkeypatch, body=["not", "an", "object"])
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is False
    assert written[0]["text"] is None


def test_a_failed_run_keeps_a_manual_mark(monkeypatch: pytest.MonkeyPatch) -> None:
    """The text that survived the failure is still the text somebody wrote."""
    _, _, _, written = install(
        monkeypatch,
        meeting=row_with_state({"source": index.SOURCE_MANUAL}),
        summary="An error occurred.",
    )
    index.handler(RUN_EVENT, FakeContext())
    assert written[0]["state"]["source"] == index.SOURCE_MANUAL


# ── the write goes through AppSync ──────────────────────────────────────────
#
# These exercise the real SigV4 signing, so they need credentials. Static ones
# are injected here rather than left to botocore's search of the environment:
# that search succeeds on a developer machine that happens to be logged in and
# raises NoCredentialsError on a build runner, so a test relying on it is
# testing the developer's shell. `make test-lambdas` runs with no AWS and no
# network, which is the contract these have to meet.


class StaticCredentialSession:
    """A boto3 Session stand-in with fixed credentials and no config to read."""

    region_name = "us-east-1"

    @staticmethod
    def get_credentials():
        return Credentials(
            access_key="test-access-key-id",
            secret_key="test-secret-access-key",  # nosec B106 - a stub value
            token="test-session-token",
        )


@pytest.fixture(autouse=True)
def static_signing_credentials(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sign every write in this module with known credentials.

    Autouse so a write reached from any test in the file -- not only the ones
    below -- is signed deterministically.
    """
    monkeypatch.setattr(index, "signing_session", StaticCredentialSession())
    # The backoff is real time, and these tests drive it to its limit.
    monkeypatch.setattr(index, "API_WRITE_BACKOFF_SECONDS", 0)


def _send_through(monkeypatch: pytest.MonkeyPatch, fake_post) -> None:
    """Answer the API client's requests with ``fake_post(url, data, headers,
    timeout)``, a stand-in written in the shape of ``requests.post``.


    The stand-in speaks GraphQL's envelope: it is given the field's arguments
    as ``variables`` and answers ``{"data": {field: ...}}`` or
    ``{"errors": [...]}``, which this turns into the REST API's answer (the
    field's value, or the errors with a 400).
    """

    def send(method, url, body, headers, timeout):  # noqa: ARG001
        field = url.rsplit("/", 1)[-1]
        arguments = json.loads(body.decode("utf-8")).get("arguments") or {}
        envelope = json.dumps({"field": field, "variables": arguments})
        answer = fake_post(url, data=envelope, headers=headers, timeout=timeout).json()
        if answer.get("errors"):
            return 400, json.dumps({"errors": answer["errors"]}).encode("utf-8")
        return 200, json.dumps((answer.get("data") or {}).get(field)).encode("utf-8")

    monkeypatch.setattr(index.lma_api_client, "_urllib3_send", send)


def test_signing_needs_no_ambient_credentials() -> None:
    """The guard on the fixture above.

    If the module ever resolves credentials somewhere other than
    `signing_session`, the fixture stops covering it and the tests here go back
    to depending on whichever credentials the process happens to have.
    """
    source = (Path(__file__).resolve().parent / "index.py").read_text(encoding="utf-8")
    assert source.count("boto3.Session()") == 1
    assert "signing_session = boto3.Session()" in source
    assert "lma_api_client.Client(session=signing_session" in source


def test_the_result_is_written_through_the_api(monkeypatch: pytest.MonkeyPatch) -> None:
    """Writing to DynamoDB directly would skip the onUpdateCall publish, and
    every open meeting page would keep showing the old summary until it was
    reloaded."""
    posted = {}

    class FakeResponse:
        @staticmethod
        def json():
            return {"data": {"updateCallSummaryText": {"CallId": CALL_ID}}}

    def fake_post(url, data=None, headers=None, timeout=None):  # noqa: D103
        posted["url"] = url
        posted["body"] = json.loads(data)
        return FakeResponse()

    _send_through(monkeypatch, fake_post)
    index.write_summary(CALL_ID, text="text", state={"status": index.STATUS_IDLE})

    assert posted["url"] == f"{API_URL}/iam/op/updateCallSummaryText"
    assert posted["body"]["field"] == "updateCallSummaryText"
    assert posted["body"]["variables"]["input"]["CallSummaryText"] == "text"
    assert json.loads(posted["body"]["variables"]["input"]["CallSummaryState"]) == {
        "status": index.STATUS_IDLE
    }


def test_a_state_only_write_sends_no_summary_text(monkeypatch: pytest.MonkeyPatch) -> None:
    """Sending an empty string instead would blank the stored summary, which is
    exactly what a failed run must not do."""
    posted = {}

    class FakeResponse:
        @staticmethod
        def json():
            return {"data": {}}

    _send_through(
        monkeypatch,
        lambda url, data=None, headers=None, timeout=None: (
            posted.update(body=json.loads(data)) or FakeResponse()
        ),
    )
    index.write_summary(CALL_ID, state={"status": index.STATUS_FAILED})
    assert "CallSummaryText" not in posted["body"]["variables"]["input"]


def test_the_write_selects_every_field_the_subscription_does(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AppSync publishes a mutation's own response to onUpdateCall's
    subscribers, and a field the subscription selects that the mutation did not
    arrives as null -- so a narrow payload would blank the meeting's status,
    timestamps and names in every open page."""
    subscription = (
        Path(__file__).resolve().parents[2]
        / "ui"
        / "src"
        / "graphql"
        / "queries"
        / "onUpdateCall.js"
    ).read_text(encoding="utf-8")
    selected = {
        line.strip()
        for line in subscription.splitlines()
        if line.strip() and line.strip()[0].isupper()
    }
    missing = sorted(field for field in selected if field not in index._CALL_FIELDS)
    assert missing == []


def test_an_api_error_is_raised_rather_than_ignored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    class FakeResponse:
        @staticmethod
        def json():
            return {"errors": [{"message": "item put condition failure"}]}

    _send_through(monkeypatch, lambda *args, **kwargs: FakeResponse())
    with pytest.raises(RuntimeError):
        index.write_summary(CALL_ID, text="text")


def test_a_refused_write_is_not_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A refused write would be refused the same way again; only an unreachable
    endpoint is worth another attempt."""
    attempts = []

    class FakeResponse:
        @staticmethod
        def json():
            return {"errors": [{"message": "item put condition failure"}]}

    def fake_post(*args, **kwargs):
        attempts.append(1)
        return FakeResponse()

    _send_through(monkeypatch, fake_post)
    with pytest.raises(RuntimeError):
        index.write_summary(CALL_ID, text="text")
    assert len(attempts) == 1


def test_an_unreachable_endpoint_is_retried_before_the_summary_is_given_up_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Retried here rather than by letting the asynchronous invoke fail, which
    would re-run the whole summarisation for an answer already in hand."""
    attempts = []

    class FakeResponse:
        @staticmethod
        def json():
            return {"data": {}}

    def fake_post(*args, **kwargs):
        attempts.append(1)
        if len(attempts) < index.API_WRITE_ATTEMPTS:
            raise OSError("connection reset")
        return FakeResponse()

    _send_through(monkeypatch, fake_post)
    index.write_summary(CALL_ID, text="text")
    assert len(attempts) == index.API_WRITE_ATTEMPTS


def test_an_answer_that_is_not_the_apis_is_retried(monkeypatch: pytest.MonkeyPatch) -> None:
    """A gateway's error page (not JSON) means the API was not reached, as
    before, when the body could not be read as JSON."""
    answers = [(502, b"<html>Bad Gateway</html>"), (200, b'{"CallId": "c"}')]
    sent = []

    def send(method, url, body, headers, timeout):  # noqa: ARG001
        sent.append(url)
        return answers.pop(0)

    monkeypatch.setattr(index.lma_api_client, "_urllib3_send", send)
    index.write_summary(CALL_ID, text="text")
    assert len(sent) == 2


def test_every_attempt_is_signed_afresh(monkeypatch: pytest.MonkeyPatch) -> None:
    """A retry seconds after the first attempt must not carry the first
    attempt's signature, which SigV4 dates."""
    signatures = []

    class FakeResponse:
        @staticmethod
        def json():
            return {"data": {}}

    def fake_post(url, data=None, headers=None, timeout=None):
        signatures.append(headers["Authorization"])
        if len(signatures) < index.API_WRITE_ATTEMPTS:
            raise OSError("connection reset")
        return FakeResponse()

    _send_through(monkeypatch, fake_post)
    index.write_summary(CALL_ID, text="text")
    assert len(signatures) == index.API_WRITE_ATTEMPTS
    # Signed, and signed with the credentials injected here rather than
    # whatever the process could find.
    assert all("test-access-key-id" in signature for signature in signatures)


def test_each_attempt_waits_only_as_long_as_the_configured_timeout(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The number the worst-case budget is calculated from, so it has to be the
    number actually passed to the request."""
    timeouts = []

    def fake_post(url, data=None, headers=None, timeout=None):
        timeouts.append(timeout)
        raise OSError("connection reset")

    _send_through(monkeypatch, fake_post)
    with pytest.raises(RuntimeError):
        index.write_summary(CALL_ID, text="text")
    assert timeouts == [index.API_WRITE_TIMEOUT_SECONDS] * index.API_WRITE_ATTEMPTS


def test_the_backoff_doubles_and_does_not_follow_the_last_attempt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Waiting after the final attempt would spend the budget on nothing."""
    slept = []

    def never_answers(*args, **kwargs):
        raise OSError("connection reset")

    monkeypatch.setattr(index, "API_WRITE_BACKOFF_SECONDS", 1)
    monkeypatch.setattr(index.time, "sleep", slept.append)
    _send_through(monkeypatch, never_answers)
    with pytest.raises(RuntimeError):
        index.write_summary(CALL_ID, text="text")
    assert slept == [1, 2]


def test_an_endpoint_that_never_answers_eventually_raises(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    attempts = []

    def fake_post(*args, **kwargs):
        attempts.append(1)
        raise OSError("connection reset")

    _send_through(monkeypatch, fake_post)
    with pytest.raises(RuntimeError) as raised:
        index.write_summary(CALL_ID, text="text")
    assert len(attempts) == index.API_WRITE_ATTEMPTS
    # The last transport error is carried out, so the log says what went wrong
    # rather than only that something did.
    assert "connection reset" in str(raised.value)


def test_a_failed_run_still_records_the_failure_when_the_first_write_is_slow(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The whole budget, end to end: a summariser that never answers and a
    first write attempt that has to be retried still leaves the meeting with a
    recorded failure rather than a run that vanished."""
    posted = []

    class FakeResponse:
        @staticmethod
        def json():
            return {"data": {}}

    def fake_post(url, data=None, headers=None, timeout=None):
        posted.append(json.loads(data))
        if len(posted) < 2:
            raise OSError("connection reset")
        return FakeResponse()

    install(monkeypatch, error=RuntimeError("timed out waiting for the summariser"))
    # install() stubs write_summary; this test wants the real one, captured at
    # import before anything replaced it.
    monkeypatch.setattr(index, "write_summary", REAL_WRITE_SUMMARY)
    _send_through(monkeypatch, fake_post)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is False
    assert len(posted) == 2
    state = json.loads(posted[-1]["variables"]["input"]["CallSummaryState"])
    assert state["status"] == index.STATUS_FAILED
    assert "CallSummaryText" not in posted[-1]["variables"]["input"]


def test_the_run_is_queued_with_a_client_that_cannot_duplicate_it() -> None:
    """A socket timeout on an Event invoke that did in fact succeed would queue
    the run a second time, and the second leg has no single-flight check of its
    own."""
    source = (Path(__file__).resolve().parent / "index.py").read_text(encoding="utf-8")
    config = re.search(r"starter_client = boto3\.client\((.*?)\n\)", source, re.S)
    assert config, "the dedicated client config is gone"
    assert '"max_attempts": 1' in config.group(1)


# ── failures while starting ─────────────────────────────────────────────────


def test_a_failure_while_starting_is_reported_not_raised(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The browser gets a sentence rather than DynamoDB internals."""
    _, _, _, _ = install(monkeypatch)

    def boom(*args, **kwargs):
        raise RuntimeError("table unavailable")

    monkeypatch.setattr(index, "read_meeting", boom)
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert result["Message"] == "could not start regenerating the summary"


def test_a_failure_to_mark_the_meeting_does_not_fail_the_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The run is already queued by then, so reporting a failure would be
    wrong."""
    ddb = FakeDynamo()
    starter = FakeStarter()
    monkeypatch.setattr(index, "dynamodb", ddb)
    monkeypatch.setattr(index, "starter_client", starter)

    def boom(*args, **kwargs):
        raise RuntimeError("appsync unavailable")

    monkeypatch.setattr(index, "write_summary", boom)
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is True
    assert starter.calls


def test_a_meeting_whose_transcript_was_deleted_is_not_regenerated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The kept summary is not replaced by one written from an empty transcript."""
    deleted = {**MEETING_ROW, "TranscriptDeletedAt": {"S": "2026-11-02T10:30:00.000Z"}}
    _, _, starter, written = install(monkeypatch, meeting=deleted)
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert "transcript was deleted" in result["Message"]
    assert starter.calls == []
    assert written == []


# ── the end-of-meeting summary's own state ──────────────────────────────────


def _end_of_meeting_run(seconds_ago: int) -> dict:
    started = datetime.now(timezone.utc) - timedelta(seconds=seconds_ago)
    return {
        "source": index.SOURCE_GENERATED,
        "status": index.STATUS_RUNNING,
        "trigger": index.TRIGGER_MEETING_END,
        "startedAt": started.isoformat(),
    }


def test_an_end_of_meeting_summary_in_flight_declines_a_regeneration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _, _, starter, written = install(monkeypatch, meeting=row_with_state(_end_of_meeting_run(30)))
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert result["Message"] == "the meeting's summary is still being generated"
    assert starter.calls == []
    assert written == []


def test_an_overdue_end_of_meeting_summary_accepts_a_regeneration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The meeting page offers Regenerate once it has waited this long, so the
    run it offers has to be accepted -- well before a regeneration's own mark
    would go stale."""
    overdue = index.MEETING_END_PATIENCE_SECONDS + 30
    assert overdue < index.STALE_RUN_SECONDS
    _, _, starter, _ = install(monkeypatch, meeting=row_with_state(_end_of_meeting_run(overdue)))
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is True
    assert starter.calls


@pytest.mark.parametrize("summary", [NEW_SUMMARY, "An error occurred."])
def test_a_run_the_meeting_outlived_leaves_the_end_of_meeting_state_alone(
    monkeypatch: pytest.MonkeyPatch, summary: str
) -> None:
    """Whatever the outcome, a regeneration started during the meeting writes
    nothing once the end-of-meeting summary has marked the meeting as its own:
    an "idle" or "failed" over that mark would hide a summary on its way."""
    live = {**MEETING_ROW, "Status": {"S": "STARTED"}}
    ended = row_with_state(_end_of_meeting_run(5), Status={"S": "ENDED"})
    _, _, _, written = install(monkeypatch, meeting=live, then=ended, summary=summary)
    assert index.handler(RUN_EVENT, FakeContext()) == {"ok": False, "reason": "superseded"}
    assert written == []


def test_the_end_of_meeting_patience_matches_the_meeting_page() -> None:
    """The page offers Regenerate after MEETING_END_PATIENCE_MS; a backend that
    waited longer would refuse what the page offers."""
    ui_state = (
        Path(__file__).resolve().parents[2]
        / "ui"
        / "src"
        / "components"
        / "common"
        / "summary-state.js"
    ).read_text(encoding="utf-8")
    match = re.search(r"MEETING_END_PATIENCE_MS = (\d+) \* 1000", ui_state)
    assert match, "MEETING_END_PATIENCE_MS is gone from summary-state.js"
    assert int(match.group(1)) == index.MEETING_END_PATIENCE_SECONDS


# ── Summary Ready ───────────────────────────────────────────────────────────


class RecordingEvents:
    """Stands in for the EventBridge client lma_events publishes with."""

    def __init__(self, fail=False):
        self.entries = []
        self.fail = fail

    def put_events(self, Entries):  # noqa: N803 - the boto3 argument name
        if self.fail:
            raise RuntimeError("endpoint unreachable")
        self.entries.extend(Entries)
        return {"FailedEntryCount": 0, "Entries": [{"EventId": "1"}]}


@pytest.fixture
def events(monkeypatch):
    """A configured bus, a recording client, and the notification recorded."""
    recorder = RecordingEvents()
    notified = []
    monkeypatch.setenv("MEETING_EVENT_BUS_NAME", "lma-test-meeting-events")
    monkeypatch.setattr(index.lma_events, "_CLIENT", recorder)
    monkeypatch.setattr(
        index.lma_events,
        "notify_summary_ready",
        lambda call_id, regenerated=False, graphql=None: notified.append((call_id, regenerated)),
    )
    recorder.notified = notified
    return recorder


@pytest.fixture(autouse=True)
def no_notification(monkeypatch):
    """No test sends the in-app notification's request; the one above records it."""
    monkeypatch.setattr(index.lma_events, "notify_summary_ready", lambda *a, **k: False)


STORED_MEETING = {
    "CallId": CALL_ID,
    "Owner": OWNER,
    "Status": "ENDED",
    "UpdatedAt": "2026-11-19T16:00:00.000Z",
    "Labels": [{"Key": "project", "Value": "acme-claims"}],
    "Audience": "external",
    "SummaryProfile": "discovery-session",
    "CallSummaryText": NEW_SUMMARY,
    # A regeneration does not move UpdatedAt; the state's time is the summary's.
    "CallSummaryState": json.dumps({"source": "generated", "updatedAt": "2026-11-20T09:30:00Z"}),
    "MeetingContext": "the briefing",
    "Agenda": "the agenda",
}


def _install_storing(monkeypatch, **kwargs):
    ddb, fake_lambda, starter, written = install(monkeypatch, **kwargs)

    def store(call_id, text=None, state=None, action_items=None):
        written.append({"call_id": call_id, "text": text, "state": state})
        return {"data": {"updateCallSummaryText": STORED_MEETING}}

    monkeypatch.setattr(index, "write_summary", store)
    return ddb, fake_lambda, starter, written


def test_a_regenerated_summary_publishes_summary_ready_with_ids_only(monkeypatch, events) -> None:
    _install_storing(monkeypatch)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is True
    (entry,) = events.entries
    assert entry["Source"] == "lma"
    assert entry["DetailType"] == "Summary Ready"
    assert entry["EventBusName"] == "lma-test-meeting-events"
    assert json.loads(entry["Detail"]) == {
        "version": 1,
        "meetingId": CALL_ID,
        "owner": OWNER,
        "labels": {"project": "acme-claims"},
        "audience": "external",
        "status": "ENDED",
        "summaryProfile": "discovery-session",
        "occurredAt": "2026-11-20T09:30:00.000Z",
    }
    assert events.notified == [(CALL_ID, True)]


def test_a_failed_regeneration_publishes_nothing(monkeypatch, events) -> None:
    _install_storing(monkeypatch, summary="An error occurred.")
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is False
    assert events.entries == []
    assert events.notified == []


def test_an_unreachable_bus_does_not_fail_the_regeneration(monkeypatch, events) -> None:
    events.fail = True
    _, _, _, written = _install_storing(monkeypatch)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is True
    assert written[-1]["text"] == NEW_SUMMARY


def test_without_a_bus_a_regeneration_publishes_no_event(monkeypatch, events) -> None:
    monkeypatch.delenv("MEETING_EVENT_BUS_NAME")
    _install_storing(monkeypatch)
    assert index.handler(RUN_EVENT, FakeContext())["ok"] is True
    assert events.entries == []
    # The in-app notification is a separate mechanism and still goes.
    assert events.notified == [(CALL_ID, True)]


# ── the daily request limit and who started the run ─────────────────────────


def _limited_to(monkeypatch, limit):
    monkeypatch.setattr(index.lma_request_limits, "daily_limit", lambda is_admin, read=None: limit)


def test_a_run_is_counted_against_the_callers_day(monkeypatch) -> None:
    ddb, _, _, _ = install(monkeypatch)
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is True
    assert list(ddb.counts.values()) == [1]
    ((pk, sk),) = ddb.counts
    assert pk == f"usr#{OWNER}" and sk.startswith("assistant-requests#")


def test_a_run_over_the_daily_limit_is_refused_with_when_the_count_starts_again(
    monkeypatch,
) -> None:
    _limited_to(monkeypatch, 1)
    _, _, starter, written = install(monkeypatch)
    index.handler(start_event({"username": OWNER}), FakeContext())
    starter.calls.clear()
    written.clear()
    result = index.handler(start_event({"username": OWNER}), FakeContext())
    assert result["Success"] is False
    assert "00:00 UTC" in result["Message"]
    assert not starter.calls and not written


def test_a_run_refused_for_another_reason_is_not_counted(monkeypatch) -> None:
    ddb, _, _, _ = install(monkeypatch)
    result = index.handler(start_event({"username": "someone-else"}), FakeContext())
    assert result["Success"] is False
    assert ddb.counts == {}


def test_a_run_that_could_not_be_queued_is_given_back(monkeypatch) -> None:
    ddb, _, _, _ = install(monkeypatch, starter=FakeStarter(error=RuntimeError("throttled")))
    assert index.handler(start_event({"username": OWNER}), FakeContext())["Success"] is False
    assert list(ddb.counts.values()) == [0]


def test_the_second_legs_own_invoke_is_not_counted(monkeypatch) -> None:
    ddb, _, _, _ = install(monkeypatch)
    index.handler({**RUN_EVENT, "RequestedBy": OWNER}, FakeContext())
    assert ddb.counts == {}


def test_the_summariser_is_told_who_started_the_run(monkeypatch) -> None:
    _, fake_lambda, starter, _ = install(monkeypatch)
    index.handler(start_event({"username": OWNER}), FakeContext())
    index.handler(json.loads(starter.calls[0]["Payload"]), FakeContext())
    assert fake_lambda.payloads[-1]["RequestedBy"] == OWNER


def test_a_run_with_no_caller_named_tells_the_summariser_nobody(monkeypatch) -> None:
    _, fake_lambda, _, _ = install(monkeypatch)
    index.handler(RUN_EVENT, FakeContext())
    assert "RequestedBy" not in fake_lambda.payloads[-1]
