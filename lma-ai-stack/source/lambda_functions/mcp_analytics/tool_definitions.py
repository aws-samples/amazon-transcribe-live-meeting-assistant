# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The MCP definitions of the meeting tools.

The API key endpoint serves them; the OAuth endpoint (the AgentCore Gateway
target) serves the seven original tools in index.MCP_TOOLS only.

A tool whose annotations carry ``readOnlyHint: true`` changes nothing and is
answered for any key. Every other tool here changes something and is answered
only for a key with the read-write scope (index.scope_allows); a key without it
is not offered them in tools/list either. ``destructiveHint`` marks the tools
whose change cannot be taken back or takes something away from people. That
includes the tools that replace one of a meeting's preparation settings as a
whole and clear it when sent an empty one: update_meeting_agenda (the agenda),
set_meeting_context, set_meeting_checklist (the whole checklist),
update_meeting_metadata (which replaces the labels, and sets the audience,
summary profile and live guidance it is given) and update_scheduled_meeting (a scheduled Virtual
Participant's settings). A tool that changes one part, such
as update_checklist_item, is not destructive. ``idempotentHint`` marks the ones
that change nothing more when called again with the same arguments.

Each value an argument accepts is named in its description too, as the
original tools' descriptions do for the gateway's schema format, which has no
``enum``.
"""

from typing import Any, Dict, List

#: The whiteboard templates, as lma_whiteboards.rules.TEMPLATES names them
#: (test_whiteboard_tools checks the two agree).
WHITEBOARD_TEMPLATES = [
    "decisions",
    "process",
    "architecture",
    "comparison",
    "timeline",
    "gantt",
    "user_stories",
    "raci",
    "risks",
    "decision_log",
    "retrospective",
    "requirements",
    "gaps",
    "stride",
    "blank",
]

READ_ONLY = {"readOnlyHint": True, "destructiveHint": False, "idempotentHint": True}
WRITE = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": False}
WRITE_IDEMPOTENT = {"readOnlyHint": False, "destructiveHint": False, "idempotentHint": True}
DESTRUCTIVE = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": False}
DESTRUCTIVE_IDEMPOTENT = {"readOnlyHint": False, "destructiveHint": True, "idempotentHint": True}

MEETING_ID = {"type": "string", "description": "Meeting ID (CallId)"}
VP_ID = {"type": "string", "description": "Virtual Participant id"}

LABELS = {
    "type": "object",
    "additionalProperties": {"type": "string"},
    "description": (
        'Labels as an object of key to value, for example {"project": "website-relaunch"}: '
        "at most 20; a key is 1 to 63 lower-case letters, digits, '.', '_' and '-', starting "
        "with a letter or digit; a value is at most 256 characters"
    ),
}
AUDIENCE = {
    "type": "string",
    "enum": ["internal", "external", ""],
    "description": (
        "internal (only the owner's organization) or external (customers or partners "
        "present); an empty string clears it"
    ),
}
CONTEXT = {
    "type": "string",
    "description": (
        "The meeting context: a Markdown briefing for the meeting assistant and the "
        "summary (goals, background, terms), at most 20000 characters"
    ),
}
CHECKLIST_ITEM = {
    "type": "object",
    "properties": {
        "itemId": {
            "type": "string",
            "description": (
                "A stable id you choose, unique in the meeting: 1 to 64 letters, digits, "
                "'.', '_', ':' and '-'"
            ),
        },
        "text": {"type": "string", "description": "What the item is, at most 500 characters"},
        "kind": {
            "type": "string",
            "enum": ["question", "topic", "risk", "confirm", "decision", "action"],
            "description": "question, topic, risk, confirm, decision or action",
        },
        "priority": {
            "type": "string",
            "enum": ["must", "should", "could"],
            "description": "must, should (the default) or could",
        },
        "source": {
            "type": "string",
            "description": "An opaque reference of yours, returned unchanged (at most 256 characters)",
        },
    },
    "required": ["itemId", "text", "kind"],
}
CHECKLIST = {
    "type": "array",
    "items": CHECKLIST_ITEM,
    "description": "The checklist: at most 100 items the meeting should cover",
}
SHARE_WITH = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        "Email addresses of LMA users to share the meeting with once the Virtual "
        "Participant creates it (at most 50); the Virtual Participant itself is not shared"
    ),
}
PARTICIPANT = {
    "type": "object",
    "properties": {
        "name": {
            "type": "string",
            "description": "The person's name, at most 200 characters (optional)",
        },
        "email": {"type": "string", "description": "The person's email address"},
    },
    "required": ["email"],
}
PARTICIPANTS = {
    "type": "array",
    "items": {
        "anyOf": [PARTICIPANT, {"type": "string", "description": "An email address on its own"}]
    },
    "description": (
        "The participant list: the people expected at the meeting, for example a calendar "
        "invite's attendees, each {name, email} or an email address on its own (at most 100; "
        "an address is listed once). "
        "With the deployment's Meeting Sharing setting on (the default), the meeting is "
        "shared, read-only, with each person listed, from when it starts"
    ),
}
AGENDA = {
    "type": "string",
    "description": "The agenda, one item per line (at most 10000 characters)",
}
SUMMARY_PROFILE = {
    "type": "string",
    "description": (
        "The summary profile the meeting is summarised with, for example discovery-session "
        "(list_summary_profiles lists them); default, or an empty string, for the default"
    ),
}
PLAYBOOK = {
    "type": "string",
    "description": (
        "The meeting playbook for the meeting: a playbook's skill id, such as sprint-planning, "
        "or none for no playbook; an empty string removes the choice, so the configuration "
        "profile's default playbook applies when the meeting starts"
    ),
}
GUIDANCE = {
    "type": "boolean",
    "description": (
        "Live guidance on (true) or off (false) for the meeting: while it is in progress, "
        "its checklist items are marked covered and guidance is offered to the people "
        "running it, each run a model call billed to the meeting"
    ),
}

WHITEBOARD_PANELS = {
    "type": "array",
    "description": "At most 12 panels",
    "items": {
        "type": "object",
        "properties": {
            "panelId": {
                "type": "string",
                "description": "An existing panel's id; absent for a new one",
            },
            "title": {"type": "string", "description": "At most 80 characters"},
            "kind": {
                "type": "string",
                "enum": ["markdown", "mermaid"],
                "description": (
                    "markdown (at most 8000 characters) or mermaid (at most 6000; in a "
                    "flowchart, every node label, edge label and subgraph title in double "
                    'quotes: A["x (y)"] -->|"z (w)"| B)'
                ),
            },
            "content": {"type": "string"},
            "source": {
                "type": "string",
                "enum": ["assistant"],
                "description": "assistant, to let the assistant update the panel",
            },
        },
        "required": ["title"],
    },
}

MEETING_TOOLS: List[Dict[str, Any]] = [
    {
        "name": "push_meeting_guidance",
        "description": (
            "Leave a short note of guidance on a meeting for the people following it in "
            "LMA: it appears at once in the meeting page's notifications panel for the "
            "meeting's owner and the people it is shared with, and is stored with the "
            "meeting until its transcript is deleted. It is NOT posted to the meeting's "
            "chat, so other participants do not see it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meeting_id": MEETING_ID,
                "text": {"type": "string", "description": "The guidance, at most 2000 characters"},
                "title": {
                    "type": "string",
                    "description": "Optional heading, at most 200 characters",
                },
                "level": {
                    "type": "string",
                    "enum": ["info", "warning", "urgent"],
                    "description": "How prominently it is shown (default info)",
                },
            },
            "required": ["meeting_id", "text"],
        },
        "annotations": WRITE,
    },
    {
        "name": "request_meeting_digest",
        "description": (
            "Make a short digest of a meeting so far -- a summary, what is covered and still "
            "open, the decisions and the actions -- and publish it to the meeting's "
            "notifications as guidance of type meeting_digest for its owner and the people it "
            "is shared with. Returns the digest's text. One model call, billed to the meeting. "
            "Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meeting_id": MEETING_ID},
            "required": ["meeting_id"],
        },
        "annotations": WRITE,
    },
    {
        "name": "list_meeting_guidance",
        "description": "List the guidance given on a meeting, newest first.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "meeting_id": MEETING_ID,
                "limit": {"type": "number", "description": "Most items to return (default 50)"},
            },
            "required": ["meeting_id"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "list_meeting_notifications",
        "description": (
            "List the notifications LMA showed on a meeting's page to the people who can see "
            "the meeting -- guidance (category 'guidance') and any other category -- oldest "
            "first, a page at a time. Each has its category, type, severity, title, body "
            "(Markdown), refs, dedupKey, actions and times. Pass since (ISO 8601) to get only "
            "those created or updated since then. While nextCursor is set there may be more: "
            "pass it as cursor for the next page, which can be short or empty."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meeting_id": MEETING_ID,
                "category": {"type": "string", "description": "Only this category"},
                "since": {
                    "type": "string",
                    "description": "Only those created or updated at or after this ISO 8601 time",
                },
                "limit": {"type": "number", "description": "Most items to return (default 100)"},
                "cursor": {"type": "string", "description": "nextCursor from the previous page"},
            },
            "required": ["meeting_id"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "get_meeting_agenda",
        "description": (
            "Get a meeting's agenda, with where it came from (agendaSource), who last "
            "changed it and when."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID},
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "update_meeting_agenda",
        "description": (
            "Replace a meeting's agenda, while it runs or after it has ended. The previous "
            "agenda is overwritten; pass an empty string to clear it. To change the agenda "
            "of a Virtual Participant that has not started yet, use update_scheduled_meeting. "
            "Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID, "agenda": AGENDA},
            "required": ["meetingId", "agenda"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "get_meeting_context",
        "description": (
            "Get a meeting's context: the Markdown briefing for the meeting assistant and "
            "the summary, with who last changed it and when."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID},
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "set_meeting_context",
        "description": (
            "Replace a meeting's context (a Markdown briefing for the meeting assistant and "
            "the summary). Pass an empty string to clear it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID, "context": CONTEXT},
            "required": ["meetingId", "context"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "get_meeting_checklist",
        "description": (
            "Get a meeting's checklist: each item with its status (open, covered, partial, "
            "deferred or not_applicable), who set it (statusSource user or assistant), its "
            "evidence in the transcript and its note."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID},
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "set_meeting_checklist",
        "description": (
            "Replace a meeting's whole checklist, in the order given. An item whose itemId "
            "was already there keeps its status, evidence and note, unless resetStatuses is "
            "true; an item left out is removed with its progress. Pass an empty list to clear "
            "it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "items": CHECKLIST,
                "resetStatuses": {
                    "type": "boolean",
                    "description": "Start every item again as open (default false)",
                },
            },
            "required": ["meetingId", "items"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "update_checklist_item",
        "description": (
            "Set the status or the note of one checklist item. The status is recorded as "
            "set by a user (statusSource user), so the meeting assistant does not change it "
            "afterwards. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "itemId": {"type": "string", "description": "The item's itemId"},
                "status": {
                    "type": "string",
                    "enum": ["open", "covered", "partial", "deferred", "not_applicable"],
                    "description": "open, covered, partial, deferred or not_applicable",
                },
                "note": {
                    "type": "string",
                    "description": "A note, at most 1000 characters; an empty string clears it",
                },
            },
            "required": ["meetingId", "itemId"],
        },
        "annotations": WRITE_IDEMPOTENT,
    },
    {
        "name": "update_meeting_metadata",
        "description": (
            "Replace a meeting's labels, set its audience, set its summary profile, turn its "
            "live guidance on or off, or any of them. The labels given replace all of the "
            "meeting's labels; pass {} to clear them. The summary profile applies to the summary "
            "written when the meeting ends and to later regenerations. Requires a read-write "
            "API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "labels": LABELS,
                "audience": AUDIENCE,
                "summaryProfile": SUMMARY_PROFILE,
                "guidance": GUIDANCE,
            },
            "required": ["meetingId"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "list_meeting_whiteboards",
        "description": (
            "List a meeting's whiteboards (named panels the assistant can keep up to date during "
            "the meeting and its people can edit), without their panels: each one's id, title, "
            "template, version and whether the assistant updates it, and whether the assistant's "
            "updates are on for the meeting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID},
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "get_meeting_whiteboard",
        "description": (
            "Get one whiteboard of a meeting with its panels (Markdown, or a diagram in a subset "
            "of Mermaid), each marked source user or assistant, or an earlier version of it. "
            "Pass ifNewerThan with the version you already have to poll cheaply: the answer is "
            "{notModified: true} while the whiteboard is still at that version."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "whiteboardId": {"type": "string", "description": "The whiteboard's id"},
                "version": {"type": "integer", "description": "An earlier version to read"},
                "ifNewerThan": {
                    "type": "integer",
                    "description": "The version you have; answered notModified while it is current",
                },
                "format": {
                    "type": "string",
                    "enum": ["json", "markdown"],
                    "description": "json (the default) or markdown (the whiteboard as one document)",
                },
            },
            "required": ["meetingId", "whiteboardId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "create_meeting_whiteboard",
        "description": (
            "Make a whiteboard on a meeting, from a template (decisions, process, architecture, "
            "comparison, timeline, gantt, user_stories, raci, risks, decision_log, retrospective, "
            "requirements, gaps, stride or blank) or with the panels given. Panels you give are "
            "recorded as yours (source user), so the assistant does not change them; give a panel source "
            "assistant to let it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "title": {"type": "string", "description": "At most 120 characters"},
                "template": {
                    "type": "string",
                    "enum": WHITEBOARD_TEMPLATES,
                    "description": (
                        "decisions (the default), process, architecture, comparison, timeline, "
                        "gantt (a project plan as a Gantt chart), user_stories, raci, risks (a "
                        "risk register), decision_log, retrospective, requirements (with "
                        "stable IDs), gaps (with the next agenda), stride (a threat model) "
                        "or blank"
                    ),
                },
                "instructions": {
                    "type": "string",
                    "description": "What the assistant should keep on it, at most 1000 characters",
                },
                "assistantUpdates": {
                    "type": "boolean",
                    "description": "Whether the assistant updates it (default true)",
                },
                "panels": WHITEBOARD_PANELS,
            },
            "required": ["meetingId"],
        },
        "annotations": WRITE,
    },
    {
        "name": "update_meeting_whiteboard",
        "description": (
            "Change a whiteboard made from baseVersion: its title, instructions, whether the "
            "assistant updates it, or its panels (the whole new list, in order; a panel left out "
            "is removed). Refused if the whiteboard has changed since baseVersion: read it again "
            "and retry. Panels you change become yours (source user). Requires a read-write API "
            "key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "whiteboardId": {"type": "string", "description": "The whiteboard's id"},
                "baseVersion": {
                    "type": "integer",
                    "description": "The version the change is made from",
                },
                "title": {"type": "string", "description": "At most 120 characters"},
                "instructions": {"type": "string", "description": "At most 1000 characters"},
                "assistantUpdates": {
                    "type": "boolean",
                    "description": "Whether the assistant updates it",
                },
                "panels": WHITEBOARD_PANELS,
            },
            "required": ["meetingId", "whiteboardId", "baseVersion"],
        },
        "annotations": WRITE,
    },
    {
        "name": "get_meeting_consent",
        "description": (
            "Get a meeting's consent record in LMA's own values: mode (off, notify or "
            "opt_in), rule for an opt-in meeting (each_participant or owner_attests, else "
            "null), status (pending, granted, objected or not_required), captureAllowed, "
            "the notices posted (channel, postedAt), the owner's attestation, and one entry "
            "per consent event (participantName, decision consent or objection, source "
            "chat, voice, ui, attestation or pre_meeting, at, speakerId, speakerLinkBasis, "
            "speakerLinkedAt, matchBasis, matchedNameSource and givenInAdvance). A "
            "pre_meeting event is a consent given in advance, counted for an attendee whose "
            "display name matched the participant list (matchBasis display_name; "
            "matchedNameSource list, display_name, short_name or phone_number, which of the listed "
            "person's names it was), or the objection recorded when "
            "it was withdrawn during the meeting; givenInAdvance gives its scope, times and "
            "text hash, never the address. A reply said aloud while the meeting was transcribed is "
            "linked to the transcript speaker who said it (speakerLinkBasis same_segment); "
            "on Teams through Azure Communication Services and the Zoom Meeting SDK, a chat "
            "reply is linked to the speaker whose lines carry the sender's platform "
            "participant id (speakerLinkBasis platform_identity; the id is not returned). "
            "speakerId is then that speaker's id in get_meeting_export's participants "
            "while the transcript confirms the link; otherwise speakerId is null. A name is "
            "never matched to a speaker. hasEvidence says whether evidence exists, and evidence "
            "lists each evidence entry without its image: the event it was taken for (eventId), "
            "when, the vision check's verdict and explanation (check), and, for the chat "
            "screenshot taken for one typed reply, the message it was taken for as read from "
            "the meeting chat (message: sender, text, messageId and platformTime where the "
            "platform gives them, receivedAt, and the message's page element as snippetSha256 "
            "with a bounded snippet). The evidence images are not returned."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID},
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "update_scheduled_meeting",
        "description": (
            "Change a Virtual Participant that is waiting for its scheduled launch: its "
            "scheduled time, meeting name, agenda, labels, audience, context, checklist, "
            "summary profile, live guidance, participant list, or who the meeting is shared "
            "with once it starts. "
            "Each argument given replaces "
            "that setting; an empty value removes it. Refused within 5 minutes of the start, "
            "and a new time must be at least 5 minutes away. Only its owner or an Admin may "
            "change it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "virtualParticipantId": VP_ID,
                "scheduledTime": {"type": "string", "description": "ISO 8601 datetime"},
                "meetingName": {"type": "string", "description": "Name/title of the meeting"},
                "agenda": AGENDA,
                "labels": LABELS,
                "audience": AUDIENCE,
                "context": CONTEXT,
                "checklist": CHECKLIST,
                "summaryProfile": SUMMARY_PROFILE,
                "guidance": GUIDANCE,
                "playbook": PLAYBOOK,
                "shareWith": SHARE_WITH,
                "participants": PARTICIPANTS,
            },
            "required": ["virtualParticipantId"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "end_meeting",
        "description": (
            "End a meeting that a Virtual Participant is capturing: the VP leaves the "
            "meeting and recording and transcription stop, which cannot be undone. A "
            "meeting streamed from a browser tab or the desktop app is ended where it is "
            "streamed instead. Only the VP's owner or an Admin may end it. Requires a "
            "read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "reason": {"type": "string", "description": "Optional reason, recorded on the VP"},
            },
            "required": ["meetingId"],
        },
        "annotations": DESTRUCTIVE,
    },
    {
        "name": "end_virtual_participant",
        "description": (
            "End a Virtual Participant: it leaves its meeting, which stops recording and "
            "transcription, or, if it is waiting for a scheduled launch, the launch is "
            "cancelled. This cannot be undone. Calling it again for one that has already "
            "finished changes nothing and says so (alreadyEnded). Only its owner or an Admin "
            "may end it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "virtualParticipantId": VP_ID,
                "reason": {"type": "string", "description": "Optional reason, recorded on the VP"},
            },
            "required": ["virtualParticipantId"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "delete_meeting",
        "description": (
            "PERMANENTLY DELETE a meeting and everything stored with it: transcript, "
            "summary, recordings, key frames, chat attachments, consent record. This cannot "
            "be undone. Nothing is deleted unless `confirm` is true; confirm with the user "
            "first. Only the meeting's owner or an Admin may delete it. Requires a "
            "read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "confirm": {"type": "boolean", "description": "Must be true to delete"},
            },
            "required": ["meetingId", "confirm"],
        },
        "annotations": DESTRUCTIVE,
    },
    {
        "name": "ask_meeting_assistant",
        "description": (
            "Ask the LMA meeting assistant a question about one meeting, the way the "
            "meeting page's assistant chat does. The answer is also added to the meeting's "
            "assistant conversation on the meeting page. Returns within about 20 seconds: "
            "with `status` answered and the `answer`, or, while the assistant is still "
            "working (it uses its model and tools, which can take a minute or more), with "
            "`status` pending and an `answerId` to pass to get_meeting_assistant_answer. "
            "Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "question": {
                    "type": "string",
                    "description": "The question, at most 4000 characters",
                },
            },
            "required": ["meetingId", "question"],
        },
        "annotations": WRITE,
    },
    {
        "name": "get_meeting_assistant_answer",
        "description": (
            "Get the meeting assistant's answer to a question ask_meeting_assistant "
            "returned as pending. Returns `status` answered with the `answer`, pending "
            "while it is still being written (ask again in a few seconds), or failed when "
            "the assistant could not answer or no answer has come. An answer takes at most "
            "about six minutes, and one that arrives late is still returned afterwards."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "answerId": {
                    "type": "string",
                    "description": "The answerId ask_meeting_assistant returned",
                },
            },
            "required": ["meetingId", "answerId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "get_meeting_record",
        "description": (
            "Get the parts of a meeting's record named in `include`: details, summary, "
            "transcript, chat_links, key_frames, chat_attachments (titles, summaries and "
            "download links), recordings (audio and video download links) and consent (the "
            "consent record and its evidence screenshots; meeting owner or Admin only). "
            "Defaults to details and summary. The answer contains SENSITIVE content and "
            "pre-signed download links that work for anyone holding them until "
            "`linksExpireAt` (one hour); do not share them."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "include": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "details",
                            "summary",
                            "transcript",
                            "chat_links",
                            "key_frames",
                            "chat_attachments",
                            "recordings",
                            "consent",
                        ],
                    },
                    "description": (
                        "Sections to return (default details and summary): details, summary, "
                        "transcript, chat_links, key_frames, chat_attachments, recordings, consent"
                    ),
                },
            },
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "get_meeting_export",
        "description": (
            "Get one structured record of a meeting (the LMA meeting export, schemaVersion 1, "
            "published as docs/schemas/meeting-export-v1.schema.json): the meeting's details "
            "and labels, its participants and where each name came from (a name is null when "
            "nobody gave or confirmed one), consent, agenda, context and checklist, the "
            "transcript with speech, chat and text read from the shared screen, links shared "
            "in the chat, key frames as alt text, the summary by section, structured action "
            "items with owners and due dates, and the guidance given. Once the transcript was "
            "deleted under the Retention settings it is left out and meeting.transcriptRetained "
            "is false. A large export is answered with {exportUrl, expiresAt, sizeBytes} instead: a link "
            "that works for anyone holding it for ten minutes; do not share it. The answer "
            "contains SENSITIVE meeting content."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "include": {
                    "type": "array",
                    "items": {
                        "type": "string",
                        "enum": [
                            "transcript",
                            "chat",
                            "summary",
                            "checklist",
                            "consent",
                            "actionItems",
                            "keyframes",
                            "guidance",
                            "whiteboards",
                        ],
                    },
                    "description": (
                        "Parts to include (default all): transcript, chat, summary, checklist, "
                        "consent, actionItems, keyframes, guidance, whiteboards. The meeting, its agenda and "
                        "its context are always included"
                    ),
                },
            },
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "share_meeting",
        "description": (
            "Change who a meeting is shared with (by email address): action add (the "
            "default) lets them read its transcript, summary and recordings in LMA; action "
            "remove takes that access away. Returns the meeting's sharedWith. Only the "
            "meeting's owner or an Admin may change it. Requires a read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "meetingId": MEETING_ID,
                "users": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": "Email addresses (at most 50)",
                },
                "action": {
                    "type": "string",
                    "enum": ["add", "remove"],
                    "description": "add (default) or remove",
                },
            },
            "required": ["meetingId", "users"],
        },
        "annotations": DESTRUCTIVE_IDEMPOTENT,
    },
    {
        "name": "regenerate_meeting_summary",
        "description": (
            "Generate the meeting's summary again from its transcript. The new summary "
            "REPLACES the current one, including any edits made to it, when it finishes "
            "(usually within a few minutes). Pass summaryProfile to write this summary with "
            "another profile; the meeting's own summary profile is not changed. Requires a "
            "read-write API key."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID, "summaryProfile": SUMMARY_PROFILE},
            "required": ["meetingId"],
        },
        "annotations": DESTRUCTIVE,
    },
    {
        "name": "list_summary_profiles",
        "description": (
            "List the summary profiles a meeting can be summarised with: each one's name (the "
            "value summaryProfile takes), label, description and whether it lists structured "
            "action items with owners and due dates. default is the deployment's standard "
            "summary."
        ),
        "inputSchema": {"type": "object", "properties": {}},
        "annotations": READ_ONLY,
    },
    {
        "name": "get_meeting_cost",
        "description": "Get the itemised cost estimate of a meeting (AWS services it used).",
        "inputSchema": {
            "type": "object",
            "properties": {"meetingId": MEETING_ID},
            "required": ["meetingId"],
        },
        "annotations": READ_ONLY,
    },
    {
        "name": "list_virtual_participants",
        "description": (
            "List the Virtual Participants you can see (yours and those shared with you), "
            "newest first, with their status and meeting. Start one with start_meeting_now "
            "or schedule_meeting."
        ),
        "inputSchema": {
            "type": "object",
            "properties": {
                "status": {
                    "type": "string",
                    "description": "Only this status, e.g. ACTIVE or SCHEDULED",
                },
                "limit": {"type": "number", "description": "Most to return (default 25, max 100)"},
            },
        },
        "annotations": READ_ONLY,
    },
]
