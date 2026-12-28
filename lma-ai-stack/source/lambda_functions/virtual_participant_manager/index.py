# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""
Virtual Participant Manager Lambda Function
Handles VP termination with registry-based task ARN lookup
"""

import json
import logging
import os
from datetime import datetime, timezone
from typing import Any, Dict, Optional, Tuple

import boto3
from access import NotAuthorizedError, caller_may_change
from alb_cleanup import ALBCleanupManager
from ecs_manager import ECSTaskManager
from join_again import JoinAgainRefused, join_again_virtual_participant
from microvm_client import MicrovmError
from microvm_manager import MicrovmManager
from rejoin import RejoinRefused, rejoin_virtual_participant
from start import StartRefused, start_virtual_participant

# Configure logging
logger = logging.getLogger()
logger.setLevel(logging.INFO)

# Initialize AWS clients
dynamodb = boto3.resource("dynamodb")
scheduler = boto3.client("scheduler")


class VirtualParticipantNotFound(ValueError):
    """A Virtual Participant that does not exist, answered with 404."""


class VirtualParticipantManager:
    def __init__(self, table_name: str):
        self.table = dynamodb.Table(table_name)
        self.ecs_manager = ECSTaskManager()
        self.alb_cleanup_manager = ALBCleanupManager()
        self.microvm_manager = MicrovmManager()

    def get_current_timestamp(self) -> str:
        """Get current timestamp in ISO format"""
        return datetime.now(timezone.utc).isoformat()

    def get_virtual_participant(
        self, vp_id: str, raise_errors: bool = False
    ) -> Optional[Dict[str, Any]]:
        """Get Virtual Participant by ID; None when it does not exist.

        A read that fails is logged and answered None too, unless ``raise_errors``,
        when it raises, so a caller that answers "not found" is told only of a
        Virtual Participant that does not exist.
        """
        try:
            response = self.table.get_item(Key={"id": vp_id})
            return response.get("Item")
        except Exception as e:
            logger.error(f"Error getting VP {vp_id}: {str(e)}")
            if raise_errors:
                raise
            return None

    def end_virtual_participant(
        self,
        vp_id: str,
        end_reason: str,
        ended_by: str = None,
        identity: Optional[Dict[str, Any]] = None,
        vp: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """End a Virtual Participant with ECS container termination and Kinesis END event.

        `identity` is the AppSync caller's; when given, the caller must be the
        Virtual Participant's owner, an Admin or a backend role. `vp` is the row
        when the caller has already read it.
        """

        current_time = self.get_current_timestamp()

        logger.info(f"Ending Virtual Participant {vp_id}")

        # Get VP details
        if vp is None:
            vp = self.get_virtual_participant(vp_id, raise_errors=True)
        if identity is not None and not caller_may_change(identity, vp):
            # Told the same way whether or not the row exists.
            raise NotAuthorizedError(
                f"User {identity.get('username')} is not authorized to change "
                f"Virtual Participant {vp_id}"
            )
        if not vp:
            raise VirtualParticipantNotFound(f"Virtual Participant {vp_id} not found")

        call_id = vp.get("CallId")
        is_scheduled = vp.get("isScheduled", False)
        vp_status = vp.get("status", "")

        # Handle scheduled VPs differently
        schedule_cancelled = False
        if is_scheduled and vp_status == "SCHEDULED":
            logger.info(f"VP {vp_id} is scheduled, attempting to cancel EventBridge schedule")
            schedule_cancelled = self.cancel_eventbridge_schedule(vp_id)

            # For scheduled VPs that are cancelled, set status to CANCELLED instead of ENDED
            final_status = "CANCELLED" if "cancelled" in end_reason.lower() else "ENDED"
        else:
            final_status = "ENDED"

        # Send END event to Kinesis (only for active VPs with CallId)
        kinesis_end_success = False
        if call_id:
            try:
                kinesis_end_success = self.send_end_meeting_event(call_id, vp)
                logger.info(f"Sent END event to Kinesis for CallId {call_id}")
            except Exception as e:
                logger.error(f"Failed to send END event to Kinesis: {e}")

        # Stop ECS container using registry (only for active VPs)
        ecs_termination_success = False
        alb_cleanup_success = False
        if not is_scheduled or vp_status != "SCHEDULED":
            ecs_termination_success, alb_cleanup_success = self.terminate_registered_host(
                vp_id, end_reason
            )

        # Update VP status
        try:
            update_expression = "SET #status = :status, updatedAt = :updated_at, endedAt = :ended_at, endReason = :end_reason"
            expression_values = {
                ":status": final_status,
                ":updated_at": current_time,
                ":ended_at": current_time,
                ":end_reason": end_reason,
            }

            # Add additional fields based on VP type
            if is_scheduled and vp_status == "SCHEDULED":
                update_expression += ", scheduleCancelled = :schedule_cancelled"
                expression_values[":schedule_cancelled"] = schedule_cancelled
            else:
                update_expression += ", ecsTerminated = :ecs_terminated, kinesisEndSent = :kinesis_end_sent, albCleanedUp = :alb_cleanup"
                expression_values[":ecs_terminated"] = ecs_termination_success
                expression_values[":kinesis_end_sent"] = kinesis_end_success
                expression_values[":alb_cleanup"] = alb_cleanup_success

            response = self.table.update_item(
                Key={"id": vp_id},
                UpdateExpression=update_expression,
                ExpressionAttributeNames={"#status": "status"},
                ExpressionAttributeValues=expression_values,
                ReturnValues="ALL_NEW",
            )

            logger.info(f"VP {vp_id} terminated successfully with status {final_status}")
            return response["Attributes"]

        except Exception as e:
            logger.error(f"Error updating VP {vp_id} status: {str(e)}")
            raise

    def terminate_registered_host(self, vp_id: str, reason: str) -> Tuple[bool, bool]:
        """Stop the host the task registry holds for this VP, and remove its entry.

        Returns whether the host was terminated and whether its ALB resources were
        cleaned up. Both are False when the registry holds no host.
        """
        task_details = self.get_task_details_from_registry(vp_id)
        if not task_details:
            logger.warning(f"No task details found in registry for VP {vp_id}")
            return False, False

        terminated = False
        alb_cleaned_up = False
        # A MicroVM-hosted VP has a microvmId and no taskArn. Dispatch on
        # what the registry actually holds rather than on a launch-type
        # setting, so a stack whose parameter changed mid-meeting still
        # terminates the VPs that are already running.
        microvm_id = task_details.get("microvmId")
        if microvm_id:
            logger.info(f"Found MicroVM {microvm_id} in registry for VP {vp_id}")
            terminated = self.microvm_manager.terminate_microvm(microvm_id, vp_id)
            # No ALB under MICROVM: each MicroVM is reached through its
            # own HTTPS endpoint, so there is no target group or listener
            # rule to remove.
        else:
            task_arn = task_details.get("taskArn")
            cluster_arn = task_details.get("clusterArn")
            logger.info(f"Found task details in registry for VP {vp_id}")

            # Direct termination using stored ARNs
            terminated = self.ecs_manager.stop_vp_task_by_arn(task_arn, cluster_arn, vp_id, reason)

            # Clean up ALB resources (target group and listener rule)
            listener_arn = os.environ.get("ALB_LISTENER_ARN")
            if listener_arn:
                logger.info(f"Cleaning up ALB resources for VP {vp_id}")
                alb_cleaned_up = self.alb_cleanup_manager.cleanup_vp_alb_resources(
                    vp_id, listener_arn
                )
            else:
                logger.warning(
                    "ALB_LISTENER_ARN environment variable not set, skipping ALB cleanup"
                )

        # Clean up registry entry
        if terminated:
            self.cleanup_registry_entry(vp_id)
        return terminated, alb_cleaned_up

    def registered_host_running(self, vp_id: str) -> bool:
        """Whether a host the task registry holds for this VP may still be running.

        A host that is gone -- an ECS task that has STOPPED or is not found, a
        MicroVM that is TERMINATED, FAILED or not found -- is not, and its stale
        registry entry is removed. A host whose state cannot be read is taken to
        be running. An entry that names no host (the MicroVM launcher's staged
        configuration alone) is not a host.
        """
        task_details = self.get_task_details_from_registry(vp_id)
        if not task_details:
            return False
        microvm_id = task_details.get("microvmId")
        task_arn = task_details.get("taskArn")
        if not microvm_id and not task_arn:
            return False
        try:
            if microvm_id:
                try:
                    state = self.microvm_manager.client.get_microvm(microvm_id).get("state")
                except MicrovmError as error:
                    if error.status != 404:
                        raise
                    state = "TERMINATED"
                gone = state in ("TERMINATED", "FAILED")
            else:
                described = self.ecs_manager.ecs_client.describe_tasks(
                    cluster=task_details.get("clusterArn"), tasks=[task_arn]
                )
                tasks = described.get("tasks") or []
                gone = not tasks or all(t.get("lastStatus") == "STOPPED" for t in tasks)
        except Exception:  # noqa: BLE001 - unknown is treated as running
            logger.exception(f"VP {vp_id}: could not read the state of its registered host")
            return True
        if gone:
            self.cleanup_registry_entry(vp_id)
        return not gone

    def send_end_meeting_event(self, call_id: str, vp: Dict[str, Any]) -> bool:
        """Send END event to Kinesis to close the meeting transcript"""
        try:
            kinesis_stream_name = os.environ.get("KINESIS_STREAM_NAME")
            if not kinesis_stream_name:
                return False

            kinesis = boto3.client("kinesis")

            end_call_event = {
                "EventType": "END",
                "CallId": call_id,
                "CustomerPhoneNumber": "Virtual Participant",
                "SystemPhoneNumber": "LMA System",
                "CreatedAt": self.get_current_timestamp(),
                "AgentId": vp.get("owner", "Unknown"),
                "AccessToken": "",
                "IdToken": "",
                "RefreshToken": "",
            }
            # The END names the VP's capture session, the first one's too, so
            # the call event processor can tell it from the END of another.
            end_call_event["SessionNumber"] = max(int(vp.get("sessionNumber") or 1), 1)

            kinesis.put_record(
                StreamName=kinesis_stream_name,
                PartitionKey=call_id,
                Data=json.dumps(end_call_event).encode("utf-8"),
            )

            return True

        except Exception as e:
            logger.error(f"Error sending END event to Kinesis: {e}")
            return False

    def get_task_details_from_registry(self, vp_id: str) -> Optional[Dict[str, Any]]:
        """Get task details from VPTaskRegistry table"""
        try:
            registry_table_name = os.environ.get("VP_TASK_REGISTRY_TABLE_NAME")
            if not registry_table_name:
                logger.warning("VP_TASK_REGISTRY_TABLE_NAME environment variable not set")
                return None

            registry_table_resource = dynamodb.Table(registry_table_name)
            response = registry_table_resource.get_item(Key={"vpId": vp_id})

            return response.get("Item")

        except Exception as e:
            logger.error(f"Error getting task details from registry: {e}")
            return None

    def cleanup_registry_entry(self, vp_id: str) -> bool:
        """Clean up registry entry after task termination"""
        try:
            registry_table_name = os.environ.get("VP_TASK_REGISTRY_TABLE_NAME")
            if not registry_table_name:
                logger.warning("VP_TASK_REGISTRY_TABLE_NAME environment variable not set")
                return False

            registry_table_resource = dynamodb.Table(registry_table_name)
            registry_table_resource.delete_item(Key={"vpId": vp_id})
            logger.info(f"Cleaned up registry entry for VP {vp_id}")
            return True

        except Exception as e:
            logger.error(f"Error cleaning up registry entry: {e}")
            return False

    def cancel_eventbridge_schedule(self, vp_id: str) -> bool:
        """Cancel EventBridge schedule for a scheduled VP"""
        try:
            schedule_group_name = os.environ.get("VP_SCHEDULE_GROUP_NAME")
            logger.info(f"VP_SCHEDULE_GROUP_NAME from environment: '{schedule_group_name}'")

            if not schedule_group_name or schedule_group_name.strip() == "":
                logger.warning("VP_SCHEDULE_GROUP_NAME environment variable not set or empty")
                # Try to use a fallback pattern based on the known format
                logger.info("Attempting to use fallback schedule group name pattern")
                # This is a temporary fallback - ideally the environment variable should be set
                schedule_group_name = "LMA-VIRTUALPARTICIPANTSTACK-1ICEYE8S4JXFV-vp-schedules"  # pragma: allowlist secret
                logger.info(f"Using fallback schedule group name: {schedule_group_name}")

            # The schedule name is the VP ID (as set by the VirtualParticipantSchedulerFunction)
            schedule_name = vp_id

            logger.info(
                f"Attempting to delete schedule {schedule_name} from group {schedule_group_name}"
            )

            scheduler.delete_schedule(GroupName=schedule_group_name, Name=schedule_name)

            logger.info(f"Successfully cancelled EventBridge schedule for VP {vp_id}")
            return True

        except scheduler.exceptions.ResourceNotFoundException:
            logger.warning(
                f"Schedule for VP {vp_id} not found (may have already been executed or deleted)"
            )
            return True  # Consider this a success since the schedule is gone

        except Exception as e:
            logger.error(f"Error cancelling EventBridge schedule for VP {vp_id}: {str(e)}")
            return False


# Statuses that indicate the VP is not actively running / scheduled and can be
# deleted immediately without first calling end_virtual_participant.
_INACTIVE_VP_STATUSES = {"ENDED", "COMPLETED", "FAILED", "CANCELLED"}


def _delete_virtual_participants(
    vp_manager: "VirtualParticipantManager",
    vp_ids,
    ended_by: Optional[str] = None,
    identity: Optional[Dict[str, Any]] = None,
):
    """Delete one or more Virtual Participants.

    For any VP that is not already in a terminal state, end_virtual_participant
    is invoked first to clean up ECS task, ALB resources and any EventBridge
    schedule. The DynamoDB record is then removed.

    Each id is judged on its own against `identity`: a Virtual Participant the
    caller may not change is left as it is and reported as not authorized.
    """

    deleted = []
    errors = []

    for vp_id in vp_ids:
        try:
            vp = vp_manager.get_virtual_participant(vp_id)
            if identity is not None and not caller_may_change(identity, vp):
                # Told the same way whether or not the row exists.
                logger.warning(f"VP {vp_id}: caller may not delete it")
                errors.append({"id": vp_id, "error": "not authorized"})
                continue
            if not vp:
                logger.warning(f"VP {vp_id} not found - treating as already deleted")
                deleted.append(vp_id)
                continue

            status = vp.get("status", "")
            if status not in _INACTIVE_VP_STATUSES:
                logger.info(f"VP {vp_id} has status {status}, ending before delete")
                try:
                    vp_manager.end_virtual_participant(
                        vp_id=vp_id,
                        end_reason="Deleted by user",
                        ended_by=ended_by,
                        vp=vp,
                    )
                except Exception as end_err:  # noqa: BLE001
                    # Log but continue - we still want to attempt the delete so
                    # stale records can be removed.
                    logger.error(f"Error ending VP {vp_id} before delete: {end_err}")

            # Delete the DynamoDB record
            vp_manager.table.delete_item(Key={"id": vp_id})
            logger.info(f"Deleted VP record for {vp_id}")
            deleted.append(vp_id)

        except Exception as e:  # noqa: BLE001
            logger.error(f"Error deleting VP {vp_id}: {e}")
            errors.append({"id": vp_id, "error": str(e)})

    if errors:
        result_msg = (
            f"Deleted {len(deleted)} Virtual Participant(s). {len(errors)} failed: {errors}"
        )
    elif len(deleted) == 1:
        result_msg = "Successfully deleted 1 Virtual Participant."
    else:
        result_msg = f"Successfully deleted {len(deleted)} Virtual Participants."

    return {"Result": result_msg}


def lambda_handler(event, context):
    """Lambda handler for Virtual Participant management operations"""

    logger.info("Processing VP management request")

    table_name = os.environ.get("TABLE_NAME", "VirtualParticipants")
    vp_manager = VirtualParticipantManager(table_name)

    try:
        operation = event.get("operation")
        arguments = event.get("arguments", {})

        if operation == "endVirtualParticipant":
            input_data = arguments.get("input", {})

            result = vp_manager.end_virtual_participant(
                vp_id=input_data["id"],
                end_reason=input_data["endReason"],
                ended_by=input_data.get("endedBy"),
                identity=event.get("identity") or {},
            )

            logger.info("VP termination completed successfully")

        elif operation == "startVirtualParticipant":
            input_data = arguments.get("input", {})
            result = start_virtual_participant(
                vp_manager, input_data.get("id") or "", identity=event.get("identity") or {}
            )
            logger.info("VP launch started")

        elif operation == "rejoinVirtualParticipant":
            input_data = arguments.get("input", {})
            result = rejoin_virtual_participant(
                vp_manager, input_data["id"], identity=event.get("identity") or {}
            )
            logger.info("VP rejoin started")

        elif operation == "joinAgainVirtualParticipant":
            result = join_again_virtual_participant(
                vp_manager, arguments.get("input", {}), identity=event.get("identity") or {}
            )
            logger.info("VP join again started")

        elif operation == "deleteVirtualParticipants":
            input_data = arguments.get("input", {})
            ids = input_data.get("ids", [])
            if not ids:
                raise ValueError("deleteVirtualParticipants requires at least one id")

            # Determine who performed the deletion (for end_virtual_participant audit)
            identity = event.get("identity") or {}
            claims = identity.get("claims") or {}
            ended_by = (
                claims.get("email") or claims.get("cognito:username") or identity.get("username")
            )

            result = _delete_virtual_participants(
                vp_manager, ids, ended_by=ended_by, identity=identity
            )

            logger.info("VP deletion completed successfully")

        else:
            raise ValueError(f"Unknown operation: {operation}")

        return {"statusCode": 200, "body": result}

    except NotAuthorizedError as e:
        logger.warning(str(e))
        return {"statusCode": 403, "body": {"error": str(e), "errorType": "AuthorizationError"}}

    except VirtualParticipantNotFound as e:
        # Only a caller who may change any VP (an Admin, a backend) gets here;
        # anyone else was refused above the same way for a missing one.
        logger.warning(str(e))
        return {"statusCode": 404, "body": {"error": str(e), "errorType": "NotFound"}}

    except (RejoinRefused, JoinAgainRefused, StartRefused) as e:
        logger.warning(str(e))
        return {"statusCode": 400, "body": {"error": str(e), "errorType": "BadRequest"}}

    except Exception as e:
        logger.error(f"Error processing request: {str(e)}")

        return {"statusCode": 500, "body": {"error": str(e)}}
