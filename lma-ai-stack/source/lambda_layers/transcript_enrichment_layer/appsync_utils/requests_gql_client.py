# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""AppSync Requests Gql Client"""

from typing import Optional
from urllib.parse import urlparse

from gql.client import Client
from gql.transport.appsync_auth import AppSyncIAMAuthentication
from gql.transport.requests import RequestsHTTPTransport
from lma_api_client import APPSYNC, transport_name
from lma_api_client import Client as LmaApiClient
from requests.auth import AuthBase

from .lma_api_transport import LmaApiSyncTransport, gql_client_arguments


class RequestsIamAuth(AuthBase):
    """Requests Sigv4 IAM Auth"""

    # pylint: disable=too-few-public-methods

    def __init__(self, url: str):
        self._host = str(urlparse(url).netloc)
        self._auth = AppSyncIAMAuthentication(host=self._host)

    def __call__(self, r):
        r.headers = self._auth.get_headers(data=r.body.decode("utf-8"))
        return r


class AppsyncRequestsGqlClient(Client):
    """The LMA API as a synchronous gql client.

    With ``LMA_API_TRANSPORT`` unset or ``appsync``, gql's requests transport
    to ``url`` (the AppSync endpoint), signed with the function's role. With
    ``rest`` or ``inprocess``, ``lma_api_client`` carries each operation
    (``timeout`` applies to each request; gql's ``retries`` does not), and
    ``url`` is not used (see ``lma_api_transport``).
    """

    def __init__(  # pylint: disable=too-many-arguments
        self,
        url: str,
        retries: int = 3,
        timeout: Optional[int] = 5,
        api_transport: Optional[str] = None,
        **kwargs,
    ):
        self.lma_api_transport = transport_name(
            {"LMA_API_TRANSPORT": api_transport} if api_transport else None
        )
        if self.lma_api_transport == APPSYNC:
            auth = RequestsIamAuth(url=url)
            gql_transport = RequestsHTTPTransport(
                url=url, auth=auth, retries=retries, timeout=timeout
            )
            super().__init__(transport=gql_transport, **kwargs)
            return
        api = LmaApiClient(self.lma_api_transport)
        super().__init__(
            transport=LmaApiSyncTransport(api, timeout=timeout), **gql_client_arguments(kwargs)
        )
