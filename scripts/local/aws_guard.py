# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Where the AWS SDK calls of a local deployment go.

The local deployment (``docs/local-deployment.md``) runs the stack's Python
functions on this machine. Their boto3 calls are routed here, once per
process, by ``install()``:

* **Local data services** (``local_endpoints``, DynamoDB): the client is
  pointed at the local endpoint and signs with fixed local credentials, so
  the tables never depend on, or receive, the user's AWS credentials.
* **Served in process** (``handlers``, keyed by ``(service, operation)``): for
  example ``lambda.Invoke`` runs the named function locally and
  ``kinesis.PutRecord`` queues the record for the call event processor. The
  handler's return value is the operation's response.
* **AWS AI services** (``real_services``, Amazon Bedrock): sent to AWS with the
  credentials the process finds, or with an Amazon Bedrock API key
  (``BEDROCK_API_KEY_VARIABLE``, which botocore sends as a bearer token instead
  of signing, and prefers to credentials for Amazon Bedrock), only when the
  user turned that on. The route is chosen from the service and the operation
  before botocore authenticates the request, so a key and credentials are
  routed alike. The
  operations botocore's credential providers call to resolve a profile
  (``CREDENTIAL_OPERATIONS``: STS role assumption, IAM Identity Center role
  credentials and token refresh) are allowed with them, and no other
  operation of those services.
* **Everything else** is refused with a ``ClientError`` whose code is
  ``NotAvailableLocally``, before anything is signed or sent. A local
  deployment therefore cannot read or change resources in an AWS account,
  whatever credentials it has.
"""

from __future__ import annotations

import inspect
import logging
import os
import re
import threading
from typing import Any, Callable, Mapping
from urllib.parse import urlparse

#: Fixed credentials for the local data services. DynamoDB Local accepts any
#: key; these name the purpose instead of looking like a real one.
LOCAL_ACCESS_KEY = "lmalocal"
LOCAL_SECRET_KEY = "lmalocal"
NOT_AVAILABLE = "NotAvailableLocally"
#: The ``(service, operation)`` pairs botocore's credential providers call
#: while resolving a profile's credentials.
CREDENTIAL_OPERATIONS = frozenset(
    {
        ("sts", "AssumeRole"),
        ("sts", "AssumeRoleWithWebIdentity"),
        ("sso", "GetRoleCredentials"),
        ("sso-oidc", "CreateToken"),
    }
)
#: The AI services a local deployment may call in AWS, when allowed.
AI_SERVICES = frozenset({"bedrock-runtime"})

#: The variable an Amazon Bedrock API key is given in. botocore (1.39.0 and
#: later) sends it as a bearer token for Amazon Bedrock and for no other service.
BEDROCK_API_KEY_VARIABLE = "AWS_BEARER_TOKEN_BEDROCK"
#: What stands for the key wherever it would be printed.
REDACTED = "<redacted Amazon Bedrock API key>"
#: A short-term key's form (``bedrock-api-key-`` and base64), redacted even
#: when it is not the one in the environment.
_SHORT_TERM_KEY = re.compile(r"bedrock-api-key-[A-Za-z0-9+/=%_-]+")

_LOCK = threading.Lock()
_STATE: dict = {}


def is_local_endpoint(url: str) -> bool:
    """Loopback, or a single-label host name (a container on the deployment's
    own network, such as ``dynamodb``): never an AWS endpoint, which always
    has a dotted name."""
    parsed = urlparse(url or "")
    host = (parsed.hostname or "").lower()
    if parsed.scheme not in ("http", "https") or not host:
        return False
    if host in ("localhost", "::1") or host.startswith("127."):
        return True
    return "." not in host and ":" not in host


def not_available(service: str, operation: str) -> Exception:
    from botocore.exceptions import ClientError  # noqa: PLC0415

    return ClientError(
        {
            "Error": {
                "Code": NOT_AVAILABLE,
                "Message": f"{service} {operation} is not available in the local deployment",
            },
            "ResponseMetadata": {"HTTPStatusCode": 501},
        },
        operation,
    )


def bedrock_api_key(environ=os.environ) -> str:
    """The Amazon Bedrock API key in the environment, or ``""``."""
    return (environ.get(BEDROCK_API_KEY_VARIABLE) or "").strip()


def redact(text: str, environ=os.environ) -> str:
    """``text`` with the Amazon Bedrock API key, and anything shaped like a
    short-term key, replaced by ``REDACTED``."""
    key = bedrock_api_key(environ)
    text = str(text)
    if key:
        text = text.replace(key, REDACTED)
    return _SHORT_TERM_KEY.sub(REDACTED, text)


class RedactingFilter(logging.Filter):
    """Redacts the Amazon Bedrock API key from each record a handler writes.

    A traceback that holds the key is moved, redacted, into the message and the
    record's exception dropped, so a formatter that formats the exception
    itself (as AWS Lambda Powertools' does) has none left to print."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            self._redact_message(record)
        except Exception:  # noqa: BLE001 - a malformed record is the handler's to report
            # The handler reports it with its format string and arguments.
            record.msg = redact(str(record.msg))
            if isinstance(record.args, tuple):
                record.args = tuple(_redact_value(a) for a in record.args)
            elif record.args is not None:
                record.args = _redact_value(record.args)
        # The stack (stack_info=True) and any value given with extra=, which a
        # structured formatter such as Powertools' writes beside the message.
        for name, value in list(vars(record).items()):
            if name not in ("msg", "args", "exc_info"):
                redacted = _redact_value(value)
                if redacted is not value:
                    setattr(record, name, redacted)
        return True

    @staticmethod
    def _redact_message(record: logging.LogRecord) -> None:
        message = record.getMessage()
        cleaned = redact(message)
        traceback_text = record.exc_text or ""
        if record.exc_info and not traceback_text:
            traceback_text = logging.Formatter().formatException(record.exc_info)
        if traceback_text and redact(traceback_text) != traceback_text:
            cleaned = f"{cleaned}\n{redact(traceback_text)}"
            record.exc_info, record.exc_text = None, None
        if cleaned != message:
            record.msg, record.args = cleaned, None


def _redact_value(value: Any) -> Any:
    """``value`` with the key redacted from it and from the strings, lists, tuples
    and dicts it holds; ``value`` itself when there was nothing to redact."""
    if isinstance(value, str):
        redacted = redact(value)
        return value if redacted == value else redacted
    if isinstance(value, (list, tuple)):
        items = [_redact_value(v) for v in value]
        if all(a is b for a, b in zip(items, value)):
            return value
        return type(value)(items)
    if isinstance(value, dict):
        items = {k: _redact_value(v) for k, v in value.items()}
        if all(items[k] is value[k] for k in value):
            return value
        return items
    return value


def _add_filter(handler: logging.Handler) -> None:
    if not any(isinstance(f, RedactingFilter) for f in handler.filters):
        handler.addFilter(RedactingFilter())


def redact_logs() -> None:
    """Add ``RedactingFilter`` to every log handler of this process: those of the
    root logger and of every logger made so far, and every handler added to any
    logger from now on. A function's own logger (AWS Lambda Powertools' writes
    through a handler of its own, and does not pass records to the root logger)
    is covered as well as the root logger's."""
    loggers = [logging.getLogger(), *logging.Logger.manager.loggerDict.values()]
    for logger in loggers:
        for handler in getattr(logger, "handlers", []):
            _add_filter(handler)
    with _LOCK:
        if _STATE.get("log_handlers_redacted"):
            return
        original_add = logging.Logger.addHandler

        def add_handler(self, handler):
            _add_filter(handler)
            original_add(self, handler)

        logging.Logger.addHandler = add_handler
        _STATE["log_handlers_redacted"] = True


def decide(
    service: str,
    operation: str,
    *,
    local_endpoints: Mapping[str, str],
    handlers: Mapping[tuple, Callable],
    real_services: frozenset,
    real_operations: frozenset = frozenset(),
) -> str:
    """``handler``, ``local``, ``aws`` or ``refuse`` for one call.

    ``real_services`` sends every operation of a service to AWS;
    ``real_operations`` sends only the listed ``(service, operation)`` pairs.
    """
    if (service, operation) in handlers:
        return "handler"
    if service in local_endpoints:
        return "local"
    if service in real_services or (service, operation) in real_operations:
        return "aws"
    return "refuse"


def install(
    *,
    local_endpoints: Mapping[str, str],
    handlers: Mapping[tuple, Callable[[dict], Any]],
    real_services: frozenset = frozenset(),
    region: str = "us-east-1",
) -> None:
    """Route this process's boto3 calls as the module docstring describes.

    ``real_services`` names the AWS services allowed to reach AWS (a subset of
    ``AI_SERVICES``); ``CREDENTIAL_OPERATIONS`` come with any of them.
    """
    import botocore.client  # noqa: PLC0415
    import botocore.session  # noqa: PLC0415

    for name, url in local_endpoints.items():
        if not is_local_endpoint(url):
            raise ValueError(f"{name} endpoint {url!r} is not a local endpoint")
    unknown = set(real_services) - AI_SERVICES
    if unknown:
        raise ValueError(f"not AI services a local deployment may call: {sorted(unknown)}")
    real_operations = CREDENTIAL_OPERATIONS if real_services else frozenset()

    with _LOCK:
        _STATE.update(
            local_endpoints=dict(local_endpoints),
            handlers=dict(handlers),
            real_services=frozenset(real_services),
            real_operations=real_operations,
            region=region,
        )
        if _STATE.get("installed"):
            return
        original_create = botocore.session.Session.create_client
        original_call = botocore.client.BaseClient._make_api_call  # noqa: SLF001
        signature = inspect.signature(original_create)

        def create_client(self, *args, **kwargs):
            bound = signature.bind(self, *args, **kwargs)
            arguments = dict(bound.arguments)
            service = arguments.get("service_name")
            endpoint = _STATE["local_endpoints"].get(service)
            if endpoint:
                arguments.update(
                    endpoint_url=endpoint,
                    aws_access_key_id=LOCAL_ACCESS_KEY,
                    aws_secret_access_key=LOCAL_SECRET_KEY,
                    aws_session_token=None,
                )
                arguments["region_name"] = arguments.get("region_name") or _STATE["region"]
            arguments.pop("self", None)
            return original_create(self, **arguments)

        def make_api_call(self, operation_name, api_params):
            service = self.meta.service_model.service_name
            route = decide(
                service,
                operation_name,
                local_endpoints=_STATE["local_endpoints"],
                handlers=_STATE["handlers"],
                real_services=_STATE["real_services"],
                real_operations=_STATE["real_operations"],
            )
            if route == "handler":
                return _STATE["handlers"][(service, operation_name)](dict(api_params))
            if route == "local" and not is_local_endpoint(self.meta.endpoint_url):
                # A client made before install(), or given its own endpoint.
                raise not_available(service, operation_name)
            if route == "refuse":
                raise not_available(service, operation_name)
            return original_call(self, operation_name, api_params)

        botocore.session.Session.create_client = create_client
        botocore.client.BaseClient._make_api_call = make_api_call  # noqa: SLF001
        _STATE["installed"] = True


__all__ = [
    "AI_SERVICES",
    "BEDROCK_API_KEY_VARIABLE",
    "REDACTED",
    "RedactingFilter",
    "bedrock_api_key",
    "CREDENTIAL_OPERATIONS",
    "LOCAL_ACCESS_KEY",
    "NOT_AVAILABLE",
    "decide",
    "install",
    "is_local_endpoint",
    "not_available",
    "redact",
    "redact_logs",
]
