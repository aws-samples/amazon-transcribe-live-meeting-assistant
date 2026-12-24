# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The LMA API as a gql client, for Meeting Assistant streaming.

``lma_api_client`` (from this stack's copy of the configuration layer) carries
each operation, over the transport ``LMA_API_TRANSPORT`` names (``rest`` by
default, or ``inprocess``); the callers here never fetch the schema, so none is
needed. Without that layer (this template deployed on its own, which it
supports) there is no client: constructing one raises ``RuntimeError``, which
the callers log, and the features that call the API are not offered unless
``LMA_API_URL`` is set.
"""
import logging

from gql.client import Client

LOGGER = logging.getLogger(__name__)


class AppsyncRequestsGqlClient(Client):
    """The LMA API as a synchronous gql client (the name is kept for callers)."""

    def __init__(
        self,
        url: str | None = None,
        retries: int = 3,
        timeout: int | None = 5,
        api_transport: str | None = None,
        **kwargs,
    ):
        del url, retries
        # pylint: disable=import-outside-toplevel
        try:
            import lma_api_client  # the stack's configuration layer
            from lma_api_client.gql_transport import LmaApiSyncTransport
        except ImportError as error:
            LOGGER.warning(
                "The LMA API client needs the configuration layer, which this function does not have"
            )
            raise RuntimeError(
                "The LMA API client needs the configuration layer, which this function does not have"
            ) from error
        self.lma_api_transport = lma_api_client.transport_name(
            {"LMA_API_TRANSPORT": api_transport} if api_transport else None
        )
        api = lma_api_client.Client(self.lma_api_transport)
        kwargs.pop("fetch_schema_from_transport", None)
        super().__init__(transport=LmaApiSyncTransport(api, timeout=timeout), **kwargs)
