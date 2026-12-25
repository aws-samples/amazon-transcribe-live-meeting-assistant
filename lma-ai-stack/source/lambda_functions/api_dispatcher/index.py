#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The LMA REST API's dispatcher: ``POST /op/{field}`` and ``POST /iam/op/{field}``.

``handler`` serves the REST API. ``backend_handler`` serves the backend
functions (``<Caller>BackendApiFunction`` in lma-ai-api.yaml), which a backend
inside the VPC invokes directly instead of calling the REST API; who the caller
is and which fields it may call come from the function's configuration
(``lma_api.backend``), never from the event.

Every request is served by ``lma_api.dispatcher.Dispatcher`` (see its
docstring: identity, group floor, arguments, the field's resolver Lambda or
Python port, projection, publishing, the response). This module wires it to:

* the resolver Lambdas, by the function map in the SSM parameter named by
  ``FIELD_FUNCTION_MAP_PARAM`` (logical id -> ARN);
* the tables the ports read and write (``EVENT_SOURCING_TABLE``,
  ``VIRTUAL_PARTICIPANT_TABLE``);
* the realtime publisher: RealtimeTable (``REALTIME_TABLE``) and the WebSocket
  API's management endpoint (``REALTIME_MANAGEMENT_ENDPOINT``);
* the secret that signs pagination tokens (``LMA_API_TOKEN_SECRET_ARN``, read
  once per container into ``LMA_API_TOKEN_SECRET``, which ``lma_api.dynamodb``
  reads; it is not set in the function's configuration).

Each request writes one access line to the log: the request id, the field, the
route's auth mode, the caller's sub (signed-in users) or role session ARN
(IAM callers), the status and the duration. No token, header or argument is
logged.
"""

from __future__ import annotations

import json
import logging
import os
import time
from typing import Any

import boto3
from botocore.config import Config
from lma_api.backend import caller_from_environment
from lma_api.dispatcher import Dispatcher, LambdaInvoker
from lma_api.dynamodb import TOKEN_SECRET_ENV
from lma_api.ops import Runtime
from lma_realtime.publisher import Publisher
from lma_realtime.sender import ApiGatewayManagementSender
from lma_realtime.store import DynamoStore

LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))


def _token_secret() -> str:
    secret = boto3.client("secretsmanager").get_secret_value(
        SecretId=os.environ["LMA_API_TOKEN_SECRET_ARN"]
    )["SecretString"]
    if not secret:
        raise RuntimeError("the pagination token secret is empty")
    return secret


os.environ[TOKEN_SECRET_ENV] = _token_secret()

_DYNAMODB = boto3.client(
    "dynamodb", config=Config(connect_timeout=2, read_timeout=5, retries={"mode": "standard"})
)
DISPATCHER = Dispatcher(
    invoker=LambdaInvoker(),
    runtime=Runtime(
        dynamodb=_DYNAMODB,
        tables={
            "EventSourcingTable": os.environ["EVENT_SOURCING_TABLE"],
            "VirtualParticipantTable": os.environ["VIRTUAL_PARTICIPANT_TABLE"],
        },
        config={
            "MeetingRecordExpirationInDays": os.environ.get(
                "MEETING_RECORD_EXPIRATION_IN_DAYS", "90"
            ),
        },
    ),
    publisher=Publisher(
        DynamoStore(_DYNAMODB, os.environ["REALTIME_TABLE"]),
        ApiGatewayManagementSender(os.environ["REALTIME_MANAGEMENT_ENDPOINT"]),
    ),
)


def _caller(event: dict) -> tuple[str, str]:
    context = event.get("requestContext") or {}
    if (event.get("resource") or "").startswith("/iam/"):
        return "iam", str((context.get("identity") or {}).get("userArn") or "")
    return "cognito", str((context.get("authorizer") or {}).get("sub") or "")


def handler(event: dict, context: Any) -> dict:
    started = time.monotonic()
    answer = DISPATCHER.handle(event)
    mode, caller = _caller(event)
    LOGGER.info(
        json.dumps(
            {
                "access": "lma-api",
                "requestId": (event.get("requestContext") or {}).get("requestId"),
                "field": (event.get("pathParameters") or {}).get("field"),
                "auth": mode,
                "caller": caller,
                "status": answer.get("statusCode"),
                "ms": round((time.monotonic() - started) * 1000),
            }
        )
    )
    return answer


#: The caller a backend function serves (None in the REST API's function, and in
#: a backend function whose configuration is unusable: every request refused).
BACKEND_CALLER = caller_from_environment()

#: The backend functions' server errors (the catalogue's BACKEND_API_SERVER_ERRORS),
#: which API Gateway's 5XXError does not count since these requests bypass it.
SERVER_ERROR_METRIC = "BackendApiServerErrors"


def _server_error_metric(caller: str, sink=print) -> None:
    """One embedded-metric record of SERVER_ERROR_METRIC: the total (no dimension)
    and the count per caller (``Caller``, one per backend function), in
    METRIC_NAMESPACE; nothing when it is unset."""
    namespace = os.environ.get("METRIC_NAMESPACE", "").strip()
    if not namespace:
        return
    sink(
        json.dumps(
            {
                "_aws": {
                    "Timestamp": int(time.time() * 1000),
                    "CloudWatchMetrics": [
                        {
                            "Namespace": namespace,
                            "Dimensions": [[], ["Caller"]],
                            "Metrics": [{"Name": SERVER_ERROR_METRIC, "Unit": "Count"}],
                        }
                    ],
                },
                "Caller": caller or "unconfigured",
                SERVER_ERROR_METRIC: 1,
            }
        )
    )


def backend_handler(event: dict, context: Any) -> dict:
    started = time.monotonic()
    answer = DISPATCHER.handle_backend(event, BACKEND_CALLER)
    field = event.get("field") if isinstance(event, dict) else None
    status = answer.get("statusCode")
    if isinstance(status, int) and status >= 500:
        _server_error_metric(BACKEND_CALLER.name if BACKEND_CALLER else "")
    LOGGER.info(
        json.dumps(
            {
                "access": "lma-api",
                "requestId": getattr(context, "aws_request_id", None),
                "field": field if isinstance(field, str) else None,
                "auth": "backend",
                "caller": BACKEND_CALLER.name if BACKEND_CALLER else "",
                "status": status,
                "ms": round((time.monotonic() - started) * 1000),
            }
        )
    )
    return answer
