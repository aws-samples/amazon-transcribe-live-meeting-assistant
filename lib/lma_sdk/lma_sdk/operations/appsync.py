# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""``client.appsync``: kept for existing callers; the same object as ``client.api``.

``client.appsync.graphql(query, variables)`` answers as it always has, through
AppSync unless ``LMA_API_TRANSPORT`` names another transport. New code uses
``client.api`` (see ``lma_sdk.operations.api``).
"""

from __future__ import annotations

from lma_sdk.operations.api import ApiOperations, _extract_appsync_url

#: The class ``client.appsync`` was before ``client.api``; the same class now.
AppSyncOperations = ApiOperations

__all__ = ["AppSyncOperations", "_extract_appsync_url"]
