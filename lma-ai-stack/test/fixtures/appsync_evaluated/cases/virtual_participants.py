# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The Virtual Participant table's resolvers: every template, every branch."""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, LISTED, OTHER_LISTED, OWNER, SHAPES, case  # noqa: E402

CASES = []

WRITERS = ("owner", "listed", "admin", "backend", "iam-user", "no-groups", "participant")
CCF = {
    "type": "DynamoDB:ConditionalCheckFailedException",
    "message": "The conditional request failed",
}
OTHER_ERROR = {"type": "DynamoDB:ProvisionedThroughputExceededException", "message": "slow down"}
FAR = 2_000_000_000
PAST = 1_000_000_000


def ctx(identity=None, arguments=None, **extra):
    found = {"arguments": arguments or {}}
    if identity is not None:
        found["identity"] = identity
    found.update(extra)
    return found


def add(case_id, template, function, context):
    CASES.append(case(f"{template}-{function}-{case_id}", template, function, context))


ROW = {
    "id": "vp1",
    "Owner": OWNER,
    "owner": OWNER,
    "status": "JOINED",
    "SharedWith": f"{OTHER_LISTED},{LISTED}",
    "meetingPassword": "secret",
    "meetingName": "Weekly",
}

# ── updateVirtualParticipant ────────────────────────────────────────────────
UPDATE = "UpdateVirtualParticipantResolver.RequestMappingTemplate"
UPDATE_INPUTS = {
    "status-only": {"id": "vp1", "status": "JOINING"},
    "terminal": {
        "id": "vp1",
        "status": "ENDED",
        "errorMessage": "Asked to leave",
        "endTrigger": "x:y",
    },
    "no-status": {"id": "vp1", "errorMessage": "step 2"},
    "blank-status": {"id": "vp1", "status": " ", "joinMethod": "acs"},
    "viewer": {"id": "vp1", "vncEndpoint": "host", "vncPort": 5901, "vncReady": False},
    "viewer-port-only": {"id": "vp1", "vncPort": 0},
    "call-id": {"id": "vp1", "CallId": "c1", "status": "JOINED"},
    "manual-set": {
        "id": "vp1",
        "status": "MANUAL_ACTION_REQUIRED",
        "statusBeforeManualAction": "JOINING",
        "manualActionType": "CAPTCHA",
        "manualActionMessage": "Solve it",
        "manualActionTimeoutSeconds": 120,
        "manualActionStartTime": "2026-01-01T00:00:00.000Z",
    },
    "manual-clear-with-status": {
        "id": "vp1",
        "clearManualAction": True,
        "status": "JOINING",
        "manualActionType": "X",
    },
    "manual-clear-without-status": {"id": "vp1", "clearManualAction": True},
    "manual-clear-false": {"id": "vp1", "clearManualAction": False, "manualActionType": "X"},
    "clear-error": {
        "id": "vp1",
        "clearErrorMessage": True,
        "errorMessage": "ignored",
        "status": "JOINED",
    },
    "video-off": {"id": "vp1", "videoRecordingOffReason": "configuration"},
    "video-off-bad": {"id": "vp1", "videoRecordingOffReason": "nope"},
    "video-off-clear": {
        "id": "vp1",
        "clearVideoRecordingOffReason": True,
        "videoRecordingOffReason": "nope",
    },
    "nothing": {"id": "vp1"},
}
for input_id, data in UPDATE_INPUTS.items():
    for caller in WRITERS:
        add(f"{input_id}-{caller}", UPDATE, "request", ctx(CALLERS[caller], {"input": data}))
add("no-identity", UPDATE, "request", ctx(None, {"input": {"id": "vp1", "status": "FAILED"}}))

RESPONSE = "updateVirtualParticipant.response.vtl"
for shape, value in SHAPES.items():
    row = {**ROW}
    if value is None:
        row.pop("SharedWith")
    else:
        row["SharedWith"] = value
    add(shape, RESPONSE, "response", ctx(CALLERS["backend"], {"input": {"id": "vp1"}}, result=row))
add("null-result", RESPONSE, "response", ctx(CALLERS["backend"], {}, result=None))
add("empty-result", RESPONSE, "response", ctx(CALLERS["backend"], {}, result={}))
add("error", RESPONSE, "response", ctx(CALLERS["backend"], {}, result=None, error=OTHER_ERROR))
add("ccf", RESPONSE, "response", ctx(CALLERS["owner"], {}, result=None, error=CCF))

# ── acknowledgeVPFailure ────────────────────────────────────────────────────
ACK = "AcknowledgeVPFailureResolver"
for caller in WRITERS:
    add(
        caller,
        f"{ACK}.RequestMappingTemplate",
        "request",
        ctx(CALLERS[caller], {"virtualParticipantId": "vp1"}),
    )
add(
    "no-identity",
    f"{ACK}.RequestMappingTemplate",
    "request",
    ctx(None, {"virtualParticipantId": "vp1"}),
)
for restricted in (True, False, None):
    add(
        f"ccf-{restricted}",
        f"{ACK}.ResponseMappingTemplate",
        "response",
        ctx(
            CALLERS["owner"],
            {"virtualParticipantId": "vp1"},
            result=None,
            error=CCF,
            **({"stash": {"vpCallerRestricted": restricted}} if restricted is not None else {}),
        ),
    )
add(
    "ccf-no-id",
    f"{ACK}.ResponseMappingTemplate",
    "response",
    ctx({"groups": []}, {}, error=CCF, stash={"vpCallerRestricted": True}),
)
add(
    "other-error",
    f"{ACK}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"virtualParticipantId": "vp1"}, error=OTHER_ERROR),
)
add(
    "ok",
    f"{ACK}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"virtualParticipantId": "vp1"}, result={"id": "vp1"}),
)

# ── listVirtualParticipants ─────────────────────────────────────────────────
LIST = "ListVirtualParticipantsResolver"
add("scan", f"{LIST}.RequestMappingTemplate", "request", ctx(CALLERS["owner"]))
items = []
for i, (shape, value) in enumerate(SHAPES.items()):
    item = {"id": f"vp{i}", "Owner": OWNER, "meetingPassword": "pw", "status": "JOINED"}
    if value is not None:
        item["SharedWith"] = value
    items.append(item)
items.append({"id": "vp-other", "Owner": "someone@example.com", "meetingPassword": "pw"})
items.append({"id": "vp-no-owner"})
for caller in (*WRITERS, "stranger", "suffix-of-entry"):
    add(
        caller,
        "listVirtualParticipants.response.vtl",
        "response",
        ctx(CALLERS[caller], result={"items": items, "nextToken": None}),
    )
add(
    "no-username",
    "listVirtualParticipants.response.vtl",
    "response",
    ctx({"groups": ["User"]}, result={"items": items}),
)
add(
    "no-items", "listVirtualParticipants.response.vtl", "response", ctx(CALLERS["owner"], result={})
)
add(
    "no-items-admin",
    "listVirtualParticipants.response.vtl",
    "response",
    ctx(CALLERS["admin"], result={}),
)
add(
    "error",
    "listVirtualParticipants.response.vtl",
    "response",
    ctx(CALLERS["owner"], result=None, error=OTHER_ERROR),
)

# ── getVirtualParticipant ───────────────────────────────────────────────────
GET = "GetVirtualParticipantResolver"
add("vp1", f"{GET}.RequestMappingTemplate", "request", ctx(CALLERS["owner"], {"id": "vp1"}))
GET_ROWS = {
    "password": {**ROW},
    "blank-password": {**ROW, "meetingPassword": "  "},
    "no-password": {k: v for k, v in ROW.items() if k != "meetingPassword"},
    "legacy-zoom": {**ROW, "userZoomSub": "sub-1"},
    "zoom-recorded": {**ROW, "userZoomSub": "sub-1", "useStoredZoomAccount": False},
    "list-shared": {**ROW, "SharedWith": [LISTED]},
    "no-owner": {"id": "vp1"},
}
for row_id, row in GET_ROWS.items():
    for caller in (
        "owner",
        "listed",
        "admin",
        "backend",
        "iam-user",
        "stranger",
        "suffix-of-entry",
        "no-groups",
    ):
        add(
            f"{row_id}-{caller}",
            "getVirtualParticipant.response.vtl",
            "response",
            ctx(CALLERS[caller], {"id": "vp1"}, result=row),
        )
for caller in ("owner", "admin", "backend"):
    add(
        f"missing-{caller}",
        "getVirtualParticipant.response.vtl",
        "response",
        ctx(CALLERS[caller], {"id": "vp1"}, result=None),
    )
add(
    "no-username",
    "getVirtualParticipant.response.vtl",
    "response",
    ctx({"groups": []}, {"id": "vp1"}, result={**ROW}),
)
add(
    "error",
    "getVirtualParticipant.response.vtl",
    "response",
    ctx(CALLERS["owner"], {"id": "vp1"}, error=OTHER_ERROR),
)

# ── shareVirtualParticipant ─────────────────────────────────────────────────
SHARE = "ShareVirtualParticipantResolver"
SHARE_INPUTS = {
    "two": [OTHER_LISTED, LISTED],
    "repeat-and-layout": [f" {LISTED}", LISTED, "\u200b", "", None, OTHER_LISTED],
    "empty": [],
    "absent": None,
    "separator": [f"{LISTED},x@y.z"],
    "bracket": ["[a@b.c]"],
    "not-email": ["bob"],
    "no-dot": ["bob@example"],
    "dot-at-end": ["bob@example."],
    "two-ats": ["a@b@c.d"],
    "inner-space": ["bo b@example.com"],
}
for input_id, recipients in SHARE_INPUTS.items():
    data = {"id": "vp1"}
    if recipients is not None:
        data["SharedWith"] = recipients
    for caller in ("owner", "admin", "backend"):
        add(
            f"{input_id}-{caller}",
            f"{SHARE}.RequestMappingTemplate",
            "request",
            ctx(CALLERS[caller], {"input": data}),
        )
for restricted in (True, False):
    add(
        f"ccf-{restricted}",
        f"{SHARE}.ResponseMappingTemplate",
        "response",
        ctx(
            CALLERS["listed"],
            {"input": {"id": "vp1"}},
            error=CCF,
            stash={"vpCallerRestricted": restricted},
        ),
    )
add(
    "other-error",
    f"{SHARE}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, error=OTHER_ERROR),
)
add(
    "ok",
    f"{SHARE}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result={**ROW, "SharedWith": LISTED}),
)
add(
    "null-result",
    f"{SHARE}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result=None),
)

# ── pipeline before/after ───────────────────────────────────────────────────
for resource in (
    "CreateVirtualParticipantResolver",
    "UnshareVirtualParticipantResolver",
    "UpdateScheduledVirtualParticipantResolver",
):
    add(
        "before",
        f"{resource}.RequestMappingTemplate",
        "request",
        ctx(CALLERS["owner"], {"input": {"id": "vp1"}}),
    )
    add(
        "after",
        f"{resource}.ResponseMappingTemplate",
        "response",
        ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result={"id": "vp1", "x": [1]}),
    )
    add(
        "after-null",
        f"{resource}.ResponseMappingTemplate",
        "response",
        ctx(CALLERS["owner"], {}, result=None),
    )

# ── validateMeetingPreparation / checkVirtualParticipantVideoRecording ─────
VALIDATE = "validateMeetingPreparation"
add(
    "none",
    f"{VALIDATE}.request.vtl",
    "request",
    ctx(CALLERS["owner"], {"input": {"meetingName": "x", "meetingPassword": "pw"}}),
)
add(
    "some",
    f"{VALIDATE}.request.vtl",
    "request",
    ctx(CALLERS["owner"], {"input": {"labels": ["a"], "checklist": None, "meetingPassword": "pw"}}),
)
add(
    "all",
    f"{VALIDATE}.request.vtl",
    "request",
    ctx(
        CALLERS["owner"],
        {
            "input": {
                "labels": ["a"],
                "audience": "Team",
                "meetingContext": "ctx",
                "checklist": [{"Text": "x"}],
                "summaryProfile": "default",
                "participants": [{"Name": "Ann"}],
            }
        },
    ),
)
add(
    "ok",
    f"{VALIDATE}.response.vtl",
    "response",
    ctx(CALLERS["owner"], {}, result={"present": ["labels"], "labels": ["a"]}),
)
add(
    "error",
    f"{VALIDATE}.response.vtl",
    "response",
    ctx(CALLERS["owner"], {}, error={"type": "Lambda:Unhandled", "message": "Too many labels"}),
)
CHECK = "checkVirtualParticipantVideoRecording"
for value in (True, False, None):
    data = {} if value is None else {"enableVideoRecording": value}
    add(
        f"enable-{value}", f"{CHECK}.request.vtl", "request", ctx(CALLERS["owner"], {"input": data})
    )
for result in (True, False):
    add(
        f"result-{result}",
        f"{CHECK}.response.vtl",
        "response",
        ctx(CALLERS["owner"], {}, result=result),
    )
add("result-null", f"{CHECK}.response.vtl", "response", ctx(CALLERS["owner"], {}, result=None))
add(
    "error",
    f"{CHECK}.response.vtl",
    "response",
    ctx(CALLERS["owner"], {}, result=True, error={"type": "Lambda:Unhandled", "message": "x"}),
)

# ── createVirtualParticipant's write ────────────────────────────────────────
CREATE = "CreateVirtualParticipantAppSyncFunction"
BASE = {
    "meetingName": "Weekly",
    "meetingPlatform": "ZOOM",
    "meetingId": "123",
    "status": "INITIALIZING",
}
CREATE_INPUTS = {
    "minimal": {**BASE},
    "missing-name": {"meetingPlatform": "TEAMS", "meetingId": "1", "status": "INITIALIZING"},
    "scheduled": {
        **BASE,
        "status": "SCHEDULED",
        "meetingTime": FAR,
        "isScheduled": True,
        "scheduledTimeZone": "Europe/Paris",
    },
    "scheduled-past": {**BASE, "status": "SCHEDULED", "meetingTime": PAST, "isScheduled": False},
    "password": {**BASE, "meetingPassword": "pw"},
    "blank-password": {**BASE, "meetingPassword": " "},
    "owner-override": {**BASE, "owner": OTHER_LISTED},
    "subs": {**BASE, "userSub": "input-sub", "userZoomSub": "input-zoom"},
    "blank-subs": {**BASE, "userSub": "", "userZoomSub": " "},
    "video-on": {**BASE, "enableVideoRecording": True},
    "video-off": {**BASE, "enableVideoRecording": False},
    "guidance": {**BASE, "guidanceEnabled": False, "useStoredZoomAccount": True},
    "playbook": {**BASE, "playbook": "weekly-sync"},
    "playbook-none": {**BASE, "playbook": "none"},
    "playbook-bad": {**BASE, "playbook": "Weekly Sync"},
    "playbook-long": {**BASE, "playbook": "a" * 81},
    "agenda": {**BASE, "agenda": "1. Budget"},
    "agenda-long": {**BASE, "agenda": "x" * 10001},
    "agenda-blank": {**BASE, "agenda": "  "},
    "shared": {**BASE, "meetingSharedWith": [f" {LISTED}", LISTED, "", None, OTHER_LISTED]},
    "shared-empty": {**BASE, "meetingSharedWith": []},
    "shared-bad": {**BASE, "meetingSharedWith": ["bob"]},
    "shared-many": {**BASE, "meetingSharedWith": [f"u{i}@example.com" for i in range(51)]},
    "consent": {**BASE, "consentMode": "opt_in", "consentRule": "owner_attests"},
    "consent-notify": {**BASE, "consentMode": "notify"},
    "consent-bad-mode": {**BASE, "consentMode": "always"},
    "consent-bad-rule": {**BASE, "consentMode": "opt_in", "consentRule": "nobody"},
    "consent-rule-without-opt-in": {
        **BASE,
        "consentMode": "notify",
        "consentRule": "owner_attests",
    },
    "consent-rule-alone": {**BASE, "consentRule": "owner_attests"},
    "timezone-long": {**BASE, "scheduledTimeZone": "z" * 65},
}
for input_id, data in CREATE_INPUTS.items():
    for caller in ("owner", "backend"):
        add(
            f"{input_id}-{caller}",
            f"{CREATE}.RequestMappingTemplate",
            "request",
            ctx(CALLERS[caller], {"input": data}),
        )
CREATE_STASH = {
    "video-setting-off": {"recordVpMeetingVideo": False},
    "video-setting-on": {"recordVpMeetingVideo": True},
    "preparation": {
        "preparation": {
            "present": ["labels", "audience", "checklist"],
            "labels": ["a", "b"],
            "audience": None,
            "checklist": [{"Text": "x", "Done": False}],
        }
    },
}
for stash_id, stash in CREATE_STASH.items():
    for input_id in ("minimal", "video-off", "video-on"):
        add(
            f"{stash_id}-{input_id}",
            f"{CREATE}.RequestMappingTemplate",
            "request",
            ctx(CALLERS["owner"], {"input": CREATE_INPUTS[input_id]}, stash=dict(stash)),
        )
add(
    "no-username",
    f"{CREATE}.RequestMappingTemplate",
    "request",
    ctx({"sub": "s1", "groups": []}, {"input": BASE}),
)
add(
    "ok", f"{CREATE}.ResponseMappingTemplate", "response", ctx(CALLERS["owner"], {}, result={**ROW})
)
add("null", f"{CREATE}.ResponseMappingTemplate", "response", ctx(CALLERS["owner"], {}, result=None))
add(
    "error",
    f"{CREATE}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {}, error=OTHER_ERROR),
)

# ── unshareVirtualParticipant ───────────────────────────────────────────────
READ_SHARING = "ReadVirtualParticipantSharingAppSyncFunction"
add(
    "read",
    f"{READ_SHARING}.RequestMappingTemplate",
    "request",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}),
)
for row_id, row in {
    "row": {**ROW},
    "row-list": {**ROW, "SharedWith": [LISTED]},
    "row-no-sharing": {"id": "vp1", "Owner": OWNER},
    "row-no-owner": {"id": "vp1", "SharedWith": LISTED},
    "missing": None,
}.items():
    add(
        row_id,
        f"{READ_SHARING}.ResponseMappingTemplate",
        "response",
        ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result=row),
    )
add(
    "error",
    f"{READ_SHARING}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {}, error=OTHER_ERROR),
)

UNSHARE = "unshareVirtualParticipant.request.vtl"
UNSHARE_STASH = {
    "text": {
        "vpFound": True,
        "vpOwnerAsRead": OWNER,
        "sharedWithAsRead": f"{OTHER_LISTED},{LISTED}",
    },
    "list": {
        "vpFound": True,
        "vpOwnerAsRead": OWNER,
        "sharedWithAsRead": [OTHER_LISTED, LISTED, LISTED],
    },
    "empty-list": {"vpFound": True, "vpOwnerAsRead": OWNER, "sharedWithAsRead": []},
    "absent": {"vpFound": True, "vpOwnerAsRead": OWNER},
    "missing": {"vpFound": False},
}
for stash_id, stash in UNSHARE_STASH.items():
    for caller in ("owner", "admin", "backend"):
        add(
            f"{stash_id}-{caller}",
            UNSHARE,
            "request",
            ctx(
                CALLERS[caller],
                {"input": {"id": "vp1", "SharedWith": [f" {LISTED}\u00a0", "", None]}},
                stash=dict(stash),
            ),
        )
add(
    "remove-none",
    UNSHARE,
    "request",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, stash=dict(UNSHARE_STASH["text"])),
)
UNSHARE_RESPONSE = "UnshareVirtualParticipantAppSyncFunction.ResponseMappingTemplate"
for stash_id, stash in {
    "restricted-other-owner": {"vpCallerRestricted": True, "vpFound": True, "vpOwnerAsRead": OWNER},
    "restricted-not-found": {"vpCallerRestricted": True, "vpFound": False},
    "restricted-own": {"vpCallerRestricted": True, "vpFound": True, "vpOwnerAsRead": LISTED},
    "unrestricted-not-found": {"vpCallerRestricted": False, "vpFound": False},
    "unrestricted-changed": {"vpCallerRestricted": False, "vpFound": True, "vpOwnerAsRead": OWNER},
}.items():
    add(
        stash_id,
        UNSHARE_RESPONSE,
        "response",
        ctx(
            CALLERS["listed"],
            {"input": {"id": "vp1", "SharedWith": [LISTED]}},
            error=CCF,
            stash=stash,
        ),
    )
add(
    "other-error",
    UNSHARE_RESPONSE,
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, error=OTHER_ERROR),
)
add(
    "ok",
    UNSHARE_RESPONSE,
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1", "SharedWith": [LISTED]}}, result={**ROW}),
)

# ── updateScheduledVirtualParticipant ───────────────────────────────────────
READ_SCHEDULED = "ReadScheduledVirtualParticipantAppSyncFunction"
add(
    "read",
    f"{READ_SCHEDULED}.RequestMappingTemplate",
    "request",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}),
)
add(
    "row",
    f"{READ_SCHEDULED}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result={**ROW}),
)
add(
    "missing",
    f"{READ_SCHEDULED}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result=None),
)
add(
    "error",
    f"{READ_SCHEDULED}.ResponseMappingTemplate",
    "response",
    ctx(CALLERS["owner"], {}, error=OTHER_ERROR),
)

EDIT = "updateScheduledVirtualParticipant.request.vtl"
SCHEDULED_ROW = {
    "id": "vp1",
    "Owner": OWNER,
    "status": "SCHEDULED",
    "isScheduled": True,
    "meetingTime": FAR,
    "userSub": "owner-sub",
    "meetingPassword": "pw",
}
FOUND = {"vpFound": True, "vpAsRead": SCHEDULED_ROW}
EDIT_INPUTS = {
    "name": {"id": "vp1", "meetingName": "Renamed", "meetingId": "999"},
    "empty-name": {"id": "vp1", "meetingName": " "},
    "platform": {"id": "vp1", "meetingPlatform": "TEAMS"},
    "platform-bad": {"id": "vp1", "meetingPlatform": "SKYPE"},
    "password": {"id": "vp1", "meetingPassword": "new"},
    "password-clear": {"id": "vp1", "clearMeetingPassword": True, "meetingPassword": "ignored"},
    "time": {"id": "vp1", "meetingTime": FAR + 3600, "scheduledTimeZone": "UTC"},
    "time-past": {"id": "vp1", "meetingTime": PAST},
    "timezone-long": {"id": "vp1", "scheduledTimeZone": "z" * 65},
    "agenda": {"id": "vp1", "agenda": "1. Budget"},
    "agenda-clear": {"id": "vp1", "agenda": ""},
    "agenda-long": {"id": "vp1", "agenda": "x" * 10001},
    "shared": {"id": "vp1", "meetingSharedWith": [LISTED, f" {LISTED}"]},
    "shared-clear": {"id": "vp1", "meetingSharedWith": []},
    "shared-null": {"id": "vp1", "meetingSharedWith": None},
    "shared-bad": {"id": "vp1", "meetingSharedWith": ["x"]},
    "guidance": {"id": "vp1", "guidanceEnabled": True},
    "guidance-clear": {"id": "vp1", "guidanceEnabled": None},
    "playbook": {"id": "vp1", "playbook": "sync"},
    "playbook-clear": {"id": "vp1", "playbook": None},
    "playbook-bad": {"id": "vp1", "playbook": "-x"},
    "consent": {"id": "vp1", "consentMode": "opt_in", "consentRule": "each_participant"},
    "consent-mode-only": {"id": "vp1", "consentMode": "notify"},
    "consent-clear": {"id": "vp1", "consentMode": ""},
    "consent-clear-with-rule": {"id": "vp1", "consentMode": "", "consentRule": "owner_attests"},
    "consent-bad-mode": {"id": "vp1", "consentMode": "x"},
    "consent-bad-rule": {"id": "vp1", "consentMode": "opt_in", "consentRule": "x"},
    "consent-rule-not-opt-in": {"id": "vp1", "consentMode": "off", "consentRule": "owner_attests"},
    "consent-rule-alone": {"id": "vp1", "consentRule": "owner_attests"},
    "video": {"id": "vp1", "enableVideoRecording": False},
    "zoom-on": {"id": "vp1", "useStoredZoomAccount": True},
    "zoom-off": {"id": "vp1", "useStoredZoomAccount": False},
    "nothing": {"id": "vp1"},
}
for input_id, data in EDIT_INPUTS.items():
    add(
        f"{input_id}-owner",
        EDIT,
        "request",
        ctx(CALLERS["owner"], {"input": data}, stash=dict(FOUND)),
    )
for caller in ("admin", "backend", "listed", "stranger", "no-groups"):
    add(
        f"name-{caller}",
        EDIT,
        "request",
        ctx(CALLERS[caller], {"input": EDIT_INPUTS["agenda"]}, stash=dict(FOUND)),
    )
EDIT_STATES = {
    "not-found": {"vpFound": False},
    "not-found-no-stash": {},
    "running": {"vpFound": True, "vpAsRead": {**SCHEDULED_ROW, "status": "JOINED"}},
    "not-flagged": {"vpFound": True, "vpAsRead": {**SCHEDULED_ROW, "isScheduled": False}},
    "past": {"vpFound": True, "vpAsRead": {**SCHEDULED_ROW, "meetingTime": PAST}},
    "no-time": {
        "vpFound": True,
        "vpAsRead": {k: v for k, v in SCHEDULED_ROW.items() if k != "meetingTime"},
    },
    "no-user-sub": {
        "vpFound": True,
        "vpAsRead": {k: v for k, v in SCHEDULED_ROW.items() if k != "userSub"},
    },
}
for state_id, stash in EDIT_STATES.items():
    for caller in ("owner", "admin", "stranger"):
        add(
            f"{state_id}-{caller}",
            EDIT,
            "request",
            ctx(CALLERS[caller], {"input": EDIT_INPUTS["zoom-on"]}, stash=dict(stash)),
        )
add(
    "preparation",
    EDIT,
    "request",
    ctx(
        CALLERS["owner"],
        {"input": {"id": "vp1", "labels": ["a"], "audience": ""}},
        stash={
            **FOUND,
            "preparation": {"present": ["labels", "audience"], "labels": ["a"], "audience": None},
        },
    ),
)
add(
    "repeated-removes",
    EDIT,
    "request",
    ctx(
        CALLERS["owner"],
        {"input": {"id": "vp1", "consentMode": "", "agenda": "", "playbook": ""}},
        stash=dict(FOUND),
    ),
)

EDIT_RESPONSE = "UpdateScheduledVirtualParticipantAppSyncFunction.ResponseMappingTemplate"
for stash_id, stash in {
    "restricted-other": {"vpCallerRestricted": True, "vpFound": True, "vpAsRead": SCHEDULED_ROW},
    "restricted-own": {
        "vpCallerRestricted": True,
        "vpFound": True,
        "vpAsRead": {**SCHEDULED_ROW, "Owner": LISTED},
    },
    "restricted-none": {"vpCallerRestricted": True, "vpFound": False},
    "unrestricted-none": {"vpCallerRestricted": False, "vpFound": False},
    "unrestricted-changed": {
        "vpCallerRestricted": False,
        "vpFound": True,
        "vpAsRead": SCHEDULED_ROW,
    },
}.items():
    add(
        stash_id,
        EDIT_RESPONSE,
        "response",
        ctx(CALLERS["listed"], {"input": {"id": "vp1"}}, error=CCF, stash=stash),
    )
add(
    "other-error",
    EDIT_RESPONSE,
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, error=OTHER_ERROR),
)
add(
    "ok",
    EDIT_RESPONSE,
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result={**SCHEDULED_ROW}),
)
add(
    "ok-no-password",
    EDIT_RESPONSE,
    "response",
    ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result={"id": "vp1"}),
)
add("null", EDIT_RESPONSE, "response", ctx(CALLERS["owner"], {"input": {"id": "vp1"}}, result=None))
