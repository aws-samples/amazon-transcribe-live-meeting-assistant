# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Transcript segments, key frames, chat attachments and the checked meeting writes.

Ports of the templates of:

* ``addTranscriptSegment`` (``addTranscriptSegment.request.vtl`` +
  ``dDbPutCondition.response.vtl``): a ``trs#<CallId>`` / ``s#<SegmentId>`` row,
  the legacy channels CALLER and AGENT stored as REMOTE and LOCAL, a partial
  segment written only over a partial one;
* ``addVideoKeyframe`` (``kf#`` / ``f#``) and ``addChatAttachment``
  (``att#`` / ``a#``);
* ``deleteTranscriptSegment`` and ``shareTranscriptSegment``, on a row whose PK
  names a transcript;
* the pipelines ``updateSpeakerIdentities``, ``updateCallSummaryText`` and
  ``updateCallAgenda``: ``authorizeCallWrite`` reads the meeting and records in
  the stash how the caller relates to it, and the write is conditional on that
  relation still holding.
"""

from __future__ import annotations

from typing import Any

from lma_access import is_backend_role, shared_with_entries

from ..appsync import Context, interpolate, util
from . import Pipeline, Step, Unit
from .meeting_writes import shared_with_published_response

EVENT_SOURCING = ("dynamodb", "EventSourcingTable")


# ── shared pieces ───────────────────────────────────────────────────────────


def _raise_error(ctx: Context) -> None:
    if ctx.error:
        util.error(ctx.error.get("message"), ctx.error.get("type"))


def _input(ctx: Context) -> dict:
    value = ctx.args.get("input")
    if not isinstance(value, dict):
        value = {}
        ctx.args["input"] = value
    return value


def _is_admin(identity: Any) -> bool:
    groups = (identity or {}).get("groups")
    return isinstance(groups, list) and "Admin" in groups


def _published_shared_with(result: dict) -> None:
    """The "SharedWith published" block: entries written back as ``"[a, b]"``."""
    entries = shared_with_entries(util.default_if_null(result.get("SharedWith"), ""))
    if entries:
        result["SharedWith"] = "[" + ", ".join(entries) + "]"


def _meeting_key(ctx: Context) -> str:
    return "c#" + interpolate(_input(ctx).get("CallId"), "${ctx.args.input.CallId}")


def _write_condition(ctx: Context) -> dict:
    """The condition block the three checked writes share."""
    identity = ctx.identity or {}
    names = {"#PK": "PK"}
    values: dict = {}
    condition = "attribute_exists(#PK)"
    if not is_backend_role(identity) and not _is_admin(identity):
        names["#Owner"] = "Owner"
        values[":caller"] = util.to_dynamodb(identity.get("username"))
        access = ctx.stash.get("callerAccess")
        if access == "shared-list":
            names["#SharedWith"] = "SharedWith"
            values[":sharedWithList"] = util.to_dynamodb("L")
            values[":sharedWithSet"] = util.to_dynamodb("SS")
            condition += (
                " AND (#Owner = :caller OR ((attribute_type(#SharedWith, :sharedWithList) OR "
                "attribute_type(#SharedWith, :sharedWithSet)) AND contains(#SharedWith, :caller)))"
            )
        elif access == "shared-text":
            names["#SharedWith"] = "SharedWith"
            values[":sharedWithAsRead"] = util.to_dynamodb(ctx.stash.get("sharedWithAsRead"))
            condition += " AND (#Owner = :caller OR #SharedWith = :sharedWithAsRead)"
        else:
            condition += " AND #Owner = :caller"
    return {"expression": condition, "names": names, "values": values}


def _condition_block(condition: dict) -> dict:
    block = {"expression": condition["expression"], "expressionNames": condition["names"]}
    if condition["values"]:
        block["expressionValues"] = condition["values"]
    return block


def _truthy(value: Any) -> bool:
    """Velocity's ``#if``: null and false are false, anything else true."""
    return value is not None and value is not False


# ── addTranscriptSegment, addVideoKeyframe, addChatAttachment ───────────────


def add_transcript_segment_request(ctx: Context) -> dict:
    data = _input(ctx)
    pk = "trs#" + interpolate(data.get("CallId"), "${ctx.args.input.CallId}")
    sk = "s#" + interpolate(data.get("SegmentId"), "${ctx.args.input.SegmentId}")
    if data.get("Channel") == "CALLER":
        data["Channel"] = "REMOTE"
    elif data.get("Channel") == "AGENT":
        data["Channel"] = "LOCAL"
    data["CreatedAt"] = util.default_if_null_or_blank(data.get("CreatedAt"), util.now_iso8601())
    request = {
        "version": "2018-05-29",
        "operation": "PutItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(sk)},
        "attributeValues": util.to_map_values(data),
    }
    if _truthy(data.get("IsPartial")):
        request["condition"] = {
            "expression": "attribute_not_exists(IsPartial) OR IsPartial = :true",
            "expressionValues": {":true": {"BOOL": True}},
        }
    return request


def add_video_keyframe_request(ctx: Context) -> dict:
    data = _input(ctx)
    pk = "kf#" + interpolate(data.get("CallId"), "${ctx.args.input.CallId}")
    sk = "f#" + interpolate(data.get("FrameId"), "${ctx.args.input.FrameId}")
    data["CreatedAt"] = util.default_if_null_or_blank(data.get("CreatedAt"), util.now_iso8601())
    data["UpdatedAt"] = util.now_iso8601()
    return {
        "version": "2018-05-29",
        "operation": "PutItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(sk)},
        "attributeValues": util.to_map_values(data),
    }


def add_video_keyframe_response(ctx: Context) -> Any:
    # No error check of its own: an unwritten frame answers null.
    if ctx.result and isinstance(ctx.result, dict):
        _published_shared_with(ctx.result)
    return ctx.result


def add_chat_attachment_request(ctx: Context) -> dict:
    data = _input(ctx)
    pk = "att#" + interpolate(data.get("CallId"), "${ctx.args.input.CallId}")
    sk = "a#" + interpolate(data.get("AttachmentId"), "${ctx.args.input.AttachmentId}")
    data["CreatedAt"] = util.default_if_null_or_blank(data.get("CreatedAt"), util.now_iso8601())
    data["UpdatedAt"] = util.now_iso8601()
    names: dict = {}
    values: dict = {}
    parts = []
    for key, value in data.items():
        if value is None:
            continue
        parts.append(f"#{key} = :{key}")
        names[f"#{key}"] = key
        values[f":{key}"] = util.to_dynamodb(value)
    expression = ("SET " + ", ".join(parts)) if parts else ""
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(sk)},
        "update": {"expression": expression, "expressionNames": names, "expressionValues": values},
    }


def add_chat_attachment_response(ctx: Context) -> Any:
    _raise_error(ctx)
    return ctx.result


# ── deleteTranscriptSegment, shareTranscriptSegment ─────────────────────────


def _require_transcript_key(ctx: Context) -> dict:
    data = _input(ctx)
    pk = util.default_if_null(data.get("PK"), "")
    if not (isinstance(pk, str) and pk.startswith("trs#")):
        util.error("PK must name a meeting's transcript", "ValidationError")
    return data


def delete_transcript_segment_request(ctx: Context) -> dict:
    data = _require_transcript_key(ctx)
    return {
        "version": "2018-05-29",
        "operation": "DeleteItem",
        "key": {"PK": util.to_dynamodb(data.get("PK")), "SK": util.to_dynamodb(data.get("SK"))},
    }


def delete_transcript_segment_response(ctx: Context) -> Any:
    return ctx.result


def share_transcript_segment_request(ctx: Context) -> dict:
    data = _require_transcript_key(ctx)
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"PK": util.to_dynamodb(data.get("PK")), "SK": util.to_dynamodb(data.get("SK"))},
        "update": {
            "expression": "SET SharedWith = :val",
            "expressionValues": {":val": util.to_dynamodb(data.get("SharedWith"))},
        },
    }


def share_transcript_segment_response(ctx: Context) -> Any:
    return _input(ctx).get("PK")


# ── authorizeCallWrite and the checked writes ───────────────────────────────


def authorize_call_write_request(ctx: Context) -> dict:
    pk = _meeting_key(ctx)
    return {
        "version": "2018-05-29",
        "operation": "GetItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(pk)},
        "consistentRead": True,
    }


def authorize_call_write_response(ctx: Context) -> dict:
    _raise_error(ctx)
    access = "none"
    username = (ctx.identity or {}).get("username")
    result = ctx.result
    if result:
        raw = util.default_if_null(result.get("SharedWith"), "")
        entries = shared_with_entries(raw)
        if not util.is_null_or_blank(username) and result.get("Owner") == username:
            access = "owner"
        elif not util.is_null_or_blank(username) and username in entries:
            if isinstance(raw, str):
                access = "shared-text"
                ctx.stash["sharedWithAsRead"] = raw
            else:
                access = "shared-list"
    ctx.stash["callerAccess"] = access
    return {}


def update_speaker_identities_request(ctx: Context) -> dict:
    pk = _meeting_key(ctx)
    condition = _write_condition(ctx)
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(pk)},
        "update": {
            "expression": "SET #SpeakerIdentities = :SpeakerIdentities",
            "expressionNames": {"#SpeakerIdentities": "SpeakerIdentities"},
            "expressionValues": {
                ":SpeakerIdentities": util.to_dynamodb(_input(ctx).get("SpeakerIdentities"))
            },
        },
        "condition": _condition_block(condition),
    }


def update_call_summary_text_request(ctx: Context) -> dict:
    pk = _meeting_key(ctx)
    data = _input(ctx)
    has_text = data.get("CallSummaryText") is not None
    has_state = data.get("CallSummaryState") is not None
    if not has_text and not has_state:
        util.error(
            "updateCallSummaryText needs CallSummaryText, CallSummaryState or both", "BadRequest"
        )
    condition = _write_condition(ctx)
    names: dict = {}
    values: dict = {}
    expression = "SET"
    if has_text:
        names["#CallSummaryText"] = "CallSummaryText"
        values[":CallSummaryText"] = util.to_dynamodb(data.get("CallSummaryText"))
        expression += " #CallSummaryText = :CallSummaryText"
        if has_state:
            expression += ","
    if has_state:
        names["#CallSummaryState"] = "CallSummaryState"
        values[":CallSummaryState"] = util.to_dynamodb(data.get("CallSummaryState"))
        expression += " #CallSummaryState = :CallSummaryState"
    if data.get("ActionItems") is not None:
        if not has_text:
            util.error("ActionItems are written only with CallSummaryText", "BadRequest")
        names["#ActionItems"] = "ActionItems"
        values[":ActionItems"] = util.to_dynamodb(data.get("ActionItems"))
        expression += ", #ActionItems = :ActionItems"
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(pk)},
        "update": {"expression": expression, "expressionNames": names, "expressionValues": values},
        "condition": _condition_block(condition),
    }


MAX_AGENDA_CHARS = 10000
AGENDA_SOURCES = ("scheduled", "mcp", "ui", "derived")


def update_call_agenda_request(ctx: Context) -> dict:
    pk = _meeting_key(ctx)
    data = _input(ctx)
    agenda = data.get("Agenda")
    if isinstance(agenda, str) and len(agenda) > MAX_AGENDA_CHARS:
        util.error(f"The agenda is longer than {MAX_AGENDA_CHARS} characters", "BadRequest")
    identity = ctx.identity or {}
    if not is_backend_role(identity):
        source = "ui"
        updated_by = identity.get("username")
    else:
        source = data.get("AgendaSource")
        if util.is_null_or_blank(source) or source not in AGENDA_SOURCES:
            util.error("AgendaSource must be one of scheduled, mcp, ui or derived", "BadRequest")
        updated_by = data.get("AgendaUpdatedBy")
        if util.is_null_or_blank(updated_by):
            updated_by = "LMA"
    condition = _write_condition(ctx)
    if data.get("OnlyIfUnset") is True:
        condition["names"]["#ExistingAgenda"] = "Agenda"
        condition["values"][":noAgenda"] = util.to_dynamodb("")
        condition["expression"] += (
            " AND (attribute_not_exists(#ExistingAgenda) OR #ExistingAgenda = :noAgenda)"
        )
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(pk)},
        "update": {
            "expression": (
                "SET #Agenda = :Agenda, #AgendaSource = :AgendaSource, "
                "#AgendaUpdatedBy = :AgendaUpdatedBy, #AgendaUpdatedAt = :AgendaUpdatedAt"
            ),
            "expressionNames": {
                "#Agenda": "Agenda",
                "#AgendaSource": "AgendaSource",
                "#AgendaUpdatedBy": "AgendaUpdatedBy",
                "#AgendaUpdatedAt": "AgendaUpdatedAt",
            },
            "expressionValues": {
                ":Agenda": util.to_dynamodb(agenda),
                ":AgendaSource": util.to_dynamodb(source),
                ":AgendaUpdatedBy": util.to_dynamodb(updated_by),
                ":AgendaUpdatedAt": util.to_dynamodb(util.now_iso8601()),
            },
        },
        "condition": _condition_block(condition),
    }


def _pipeline_before(ctx: Context) -> dict:
    return {}


def _pipeline_after(ctx: Context) -> Any:
    return ctx.result


AUTHORIZE_CALL_WRITE = Step(
    "AuthorizeCallWriteAppSyncFunction",
    EVENT_SOURCING,
    authorize_call_write_request,
    authorize_call_write_response,
    "authorizeCallWrite.request.vtl",
    "authorizeCallWrite.response.vtl",
)


def _checked_write(resolver: str, function: str, template: str, request) -> Pipeline:
    """authorizeCallWrite, then the write; dDbPutCondition answers it.

    The write's response is ``dDbPutCondition.response.vtl``, ported once in
    ``meeting_writes``.
    """
    return Pipeline(
        steps=(
            AUTHORIZE_CALL_WRITE,
            Step(
                function,
                EVENT_SOURCING,
                request,
                shared_with_published_response,
                template,
                "dDbPutCondition.response.vtl",
            ),
        ),
        before=_pipeline_before,
        after=_pipeline_after,
        before_key=f"{resolver}.RequestMappingTemplate",
        after_key=f"{resolver}.ResponseMappingTemplate",
    )


RESOLVERS = {
    "addTranscriptSegment": Unit(
        Step(
            "addTranscriptSegment",
            EVENT_SOURCING,
            add_transcript_segment_request,
            shared_with_published_response,
            "addTranscriptSegment.request.vtl",
            "dDbPutCondition.response.vtl",
        )
    ),
    "addVideoKeyframe": Unit(
        Step(
            "addVideoKeyframe",
            EVENT_SOURCING,
            add_video_keyframe_request,
            add_video_keyframe_response,
            "addVideoKeyframe.request.vtl",
            "addVideoKeyframe.response.vtl",
        )
    ),
    "addChatAttachment": Unit(
        Step(
            "addChatAttachment",
            EVENT_SOURCING,
            add_chat_attachment_request,
            add_chat_attachment_response,
            "addChatAttachment.request.vtl",
            "addChatAttachment.response.vtl",
        )
    ),
    "deleteTranscriptSegment": Unit(
        Step(
            "deleteTranscriptSegment",
            EVENT_SOURCING,
            delete_transcript_segment_request,
            delete_transcript_segment_response,
            "deleteTranscriptSegment.request.vtl",
            "DeleteTranscriptSegmentAppSyncResolver.ResponseMappingTemplate",
        )
    ),
    "shareTranscriptSegment": Unit(
        Step(
            "shareTranscriptSegment",
            EVENT_SOURCING,
            share_transcript_segment_request,
            share_transcript_segment_response,
            "shareTranscriptSegment.request.vtl",
            "ShareTranscriptSegmentAppSyncResolver.ResponseMappingTemplate",
        )
    ),
    "updateSpeakerIdentities": _checked_write(
        "UpdateSpeakerIdentitiesAppSyncResolver",
        "UpdateSpeakerIdentitiesAppSyncFunction",
        "updateSpeakerIdentities.request.vtl",
        update_speaker_identities_request,
    ),
    "updateCallSummaryText": _checked_write(
        "UpdateCallSummaryTextAppSyncResolver",
        "UpdateCallSummaryTextAppSyncFunction",
        "updateCallSummaryText.request.vtl",
        update_call_summary_text_request,
    ),
    "updateCallAgenda": _checked_write(
        "UpdateCallAgendaAppSyncResolver",
        "UpdateCallAgendaAppSyncFunction",
        "updateCallAgenda.request.vtl",
        update_call_agenda_request,
    ),
}
