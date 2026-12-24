# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""AppSync Async IO Gql Client"""

from typing import Optional
from urllib.parse import urlparse

from gql.client import Client
from gql.transport.aiohttp import AIOHTTPTransport
from gql.transport.appsync_auth import AppSyncIAMAuthentication
from lma_api_client import APPSYNC, transport_name
from lma_api_client import Client as LmaApiClient

from .lma_api_transport import LmaApiAsyncTransport, gql_client_arguments


class AppsyncAioGqlClient(Client):
    """The LMA API as an asyncio gql client.

    With ``LMA_API_TRANSPORT`` unset or ``appsync``, gql's AIOHTTP transport to
    ``url`` (the AppSync endpoint), signed with the function's role. With
    ``rest`` or ``inprocess``, ``lma_api_client`` carries each operation and
    ``url`` is not used (see ``lma_api_transport``).
    """

    def __init__(
        self,
        url: str,
        api_transport: Optional[str] = None,
        **kwargs,
    ):
        self.lma_api_transport = transport_name(
            {"LMA_API_TRANSPORT": api_transport} if api_transport else None
        )
        if self.lma_api_transport == APPSYNC:
            host = str(urlparse(url).netloc)
            auth = AppSyncIAMAuthentication(host=host)
            super().__init__(transport=AIOHTTPTransport(url=url, auth=auth), **kwargs)
            return
        api = LmaApiClient(self.lma_api_transport)
        super().__init__(transport=LmaApiAsyncTransport(api), **gql_client_arguments(kwargs))
