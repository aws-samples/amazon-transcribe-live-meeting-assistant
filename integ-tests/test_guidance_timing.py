# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Live guidance reports a topic gone late at 60% of the planned length, in a pause.

A synthetic meeting with live guidance on (a START on the CallDataStream, as
live_guidance_probe sends it) has a four-item agenda of one minute each, so its
planned length is four minutes and 60% of it is 2:24. Its first topic is
discussed at real pace for about 70 seconds; then nobody speaks. In that pause
two things reach the meeting: the schedule a run made for the 60% point
(``Trigger: milestone``) at about 2:27, and the call event processor's
follow-up, about an interval after the first segment no run had read. The test
waits until 3:30 and checks that:

* before the point, a run had made the meeting's schedule for it (a ``gm-``
  schedule named for the meeting in the live passes' follow-up group), so the
  card does not depend on the processor's follow-up;

* a guidance item about the undiscussed agenda items (``uncovered_topic``) was
  published by 3:15, that is within about 50 seconds of the point, with nothing
  said meanwhile (one published earlier, by a run that judged an item late from
  the agenda timing alone, also counts, and is printed);
* where it says when the first topic started, it says 0:00, the meeting time.

The meeting is ended before its rows are removed, so the schedule for the 90%
point, about 3:40, finds an ended meeting and does nothing.

Opt-in (``LMA_TEST_GUIDANCE_TIMING=1``): it makes about three model calls and
takes about four minutes. Live guidance must be available on the stack (its
Maximum runs per meeting above 0). The meeting's rows are removed afterwards.
"""

from __future__ import annotations

import hashlib
import os
import re
import time
import uuid
from datetime import datetime, timezone

import pytest

ENABLED = os.environ.get("LMA_TEST_GUIDANCE_TIMING", "") not in ("", "0", "false")
pytestmark = [
    pytest.mark.optional_feature,
    pytest.mark.skipif(not ENABLED, reason="opt-in: set LMA_TEST_GUIDANCE_TIMING=1"),
]

AGENDA = (
    "1. Storage options for the archive (1 minute)\n"
    "2. Processing pipeline (1 minute)\n"
    "3. Budget and timeline (1 minute)\n"
    "4. Next steps and owners (1 minute)"
)
#: Seconds from the meeting's start at which 60% of its four minutes is reached.
POINT = 144
#: Spoken about the first topic only: (start second, speaker, channel, text).
TURNS = [
    (1, "Dana", "LOCAL", "Thanks everyone. Four topics, a minute each. Storage first."),
    (8, "Tom", "REMOTE", "For storage I looked at keeping the masters on our own file servers."),
    (15, "Priya", "REMOTE", "The masters are about four hundred terabytes in total today."),
    (22, "Tom", "REMOTE", "And they grow by roughly thirty terabytes a year with new shows."),
    (29, "Dana", "LOCAL", "How often does anyone actually restore an old master?"),
    (36, "Priya", "REMOTE", "Rarely. Maybe two or three percent of them in a year."),
    (43, "Tom", "REMOTE", "So most of it could sit on a cold tier and nobody would notice."),
    (50, "Priya", "REMOTE", "The editors still want the last two seasons on fast disk."),
    (57, "Dana", "LOCAL", "Let us stay on storage until we agree the tiers."),
    (64, "Tom", "REMOTE", "Then I would say two seasons hot and everything else cold."),
    (71, "Priya", "REMOTE", "That works for me, as long as restores take less than a day."),
]
@pytest.fixture(scope="module")
def observed(client):
    from live_guidance_probe import Deployment, Meeting

    deployment = Deployment(client.stack_name, client.region)
    meeting = Meeting(deployment, "integ-test-owner", guided=True)
    meeting.call_id = f"integ-test-guidance-timing-{uuid.uuid4().hex[:10]}"
    started = time.time()
    created = datetime.fromtimestamp(started, tz=timezone.utc).isoformat()
    try:
        meeting._put(  # pylint: disable=protected-access
            {
                "EventType": "START",
                "CallId": meeting.call_id,
                "CustomerPhoneNumber": "Integ Test Participant",
                "SystemPhoneNumber": "LMA Integ Test",
                "AgentId": "integ-test-owner",
                "CreatedAt": created,
                "AccessToken": "",
                "IdToken": "",
                "RefreshToken": "",
                "Agenda": AGENDA,
                "AgendaSource": "scheduled",
                "AgendaUpdatedBy": "integ-test-owner",
                "AgendaUpdatedAt": created,
                "MeetingMetadataUpdatedAt": created,
                "GuidanceEnabled": True,
            }
        )
        assert meeting.wait_created(), f"no meeting {meeting.call_id}"
        schedules = []
        group = _follow_up_group(deployment.session, client.stack_name)
        prefix = f"gm-{hashlib.sha256(meeting.call_id.encode('utf-8')).hexdigest()[:20]}-60"
        for number, (at, speaker, channel, text) in enumerate(TURNS):
            time.sleep(max(0.0, started + at + 5 - time.time()))
            meeting.send_segments(
                [
                    {
                        "SegmentId": f"t{number}",
                        "Channel": channel,
                        "Speaker": speaker,
                        "StartTime": at,
                        "EndTime": at + 5,
                        "Transcript": text,
                    }
                ]
            )
        # Looked for after the first run (at about 1:10) and before the point.
        scheduler = deployment.session.client("scheduler")
        while time.time() < started + POINT - 4 and not schedules:
            schedules = [
                s["Name"]
                for s in scheduler.list_schedules(GroupName=group, NamePrefix=prefix).get("Schedules", [])
            ]
            time.sleep(4)
        time.sleep(max(0.0, started + 210 - time.time()))
        meeting.end()
        yield {
            "started": started,
            "guidance": meeting.guidance(),
            "state": meeting.state() or {},
            "schedules": schedules,
        }
    finally:
        meeting.cleanup()


def _follow_up_group(session, stack_name: str) -> str:
    """The live passes' follow-up schedule group, from the AI stack's resolvers stack outputs."""
    cfn = session.client("cloudformation")
    ai = cfn.describe_stack_resource(StackName=stack_name, LogicalResourceId="AISTACK")
    resolvers = cfn.describe_stack_resource(
        StackName=ai["StackResourceDetail"]["PhysicalResourceId"], LogicalResourceId="LambdaResolversStack"
    )
    outputs = cfn.describe_stacks(StackName=resolvers["StackResourceDetail"]["PhysicalResourceId"])["Stacks"][0]
    return next(o["OutputValue"] for o in outputs["Outputs"] if o["OutputKey"] == "LivePassFollowUpScheduleGroupName")


def test_a_run_scheduled_the_60_percent_point_before_it(observed) -> None:
    assert observed["schedules"], "no schedule for the 60% point was made before it"


def _late_topics(observed) -> list[dict]:
    return [g for g in observed["guidance"] if g.get("Type") == "uncovered_topic"]


def _published_at(observed, item) -> float:
    created = datetime.fromisoformat(str(item["CreatedAt"]).replace("Z", "+00:00")).timestamp()
    return created - observed["started"]


@pytest.mark.model_dependent
def test_a_late_topic_is_reported_soon_after_60_percent_in_a_pause(observed) -> None:
    late = _late_topics(observed)
    print({"guidance": [(g.get("Type"), g.get("Title"), g.get("CreatedAt")) for g in observed["guidance"]]})
    assert late, f"no uncovered_topic item by 3:30: {observed['guidance']}"
    first = min(_published_at(observed, g) for g in late)
    if first < POINT:
        print(f"an uncovered_topic item was published at {first:.0f} s, before the point")
    assert first <= POINT + 51, f"published at {first:.0f} s, the point is {POINT} s"


@pytest.mark.model_dependent
def test_a_late_topic_gives_the_first_topics_start_in_meeting_time(observed) -> None:
    for item in _late_topics(observed):
        text = f"{item.get('Title') or ''} {item.get('Body') or ''}"
        started = re.search(r"started (?:at )?(\d{1,2}:[0-5]\d)", text)
        if started:
            assert started.group(1) == "0:00", text
