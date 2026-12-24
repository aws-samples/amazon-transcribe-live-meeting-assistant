# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The LMA API as a synchronous gql client."""

from typing import Optional

from gql.client import Client
from lma_api_client import Client as LmaApiClient
from lma_api_client import transport_name

from .lma_api_transport import LmaApiSyncTransport, gql_client_arguments


class AppsyncRequestsGqlClient(Client):
    """The LMA API as a synchronous gql client.

    ``lma_api_client`` carries each operation, over the transport
    ``LMA_API_TRANSPORT`` names (``rest`` by default, or ``inprocess``; see
    ``lma_api_transport``). ``timeout`` applies to each request; ``retries``
    and ``url`` are accepted for the callers' existing call shape and are not
    used.
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        url: Optional[str] = None,
        retries: int = 3,
        timeout: Optional[int] = 5,
        api_transport: Optional[str] = None,
        **kwargs,
    ):
        del url, retries
        self.lma_api_transport = transport_name(
            {"LMA_API_TRANSPORT": api_transport} if api_transport else None
        )
        api = LmaApiClient(self.lma_api_transport)
        super().__init__(
            transport=LmaApiSyncTransport(api, timeout=timeout), **gql_client_arguments(kwargs)
        )
