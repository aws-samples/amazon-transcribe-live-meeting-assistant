# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Meeting lifecycle events on a live stack, caught on the stack's own event bus.

Creates a temporary SQS queue and a temporary rule on the meeting event bus
(MeetingEventBusName) matching one synthetic meeting, waits until the rule
is a minute old and has delivered the last three of the probe's own events
in a row (``wait_for_rule``), then drives that
meeting through every transition that publishes an event:

* START, ADD_SUMMARY and END on the call data stream, as the capture clients and
  the summary orchestrator write them -> Meeting Started, Summary Ready and
  Meeting Ended from the call event processor;
* a synthetic Virtual Participant row in the Virtual Participant table, written
  and moved through JOINING to MANUAL_ACTION_REQUIRED, with one write in between
  that leaves the status alone -> Virtual Participant Status Changed, read from
  the table's stream. The row is not scheduled, so the scheduler ignores it, and
  nothing launches.

Then reads the queue until all four detail-types have arrived or the time is up,
and returns what it saw. Everything a run made -- the rule and its target, the
queue, the meeting's rows and the Virtual Participant row -- is deleted by
``cleanup``.

With LMA_INTEG_EVENTS_CONTROL=1 (set on the nightly's test shards) the probe
also keeps a standing control rule and queue on the bus (CONTROL_RULE), which
a run does not delete. The events that rule received for the meeting count
as received (``with_control_events``), since that older rule has none of a
new rule's start-up delay; and when an event is still missing, ``diagnosis``
says whether either rule saw it. Remove them with ``remove_control``, or
``python integ-tests/meeting_events_probe.py <stack-name> --remove-control``,
before switching EnableMeetingEvents off or deleting the stack.

Used by test_meeting_events.py, and runnable on its own:

    AWS_PROFILE=default python integ-tests/meeting_events_probe.py <stack-name>
"""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from datetime import UTC, datetime
from typing import Any

import boto3

DETAIL_TYPES = (
    "Meeting Started",
    "Meeting Ended",
    "Summary Ready",
    "Virtual Participant Status Changed",
)
SUMMARY_TEXT = "Integration summary text that no event may carry."
LABEL = {"Key": "integ-events", "Value": "probe"}
# The probe's own event, put on the bus until the new rule delivers it, so the
# meeting starts only once the rule is matching. Its source is not ``lma``, so
# no subscriber of LMA's events receives it, and it is never among the events
# the probe returns.
RULE_READY_SOURCE = "lma.integ-test"
RULE_READY_DETAIL_TYPE = "Integ Test Rule Ready"
# How many of the probe's own events must arrive in succession before the
# meeting starts (see wait_for_rule).
RULE_READY_IN_A_ROW = 3
# How long the new rule must have existed, delivering every one of the probe's
# events in the last stretch, before the meeting starts (see wait_for_rule).
RULE_MIN_AGE_SECONDS = 60.0
# The pause between the probe's events once they are being delivered.
RULE_READY_PAUSE_SECONDS = 1.0


def _outputs(cfn, stack_name: str) -> dict[str, str]:
    stack = cfn.describe_stacks(StackName=stack_name)["Stacks"][0]
    return {o["OutputKey"]: o["OutputValue"] for o in stack.get("Outputs", [])}


def _resources(cfn, stack_name: str) -> list[dict]:
    return [
        r
        for page in cfn.get_paginator("list_stack_resources").paginate(
            StackName=stack_name
        )
        for r in page["StackResourceSummaries"]
    ]


def _ai_stack_resource(cfn, stack_name: str, logical_id: str) -> str:
    ai_stack = next(
        r["PhysicalResourceId"]
        for r in _resources(cfn, stack_name)
        if r["LogicalResourceId"] == "AISTACK"
    )
    return next(
        r["PhysicalResourceId"]
        for r in _resources(cfn, ai_stack)
        if r["LogicalResourceId"] == logical_id
    )


def bus_name(stack_name: str, region: str | None = None) -> str | None:
    """The stack's meeting event bus, or None when EnableMeetingEvents is false."""
    cfn = boto3.Session(region_name=region).client("cloudformation")
    return _outputs(cfn, stack_name).get("MeetingEventBusName") or None


def _now() -> str:
    return datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z")


def wait_for_rule(
    events,
    sqs,
    bus: str,
    queue_url: str,
    call_id: str,
    timeout_s: float = 180.0,
    in_a_row: int = RULE_READY_IN_A_ROW,
    min_age_s: float = RULE_MIN_AGE_SECONDS,
) -> None:
    """Return once the new rule delivers to the queue reliably; raise if it never does.

    A new rule and target start matching a short while after they are made, and
    how long is not fixed: an event published before then is not delivered.
    Nor does one delivery mean every later event is matched, since the rule
    reaches EventBridge's hosts one by one: a rule has delivered three events
    in a row within a second of being made and then missed one a few seconds
    later. So an event of the probe's own is put on the bus, one at a time,
    until the rule is at least ``min_age_s`` old (counted from this call, made
    just after the rule) and the last ``in_a_row`` of them in succession have
    arrived.
    """
    started = time.monotonic()
    deadline = started + timeout_s
    delivered = 0
    while time.monotonic() < deadline:
        events.put_events(
            Entries=[
                {
                    "Source": RULE_READY_SOURCE,
                    "DetailType": RULE_READY_DETAIL_TYPE,
                    "Detail": json.dumps({"meetingId": call_id}),
                    "EventBusName": bus,
                }
            ]
        )
        response = sqs.receive_message(
            QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=5
        )
        arrived = False
        for message in response.get("Messages", []):
            arrived = arrived or (
                json.loads(message["Body"]).get("source") == RULE_READY_SOURCE
            )
            sqs.delete_message(
                QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"]
            )
        delivered = delivered + 1 if arrived else 0
        if delivered >= in_a_row and time.monotonic() - started >= min_age_s:
            return
        if arrived:
            time.sleep(RULE_READY_PAUSE_SECONDS)
    raise RuntimeError(
        f"the rule on {bus} did not deliver {in_a_row} events in a row to its queue "
        f"in {timeout_s:.0f}s"
    )


#: The standing control rule: made once per bus and never removed by a run, so
#: it is long past any delay a new rule has before it matches. It takes every
#: LMA event for a probe meeting. What it received counts as received (see
#: with_control_events), and when an event is missing the report says whether
#: the bus carried it at all (see control_events).
CONTROL_RULE = "lma-integ-events-control"
CONTROL_PATTERN = {"source": ["lma"], "detail": {"meetingId": [{"prefix": "integ-test-events-"}]}}
#: An hour: messages of runs that never read them expire on their own.
CONTROL_RETENTION_SECONDS = 3600
#: The environment variable that turns the control rule on (see the docstring).
CONTROL_ENV_VAR = "LMA_INTEG_EVENTS_CONTROL"
#: Younger than this, the control rule may still be starting up itself, so a
#: miss of both rules says nothing about publishing.
CONTROL_MIN_AGE_SECONDS = 120.0
#: Receives before read_control gives up; enough to pass a few runs' backlog.
CONTROL_READ_PASSES = 15
_CREATED_PREFIX = "created "


def _control_queue_name(bus: str) -> str:
    return f"{bus}-integ-control"[:80]


def _control_description() -> str:
    created = datetime.now(UTC).isoformat(timespec="seconds")
    return f"{_CREATED_PREFIX}{created}; standing control for the meeting events integration test"


def _put_control_rule(events, bus: str) -> str:
    """Put the control rule as it should be, stamped now: its delivery path starts here."""
    return events.put_rule(
        Name=CONTROL_RULE,
        EventBusName=bus,
        EventPattern=json.dumps(CONTROL_PATTERN),
        State="ENABLED",
        Description=_control_description(),
    )["RuleArn"]


def ensure_control(events, sqs, bus: str) -> tuple[str, float | None]:
    """The control queue's URL, and how long the control rule has delivered to it, in seconds.

    The rule is created when missing and otherwise left alone: updating a rule
    would make it new again. Its queue policy and its target are checked on
    every run, since an earlier run or a partial removal can leave a rule that
    delivers nothing; whichever is missing is put back, and then the age is 0,
    because the delivery path is new. The age is None when the rule's
    description carries no creation time.
    """
    queue_url = sqs.create_queue(
        QueueName=_control_queue_name(bus),
        Attributes={
            "SqsManagedSseEnabled": "true",
            "MessageRetentionPeriod": str(CONTROL_RETENTION_SECONDS),
        },
    )["QueueUrl"]
    attributes = sqs.get_queue_attributes(
        QueueUrl=queue_url, AttributeNames=["QueueArn", "Policy"]
    )["Attributes"]
    queue_arn = attributes["QueueArn"]
    try:
        described = events.describe_rule(Name=CONTROL_RULE, EventBusName=bus)
    except events.exceptions.ResourceNotFoundException:
        described = None
    fresh = described is None
    if fresh:
        rule_arn = _put_control_rule(events, bus)
    else:
        rule_arn = described["Arn"]
        pattern = json.loads(described.get("EventPattern") or "{}")
        if described.get("State") != "ENABLED" or pattern != CONTROL_PATTERN:
            # Disabled, or made with an older pattern: it delivers nothing for a
            # probe meeting, so it is put back as it should be.
            _put_control_rule(events, bus)
            fresh = True
    repaired = False
    if json.loads(attributes.get("Policy") or "{}") != _queue_policy(queue_arn, rule_arn):
        _allow_rule(sqs, queue_url, queue_arn, rule_arn)
        repaired = True
    targets = events.list_targets_by_rule(Rule=CONTROL_RULE, EventBusName=bus).get("Targets", [])
    if not any(target.get("Arn") == queue_arn for target in targets):
        events.put_targets(
            Rule=CONTROL_RULE, EventBusName=bus, Targets=[{"Id": "queue", "Arn": queue_arn}]
        )
        repaired = True
    if repaired and not fresh:
        # The stamp is when the delivery path became whole, which is now: a later
        # run must not read the rule's first creation as its age.
        _put_control_rule(events, bus)
    fresh = fresh or repaired
    if fresh:
        return queue_url, 0.0
    description = described.get("Description") or ""
    if not description.startswith(_CREATED_PREFIX):
        return queue_url, None
    created_at = datetime.fromisoformat(description[len(_CREATED_PREFIX) :].split(";")[0])
    return queue_url, (datetime.now(UTC) - created_at).total_seconds()


def _queue_policy(queue_arn: str, rule_arn: str) -> dict:
    """The queue policy that lets this rule, and only it, send to the queue."""
    return {
        "Version": "2012-10-17",
        "Statement": [
            {
                "Effect": "Allow",
                "Principal": {"Service": "events.amazonaws.com"},
                "Action": "sqs:SendMessage",
                "Resource": queue_arn,
                "Condition": {"ArnEquals": {"aws:SourceArn": rule_arn}},
            }
        ],
    }


def _allow_rule(sqs, queue_url: str, queue_arn: str, rule_arn: str) -> None:
    sqs.set_queue_attributes(
        QueueUrl=queue_url,
        Attributes={"Policy": json.dumps(_queue_policy(queue_arn, rule_arn))},
    )


def control_enabled() -> bool:
    return os.environ.get(CONTROL_ENV_VAR, "") not in ("", "0", "false")


def read_control(
    sqs, queue_url: str, call_id: str, passes: int = CONTROL_READ_PASSES
) -> tuple[list[dict], bool]:
    """This meeting's events from the control queue, whole, and whether the queue was read to the end.

    Events of other runs sharing the queue are made visible again, after the
    read, for their own run to read; while it lasts they stay hidden, so the
    read moves on past them. False means the read stopped at ``passes`` with
    messages still arriving, so an event of this meeting may not have been
    reached.
    """
    found: list[dict] = []
    others: list[str] = []
    drained = False
    try:
        for _ in range(passes):
            response = sqs.receive_message(
                QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=2, VisibilityTimeout=60
            )
            messages = response.get("Messages", [])
            if not messages:
                # Messages another run holds are not returned either; drained only
                # when none are in flight apart from the ones this read holds.
                held = int(
                    sqs.get_queue_attributes(
                        QueueUrl=queue_url, AttributeNames=["ApproximateNumberOfMessagesNotVisible"]
                    )["Attributes"].get("ApproximateNumberOfMessagesNotVisible", 0)
                )
                drained = held <= len(others)
                break
            for message in messages:
                event = json.loads(message["Body"])
                detail = event.get("detail") or {}
                if detail.get("meetingId") == call_id:
                    found.append(event)
                    sqs.delete_message(QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"])
                else:
                    others.append(message["ReceiptHandle"])
    finally:
        for handle in others:
            try:
                sqs.change_message_visibility(
                    QueueUrl=queue_url, ReceiptHandle=handle, VisibilityTimeout=0
                )
            except Exception:  # noqa: BLE001 - it becomes visible again on its own
                pass
    return found, drained


def remove_control(stack_name: str, region: str | None = None) -> list[str]:
    """Delete the standing control rule, its target and its queue; the steps that failed.

    A part that is already gone is not a failure. Anything else is returned, so
    the caller does not report a removal that did not happen.
    """
    session = boto3.Session(region_name=region)
    events = session.client("events")
    sqs = session.client("sqs")
    bus = bus_name(stack_name, region=region)
    if not bus:
        return ["find the stack's meeting event bus: it has no MeetingEventBusName output"]
    gone = (events.exceptions.ResourceNotFoundException, sqs.exceptions.QueueDoesNotExist)
    failed: list[str] = []
    for label, step in (
        ("remove the rule's target", lambda: events.remove_targets(Rule=CONTROL_RULE, EventBusName=bus, Ids=["queue"])),
        ("delete the rule", lambda: events.delete_rule(Name=CONTROL_RULE, EventBusName=bus)),
        (
            "delete the queue",
            lambda: sqs.delete_queue(
                QueueUrl=sqs.get_queue_url(QueueName=_control_queue_name(bus))["QueueUrl"]
            ),
        ),
    ):
        try:
            step()
        except gone:
            pass
        except Exception as error:  # noqa: BLE001 - reported to the caller
            failed.append(f"{label}: {type(error).__name__}: {error}")
    return failed


def _brief(event: dict, received_at: str | None = None) -> dict:
    """An event's identity and timing, for the report: never its whole detail."""
    detail = event.get("detail") or {}
    brief = {
        "detailType": event.get("detail-type"),
        "id": event.get("id"),
        "time": event.get("time"),
        "meetingId": detail.get("meetingId"),
        "vpStatus": detail.get("vpStatus"),
    }
    if received_at:
        brief["receivedAt"] = received_at
    return brief


def with_control_events(seen: list[dict], control: list[dict]) -> list[dict]:
    """The run's events and the ones only the control rule received, each once.

    Both rules are on the bus and match this meeting, so an event either of
    them received was published to the bus for it. The control rule, being
    old, does not have the start-up delay of the run's new rule (see
    wait_for_rule). An event both received is the same EventBridge event, with
    the same id, and is kept once.
    """
    ids = {event.get("id") for event in seen}
    return [*seen, *(event for event in control if event.get("id") not in ids)]


def _matching(briefs: list[dict] | None, detail_type: str, vp_status: str | None) -> int:
    """How many distinct events (by EventBridge id) are of this type and status."""
    ids = {
        b.get("id") or json.dumps(b, sort_keys=True)
        for b in briefs or []
        if b.get("detailType") == detail_type and (vp_status is None or b.get("vpStatus") == vp_status)
    }
    return len(ids)


def diagnosis(observed: dict[str, Any], detail_type: str, vp_status: str | None = None) -> str:
    """What the control rule and the run's timeline say about one expected event.

    ``vp_status`` narrows a Virtual Participant Status Changed to one status. A
    verdict on publishing is given only when neither rule received it. When
    either did, the event counts as received (see with_control_events), so the
    failure is about how many or what they carry, and both rules' counts are
    given instead.
    """
    what = detail_type + (f" {vp_status}" if vp_status else "")
    control = observed.get("control_events")
    age = observed.get("control_rule_age_s")
    received = _matching(observed.get("received"), detail_type, vp_status)
    lines = [f"timeline: {json.dumps(observed.get('timeline') or {})}"]
    lines.append(f"received by the run's rule: {json.dumps(observed.get('received') or [])}")
    error = (observed.get("timeline") or {}).get("control_error")
    if control is None and error:
        lines.append(f"control rule: not read ({error})")
    elif control is None:
        lines.append("control rule: not read (set LMA_INTEG_EVENTS_CONTROL=1 to use it)")
    else:
        seen = _matching(control, detail_type, vp_status)
        aged = "unknown age" if age is None else f"{age:.0f} s old"
        head = f"control rule ({CONTROL_RULE}, {aged}): "
        if received or seen:
            missed = (
                ""
                if received
                else "; the bus carried it and only the run's new rule missed it, which"
                " counts as received"
            )
            lines.append(
                head
                + f"saw {seen} {what}, the run's rule {received} — not a missed event{missed};"
                " the failure is about how many or what they carry"
            )
        elif age is None or age < CONTROL_MIN_AGE_SECONDS:
            lines.append(
                head + f"did not see {what}, but it is too new to tell whether it was published"
            )
        elif not observed.get("control_drained", True):
            lines.append(head + f"did not see {what}, but its queue was not read to the end")
        else:
            lines.append(
                head + f"did not see {what} either — it was not published for this meeting"
            )
        lines.append(f"control events: {json.dumps(control)}")
    return "\n".join(lines)


def run_probe(
    stack_name: str, region: str | None = None, timeout_s: float = 180.0
) -> dict[str, Any]:
    session = boto3.Session(region_name=region)
    cfn = session.client("cloudformation")
    events = session.client("events")
    sqs = session.client("sqs")
    kinesis = session.client("kinesis")
    ddb = session.client("dynamodb")

    outputs = _outputs(cfn, stack_name)
    bus = outputs["MeetingEventBusName"]
    stream = outputs["CallDataStreamName"]
    vp_table = _ai_stack_resource(cfn, stack_name, "VirtualParticipantTable")

    suffix = f"{datetime.now(UTC).strftime('%Y%m%dT%H%M%S')}-{uuid.uuid4().hex[:6]}"
    call_id = f"integ-test-events-{suffix}"
    vp_id = f"integ-test-events-vp-{suffix}"
    owner = "integ-test@lma.aws"
    name = f"lma-integ-events-{suffix}"[:64]
    observed: dict[str, Any] = {
        "bus": bus,
        "call_id": call_id,
        "vp_id": vp_id,
        "rule": name,
        "queue_url": None,
        "vp_table": vp_table,
        "events": [],
        "received": [],
        "timeline": {},
        "control_events": None,
        "control_rule_age_s": None,
        "control_drained": None,
    }
    timeline = observed["timeline"]

    def mark(step: str) -> None:
        timeline[step] = _now()

    # From here on every step can raise, and the fixture never receives a
    # result to clean up after; so whatever this run has made is removed
    # before the error goes on. ``cleanup`` skips what was never created.
    try:
        # The standing control rule first (see CONTROL_RULE). Advisory: a run
        # that cannot make or read it still tests the bus with its own rule.
        control_url = None
        if control_enabled():
            try:
                control_url, observed["control_rule_age_s"] = ensure_control(events, sqs, bus)
            except Exception as error:  # noqa: BLE001 - the control only explains failures
                timeline["control_error"] = type(error).__name__
        # The queue and the rule, before anything is published.
        queue_url = sqs.create_queue(
            QueueName=name, Attributes={"SqsManagedSseEnabled": "true"}
        )["QueueUrl"]
        observed["queue_url"] = queue_url
        queue_arn = sqs.get_queue_attributes(
            QueueUrl=queue_url, AttributeNames=["QueueArn"]
        )["Attributes"]["QueueArn"]
        rule_arn = events.put_rule(
            Name=name,
            EventBusName=bus,
            EventPattern=json.dumps(
                {
                    "source": ["lma", RULE_READY_SOURCE],
                    "detail": {"meetingId": [call_id]},
                }
            ),
            State="ENABLED",
            Description="Temporary rule for the meeting events integration test",
        )["RuleArn"]
        _allow_rule(sqs, queue_url, queue_arn, rule_arn)
        events.put_targets(
            Rule=name, EventBusName=bus, Targets=[{"Id": "queue", "Arn": queue_arn}]
        )
        mark("rule_created")
        wait_for_rule(events, sqs, bus, queue_url, call_id)
        mark("rule_ready")

        def put(record: dict) -> None:
            kinesis.put_record(
                StreamName=stream,
                Data=json.dumps(record).encode("utf-8"),
                PartitionKey=call_id,
            )

        envelope = {
            "CallId": call_id,
            "AccessToken": "",
            "IdToken": "",
            "RefreshToken": "",
        }
        mark("start_put")
        put(
            {
                **envelope,
                "EventType": "START",
                "CustomerPhoneNumber": "Integ Test Participant",
                "SystemPhoneNumber": "LMA Integ Test",
                "AgentId": owner,
                "CreatedAt": _now(),
                "Labels": [LABEL],
                "Audience": "internal",
            }
        )
        time.sleep(5)

        # The Virtual Participant: a new row, a status change, a write that leaves
        # the status alone, and a prompt for a person.
        def vp_write(status: str, **extra: Any) -> None:
            item = {
                "id": {"S": vp_id},
                "status": {"S": status},
                "owner": {"S": owner},
                "Owner": {"S": owner},
                "CallId": {"S": call_id},
                "isScheduled": {"BOOL": False},
                "meetingName": {
                    "S": "Integration meeting name that no event may carry"
                },
                "updatedAt": {"S": _now()},
                "ExpiresAfter": {"N": str(int(time.time()) + 86400)},
            }
            item.update(extra)
            ddb.put_item(TableName=vp_table, Item=item)

        vp_write("INITIALIZING")
        time.sleep(2)
        vp_write("JOINING")
        time.sleep(2)
        vp_write("JOINING", errorMessage={"S": "Waiting in the lobby"})
        time.sleep(2)
        vp_write(
            "MANUAL_ACTION_REQUIRED",
            manualActionType={"S": "CAPTCHA"},
            manualActionMessage={"S": "Solve the puzzle"},
        )

        put({**envelope, "EventType": "ADD_SUMMARY", "CallSummaryText": SUMMARY_TEXT})
        time.sleep(5)
        put({**envelope, "EventType": "END", "CreatedAt": _now()})
        mark("end_put")

        deadline = time.monotonic() + timeout_s
        seen: list[dict] = []
        settling = False
        while time.monotonic() < deadline:
            response = sqs.receive_message(
                QueueUrl=queue_url, MaxNumberOfMessages=10, WaitTimeSeconds=10
            )
            for message in response.get("Messages", []):
                event = json.loads(message["Body"])
                # A later copy of the probe's own event is not one of LMA's.
                if event.get("source") != RULE_READY_SOURCE:
                    seen.append(event)
                    observed["received"].append(_brief(event, _now()))
                sqs.delete_message(
                    QueueUrl=queue_url, ReceiptHandle=message["ReceiptHandle"]
                )
            types = {event["detail-type"] for event in seen}
            vp_statuses = {
                event["detail"].get("vpStatus")
                for event in seen
                if event["detail-type"] == "Virtual Participant Status Changed"
            }
            complete = (
                set(DETAIL_TYPES) <= types and "MANUAL_ACTION_REQUIRED" in vp_statuses
            )
            # Judged on the run's rule alone: when it misses an event that the
            # control rule caught, the wait runs to timeout_s before the control
            # queue is read, which costs a few minutes on such a run only.
            if complete and not settling:
                # A little longer, so an event that should not have been published
                # has the chance to show up.
                settling = True
                deadline = min(deadline, time.monotonic() + 20)
        observed["events"] = seen
        mark("collected")
        if control_url:
            try:
                control, observed["control_drained"] = read_control(sqs, control_url, call_id)
            except Exception as error:  # noqa: BLE001 - the control only explains failures
                timeline["control_error"] = type(error).__name__
            else:
                observed["control_events"] = [_brief(event) for event in control]
                observed["events"] = with_control_events(seen, control)
    except BaseException:
        observed["events"] = []
        cleanup(stack_name, observed, region=region)
        raise
    return observed


def cleanup(
    stack_name: str, observed: dict[str, Any], region: str | None = None
) -> None:
    """Best effort: every resource and row the probe made."""
    session = boto3.Session(region_name=region)
    events = session.client("events")
    sqs = session.client("sqs")
    ddb = session.client("dynamodb")
    for step in (
        lambda: events.remove_targets(
            Rule=observed["rule"], EventBusName=observed["bus"], Ids=["queue"]
        ),
        lambda: events.delete_rule(Name=observed["rule"], EventBusName=observed["bus"]),
        lambda: (
            observed["queue_url"] and sqs.delete_queue(QueueUrl=observed["queue_url"])
        ),
        lambda: ddb.delete_item(
            TableName=observed["vp_table"], Key={"id": {"S": observed["vp_id"]}}
        ),
    ):
        try:
            step()
        except Exception:  # noqa: BLE001 - best effort
            pass
    try:
        from kds_pipeline_probe import cleanup as delete_meeting

        delete_meeting(stack_name, observed["call_id"], region=region)
    except Exception:  # noqa: BLE001 - best effort
        pass


if __name__ == "__main__":
    stack = sys.argv[1] if len(sys.argv) > 1 else "LMA"
    if "--remove-control" in sys.argv[2:]:
        failures = remove_control(stack)
        for failure in failures:
            print(f"could not {failure}", file=sys.stderr)
        if failures:
            sys.exit(1)
        print(f"removed {CONTROL_RULE} and its queue, where they existed")
        sys.exit(0)
    if not bus_name(stack):
        print(
            "no MeetingEventBusName output: EnableMeetingEvents is false on this stack"
        )
        sys.exit(2)
    result = run_probe(stack)
    try:
        for event in result["events"]:
            print(event["detail-type"], json.dumps(event["detail"]))
        missing = set(DETAIL_TYPES) - {e["detail-type"] for e in result["events"]}
        print("MISSING:", sorted(missing) if missing else "none")
    finally:
        cleanup(stack, result)
    sys.exit(1 if missing else 0)
