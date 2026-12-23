# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""getCall, getTranscriptSegments and getTranscriptSegmentsWithSentiment.

Ports of ``getCall.{request,response}.vtl``,
``getTranscriptSegments.{request,response}.vtl`` and
``getTranscriptSegmentsWithSentiment.{request,response}.vtl``: a meeting row
(``c#<CallId>``) or its transcript segments (``trs#<CallId>``), answered to a
backend role, an Admin, the owner and the SharedWith entries.
"""

from __future__ import annotations

from typing import Any

from lma_access import is_backend_role, shared_with_entries

from ..appsync import Context, interpolate, util
from . import Step, Unit

EVENT_SOURCING = ("dynamodb", "EventSourcingTable")


def _groups(identity: Any) -> list:
    groups = (identity or {}).get("groups")
    return groups if isinstance(groups, list) else []


def _is_cognito_user(identity: Any) -> bool:
    """The templates' $isCognitoUser: anything but an assumed role's credentials."""
    return not is_backend_role(identity)


def get_call_request(ctx: Context) -> dict:
    pk = "c#" + interpolate(ctx.args.get("CallId"), "${ctx.args.CallId}")
    return {
        "version": "2018-05-29",
        "operation": "GetItem",
        "key": {"PK": util.to_dynamodb(pk), "SK": util.to_dynamodb(pk)},
    }


def get_call_response(ctx: Context) -> Any:
    if ctx.error:
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    result = ctx.result
    identity = ctx.identity or {}
    username = identity.get("username")
    owner = (result or {}).get("Owner") if isinstance(result, dict) else None
    entries = shared_with_entries(
        (result or {}).get("SharedWith") if isinstance(result, dict) else None
    )
    if (
        _is_cognito_user(identity)
        and "Admin" not in _groups(identity)
        and owner != username
        and username not in entries
    ):
        name = interpolate(username, "$context.identity.username")
        util.error(f"User {name} is not authorized", "AuthorizationError")
    return result


RETIRED_CHANNELS = ("CATEGORY_MATCH", "AGENT_VOICETONE", "CALLER_VOICETONE")


def _segments_request(ctx: Context, is_partial: Any) -> dict:
    pk = "trs#" + interpolate(ctx.args.get("callId"), "${ctx.args.callId}")
    next_token = ctx.args.get("nextToken")
    return {
        "version": "2018-05-29",
        "operation": "Query",
        "nextToken": None if next_token in (None, "") else next_token,
        "query": {
            "expression": "#PK = :PK",
            "expressionNames": {"#PK": "PK"},
            "expressionValues": {":PK": util.to_dynamodb(pk)},
        },
        "filter": {
            "expression": (
                "#IsPartial = :isPartial AND (attribute_not_exists(#Channel) OR NOT "
                "(#Channel IN (:retiredChannel0, :retiredChannel1, :retiredChannel2)))"
            ),
            "expressionNames": {"#IsPartial": "IsPartial", "#Channel": "Channel"},
            "expressionValues": {
                ":isPartial": util.to_dynamodb(is_partial),
                **{
                    f":retiredChannel{i}": util.to_dynamodb(channel)
                    for i, channel in enumerate(RETIRED_CHANNELS)
                },
            },
        },
    }


def get_transcript_segments_request(ctx: Context) -> dict:
    return _segments_request(ctx, util.default_if_null(ctx.args.get("isPartial"), False))


def get_transcript_segments_with_sentiment_request(ctx: Context) -> dict:
    return _segments_request(ctx, False)


def _segments_response(ctx: Context, key: str) -> dict:
    if ctx.error:
        util.error(ctx.error.get("message"), ctx.error.get("type"))
    identity = ctx.identity or {}
    result = ctx.result or {}
    items = result.get("items") or []
    if "Admin" not in _groups(identity) and _is_cognito_user(identity):
        username = identity.get("username")
        mine = [
            item
            for item in items
            if item.get("Owner") == username
            or username in shared_with_entries(item.get("SharedWith"))
        ]
        return {key: mine, "nextToken": result.get("nextToken")}
    return {key: result.get("items"), "nextToken": result.get("nextToken")}


def get_transcript_segments_response(ctx: Context) -> dict:
    return _segments_response(ctx, "TranscriptSegments")


def get_transcript_segments_with_sentiment_response(ctx: Context) -> dict:
    return _segments_response(ctx, "TranscriptSegmentsWithSentiment")


RESOLVERS = {
    "getCall": Unit(
        Step(
            "getCall",
            EVENT_SOURCING,
            get_call_request,
            get_call_response,
            "getCall.request.vtl",
            "getCall.response.vtl",
        )
    ),
    "getTranscriptSegments": Unit(
        Step(
            "getTranscriptSegments",
            EVENT_SOURCING,
            get_transcript_segments_request,
            get_transcript_segments_response,
            "getTranscriptSegments.request.vtl",
            "getTranscriptSegments.response.vtl",
        )
    ),
    "getTranscriptSegmentsWithSentiment": Unit(
        Step(
            "getTranscriptSegmentsWithSentiment",
            EVENT_SOURCING,
            get_transcript_segments_with_sentiment_request,
            get_transcript_segments_with_sentiment_response,
            "getTranscriptSegmentsWithSentiment.request.vtl",
            "getTranscriptSegmentsWithSentiment.response.vtl",
        )
    ),
}
