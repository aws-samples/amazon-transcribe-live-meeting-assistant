#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the meeting consent rules.

What matters is the gate: an opt-in meeting is never captured before its rule
is met or after anybody objects, a notify meeting is captured until somebody
objects, and a meeting with no record is judged by the deployment's mode.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from lma_consent import rules

NOW = "2026-11-02T10:00:00+00:00"


def record(mode, rule=None, **extra):
    base = {"Mode": mode, "Rule": rule, "Events": [], "Participants": []}
    base.update(extra)
    return base


def reply(name, decision, source="chat"):
    return {"ParticipantName": name, "Decision": decision, "Source": source}


# ── the gate ───────────────────────────────────────────────────────────────


def test_off_is_never_gated() -> None:
    assert rules.evaluate(record("off"))[:2] == ("not_required", True)
    assert rules.capture_allowed(record("off"), "opt_in") is True


def test_a_meeting_without_a_record_follows_the_deployment_mode() -> None:
    assert rules.capture_allowed(None, "off") is True
    assert rules.capture_allowed(None, "notify") is True
    assert rules.capture_allowed(None, "opt_in") is False
    assert rules.capture_allowed({}, "opt_in") is False


def test_notify_is_captured_until_somebody_objects() -> None:
    meeting = record("notify")
    assert rules.evaluate(meeting)[:2] == ("pending", True)
    meeting["NoticePostedAt"] = NOW
    assert rules.evaluate(meeting)[:2] == ("granted", True)
    meeting["Events"].append(reply("Ana", "objection"))
    assert rules.evaluate(meeting)[:2] == ("objected", False)
    assert rules.capture_allowed(meeting, "off") is False


def test_each_participant_needs_every_listed_participant() -> None:
    meeting = record("opt_in", "each_participant", NoticePostedAt=NOW)
    assert rules.evaluate(meeting)[:2] == ("pending", False)
    meeting["Participants"] = ["Ana Silva", "Bo Chen"]
    meeting["Events"].append(reply("ana silva", "consent"))
    status, allowed, reason = rules.evaluate(meeting)
    assert (status, allowed) == ("pending", False)
    assert "1 participant has not consented" in reason
    meeting["Events"].append(reply("BO  CHEN", "consent", source="voice"))
    assert rules.evaluate(meeting)[:2] == ("granted", True)


def test_a_participant_who_joins_later_withholds_capture_again() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        NoticePostedAt=NOW,
        Participants=["Ana"],
        Events=[reply("Ana", "consent")],
    )
    assert rules.capture_allowed(meeting, "opt_in") is True
    meeting["Participants"].append("Cy")
    assert rules.capture_allowed(meeting, "opt_in") is False


def test_an_objection_outweighs_the_owners_attestation() -> None:
    meeting = record("opt_in", "owner_attests", NoticePostedAt=NOW)
    assert rules.evaluate(meeting)[:2] == ("pending", False)
    meeting["Attestation"] = {"AttestedBy": "owner", "Method": "verbal"}
    assert rules.evaluate(meeting)[:2] == ("granted", True)
    meeting["Events"].append(reply("Bo", "objection"))
    assert rules.evaluate(meeting)[:2] == ("objected", False)


def test_an_objection_from_somebody_who_left_still_stands() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        Participants=["Ana"],
        Events=[reply("Ana", "consent"), reply("Bo", "objection")],
    )
    assert rules.evaluate(meeting)[:2] == ("objected", False)


def test_the_latest_reply_of_a_participant_counts() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        NoticePostedAt=NOW,
        Participants=["Ana"],
        Events=[reply("Ana", "objection"), reply("Ana", "consent")],
    )
    assert rules.evaluate(meeting)[:2] == ("granted", True)
    meeting["Events"].append(reply("Ana", "objection"))
    assert rules.evaluate(meeting)[:2] == ("objected", False)


def test_an_attestation_entry_is_not_a_participants_reply() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        Participants=["Owner"],
        Events=[reply("Owner", "consent", source="attestation")],
    )
    assert rules.evaluate(meeting)[:2] == ("pending", False)


def test_an_unknown_mode_is_never_captured() -> None:
    # A record with a mode this module does not know (the resolver never
    # writes one) is not consent, and the gate and the record agree on that.
    unknown = record("something_new")
    assert rules.evaluate(unknown)[:2] == ("pending", False)
    for deployment_mode in ("off", "notify", "opt_in"):
        assert rules.capture_allowed(unknown, deployment_mode) is False


# ── status history ─────────────────────────────────────────────────────────


def test_a_change_of_status_is_logged_once() -> None:
    meeting = record("opt_in", "owner_attests", NoticePostedAt=NOW)
    rules.apply_evaluation(meeting, NOW)
    rules.apply_evaluation(meeting, NOW)
    assert [entry["Status"] for entry in meeting["StatusHistory"]] == ["pending"]
    meeting["Attestation"] = {"AttestedBy": "owner"}
    rules.apply_evaluation(meeting, "2026-11-02T10:05:00+00:00")
    assert [entry["Status"] for entry in meeting["StatusHistory"]] == ["pending", "granted"]
    assert meeting["StatusHistory"][-1]["CaptureAllowed"] is True
    assert meeting["Status"] == "granted" and meeting["CaptureAllowed"] is True


def test_the_status_history_keeps_the_newest_entries() -> None:
    meeting = record("opt_in", "each_participant", Participants=["Ana"])
    for index in range(rules.MAX_STATUS_HISTORY + 10):
        decision = "consent" if index % 2 == 0 else "objection"
        meeting["Events"].append(reply("Ana", decision))
        rules.apply_evaluation(meeting, f"t{index:04d}")
    assert len(meeting["StatusHistory"]) == rules.MAX_STATUS_HISTORY
    assert meeting["StatusHistory"][-1]["At"] == f"t{rules.MAX_STATUS_HISTORY + 9:04d}"


def test_compacting_the_events_keeps_every_participants_latest_reply() -> None:
    events = [reply("Ana", "objection")] + [reply("Bo", "consent") for _ in range(40)]
    meeting = record("opt_in", "each_participant", Participants=["Bo"], Events=events)
    before = rules.evaluate(meeting)
    meeting["Events"] = rules.compact_events(events, 10)
    assert len(meeting["Events"]) == 10
    assert meeting["Events"][0] == reply("Ana", "objection")
    assert rules.evaluate(meeting) == before == ("objected", False, "1 participant objected")


def test_compacting_leaves_a_short_list_alone() -> None:
    events = [reply("Ana", "consent")]
    assert rules.compact_events(events, 10) == events


# ── replies ────────────────────────────────────────────────────────────────

CONSENT = rules.split_phrases(rules.DEFAULT_SETTINGS["consentPhrases"])
OBJECTION = rules.split_phrases(rules.DEFAULT_SETTINGS["objectionPhrases"])


@pytest.mark.parametrize(
    "text,expected",
    [
        ("I consent", "consent"),
        ("i CONSENT!", "consent"),
        ("Sure, I agree.", "consent"),
        ("I do not consent", "objection"),
        ("I don’t consent", "objection"),
        ("I object", "objection"),
        ("Please stop recording", "objection"),
        ("I agree with Ana but I object to recording", "objection"),
        ("consenting adults", None),
        ("I disagree", None),
        ("Good morning", None),
        ("", None),
        (None, None),
    ],
)
def test_replies_are_classified_with_objections_first(text, expected) -> None:
    assert rules.classify_reply(text, CONSENT, OBJECTION) == expected


def test_names_match_case_and_spacing_insensitively() -> None:
    assert rules.normalize_name("  Ana   SILVA ") == rules.normalize_name("ana silva")
    assert rules.normalize_name(None) == ""


# ── settings ───────────────────────────────────────────────────────────────


def test_settings_of_the_wrong_kind_fall_back_to_the_defaults() -> None:
    settings = rules.effective_settings(
        {"mode": "always", "consentRule": 3, "allowPerMeetingOverride": "no"}
    )
    assert settings["mode"] == "off"
    assert settings["consentRule"] == "each_participant"
    assert settings["allowPerMeetingOverride"] is True
    assert settings["consentPhrases"][0] == "I consent"


def test_a_saved_mode_is_used() -> None:
    settings = rules.effective_settings({"mode": "opt_in", "consentRule": "owner_attests"})
    assert (settings["mode"], settings["consentRule"]) == ("opt_in", "owner_attests")


@pytest.mark.parametrize(
    "mode,rule,allowed",
    [
        ("opt_in", "each_participant", True),
        ("opt_in", "owner_attests", True),
        ("notify", None, False),
        ("off", None, False),
    ],
)
def test_without_overrides_a_meeting_may_only_be_as_strict_or_stricter(mode, rule, allowed) -> None:
    settings = rules.effective_settings(
        {"mode": "opt_in", "consentRule": "owner_attests", "allowPerMeetingOverride": False}
    )
    assert rules.override_permitted(settings, mode, rule)[0] is allowed


def test_with_overrides_any_mode_is_permitted() -> None:
    settings = rules.effective_settings({"mode": "opt_in"})
    assert rules.override_permitted(settings, "off", None) == (True, "")


def test_the_notice_placeholders_are_filled() -> None:
    text = rules.render_notice(
        rules.DEFAULT_SETTINGS["optInNoticeText"],
        lma_user="Ana",
        meeting="Weekly sync",
        consent_phrase="I consent",
        objection_phrase="I object",
    )
    assert text.startswith("Ana would like to record and transcribe this meeting (Weekly sync)")
    assert "{" not in text
    # The shipped texts carry no reply instruction: each capture client adds
    # its own. A customised text may still name the phrases.
    assert "Reply" not in text and "I consent" not in text
    custom = rules.render_notice(
        'Reply "{consent_phrase}" or "{objection_phrase}".',
        consent_phrase="I consent",
        objection_phrase="I object",
    )
    assert custom == 'Reply "I consent" or "I object".'
    assert rules.render_notice("{other} {LMA_USER}") == "{other} The meeting organizer"


def test_the_seeded_defaults_are_the_rules_defaults() -> None:
    shipped = (
        Path(__file__).resolve().parents[3]
        / "lambda_functions"
        / "configuration_seeder"
        / "defaults"
        / "MeetingConsent.json"
    )
    assert json.loads(shipped.read_text(encoding="utf-8")) == rules.DEFAULT_SETTINGS


# ── size ───────────────────────────────────────────────────────────────────


def _full_record():
    """Every list at its cap and every text at its longest."""
    long_name = "N" * rules.MAX_NAME_LENGTH
    names = [
        f"{index:03d}{long_name}"[: rules.MAX_NAME_LENGTH]
        for index in range(rules.MAX_PARTICIPANTS)
    ]
    text = "w" * rules.MAX_TEXT_LENGTH
    return {
        "Mode": "opt_in",
        "Rule": "each_participant",
        "NoticeText": "n" * rules.MAX_NOTICE_LENGTH,
        "Notices": [
            {
                "Channel": "chat",
                "Text": "n" * rules.MAX_NOTICE_LENGTH,
                "PostedAt": NOW,
                "PostedBy": "LMA",
            }
        ]
        * rules.MAX_NOTICES,
        "Participants": names,
        "ParticipantsSeen": names + [f"x{n}" for n in names],
        "Events": [
            {
                "EventId": "0123456789abcdef",
                "ParticipantName": names[index % len(names)],
                "Decision": "consent",
                "Source": "chat",
                "Text": text,
                "OccurredAt": NOW,
                "RecordedAt": NOW,
                "RecordedBy": long_name,
            }
            for index in range(rules.MAX_EVENTS)
        ],
        "Evidence": [
            {
                "EvidenceId": "0123456789abcdef",
                "S3Key": "k" * 256,
                "Note": text,
                "EventId": "0123456789abcdef",
                "OwnNames": [long_name] * 3,
                # The message as read, each field at the longest the resolver keeps.
                "ChatMessage": {
                    "Sender": long_name,
                    "Text": text,
                    "ReceivedAt": NOW,
                    "MessageId": "m" * 200,
                    "PlatformTime": "t" * 64,
                    "SnippetSource": "page",
                    "SnippetSha256": "a" * 64,
                    "SnippetLength": 16000,
                    "Snippet": "h" * 1500,
                },
                "Verification": {
                    "Verdict": "not_visible",
                    "Explanation": "e" * rules.MAX_EXPLANATION_LENGTH,
                    "Details": {"ModelId": "m" * 64, "Confidence": 0.5, "Summary": "s" * 500},
                    "Replies": [{"Name": long_name, "Text": text, "Decision": "consent"}] * 100,
                    "MissingParticipants": names,
                },
            }
        ]
        * rules.MAX_EVIDENCE,
        "StatusHistory": [
            {"Status": "pending", "CaptureAllowed": False, "At": NOW, "Reason": "r" * 100}
        ]
        * rules.MAX_STATUS_HISTORY,
    }


def test_a_record_at_every_cap_is_brought_within_the_budget() -> None:
    record = _full_record()
    assert rules.record_size(record) > rules.MAX_RECORD_BYTES
    before = rules.evaluate(record)
    rules.fit_to_budget(record)
    assert rules.record_size(record) <= rules.MAX_RECORD_BYTES
    assert rules.evaluate(record) == before
    assert len(record["Participants"]) == rules.MAX_PARTICIPANTS


def test_a_record_at_every_cap_keeps_each_reply_message_s_hash_and_length() -> None:
    record = _full_record()
    rules.fit_to_budget(record)
    for entry in record["Evidence"]:
        message = entry["ChatMessage"]
        assert "Snippet" not in message
        assert message["SnippetSha256"] == "a" * 64
        assert message["SnippetLength"] == 16000
        assert message["Sender"] == "N" * rules.MAX_NAME_LENGTH
        assert message["MessageId"] == "m" * 200
        assert message["ReceivedAt"] == NOW


def test_a_record_with_room_keeps_each_reply_message_s_snippet() -> None:
    meeting = record("opt_in", "each_participant", NoticeText="n" * 2000, Events=[])
    meeting["Evidence"] = [
        {
            "EvidenceId": f"e{n}",
            "Note": "w" * 500,
            "ChatMessage": {
                "Sender": "Bo",
                "Text": "I agree",
                "SnippetSha256": "a" * 64,
                "SnippetLength": 1500,
                "Snippet": "h" * 1500,
            },
        }
        for n in range(5)
    ]
    rules.fit_to_budget(meeting, limit=rules.record_size(meeting) - 1000)
    assert all(e["ChatMessage"]["Snippet"] == "h" * 1500 for e in meeting["Evidence"])


def test_shrinking_keeps_an_objection_and_its_words_when_it_can() -> None:
    record = _full_record()
    record["Events"].append(
        {"ParticipantName": "Bo", "Decision": "objection", "Source": "chat", "Text": "I object"}
    )
    rules.fit_to_budget(record)
    assert rules.evaluate(record)[:2] == ("objected", False)
    assert any(e["ParticipantName"] == "Bo" for e in record["Events"])


def test_a_record_within_the_budget_is_left_alone() -> None:
    record = {"Mode": "notify", "Events": [reply("Ana", "consent")]}
    assert rules.fit_to_budget(record) == {"Mode": "notify", "Events": [reply("Ana", "consent")]}


def test_a_record_that_cannot_fit_is_refused() -> None:
    record = {"Mode": "notify", "NoticeText": "n" * 2000, "Events": []}
    with pytest.raises(rules.RecordFull):
        rules.fit_to_budget(record, limit=100)


def test_the_evidence_check_offers_the_key_frame_reader_models() -> None:
    schemas = Path(__file__).resolve().parents[1] / "lma_config" / "schemas"
    consent_schema = json.loads((schemas / "meeting_consent.json").read_text(encoding="utf-8"))
    models = json.loads((schemas / "language_models.json").read_text(encoding="utf-8"))
    assert (
        consent_schema["properties"]["verifierModelId"]["enum"]
        == models["properties"]["keyframeTextModelId"]["enum"]
    )
    assert (
        rules.DEFAULT_SETTINGS["verifierModelId"]
        in models["properties"]["keyframeTextModelId"]["enum"]
    )


def test_consent_outside_the_chat_is_listed_by_its_latest_reply() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        Participants=["Ana Silva", "Bo Chen", "Cy Diaz", "Dee Ek", "Eve Fo"],
        Events=[
            reply("ana silva", "consent"),
            reply("Bo Chen", "consent", source="voice"),
            reply("Cy Diaz", "consent", source="voice"),
            reply("Cy Diaz", "consent"),
            reply("Dee Ek", "consent", source="ui"),
            reply("Eve Fo", "consent", source="voice"),
            reply("Eve Fo", "objection"),
            reply("Owner", "consent", source="attestation"),
        ],
    )
    # Ana and Cy last consented in the chat; Eve's latest reply is an objection.
    assert rules.consented_outside_chat(meeting) == ["Bo Chen", "Dee Ek"]
    assert rules.consented_outside_chat(None) == []
    assert rules.consented_outside_chat(record("notify")) == []


# ── linking a reply to the transcript speaker who gave it ──────────────────


def line(segment_id="s2-r1-g0-s4", channel="REMOTE", speaker="Bo Chen (spk_0)"):
    return {"SegmentId": segment_id, "Channel": channel, "Speaker": speaker}


def test_a_spoken_reply_is_linked_to_its_own_transcript_line() -> None:
    link, why = rules.speaker_link(line(), "bo  chen", "voice", NOW, "LMA")
    assert why == ""
    assert link == {
        "Basis": "same_segment",
        "SegmentId": "s2-r1-g0-s4",
        "Channel": "REMOTE",
        "Speaker": "Bo Chen (spk_0)",
        "LinkedAt": NOW,
        "LinkedBy": "LMA",
    }
    # A line without a voice label, on the channel's older stored name.
    link, _ = rules.speaker_link(
        line(channel="CALLER", speaker="Bo Chen"), "Bo Chen", "voice", NOW, "LMA"
    )
    assert (link["Channel"], link["Speaker"]) == ("REMOTE", "Bo Chen")


@pytest.mark.parametrize(
    "value, name, source",
    [
        (None, "Bo Chen", "voice"),
        ("s1", "Bo Chen", "voice"),
        # Only speech is a line of the transcript a reply can be.
        (line(), "Bo Chen", "chat"),
        (line(), "Bo Chen", "ui"),
        (line(channel="MEETING_CHAT"), "Bo Chen", "voice"),
        (line(channel="AGENT_ASSISTANT"), "Bo Chen", "voice"),
        # The line's speaker is somebody else, or nobody in particular.
        (line(), "Ana Silva", "voice"),
        (line(speaker="Unknown (spk_0)"), "Unidentified participant", "voice"),
        (line(speaker="Bo Chen (spk_0) and Ana"), "Bo Chen", "voice"),
        (line(segment_id=""), "Bo Chen", "voice"),
        (line(segment_id="x" * 129), "Bo Chen", "voice"),
        (line(speaker="B" * 121), "B" * 100, "voice"),
        (line(), "", "voice"),
    ],
)
def test_a_link_that_does_not_name_the_reply_s_own_speech_is_not_stored(
    value, name, source
) -> None:
    link, why = rules.speaker_link(value, name, source, NOW, "LMA")
    assert link is None and why


def by_id(platform_id="8:acs:bo", channel="REMOTE", speaker="Bo Chen (spk_0)", **extra):
    return {
        "Basis": "platform_identity",
        "PlatformParticipantId": platform_id,
        "Channel": channel,
        "Speaker": speaker,
        **extra,
    }


def test_a_chat_reply_is_linked_by_its_sender_s_platform_id_without_comparing_names() -> None:
    link, why = rules.speaker_link(by_id(), "Robert (guest)", "chat", NOW, "LMA")
    assert why == ""
    assert link == {
        "Basis": "platform_identity",
        "PlatformParticipantId": "8:acs:bo",
        "Channel": "REMOTE",
        "Speaker": "Bo Chen (spk_0)",
        "LinkedAt": NOW,
        "LinkedBy": "LMA",
    }
    # Nothing the client sent beyond the link's own fields is kept.
    link, _ = rules.speaker_link(by_id(SegmentId="s1", Extra="x"), "Bo", "chat", NOW, "LMA")
    assert set(link) == {
        "Basis",
        "PlatformParticipantId",
        "Channel",
        "Speaker",
        "LinkedAt",
        "LinkedBy",
    }


@pytest.mark.parametrize(
    "value, source",
    [
        # Only a chat reply is linked by its sender's id.
        (by_id(), "voice"),
        (by_id(), "ui"),
        (by_id(), "attestation"),
        (by_id(platform_id=""), "chat"),
        (by_id(platform_id="x" * 257), "chat"),
        (by_id(platform_id=12345), "chat"),
        (by_id(channel="MEETING_CHAT"), "chat"),
        (by_id(speaker=""), "chat"),
        (by_id(speaker="B" * 121), "chat"),
        ({**by_id(), "Basis": "same_name"}, "chat"),
        # A same_segment link is still only for a reply said aloud.
        (line(), "chat"),
    ],
)
def test_a_platform_link_that_does_not_hold_is_not_stored(value, source) -> None:
    link, why = rules.speaker_link(value, "Bo Chen", source, NOW, "LMA")
    assert link is None and why


def test_removing_platform_ids_keeps_each_link_s_basis_and_time() -> None:
    meeting = record("notify")
    chat_link = {**by_id(), "LinkedAt": NOW, "LinkedBy": "LMA"}
    meeting["Events"] = [
        {**reply("Bo", "consent"), "SpeakerLink": chat_link},
        linked("Ana", "consent", "Ana (spk_1)"),
        reply("Cy", "objection"),
    ]
    stripped, changed = rules.without_platform_ids(meeting)
    assert changed
    assert stripped["Events"][0]["SpeakerLink"] == {
        "Basis": "platform_identity",
        "Channel": "REMOTE",
        "Speaker": "Bo Chen (spk_0)",
        "LinkedAt": NOW,
        "LinkedBy": "LMA",
    }
    assert stripped["Events"][1:] == meeting["Events"][1:]
    # The record read is not changed in place.
    assert "PlatformParticipantId" in meeting["Events"][0]["SpeakerLink"]
    assert rules.without_platform_ids(stripped) == (stripped, False)
    assert rules.without_platform_ids(None) == ({}, False)


def test_removing_message_elements_keeps_each_message_s_hash_and_words() -> None:
    meeting = record("notify")
    message = {
        "Sender": "Bo",
        "Text": "I agree",
        "ReceivedAt": NOW,
        "MessageId": "m-7",
        "PlatformTime": "4:17 AM",
        "SnippetSource": "page",
        "SnippetSha256": "a" * 64,
        "SnippetLength": 900,
        "Snippet": "<div>Bo I agree</div>",
    }
    meeting["Evidence"] = [
        {"EvidenceId": "e1", "ChatMessage": message},
        {"EvidenceId": "e2", "Kind": "screenshot"},
    ]
    stripped, changed = rules.without_message_elements(meeting)
    assert changed
    assert stripped["Evidence"][0]["ChatMessage"] == {
        key: value for key, value in message.items() if key not in ("Snippet", "MessageId")
    }
    assert stripped["Evidence"][1] == meeting["Evidence"][1]
    # The record read is not changed in place.
    assert meeting["Evidence"][0]["ChatMessage"]["Snippet"]
    assert rules.without_message_elements(stripped) == (stripped, False)
    assert rules.without_message_elements(None) == ({}, False)


def test_a_platform_link_is_kept_when_the_record_is_shrunk() -> None:
    meeting = record("notify", NoticeText="n" * 2000)
    meeting["Events"] = []
    for n in range(40):
        event = reply(f"p{n}", "consent", source="chat")
        event["Text"] = "w" * 500
        event["SpeakerLink"] = {**by_id(platform_id=f"id-{n}", speaker=f"p{n}"), "LinkedAt": NOW}
        meeting["Events"].append(event)
    rules.fit_to_budget(meeting, limit=rules.record_size(meeting) - 1000)
    assert all(e["SpeakerLink"]["PlatformParticipantId"] for e in meeting["Events"])
    assert all("SegmentId" not in e["SpeakerLink"] for e in meeting["Events"])


def linked(name, decision, speaker, segment_id="s1"):
    event = reply(name, decision, source="voice")
    event["SpeakerLink"] = {
        "Basis": "same_segment",
        "SegmentId": segment_id,
        "Channel": "REMOTE",
        "Speaker": speaker,
        "LinkedAt": NOW,
        "LinkedBy": "LMA",
    }
    return event


def test_compaction_keeps_each_linked_speaker_s_latest_reply() -> None:
    events = [linked("Bo", "consent", "Bo (spk_0)")]
    events += [reply("Bo", "consent")] + [reply(f"p{n}", "consent") for n in range(20)]
    kept = rules.compact_events(events, limit=5)
    # Bo's latest reply is the chat one, but the linked one is still the speaker's.
    assert events[0] in kept and events[1] in kept


def test_a_record_at_every_cap_with_every_reply_linked_is_brought_within_the_budget() -> None:
    full = _full_record()
    for index, event in enumerate(full["Events"]):
        name = event["ParticipantName"]
        event.update(linked(name, "consent", f"{name} (spk_{index})", segment_id="s" * 128))
    before = rules.evaluate(full)
    rules.fit_to_budget(full)
    assert rules.record_size(full) <= rules.MAX_RECORD_BYTES
    # Links are given up last, oldest first, and never change the status.
    assert rules.evaluate(full) == before
    kept = [e for e in full["Events"] if e.get("SpeakerLink")]
    assert kept and full["Events"][-1].get("SpeakerLink", {}).get("Basis") == "same_segment"
    # Each typed reply's message still matches the element it was read from.
    for entry in full["Evidence"]:
        assert entry["ChatMessage"]["SnippetSha256"] == "a" * 64
        assert entry["ChatMessage"]["SnippetLength"] == 16000


def test_a_record_with_room_keeps_each_latest_reply_s_link() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        NoticeText="n" * 2000,
        Events=[linked(f"p{n}", "consent", f"p{n} (spk_0)") for n in range(40)],
    )
    for event in meeting["Events"]:
        event["Text"] = "w" * 500
    rules.fit_to_budget(meeting, limit=rules.record_size(meeting) - 1000)
    assert all(e["SpeakerLink"]["Basis"] == "same_segment" for e in meeting["Events"])


def test_a_record_at_every_cap_with_every_reply_linked_by_platform_id_fits_the_budget() -> None:
    full = _full_record()
    for index, event in enumerate(full["Events"]):
        name = event["ParticipantName"]
        event["Source"] = "chat"
        event["SpeakerLink"] = {
            **by_id(platform_id="i" * 256, speaker=f"{name} (spk_{index})"),
            "LinkedAt": NOW,
            "LinkedBy": "LMA",
        }
    before = rules.evaluate(full)
    rules.fit_to_budget(full)
    assert rules.record_size(full) <= rules.MAX_RECORD_BYTES
    assert rules.evaluate(full) == before
    # Each reply keeps its id, which get_meeting_consent matches a stored link by.
    assert all(e.get("EventId") for e in full["Events"])
    latest = full["Events"][-1].get("SpeakerLink") or {}
    assert latest.get("Basis") == "platform_identity"
    assert latest.get("PlatformParticipantId") == "i" * 256
    assert "LinkedBy" not in latest and "SegmentId" not in latest


# ── consent given in advance ───────────────────────────────────────────────


def advance_consent(name):
    return {"ParticipantName": name, "Decision": "consent", "Source": "pre_meeting"}


def test_a_consent_given_in_advance_counts_for_an_attendee_with_no_other_reply() -> None:
    meeting = record("opt_in", "each_participant", Participants=["Bo"], NoticePostedAt=NOW)
    meeting["Events"] = [advance_consent("Bo")]
    assert rules.evaluate(meeting)[:2] == ("granted", True)


def test_an_objection_wins_over_a_consent_given_in_advance_whatever_the_order() -> None:
    for events in (
        [reply("Bo", "objection"), advance_consent("Bo")],
        [advance_consent("Bo"), reply("Bo", "objection")],
        [advance_consent("Bo"), reply("Bo", "objection", source="pre_meeting")],
    ):
        meeting = record("opt_in", "each_participant", Participants=["Bo"], Events=events)
        assert rules.evaluate(meeting)[:2] == ("objected", False), events


def test_a_reply_in_the_meeting_decides_over_a_consent_given_in_advance() -> None:
    events = [advance_consent("Bo"), reply("Bo", "objection"), reply("Bo", "consent")]
    assert rules.latest_decisions(events) == {"bo": "consent"}
    assert rules.latest_replies(events)["bo"]["Source"] == "chat"


def test_compaction_keeps_the_reply_that_decides_beside_a_consent_given_in_advance() -> None:
    events = [reply("Bo", "objection")] + [reply(f"P{i}", "consent") for i in range(20)]
    events.append(advance_consent("Bo"))
    kept = rules.compact_events(events, limit=5)
    assert reply("Bo", "objection") in kept and advance_consent("Bo") in kept
    assert rules.latest_decisions(kept)["bo"] == "objection"


def test_a_consent_given_in_advance_is_one_given_outside_the_chat() -> None:
    meeting = record(
        "opt_in", "each_participant", Participants=["Bo"], Events=[advance_consent("Bo")]
    )
    assert rules.consented_outside_chat(meeting) == ["Bo"]


# ── the notice, in opt-in ──────────────────────────────────────────────────


@pytest.mark.parametrize(
    "rule, met",
    [
        ("each_participant", {"Participants": ["Ana", "Bo"]}),
        ("owner_attests", {"Attestation": {"AttestedBy": "owner", "Method": "verbal"}}),
    ],
)
def test_opt_in_is_granted_only_once_the_notice_is_recorded_as_posted(rule, met) -> None:
    events = [reply("Ana", "consent", source="voice"), advance_consent("Bo")]
    meeting = record("opt_in", rule, Events=events, **met)
    status, allowed, reason = rules.evaluate(meeting)
    assert (status, allowed) == ("pending", False)
    assert "notice has not been recorded as posted" in reason
    assert rules.capture_allowed(meeting, "opt_in") is False
    meeting["NoticePostedAt"] = NOW
    assert rules.evaluate(meeting)[:2] == ("granted", True)
    assert rules.capture_allowed(meeting, "opt_in") is True


def test_consent_given_in_advance_by_everyone_present_waits_for_the_notice() -> None:
    meeting = record(
        "opt_in",
        "each_participant",
        Participants=["Ana", "Bo"],
        Events=[advance_consent("Ana"), advance_consent("Bo")],
    )
    rules.apply_evaluation(meeting, NOW)
    assert (meeting["Status"], meeting["CaptureAllowed"]) == ("pending", False)
    meeting["NoticePostedAt"] = NOW
    rules.apply_evaluation(meeting, "2026-11-02T10:01:00+00:00")
    assert [entry["Status"] for entry in meeting["StatusHistory"]] == ["pending", "granted"]


def test_an_opt_in_meeting_waiting_for_its_rule_gives_the_rule_as_its_reason() -> None:
    # The notice is the last thing an opt-in meeting waits for: while its rule
    # is not met yet, the reason says what the rule still needs.
    meeting = record("opt_in", "each_participant", Participants=["Ana", "Bo"])
    assert "2 participants have not consented" in rules.evaluate(meeting)[2]
    assert "waiting for the meeting owner" in rules.evaluate(record("opt_in", "owner_attests"))[2]


def test_an_objection_decides_an_opt_in_meeting_whether_or_not_the_notice_was_posted() -> None:
    meeting = record("opt_in", "each_participant", Participants=["Ana"])
    meeting["Events"].append(reply("Ana", "objection"))
    assert rules.evaluate(meeting)[:2] == ("objected", False)


@pytest.mark.parametrize(
    "value, source, expected",
    [
        (["captions", "listening"], "voice", ["listening", "captions"]),
        (["captions", "captions", 7, "other"], "voice", ["captions"]),
        (["listening"], "chat", []),
        ("listening", "voice", []),
        (None, "voice", []),
    ],
)
def test_a_spoken_reply_keeps_only_the_known_signals_once_in_order(value, source, expected) -> None:
    assert rules.reply_signals(value, source) == expected


def test_signals_are_merged_in_order() -> None:
    assert rules.merged_signals(["captions"], ["listening", "nope"]) == ["listening", "captions"]
    assert rules.merged_signals(None, []) == []


def test_reading_replies_from_captions_is_on_by_default() -> None:
    assert rules.DEFAULT_SETTINGS["readCaptionReplies"] is True
