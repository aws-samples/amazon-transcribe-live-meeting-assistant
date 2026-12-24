# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Decide whether a stack create or update needs to build the MCP servers layer.

The AI stack's ``MCPLayerBuildProject`` builds a Lambda layer holding the packages
of the MCP servers an admin installed, and attaches it to the Strands meeting
assistant function. ``mcp_server_manager`` starts that build whenever a server is
installed, updated or uninstalled. The stack's ``MCPLayerCodeBuildRun`` custom
resource also runs when the stack is created and when an update changes its
properties, which every new release does; it used to start the build each time,
and now asks :func:`decide` first:

``skip``
    No installed server has a package to install (none at all, or only
    ``streamable-http`` servers, which run nowhere in the layer). Nothing is built,
    and any version of the layer an earlier build attached is detached from the
    function, which then runs on the layers its own stack pins. A create always
    skips: the servers table is new.
``build``
    An installed server has a package, or the servers could not be read: the build
    every run used to start.

A layer that is still current is not reused across releases, deliberately. Besides
the servers' packages, the layer installs unpinned copies of packages the meeting
assistant's own layers pin (Strands, boto3), and it is attached after them, so its
copies are the ones imported. Building it again for each release keeps those
copies as recent as the build every release update used to run. CloudFormation runs
the custom resource only when its properties change, which each release does;
within a release it does not run.

The meeting assistant's own stack updates after the AI stack and sets the
function's layers from the AI stack's ``<stack>-MCPServersLayerArn`` SSM parameter
as well as its own: the build records there the layer version it attached, or
``none`` when no installed server has a package. A skip records ``none`` too
(``ParameterName``), so the meeting assistant's stack does not list a layer this
run detached.

Imports only the standard library, so it is tested without crhelper.
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass
from typing import Any, Callable, Iterable

LOGGER = logging.getLogger(__name__)

#: Attempts, and seconds between them, to detach the layer while the function is
#: still applying an earlier update (Lambda refuses a configuration change then).
DETACH_ATTEMPTS = 6
DETACH_RETRY_SECONDS = 5

#: The package type whose servers need no package in the layer.
HTTP_PACKAGE_TYPE = "streamable-http"

#: What the SSM parameter holds when the meeting assistant keeps no MCP layer.
NO_LAYER = "none"


@dataclass(frozen=True)
class Decision:
    """What the custom resource does, and why."""

    action: str  # "skip" or "build"
    reason: str


def package_lines(items: Iterable[dict]) -> list:
    """The lines the build writes to ``mcp-servers.txt``, in its order.

    Mirrors the buildspec's two ``jq -r`` filters over the DynamoDB items (a test
    holds the buildspec to them): first every item whose ``PackageType`` is set and
    is not ``streamable-http``, then every item without a ``PackageType``. ``jq -r``
    prints a missing ``NpmPackage`` as ``null``.
    """

    def value(item: dict) -> str:
        attribute = item.get("NpmPackage")
        if not isinstance(attribute, dict) or "S" not in attribute:
            return "null"
        return str(attribute["S"])

    def package_type(item: dict) -> Any:
        attribute = item.get("PackageType")
        if isinstance(attribute, dict) and "S" in attribute:
            return attribute["S"]
        return None

    items = list(items)
    typed = [value(i) for i in items if package_type(i) not in (None, HTTP_PACKAGE_TYPE)]
    untyped = [value(i) for i in items if package_type(i) is None]
    return typed + untyped


def query_servers(dynamodb: Any, table: str, account_id: str) -> list:
    """Every item of ``table`` under ``account_id``, as the build's query reads them."""
    items: list = []
    params = {
        "TableName": table,
        "KeyConditionExpression": "AccountId = :accountId",
        "ExpressionAttributeValues": {":accountId": {"S": account_id}},
        "ConsistentRead": True,
    }
    while True:
        response = dynamodb.query(**params)
        items.extend(response.get("Items", []))
        last = response.get("LastEvaluatedKey")
        if not last:
            return items
        params["ExclusiveStartKey"] = last


def _layer_name_of(arn: str) -> str:
    # arn:<partition>:lambda:<region>:<account>:layer:<name>:<version>
    parts = arn.split(":")
    return parts[6] if len(parts) >= 8 and parts[5] == "layer" else ""


def ensure_detached(
    lambda_client: Any,
    function_name: str,
    layer_name: str,
    sleep: Callable[[float], None] | None = None,
    deadline: float | None = None,
) -> str:
    """Remove every version of the layer from the function.

    Returns ``absent`` (no such function yet), ``none`` (nothing attached),
    ``detached``, or ``kept`` when the MCP layer is the function's only layer: an
    earlier build could leave it so, and the MCP layer's own Strands and boto3 are
    then what the function runs on, so removing it would leave it with no layers.
    The function's other layers keep their order. While the function
    is still applying an earlier update (``LastUpdateStatus`` ``InProgress``, or a
    ``ResourceConflictException``), it waits and tries again, up to
    :data:`DETACH_ATTEMPTS` times and not past ``deadline`` (a ``time.monotonic()``
    value); the last refusal is raised.
    """
    sleep = sleep or time.sleep
    conflict = lambda_client.exceptions.ResourceConflictException
    for attempt in range(1, DETACH_ATTEMPTS + 1):
        try:
            config = lambda_client.get_function_configuration(FunctionName=function_name)
        except lambda_client.exceptions.ResourceNotFoundException:
            return "absent"
        current = [layer["Arn"] for layer in config.get("Layers", [])]
        kept = [arn for arn in current if _layer_name_of(arn) != layer_name]
        if kept == current:
            return "none"
        if not kept:
            return "kept"
        last = attempt == DETACH_ATTEMPTS or (
            deadline is not None and time.monotonic() + DETACH_RETRY_SECONDS > deadline
        )
        if config.get("LastUpdateStatus") == "InProgress" and not last:
            sleep(DETACH_RETRY_SECONDS)
            continue
        try:
            lambda_client.update_function_configuration(FunctionName=function_name, Layers=kept)
            return "detached"
        except conflict:
            if last:
                raise
            sleep(DETACH_RETRY_SECONDS)
    raise RuntimeError("unreachable")  # pragma: no cover


def decide(
    properties: dict,
    dynamodb: Any,
    lambda_client: Any,
    log: Callable[[str], None] = LOGGER.info,
    deadline: float | None = None,
    ssm_client: Any = None,
) -> Decision:
    """Whether to build, from the ``McpLayer`` properties of the custom resource.

    On a skip, also records :data:`NO_LAYER` in the ``ParameterName`` SSM
    parameter, when the properties name one and ``ssm_client`` is given.

    Never raises: an error while reading the servers decides ``build``, and an
    error while detaching or recording is logged and still skips.
    """
    try:
        lines = package_lines(
            query_servers(dynamodb, properties["ServersTable"], str(properties["AccountId"]))
        )
    except Exception as error:  # pylint: disable=broad-except
        log(f"could not read the installed MCP servers, so building the layer: {error!r}")
        return Decision("build", f"decision failed: {type(error).__name__}")
    if any(line.strip() for line in lines):
        return Decision("build", f"{len(lines)} installed MCP server packages")
    try:
        detached = ensure_detached(
            lambda_client, properties["FunctionName"], properties["LayerName"], deadline=deadline
        )
    except Exception as error:  # pylint: disable=broad-except
        log(f"could not detach the MCP layer from the meeting assistant: {error!r}")
        detached = f"detach failed: {type(error).__name__}"
    parameter = properties.get("ParameterName")
    if parameter and ssm_client is not None:
        try:
            ssm_client.put_parameter(Name=parameter, Type="String", Value=NO_LAYER, Overwrite=True)
            detached += ", recorded none"
        except Exception as error:  # pylint: disable=broad-except
            log(
                "could not record that the meeting assistant keeps no MCP layer, so the"
                " meeting assistant's stack lists the layer recorded earlier when it next"
                f" sets the function's layers: {error!r}"
            )
            detached += f", record failed: {type(error).__name__}"
    return Decision("skip", f"no installed MCP server needs a package ({detached})")
