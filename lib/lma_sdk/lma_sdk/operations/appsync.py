# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""``client.appsync``: kept for existing callers; the same object as ``client.api``.

``client.appsync.graphql(query, variables)`` sends the operation to the
stack's REST API, as ``client.api.graphql`` does (see
``lma_sdk.operations.api``). New code uses ``client.api``.
"""

from __future__ import annotations

from lma_sdk.operations.api import ApiOperations

#: The class ``client.appsync`` was before ``client.api``; the same class now.
AppSyncOperations = ApiOperations

__all__ = ["AppSyncOperations"]
