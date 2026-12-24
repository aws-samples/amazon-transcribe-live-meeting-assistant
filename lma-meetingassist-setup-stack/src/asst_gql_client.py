# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The LMA API as a gql client, for Meeting Assistant streaming.

With ``LMA_API_TRANSPORT`` unset or ``appsync``, gql's requests transport to
the AppSync endpoint, signed with the function's role, as before. With
``rest`` or ``inprocess``, ``lma_api_client`` (from this stack's copy of the
configuration layer) carries each operation and ``url`` is not used; the
callers here never fetch the schema, so none is needed. Without that layer
(this template deployed on its own, which it supports), AppSync, with a
warning when another transport is named: unlike the other clients, which
refuse a transport they cannot use, this one keeps the meeting assistant
answering in a deployment the template allows.
"""
import logging
import os
from typing import Optional
from urllib.parse import urlparse

from gql.client import Client
from gql.transport.appsync_auth import AppSyncIAMAuthentication
from gql.transport.requests import RequestsHTTPTransport
from requests.auth import AuthBase


LOGGER = logging.getLogger(__name__)


class RequestsIamAuth(AuthBase):
    """Requests Sigv4 IAM Auth"""

    def __init__(self, url: str):
        self._host = str(urlparse(url).netloc)
        self._auth = AppSyncIAMAuthentication(host=self._host)

    def __call__(self, r):
        r.headers = self._auth.get_headers(data=r.body.decode("utf-8"))
        return r


class AppsyncRequestsGqlClient(Client):
    """AppSync Requests Gql Client"""

    def __init__(
        self,
        url: str,
        retries: int = 3,
        timeout: Optional[int] = 5,
        api_transport: Optional[str] = None,
        **kwargs,
    ):
        # pylint: disable=import-outside-toplevel
        try:
            import lma_api_client  # the stack's configuration layer
        except ImportError:  # deployed without the layer: AppSync, as before
            lma_api_client = None
            named = (api_transport or os.environ.get("LMA_API_TRANSPORT") or "").strip().lower()
            if named and named != "appsync":
                LOGGER.warning(
                    "LMA_API_TRANSPORT=%s needs the configuration layer, which this "
                    "function does not have; sending to AppSync",
                    named,
                )
        self.lma_api_transport = (
            lma_api_client.transport_name(
                {"LMA_API_TRANSPORT": api_transport} if api_transport else None
            )
            if lma_api_client is not None
            else "appsync"
        )
        if self.lma_api_transport == "appsync":
            auth = RequestsIamAuth(url=url)
            transport = RequestsHTTPTransport(url=url, auth=auth, retries=retries, timeout=timeout)
            super().__init__(transport=transport, **kwargs)
            return
        from lma_api_client.gql_transport import LmaApiSyncTransport

        api = lma_api_client.Client(self.lma_api_transport)
        kwargs.pop("fetch_schema_from_transport", None)
        super().__init__(transport=LmaApiSyncTransport(api, timeout=timeout), **kwargs)
