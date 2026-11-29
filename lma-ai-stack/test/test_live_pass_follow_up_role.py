# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The role EventBridge Scheduler runs the live pass follow-ups as.

The call event processor makes one-time schedules in the follow-up schedule
group that invoke the live guidance analyzer and the meeting whiteboards
function (docs/live-guidance.md). The role they run as may be assumed by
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
    role = _resources()["LivePassFollowUpSchedulerRole"]["Properties"]
    assert "ManagedPolicyArns" not in role
    statements = [s for policy in role["Policies"] for s in policy["PolicyDocument"]["Statement"]]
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
