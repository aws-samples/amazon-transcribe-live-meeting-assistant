# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The payload each resolver Lambda receives, and how its result is shaped.

AppSync invoked a resolver Lambda with whatever its request template built,
and passed the result through its response template. The Lambdas are unchanged
behind the REST API, so the dispatcher builds the same payloads and applies
the same response shapes. ``specs/api_routes.json`` names both for each field
(``payload`` and ``response``), as the templates were classified when AppSync
was removed; ``lma-ai-stack/test/test_api_ops_match_appsync.py`` holds both to
what AppSync's evaluate API rendered for each template (recorded fixtures).

Payload profiles:

* ``std`` -- ``{arguments, identity, info: {fieldName}}``;
* ``args_identity`` -- ``{arguments, identity}``;
* ``std_user_agent`` -- ``std`` plus ``request.userAgent``;
* ``field_args_identity`` -- ``{field, arguments, identity}``;
* ``vp_operation`` -- ``{operation: fieldName, arguments: {input}, identity,
  source, request}``;
* ``context`` and ``direct`` -- the whole resolver context.

Response shapes:

* ``error_passthrough`` -- an invocation error is the field's error, with the
  Lambda's message and type; otherwise the result;
* ``result_error_type`` -- also an error when the result names ``errorType``;
* ``shared_with_published`` -- ``dDbPutCondition.response.vtl``: a failed write
  condition is "item put condition failure", and ``SharedWith`` is published as
  ``"[a, b]"``;
* ``share_meetings`` -- ``shareMeetings.js``: a result naming ``ErrorType`` is
  an error with ``Result`` as its message; ``SharedWith`` published;
* ``vp_status_body`` -- ``endVirtualParticipant.js``: the result is
  ``{statusCode, body}``; a status other than 200 is an error; the body is the
  value, without the meeting password and with ``SharedWith`` published;
* ``vp_status_body_plain`` -- ``deleteVirtualParticipants.js``: the same
  unwrapping, the body as it is.
"""

from __future__ import annotations

from typing import Any, Callable

from lma_access import published_shared_with

from .appsync import AppSyncError


def _info(field: str, parent_type: str) -> dict:
    return {
        "fieldName": field,
        "parentTypeName": parent_type,
        "selectionSetGraphQL": "",
        "selectionSetList": [],
        "variables": {},
    }


def build(
    profile: str,
    *,
    field: str,
    parent_type: str,
    arguments: dict,
    identity: dict | None,
    headers: dict | None = None,
    source: Any = None,
) -> dict:
    """The payload ``profile`` builds for one call of ``field``."""
    headers = dict(headers or {})
    request = {"headers": headers, "domainName": None}
    if profile == "std":
        return {"arguments": arguments, "identity": identity, "info": {"fieldName": field}}
    if profile == "args_identity":
        return {"arguments": arguments, "identity": identity}
    if profile == "std_user_agent":
        return {
            "arguments": arguments,
            "identity": identity,
            "info": {"fieldName": field},
            "request": {"userAgent": headers.get("user-agent")},
        }
    if profile == "field_args_identity":
        return {"field": field, "arguments": arguments, "identity": identity}
    if profile == "vp_operation":
        return {
            "operation": field,
            "arguments": {"input": arguments.get("input")},
            "identity": identity,
            "source": source,
            "request": request,
        }
    if profile in ("context", "direct"):
        return {
            "arguments": arguments,
            "identity": identity,
            "source": source,
            "result": None,
            "request": request,
            "info": _info(field, parent_type),
            "error": None,
            "prev": None,
            "stash": {},
            "outErrors": [],
        }
    raise ValueError(f"unknown payload profile {profile!r}")


# ── response shapes ─────────────────────────────────────────────────────────


def _raise_error(error: dict | None, result: Any = None) -> None:
    if error:
        raise AppSyncError(str(error.get("message")), error.get("type"), result)


def error_passthrough(result: Any, error: dict | None) -> Any:
    _raise_error(error, result)
    return result


def result_error_type(result: Any, error: dict | None) -> Any:
    _raise_error(error)
    if isinstance(result, dict) and result.get("errorType"):
        raise AppSyncError(str(result.get("message")), result["errorType"])
    return result


def shared_with_published(result: Any, error: dict | None) -> Any:
    """``dDbPutCondition.response.vtl``, the port in ``ops.meeting_writes``."""
    from .appsync import Context  # noqa: PLC0415
    from .ops.meeting_writes import shared_with_published_response  # noqa: PLC0415

    return shared_with_published_response(Context(result=result, error=error))


def share_meetings(result: Any, error: dict | None) -> Any:
    _raise_error(error, result)
    if isinstance(result, dict) and result.get("ErrorType"):
        raise AppSyncError(str(result.get("Result")), result["ErrorType"])
    if isinstance(result, dict) and result.get("SharedWith") is not None:
        result = {**result, "SharedWith": published_shared_with(result["SharedWith"])}
    return result


def _status_body(result: Any, error: dict | None, default_message: str) -> Any:
    _raise_error(error)
    result = result if isinstance(result, dict) else {}
    body = result.get("body")
    if result.get("statusCode") != 200:
        body_map = body if isinstance(body, dict) else {}
        code = result.get("statusCode")
        raise AppSyncError(
            str(body_map.get("error") or default_message),
            body_map.get("errorType") or "InternalError",
            # The backend's own 4xx is the answer's status (each one also names an
            # errorType today); anything else is 500.
            status=code if isinstance(code, int) and 400 <= code < 500 else None,
        )
    return body


def vp_status_body(result: Any, error: dict | None) -> Any:
    body = _status_body(result, error, "The Virtual Participant request failed")
    if isinstance(body, dict):
        body = {**body, "meetingPassword": None}
        if body.get("SharedWith") is not None:
            body["SharedWith"] = published_shared_with(body["SharedWith"])
    return body


def vp_status_body_plain(result: Any, error: dict | None) -> Any:
    return _status_body(result, error, "Failed to delete Virtual Participants")


SHAPES: dict[str, Callable[[Any, dict | None], Any]] = {
    "error_passthrough": error_passthrough,
    "result_error_type": result_error_type,
    "shared_with_published": shared_with_published,
    "share_meetings": share_meetings,
    "vp_status_body": vp_status_body,
    "vp_status_body_plain": vp_status_body_plain,
}


def shape(name: str, result: Any, error: dict | None = None) -> Any:
    """``result`` (or ``error``, the ``$ctx.error`` of the invocation) as the
    field's value; raises ``AppSyncError``."""
    return SHAPES[name](result, error)
