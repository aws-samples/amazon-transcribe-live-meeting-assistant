# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The meeting row writes of the EventSourcing table.

Ports, template by template, of:

* createCall: the inline request of ``CreateCallAppSyncResolver`` (the meeting
  row, its row in the meetings list and its storage-name row, in one
  transaction) and ``createCall.response.vtl``;
* updateCallStatus, updateRecordingUrl, updateVideoRecordingUrl,
  updateCaptureContext, updateTranscriptionPause, updateAgent,
  addCallSummaryText and updateCallAggregation: ``updateCall.request.vtl``;
* startCallSession and addCallDetectedLanguage: their request templates;
* the response all of these share, ``dDbPutCondition.response.vtl``
  (``shared_with_published_response``, also used by other families);
* shareCall and deleteCall: their inline requests and response templates;
* unshareCall, a NONE data source: ``unshareCall.{request,response}.vtl``.
"""

from __future__ import annotations

import copy
import re
from typing import Any

from lma_access import published_shared_with

from ..appsync import Context, interpolate, util
from . import Step, Unit

EVENT_SOURCING = ("dynamodb", "EventSourcingTable")
NONE = ("none", None)
PUT_CONDITION = "dDbPutCondition.response.vtl"


def _input(ctx: Context) -> dict:
    value = ctx.args.get("input")
    return value if isinstance(value, dict) else {}


def _call_pk(ctx: Context) -> str:
    return "c#" + interpolate(_input(ctx).get("CallId"), "${ctx.args.input.CallId}")


def _key(pk: str, sk: str | None = None) -> dict:
    return {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(pk if sk is None else sk)}


def _is_null_or_blank(value: Any) -> bool:
    """``$util.isNullOrBlank``: null, or a string of whitespace only (any other
    value, an empty map or list included, is not blank)."""
    return value is None or (isinstance(value, str) and value.strip() == "")


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _raise_on_error(ctx: Context) -> None:
    if ctx.error:
        util.error(ctx.error.get("message"), ctx.error.get("type"))


# ── the shared response ─────────────────────────────────────────────────────


def shared_with_published_response(ctx: Context) -> Any:
    """``dDbPutCondition.response.vtl``: a failed condition is reported as "item
    put condition failure" (with no type), any other error as it is; the item's
    SharedWith is published in the ``"[a, b]"`` form."""
    if ctx.error:
        if ctx.error.get("type") == "DynamoDB:ConditionalCheckFailedException":
            util.error("item put condition failure")
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    result = ctx.result
    if result:
        raw = util.default_if_null(result.get("SharedWith"), "") if isinstance(result, dict) else ""
        published = published_shared_with(raw)
        if published is not raw and isinstance(result, dict):
            result["SharedWith"] = published
    return result


# ── createCall ──────────────────────────────────────────────────────────────


def _storage_name(call_id: str) -> str:
    """The template's three replaceAll calls (one underscore per character, a
    character outside the Basic Multilingual Plane included, as AppSync gives)."""
    name = re.sub(r"[^a-zA-Z0-9_.]", "_", call_id)
    return re.sub(r"_+$", "", re.sub(r"^_+", "", name))


#: What AppSync answers when CreatedAt is null: the template's Integer.parseInt
#: of the hour fails.
_NO_CREATED_AT = (
    "org.apache.velocity.exception.MethodInvocationException: Invocation of method "
    "'parseInt' in  class java.lang.Integer threw exception "
    "java.lang.NumberFormatException: Cannot parse null string at velocity[line 8, column 24]"
)


def create_call_request(ctx: Context) -> dict:
    table = ctx.env.get("EventSourcingTable", "EventSourcingTable")
    given = _input(ctx)
    shards_in_day = 6
    shard_divider = 24 // shards_in_day
    now = given.get("CreatedAt")
    if now is None:
        util.error(_NO_CREATED_AT)
    if not isinstance(now, str) or len(now) < 13 or not now[11:13].isdigit():
        util.error(f"CreatedAt {now!r} is not an ISO 8601 date and time")
    date = now[0:10]
    hour = int(now[11:13])
    shard_pad = f"{hour // shard_divider:02d}"
    call_id_text = interpolate(given.get("CallId"), "${ctx.args.input.CallId}")
    pk = f"c#{call_id_text}"
    list_pk = f"cls#{date}#s#{shard_pad}"
    list_sk = f"ts#{now}#id#{call_id_text}"
    storage_name = _storage_name(given["CallId"]) if isinstance(given.get("CallId"), str) else ""
    storage_name_pk = f"sn#{storage_name}"
    given["UpdatedAt"] = now
    given["Status"] = "STARTED"

    list_values = {
        "CallId": util.to_dynamodb(given.get("CallId")),
        "CreatedAt": util.to_dynamodb(given.get("CreatedAt")),
        "UpdatedAt": util.to_dynamodb(given.get("UpdatedAt")),
        "ExpiresAfter": util.to_dynamodb(given.get("ExpiresAfter")),
        "Owner": util.to_dynamodb(given.get("Owner")),
    }
    if not _is_null_or_blank(given.get("SharedWith")):
        list_values["SharedWith"] = util.to_dynamodb(given.get("SharedWith"))
    list_values["ItemType"] = util.to_dynamodb("call")

    if given.get("ExpiresAfter") is None:
        update = {
            "expression": "SET #CallId = if_not_exists(#CallId, :callId)",
            "expressionNames": {"#CallId": "CallId"},
            "expressionValues": {":callId": util.to_dynamodb(given.get("CallId"))},
        }
    else:
        update = {
            "expression": (
                "SET #CallId = if_not_exists(#CallId, :callId), "
                "#ExpiresAfter = if_not_exists(#ExpiresAfter, :expiresAfter)"
            ),
            "expressionNames": {"#CallId": "CallId", "#ExpiresAfter": "ExpiresAfter"},
            "expressionValues": {
                ":callId": util.to_dynamodb(given.get("CallId")),
                ":expiresAfter": util.to_dynamodb(given.get("ExpiresAfter")),
            },
        }
    return {
        "version": "2018-05-29",
        "operation": "TransactWriteItems",
        "transactItems": [
            {
                "table": table,
                "operation": "PutItem",
                "key": _key(pk),
                "attributeValues": util.to_map_values(given),
                "condition": {
                    "expression": "attribute_not_exists(#PK)",
                    "expressionNames": {"#PK": "PK"},
                },
            },
            {
                "table": table,
                "operation": "PutItem",
                "key": _key(list_pk, list_sk),
                "attributeValues": list_values,
            },
            {
                "table": table,
                "operation": "UpdateItem",
                "key": _key(storage_name_pk),
                "update": update,
            },
        ],
    }


def _cancellation_reasons(ctx: Context) -> list:
    """The transaction's cancellation reasons, read where AppSync puts them
    (``$ctx.result.cancellationReasons``, each with a ``type``), or where
    lma_api.dynamodb leaves them (``ctx.error.data``, each with a ``Code``)."""
    result = ctx.result if isinstance(ctx.result, dict) else {}
    reasons = result.get("cancellationReasons")
    if reasons is None:
        data = (ctx.error or {}).get("data") or {}
        reasons = data.get("cancellationReasons")
    return reasons if isinstance(reasons, list) else []


def create_call_response(ctx: Context) -> dict:
    if (ctx.error or {}).get("type") == "DynamoDB:TransactionCanceledException":
        reasons = _cancellation_reasons(ctx)
        first = reasons[0] if reasons and isinstance(reasons[0], dict) else {}
        if (first.get("type") or first.get("Code")) == "ConditionalCheckFailed":
            util.error("Item already exists")
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    keys = (ctx.result or {}).get("keys") if isinstance(ctx.result, dict) else None
    first_key = keys[0] if isinstance(keys, list) and keys else {}
    pk = (first_key or {}).get("PK")
    return {
        "CallId": pk[2:] if isinstance(pk, str) else None,
        "Owner": _input(ctx).get("Owner"),
    }


# ── the updateCall family ───────────────────────────────────────────────────

LINK_FIELDS = ("RecordingUrl", "VideoRecordingUrl")


def update_call_request(ctx: Context) -> dict:
    given = _input(ctx)
    pk = _call_pk(ctx)
    updated_at = util.default_if_null(given.get("UpdatedAt"), util.now_iso8601())
    given["UpdatedAt"] = updated_at
    link_sessions: dict = {}
    links: dict = {}
    for field in LINK_FIELDS:
        if not _is_null_or_blank(given.get(field)):
            links[field] = given.get(field)
            if _is_number(given.get(f"{field}Session")):
                link_sessions[field] = given.get(f"{field}Session")
        given.pop(f"{field}Session", None)
    if given.get("AdditionalRecording") is True:
        given.pop("RecordingUrl", None)
    given.pop("AdditionalRecording", None)

    names: dict = {}
    values: dict = {}
    assignments: dict = {}
    # The template's "avoid overwriting CreatedAt" test compares a map entry with
    # a string, which is never equal, so every non-blank value is set.
    for key, value in given.items():
        if not _is_null_or_blank(value):
            assignments[f"#{key}"] = f":{key}"
            names[f"#{key}"] = key
            values[f":{key}"] = util.to_dynamodb(value)
    expression = ""
    if assignments:
        expression = "SET" + ",".join(f" {name} = {value}" for name, value in assignments.items())
    for field in LINK_FIELDS:
        if field in links and assignments:
            list_name = f"{field}s"
            sessions_name = f"{field}Sessions"
            expression += (
                f", #{list_name} = list_append(if_not_exists(#{list_name}, :emptyList), :{list_name})"
                f", #{sessions_name} = list_append(if_not_exists(#{sessions_name}, :emptyList),"
                f" :{sessions_name})"
            )
            names[f"#{list_name}"] = list_name
            names[f"#{sessions_name}"] = sessions_name
            values[f":{list_name}"] = util.to_dynamodb([links[field]])
            if field in link_sessions:
                values[f":{sessions_name}"] = util.to_dynamodb([link_sessions[field]])
            else:
                values[f":{sessions_name}"] = {"L": [{"NULL": True}]}
            values[":emptyList"] = util.to_dynamodb([])
    update: dict = {"expression": expression}
    if names:
        update["expressionNames"] = names
    if values:
        update["expressionValues"] = values
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": _key(pk),
        "update": update,
        "condition": {
            "expression": "attribute_exists(#PK) AND #UpdatedAt < :UpdatedAt",
            "expressionNames": {"#PK": "PK", "#UpdatedAt": "UpdatedAt"},
            "expressionValues": {":UpdatedAt": util.to_dynamodb(updated_at)},
        },
    }


def start_call_session_request(ctx: Context) -> dict:
    given = _input(ctx)
    pk = _call_pk(ctx)
    now = util.now_iso8601()
    expression = (
        "SET #Status = :Status, #SessionStartedNumber = :SessionNumber, "
        "#SessionStartedAt = :now, #UpdatedAt = :now"
    )
    names = {
        "#Status": "Status",
        "#SessionStartedNumber": "SessionStartedNumber",
        "#SessionStartedAt": "SessionStartedAt",
        "#UpdatedAt": "UpdatedAt",
        "#CallSummaryState": "CallSummaryState",
    }
    values = {
        ":Status": util.to_dynamodb("STARTED"),
        ":SessionNumber": util.to_dynamodb(given.get("SessionNumber")),
        ":now": util.to_dynamodb(now),
    }
    if _is_number(given.get("SessionOffsetSeconds")):
        expression += ", #Sessions = list_append(if_not_exists(#Sessions, :emptyList), :session)"
        names["#Sessions"] = "Sessions"
        values[":emptyList"] = util.to_dynamodb([])
        values[":session"] = util.to_dynamodb(
            [
                {
                    "SessionNumber": given.get("SessionNumber"),
                    "OffsetSeconds": given.get("SessionOffsetSeconds"),
                    "StartedAt": now,
                }
            ]
        )
    expression += " REMOVE #CallSummaryState"
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": _key(pk),
        "update": {"expression": expression, "expressionNames": names, "expressionValues": values},
        "condition": {
            "expression": (
                "attribute_exists(#cPK) AND #cAllowed = :cSession AND (attribute_not_exists("
                "#cStarted) OR #cStarted < :cSession) AND attribute_not_exists(#cDeleted)"
            ),
            "expressionNames": {
                "#cPK": "PK",
                "#cAllowed": "SessionNumber",
                "#cStarted": "SessionStartedNumber",
                "#cDeleted": "TranscriptDeletedAt",
            },
            "expressionValues": {":cSession": util.to_dynamodb(given.get("SessionNumber"))},
        },
    }


def add_call_detected_language_request(ctx: Context) -> dict:
    language = _input(ctx).get("LanguageCode")
    return {
        "version": "2018-05-29",
        "operation": "UpdateItem",
        "key": _key(_call_pk(ctx)),
        "update": {
            "expression": (
                "SET #DetectedLanguages = list_append(if_not_exists(#DetectedLanguages, :empty),"
                " :languages)"
            ),
            "expressionNames": {"#DetectedLanguages": "DetectedLanguages"},
            "expressionValues": {
                ":empty": util.to_dynamodb([]),
                ":languages": util.to_dynamodb([language]),
            },
        },
        "condition": {
            "expression": (
                "attribute_exists(#PK) AND (attribute_not_exists(#DetectedLanguages) OR NOT "
                "contains(#DetectedLanguages, :language))"
            ),
            "expressionNames": {"#PK": "PK", "#DetectedLanguages": "DetectedLanguages"},
            "expressionValues": {":language": util.to_dynamodb(language)},
        },
    }


# ── shareCall and deleteCall ────────────────────────────────────────────────


def _list_row_keys(ctx: Context) -> tuple:
    """ListPK/ListSK, refused unless they name the meeting's row in the list."""
    given = _input(ctx)
    list_pk = util.default_if_null(given.get("ListPK"), "")
    list_sk = util.default_if_null(given.get("ListSK"), "")
    suffix = "#id#" + interpolate(given.get("CallId"), "${ctx.args.input.CallId}")
    if (
        not str(list_pk).startswith("cls#")
        or not str(list_sk).startswith("ts#")
        or not str(list_sk).endswith(suffix)
    ):
        util.error(
            "ListPK and ListSK must name the meeting's row in the meetings list", "ValidationError"
        )
    return list_pk, list_sk


def _list_row_condition(ctx: Context) -> dict:
    return {
        "expression": "attribute_not_exists(#PK) OR #CallId = :callId",
        "expressionNames": {"#PK": "PK", "#CallId": "CallId"},
        "expressionValues": {":callId": util.to_dynamodb(_input(ctx).get("CallId"))},
    }


def share_call_request(ctx: Context) -> dict:
    table = ctx.env.get("EventSourcingTable", "EventSourcingTable")
    given = _input(ctx)
    pk = _call_pk(ctx)
    recipients = util.default_if_null(given.get("SharedWith"), [])
    for recipient in recipients if isinstance(recipients, list) else []:
        if isinstance(recipient, str) and any(sep in recipient for sep in "[],"):
            util.error("A SharedWith entry cannot contain '[', ']' or ','", "BadRequest")
    list_pk, list_sk = _list_row_keys(ctx)
    update = {
        "expression": "SET SharedWith = :val",
        "expressionValues": {":val": util.to_dynamodb(given.get("SharedWith"))},
    }
    return {
        "version": "2018-05-29",
        "operation": "TransactWriteItems",
        "transactItems": [
            {"table": table, "operation": "UpdateItem", "key": _key(pk), "update": update},
            {
                "table": table,
                "operation": "UpdateItem",
                "key": _key(list_pk, list_sk),
                "update": copy.deepcopy(update),
                "condition": _list_row_condition(ctx),
            },
        ],
    }


def share_call_response(ctx: Context) -> dict:
    _raise_on_error(ctx)
    given = _input(ctx)
    return {
        "CallId": given.get("CallId"),
        "Owner": given.get("Owner"),
        "SharedWith": given.get("SharedWith"),
    }


def delete_call_request(ctx: Context) -> dict:
    table = ctx.env.get("EventSourcingTable", "EventSourcingTable")
    pk = _call_pk(ctx)
    list_pk, list_sk = _list_row_keys(ctx)
    return {
        "version": "2018-05-29",
        "operation": "TransactWriteItems",
        "transactItems": [
            {"table": table, "operation": "DeleteItem", "key": _key(pk)},
            {
                "table": table,
                "operation": "DeleteItem",
                "key": _key(list_pk, list_sk),
                "condition": _list_row_condition(ctx),
            },
        ],
    }


def delete_call_response(ctx: Context) -> dict:
    """The deleted meeting as onDeleteCall publishes it, SharedWith in "[a, b]" form."""
    _raise_on_error(ctx)
    given = _input(ctx)
    output = {
        "CallId": given.get("CallId"),
        "Owner": given.get("Owner"),
        "SharedWith": given.get("SharedWith"),
    }
    raw = util.default_if_null(given.get("SharedWith"), "")
    published = published_shared_with(raw)
    if published is not raw:
        output["SharedWith"] = published
    return output


# ── unshareCall (NONE) ──────────────────────────────────────────────────────


def unshare_call_request(ctx: Context) -> dict:
    """The whole resolver context as the NONE data source's payload, as
    ``$util.toJson($context)`` renders it."""
    request = dict(ctx.request or {})
    request.setdefault("headers", {})
    request.setdefault("domainName", None)
    return {
        "version": "2018-05-29",
        "payload": {
            "arguments": ctx.arguments,
            "identity": ctx.identity,
            "source": ctx.source,
            "result": ctx.result,
            "request": request,
            "info": ctx.info,
            "error": ctx.error,
            "prev": ctx.prev or None,
            "stash": ctx.stash,
            "outErrors": [],
        },
    }


def unshare_call_response(ctx: Context) -> dict:
    _raise_on_error(ctx)
    given = _input(ctx)
    return {"CallId": given.get("CallId"), "SharedWith": given.get("SharedWith")}


# ── resolvers ───────────────────────────────────────────────────────────────


def _update(field: str, request, request_key: str) -> Unit:
    return Unit(
        Step(
            field,
            EVENT_SOURCING,
            request,
            shared_with_published_response,
            request_key,
            PUT_CONDITION,
        )
    )


RESOLVERS = {
    "createCall": Unit(
        Step(
            "createCall",
            EVENT_SOURCING,
            create_call_request,
            create_call_response,
            "CreateCallAppSyncResolver.RequestMappingTemplate",
            "createCall.response.vtl",
        )
    ),
    **{
        field: _update(field, update_call_request, "updateCall.request.vtl")
        for field in (
            "updateCallStatus",
            "updateRecordingUrl",
            "updateVideoRecordingUrl",
            "updateCaptureContext",
            "updateTranscriptionPause",
            "updateAgent",
            "addCallSummaryText",
            "updateCallAggregation",
        )
    },
    "startCallSession": _update(
        "startCallSession", start_call_session_request, "startCallSession.request.vtl"
    ),
    "addCallDetectedLanguage": _update(
        "addCallDetectedLanguage",
        add_call_detected_language_request,
        "addCallDetectedLanguage.request.vtl",
    ),
    "shareCall": Unit(
        Step(
            "shareCall",
            EVENT_SOURCING,
            share_call_request,
            share_call_response,
            "ShareCallAppSyncResolver.RequestMappingTemplate",
            "shareCall.response.vtl",
        )
    ),
    "deleteCall": Unit(
        Step(
            "deleteCall",
            EVENT_SOURCING,
            delete_call_request,
            delete_call_response,
            "DeleteCallAppSyncResolver.RequestMappingTemplate",
            "deleteCall.response.vtl",
        )
    ),
    "unshareCall": Unit(
        Step(
            "unshareCall",
            NONE,
            unshare_call_request,
            unshare_call_response,
            "unshareCall.request.vtl",
            "unshareCall.response.vtl",
        )
    ),
}
