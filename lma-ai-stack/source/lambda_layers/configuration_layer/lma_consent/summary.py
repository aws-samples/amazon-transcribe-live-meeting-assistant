# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A meeting's consent record as the MCP get_meeting_consent tool and the meeting
export give it: camelCase, LMA's own values, and no evidence images.

The record is the meeting's ``Consent`` attribute, the shape getMeetingConsent
answers with (without its signed links). See docs/meeting-consent.md.

:func:`meeting_consent_output` is both the get_meeting_consent answer and the
export's ``consent`` part, so the two always give the record in one shape. It
gives the stored values unchanged -- ``mode``, ``rule``, ``status``, each
event's ``decision`` and ``source`` are LMA's own names -- with one entry per
consent event, and says only whether evidence exists.
"""

from __future__ import annotations

from typing import Any, Dict, List, Mapping, Optional

from .rules import normalize_name

# ── the consent record ──────────────────────────────────────────────────────


def speaker_link(event: Mapping[str, Any]) -> Optional[Mapping[str, Any]]:
    """The event's stored ``SpeakerLink``, when it has one in a readable shape."""
    link = event.get("SpeakerLink")
    if not isinstance(link, Mapping) or not link.get("Basis"):
        return None
    # A platform_identity link whose id was removed with the transcript keeps
    # its basis and time, and names nobody.
    if link.get("SegmentId") or link.get("Basis") == "platform_identity":
        return link
    return None


def has_speaker_links(consent: Optional[Mapping[str, Any]]) -> bool:
    """Whether any of the record's events is linked to a transcript speaker."""
    return any(
        isinstance(event, Mapping) and speaker_link(event) is not None
        for event in (consent or {}).get("Events") or []
    )


def consent_events(consent: Mapping[str, Any], speakers: Any = None) -> List[Dict[str, Any]]:
    """One entry per stored consent event, in the order recorded, values unchanged.

    ``at`` is when the reply or attestation happened, or when it was recorded
    if that is all the record holds.

    ``speakerLinkBasis`` and ``speakerLinkedAt`` say how and when the event was
    linked to the transcript speaker who gave it (``same_segment``: the reply
    is that speaker's own line of the transcript; ``platform_identity``: a
    chat reply whose sender the platform gave the same participant id as that
    speaker's rows), and are null for an event that was never linked. The
    platform's id itself is never given. ``speakerId`` is that speaker's participant id, from
    ``speakers`` (an ``lma_speakers.participants.Speakers`` over the meeting's
    final segments), when the transcript still confirms the link; null
    otherwise, and always null without ``speakers``. A name is never matched
    to a speaker.

    ``matchBasis``, ``matchedNameSource`` and ``givenInAdvance`` are set on an
    event of source ``pre_meeting``: how the attendee was matched to the
    participant list (``display_name``), which of the listed person's names
    matched (``list``, ``display_name``, ``short_name`` or ``phone_number``) and the consent
    given in advance it counted (:func:`given_in_advance`); null on every other
    event.

    ``evidenceIds`` are the ids of the evidence images taken for the event
    (an evidence entry's ``EventId``), empty when none was. Neither the images,
    their keys nor the reply's words are part of this output. Added within
    version 1 of the export's schema, so an older export may not have it.
    """
    taken_for: Dict[str, List[str]] = {}
    for entry in consent.get("Evidence") or []:
        if isinstance(entry, Mapping) and entry.get("EventId") and entry.get("EvidenceId"):
            taken_for.setdefault(str(entry["EventId"]), []).append(str(entry["EvidenceId"]))
    out = []
    for event in consent.get("Events") or []:
        if not isinstance(event, Mapping):
            continue
        link = speaker_link(event)
        pre = event.get("PreMeeting") if isinstance(event.get("PreMeeting"), Mapping) else None
        out.append(
            {
                "participantName": event.get("ParticipantName"),
                "decision": event.get("Decision"),
                "source": event.get("Source"),
                "at": event.get("OccurredAt") or event.get("RecordedAt"),
                "speakerId": speakers.linked_id(link) if link and speakers is not None else None,
                "speakerLinkBasis": link.get("Basis") if link else None,
                "speakerLinkedAt": link.get("LinkedAt") if link else None,
                "matchBasis": pre.get("MatchBasis") if pre else None,
                "matchedNameSource": pre.get("MatchedNameSource") if pre else None,
                "givenInAdvance": given_in_advance(pre),
                "evidenceIds": taken_for.get(str(event.get("EventId") or ""), []),
            }
        )
    return out


def given_in_advance(pre: Optional[Mapping[str, Any]]) -> Optional[Dict[str, Any]]:
    """The consent given in advance an event counted, as the export gives it, or None.

    Its scope, when it was given and until when, and the SHA-256 and version of
    the text agreed to; ``withdrawn`` on the objection recorded when it was
    withdrawn during the meeting. Never the person's address or the consent's id.
    """
    if not pre:
        return None
    return {
        "scope": pre.get("Scope"),
        "grantedAt": pre.get("GrantedAt"),
        "validUntil": pre.get("ValidUntil"),
        "noticeHash": pre.get("NoticeHash"),
        "noticeVersion": pre.get("NoticeVersion"),
        "withdrawn": bool(pre.get("Withdrawn")),
    }


#: A participant's consent in the export, from their latest reply.
PARTICIPANT_CONSENT = {"consent": "granted", "objection": "objected"}


def participant_consent(speaker_id: Any, events: List[Mapping[str, Any]]) -> str:
    """``granted``, ``objected`` or ``unknown`` for one transcript speaker.

    From the latest reply among ``events`` (as :func:`consent_events` gives
    them) linked to ``speaker_id``; an attestation is not a reply. ``unknown``
    when no reply is linked to the speaker: a reply under a matching name is
    not counted, because a name does not identify a speaker.

    Also ``unknown`` when the participant who gave that reply (the record's
    own participant, by its display name as the record compares names)
    replied otherwise afterwards in a reply not linked to this speaker, such as
    a chat objection after a spoken consent: the later reply is the one the
    record counts, and nothing says which speaker it came from. A later reply
    can only take a speaker's consent away, never give one.
    """
    if speaker_id is None:
        return "unknown"
    decision: Optional[str] = None
    replier: Optional[str] = None
    for event in events:
        if event.get("source") == "attestation" or event.get("decision") not in PARTICIPANT_CONSENT:
            continue
        if event.get("speakerId") == speaker_id:
            decision = event["decision"]
            replier = normalize_name(event.get("participantName"))
        elif (
            decision is not None
            and replier
            and normalize_name(event.get("participantName")) == replier
            and event["decision"] != decision
        ):
            decision, replier = None, None
    return PARTICIPANT_CONSENT[decision] if decision else "unknown"


#: A reply message's fields in the public record, from the stored ChatMessage.
_MESSAGE_FIELDS = (
    ("Sender", "sender"),
    ("Text", "text"),
    ("MessageId", "messageId"),
    ("PlatformTime", "platformTime"),
    ("ReceivedAt", "receivedAt"),
    ("SnippetSource", "snippetSource"),
    ("SnippetSha256", "snippetSha256"),
    ("SnippetLength", "snippetLength"),
    ("Snippet", "snippet"),
)


def evidence_output(consent: Mapping[str, Any]) -> List[Dict[str, Any]]:
    """The record's evidence entries, without their images or links to them.

    Each with its id, the event it was taken for (``eventId``, null for none),
    when it was taken, its note, the vision check's verdict and explanation
    (``check``, null when none ran), whether the image was deleted after its
    check, and, for the chat screenshot of one typed reply, the message it was
    taken for as the Virtual Participant read it (``message``, null otherwise).
    """
    out: List[Dict[str, Any]] = []
    for entry in consent.get("Evidence") or []:
        if not isinstance(entry, Mapping):
            continue
        check = (
            entry.get("Verification") if isinstance(entry.get("Verification"), Mapping) else None
        )
        message = (
            entry.get("ChatMessage") if isinstance(entry.get("ChatMessage"), Mapping) else None
        )
        out.append(
            {
                "evidenceId": entry.get("EvidenceId"),
                "kind": entry.get("Kind") or "screenshot",
                "eventId": entry.get("EventId") or None,
                "capturedAt": entry.get("CapturedAt"),
                "note": entry.get("Note"),
                "imageDeleted": bool(entry.get("ImageDeletedAt")),
                "check": (
                    {
                        "verdict": check.get("Verdict"),
                        "explanation": check.get("Explanation"),
                        "verifiedAt": check.get("VerifiedAt"),
                    }
                    if check
                    else None
                ),
                "message": (
                    {
                        public: (
                            int(message[stored]) if public == "snippetLength" else message[stored]
                        )
                        for stored, public in _MESSAGE_FIELDS
                        if message.get(stored) is not None
                    }
                    if message
                    else None
                ),
            }
        )
    return out


def meeting_consent_output(
    call_id: str,
    state: Optional[Mapping[str, Any]],
    speakers: Any = None,
    include_evidence: bool = False,
) -> Dict[str, Any]:
    """The meeting's consent record in the public shape, built from ``state``.

    ``state`` is either a getMeetingConsent result or ``{"Consent": <the stored
    record>}``, as the export passes it; ``None`` is read as ``{}``. The value
    returned is the public record (``meetingId``, ``mode``, ``status``,
    ``events`` and the rest), not ``state``'s shape.

    The get_meeting_consent answer and the export's ``consent`` part. A meeting
    whose consent was never started has mode ``off`` and status
    ``not_required``, and ``captureAllowed`` is the meeting's capture gate when
    ``state`` gives one (getMeetingConsent does; the export does not, so it is
    null there).
    ``speakers`` gives each linked event its ``speakerId``; see
    :func:`consent_events`.
    ``rule`` is given for an opt-in meeting only, as only opt-in uses one.
    ``include_evidence`` adds ``evidence`` (see :func:`evidence_output`):
    get_meeting_consent gives it, the export does not.
    """
    state = state or {}
    consent = state.get("Consent") or {}
    mode = consent.get("Mode") or "off"
    attestation = consent.get("Attestation") or None
    capture = consent.get("CaptureAllowed") if consent else state.get("CaptureAllowed")
    out = {
        "meetingId": call_id,
        "mode": mode,
        "rule": (consent.get("Rule") or None) if mode == "opt_in" else None,
        "status": consent.get("Status") or "not_required",
        "captureAllowed": capture,
        "noticePostedAt": consent.get("NoticePostedAt"),
        "notices": [
            {"channel": notice.get("Channel"), "postedAt": notice.get("PostedAt")}
            for notice in consent.get("Notices") or []
            if isinstance(notice, Mapping)
        ],
        "events": consent_events(consent, speakers),
        "attestation": (
            {
                "attestedBy": attestation.get("AttestedBy"),
                "method": attestation.get("Method"),
                "at": attestation.get("AttestedAt"),
            }
            if attestation
            else None
        ),
        "hasEvidence": any(entry for entry in consent.get("Evidence") or []),
        "startedAt": consent.get("StartedAt"),
        "updatedAt": consent.get("UpdatedAt"),
    }
    if include_evidence:
        # Each evidence entry's check and, for a typed reply's image, the
        # message it was taken for; never the image or a link to it.
        out["evidence"] = evidence_output(consent)
    return out
