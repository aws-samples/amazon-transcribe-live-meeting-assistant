# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The LMA API as an asyncio gql client."""

from typing import Optional

from gql.client import Client
from lma_api_client import Client as LmaApiClient
from lma_api_client import transport_name

from .lma_api_transport import LmaApiAsyncTransport, gql_client_arguments


class AppsyncAioGqlClient(Client):
    """The LMA API as an asyncio gql client.

    ``lma_api_client`` carries each operation, over the transport
    ``LMA_API_TRANSPORT`` names (``rest`` by default, or ``inprocess``; see
    ``lma_api_transport``). ``url`` is accepted for the callers' existing call
    shape and is not used.
    """

    def __init__(
        self,
        url: Optional[str] = None,
        api_transport: Optional[str] = None,
        **kwargs,
    ):
        del url
        self.lma_api_transport = transport_name(
            {"LMA_API_TRANSPORT": api_transport} if api_transport else None
        )
        api = LmaApiClient(self.lma_api_transport)
        super().__init__(transport=LmaApiAsyncTransport(api), **gql_client_arguments(kwargs))
