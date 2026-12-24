# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""gql transports that send each operation through ``lma_api_client``.

For the functions that build their requests with the gql library (the call
event processor and the meeting controls resolver, through the transcript
enrichment layer's ``appsync_utils``, and the meeting assistant, through its
``asst_gql_client``). Importing this module needs gql and graphql-core, which
those functions bundle; the rest of ``lma_api_client`` needs neither.

A transport prints the gql document and hands it to ``lma_api_client.Client``
(one root field per request), and answers as gql's own transports do, with an
``ExecutionResult`` whose ``errors`` are AppSync's error objects, so gql raises
the same ``TransportQueryError`` for them and a caller's handling of a given
``errorType`` or message is unchanged.
"""

from __future__ import annotations

import asyncio
import functools
from concurrent.futures import ThreadPoolExecutor
from typing import Any, Dict, Optional

from gql.transport.async_transport import AsyncTransport
from gql.transport.transport import Transport
from graphql import DocumentNode, ExecutionResult, print_ast

__all__ = ["LmaApiAsyncTransport", "LmaApiSyncTransport"]

#: The threads the asyncio transport sends on: as many as the client's HTTP
#: connection pool holds, so requests a caller gathers run side by side as they
#: did on gql's AIOHTTP transport (the loop's default executor has only a few
#: threads on a one- or two-vCPU function).
_EXECUTOR = ThreadPoolExecutor(max_workers=16, thread_name_prefix="lma-api")


def _result(answer: Dict[str, Any]) -> ExecutionResult:
    return ExecutionResult(data=answer.get("data"), errors=answer.get("errors") or None)


class LmaApiSyncTransport(Transport):
    """A synchronous gql transport over ``lma_api_client.Client``."""

    def __init__(self, client: Any, timeout: Optional[float] = None) -> None:
        self.client = client
        self.timeout = timeout

    def connect(self) -> None:
        """Nothing to open: each request is sent on its own."""

    def close(self) -> None:
        """Nothing to close."""

    def execute(  # type: ignore[override]  # pylint: disable=arguments-differ
        self,
        document: DocumentNode,
        variable_values: Optional[Dict[str, Any]] = None,
        operation_name: Optional[str] = None,
        **_kwargs: Any,
    ) -> ExecutionResult:
        del operation_name  # one operation per document
        answer = self.client.execute(
            print_ast(document), variable_values or {}, timeout=self.timeout
        )
        return _result(answer)


class LmaApiAsyncTransport(AsyncTransport):
    """An asyncio gql transport over ``lma_api_client.Client``.

    The client is synchronous (urllib3, or DynamoDB through boto3 in process),
    so each request runs on a pool of 16 threads; requests that the caller
    gathers still run side by side.
    """

    def __init__(self, client: Any, timeout: Optional[float] = None) -> None:
        self.client = client
        self.timeout = timeout

    async def connect(self) -> None:
        """Nothing to open: each request is sent on its own."""

    async def close(self) -> None:
        """Nothing to close."""

    async def execute(  # pylint: disable=invalid-overridden-method
        self,
        document: DocumentNode,
        variable_values: Optional[Dict[str, Any]] = None,
        operation_name: Optional[str] = None,
    ) -> ExecutionResult:
        del operation_name  # one operation per document
        query = print_ast(document)
        loop = asyncio.get_running_loop()
        answer = await loop.run_in_executor(
            _EXECUTOR,
            functools.partial(
                self.client.execute, query, variable_values or {}, timeout=self.timeout
            ),
        )
        return _result(answer)

    def subscribe(self, document, variable_values=None, operation_name=None):  # pragma: no cover
        raise NotImplementedError("Subscriptions are not sent through lma_api_client")
