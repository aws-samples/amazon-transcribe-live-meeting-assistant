# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The subscription resolvers lma_realtime replaces.

* ``subscription.js``: the filter it sets for each kind of caller, read from
  the line it logs; held to ``lma_realtime.filters.appsync_filter``.
* ``participantTranscriptSubscription.js``: whether a Participant may open the
  transcript of a meeting, for every caller and stored SharedWith shape; held
  to ``lma_realtime.subscribe.check``.
"""

from __future__ import annotations

import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
from _common import CALLERS, LISTED, OTHER_LISTED, OWNER, SHAPES, case, cognito, info  # noqa: E402

CASES = []

FILTER_CALLERS = {
    **{
        name: CALLERS[name]
        for name in ("owner", "listed", "admin", "stranger", "suffix-of-entry", "participant")
    },
    "holds-a-comma": cognito(f"{OTHER_LISTED}, {LISTED}", "User"),
    "holds-a-bracket": cognito(f"[{LISTED}", "User"),
    "admin-and-participant": cognito(OWNER, "Admin", "Participant"),
}
for name, identity in FILTER_CALLERS.items():
    CASES.append(
        case(
            f"subscription-filter-{name}",
            "subscription.js",
            "response",
            {
                "arguments": {"CallId": "c1"},
                "identity": identity,
                "info": info("onUpdateCall", "Subscription", ["CallId", "Owner", "SharedWith"]),
            },
            keep_logs=True,
            port={"kind": "subscription_filter"},
        )
    )

SELECTION = "{ CallId SegmentId Transcript Channel }"
PARTICIPANT_CALLERS = {
    "participant-listed": CALLERS["participant"],
    "participant-owner": CALLERS["participant-owner"],
    "participant-stranger": cognito("carol@example.com", "Participant"),
    "participant-admin": cognito(LISTED, "Participant", "Admin"),
    "user-listed": CALLERS["listed"],
    "participant-with-comma": cognito(f"{LISTED},x", "Participant"),
}
for shape, value in SHAPES.items():
    for name, identity in PARTICIPANT_CALLERS.items():
        meeting = {"PK": "c#c1", "SK": "c#c1", "CallId": "c1", "Owner": OWNER}
        if value is not None:
            meeting["SharedWith"] = value
        CASES.append(
            case(
                f"participant-admission-{shape}-{name}",
                "participantTranscriptSubscription.js",
                "response",
                {
                    "arguments": {"CallId": "c1"},
                    "identity": identity,
                    "result": meeting,
                    "info": {
                        **info(
                            "onAddParticipantTranscriptSegment",
                            "Subscription",
                            ["CallId", "SegmentId", "Transcript", "Channel"],
                        ),
                        "selectionSetGraphQL": SELECTION,
                    },
                },
                port={
                    "kind": "subscription_admission",
                    "field": "onAddParticipantTranscriptSegment",
                },
            )
        )
for name in ("participant-listed",):
    CASES.append(
        case(
            f"participant-admission-missing-meeting-{name}",
            "participantTranscriptSubscription.js",
            "response",
            {
                "arguments": {"CallId": "c1"},
                "identity": PARTICIPANT_CALLERS[name],
                "result": None,
                "info": {
                    **info("onAddParticipantTranscriptSegment", "Subscription", ["CallId"]),
                    "selectionSetGraphQL": "{ CallId }",
                },
            },
            port={"kind": "subscription_admission", "field": "onAddParticipantTranscriptSegment"},
        )
    )
