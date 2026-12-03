# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The role EventBridge Scheduler runs the live pass follow-ups as.

The call event processor makes one-time schedules in the follow-up schedule
group that invoke the live guidance analyzer and the meeting whiteboards
function, and the analyzer makes one for a meeting's next point of its planned
length (docs/live-guidance.md), and the whiteboards function one for the run
at a meeting's end that found another run holding the meeting. The role they
run as may be assumed by
EventBridge Scheduler only for that group's schedules in this account, and may
invoke only those two functions.
"""

from __future__ import annotations

from ai_stack_templates import flattened


def _resources() -> dict:
    return flattened()["Resources"]


def test_the_follow_up_role_is_assumed_only_for_the_follow_up_schedule_group() -> None:
    role = _resources()["LivePassFollowUpSchedulerRole"]["Properties"]
    (statement,) = role["AssumeRolePolicyDocument"]["Statement"]
    assert statement["Effect"] == "Allow"
    assert statement["Action"] == "sts:AssumeRole"
    assert statement["Principal"] == {"Service": {"Fn::Sub": "scheduler.${AWS::URLSuffix}"}}
    assert statement["Condition"] == {
        "StringEquals": {
            "aws:SourceAccount": {"Ref": "AWS::AccountId"},
            "aws:SourceArn": {"Fn::GetAtt": "LivePassFollowUpScheduleGroup.Arn"},
        }
    }
    assert _resources()["LivePassFollowUpScheduleGroup"]["Type"] == "AWS::Scheduler::ScheduleGroup"


def test_the_follow_up_role_invokes_only_the_two_follow_up_functions() -> None:
    resources = _resources()
    role = resources["LivePassFollowUpSchedulerRole"]["Properties"]
    assert "ManagedPolicyArns" not in role
    assert "Policies" not in role
    # Its permission is a policy of its own (the analyzer names the role, so the
    # role cannot name the analyzer), and the only one attached to the role.
    attached = [
        resource["Properties"]
        for resource in resources.values()
        if resource.get("Type") in ("AWS::IAM::Policy", "AWS::IAM::RolePolicy")
        and {"Ref": "LivePassFollowUpSchedulerRole"}
        in (resource["Properties"].get("Roles") or [resource["Properties"].get("RoleName")])
    ]
    assert len(attached) == 1
    statements = attached[0]["PolicyDocument"]["Statement"]
    assert statements == [
        {
            "Effect": "Allow",
            "Action": ["lambda:InvokeFunction"],
            "Resource": [
                {"Fn::GetAtt": "LiveGuidanceAnalyzerFunction.Arn"},
                {"Fn::GetAtt": "MeetingWhiteboardsFunction.Arn"},
            ],
        }
    ]


def test_the_whiteboards_function_schedules_only_in_the_follow_up_group_as_its_role() -> None:
    """The run at a meeting's end is tried again by a schedule of the follow-up group."""
    resources = _resources()
    function = resources["MeetingWhiteboardsFunction"]["Properties"]
    variables = function["Environment"]["Variables"]
    assert variables["FOLLOW_UP_SCHEDULE_GROUP"] == {"Ref": "LivePassFollowUpScheduleGroup"}
    assert variables["FOLLOW_UP_SCHEDULER_ROLE_ARN"] == {
        "Fn::GetAtt": "LivePassFollowUpSchedulerRole.Arn"
    }
    (policy,) = resources["MeetingWhiteboardsFunctionExecutionRole"]["Properties"]["Policies"]
    statements = policy["PolicyDocument"]["Statement"]
    creates = [s for s in statements if "scheduler:CreateSchedule" in s["Action"]]
    passes = [s for s in statements if "iam:PassRole" in s["Action"]]
    assert [s["Resource"] for s in creates] == [
        {
            "Fn::Sub": "arn:${AWS::Partition}:scheduler:${AWS::Region}:${AWS::AccountId}"
            ":schedule/${LivePassFollowUpScheduleGroup}/*"
        }
    ]
    assert [(s["Resource"], s["Condition"]) for s in passes] == [
        (
            {"Fn::GetAtt": "LivePassFollowUpSchedulerRole.Arn"},
            {"StringEquals": {"iam:PassedToService": {"Fn::Sub": "scheduler.${AWS::URLSuffix}"}}},
        )
    ]
