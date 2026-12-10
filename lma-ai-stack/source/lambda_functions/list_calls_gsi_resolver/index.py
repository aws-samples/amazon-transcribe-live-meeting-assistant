# Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: Apache-2.0

"""
AppSync Lambda resolver for `listCallsDateRange` and `getCallCount`.

Uses the `TypeDateIndex` GSI on EventSourcingTable for efficient queries
instead of scanning the table.

- listCallsDateRange: Paginated query on the GSI, enriched with the
  corresponding call-detail items via BatchGetItem so the client gets
  full Call objects in a single round-trip.
- getCallCount: Paginated COUNT query on the GSI.

RBAC: we apply Owner / SharedWith filtering post-query, matching the
behaviour of the deprecated listCalls* VTL resolvers (see the old
`listCalls.response.vtl` which filtered by $identity).

Performance: O(matched items) instead of O(total table items).
Scaling: single `ItemType="call"` hot partition is acceptable at
expected volumes (<< DDB per-partition read limit in on-demand mode)
since each item is tiny (~200 B).  Can be sharded later without a
schema break by changing ItemType to `call#<YYYY-MM>`.
"""

import base64
import json
import logging
import os
import time
from decimal import Decimal

import boto3
from boto3.dynamodb.conditions import Key
from botocore.exceptions import ClientError

logger = logging.getLogger()
logger.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

dynamodb = boto3.resource("dynamodb")

TYPE_DATE_INDEX = "TypeDateIndex"
ITEM_TYPE_CALL = "call"

DEFAULT_PAGE_SIZE = 50
MAX_PAGE_SIZE = 200
# Bounds on the index reads behind one listCallsDateRange request. Rows the
# caller may not see are read past on the server, up to whichever bound is met
# first; both leave the request well inside the function's 30-second timeout.
# The page bound caps one request at 250 x MAX_PAGE_SIZE (50,000) index rows
# and their meeting records; a caller who may see most of the range stops
# after the first page.
LIST_READ_BUDGET_SECONDS = 15
MAX_LIST_PAGES = 250
# DynamoDB BatchGetItem hard limit
BATCH_GET_LIMIT = 100

INVALID_TOKEN_MESSAGE = "invalid pagination token"
READ_BUDGET_MESSAGE = (
    "The meeting list for this date range could not be read in time. Choose a shorter date range."
)


class DecimalEncoder(json.JSONEncoder):
    """JSON encoder that handles Decimal objects from DynamoDB."""

    def default(self, obj):
        if isinstance(obj, Decimal):
            if obj % 1 == 0:
                return int(obj)
            return float(obj)
        return super().default(obj)


class InvalidPaginationTokenError(Exception):
    """A nextToken that this resolver did not issue for the requested range."""

    def __init__(self):
        super().__init__(INVALID_TOKEN_MESSAGE)


class ListingReadBudgetError(Exception):
    """The read budget ran out before a meeting the caller may see was found."""

    def __init__(self):
        super().__init__(READ_BUDGET_MESSAGE)


# The attributes of a TypeDateIndex resume key: the index is keyed on
# (ItemType, SK) and the table on (PK, SK).
RESUME_KEY_ATTRIBUTES = ("ItemType", "PK", "SK")


def _encode_token(last_key):
    if not last_key:
        return None
    return base64.urlsafe_b64encode(
        json.dumps(last_key, cls=DecimalEncoder).encode("utf-8")
    ).decode("ascii")


def _decode_token(token):
    """The JSON value inside a nextToken; InvalidPaginationTokenError when it has none."""
    if not token:
        return None
    try:
        raw = base64.urlsafe_b64decode(token.encode("ascii")).decode("utf-8")
        return json.loads(raw)
    except Exception as e:  # noqa: BLE001
        logger.warning("Undecodable resume position: %s", e)
        raise InvalidPaginationTokenError() from e


def _resume_key(token, start_dt, end_dt):
    """The list-row key a nextToken resumes after, checked against the range.

    The resolver only issues tokens holding the (ItemType, PK, SK) of a list
    row it returned, and the row lies inside the range it was asked for. Any
    other value is refused with one fixed message before DynamoDB sees it.
    """
    key = _decode_token(token)
    if key is None:
        return None
    if (
        not isinstance(key, dict)
        or set(key) != set(RESUME_KEY_ATTRIBUTES)
        or not all(isinstance(key[name], str) for name in RESUME_KEY_ATTRIBUTES)
        or key["ItemType"] != ITEM_TYPE_CALL
        or not key["PK"].startswith("cls#")
        or not key["SK"].startswith("ts#")
        or (start_dt and key["SK"] < _sk_bound(start_dt))
        or (end_dt and key["SK"] > f"{_sk_bound(end_dt)}#~")
    ):
        logger.warning("Resume position is not a list-row key inside the requested range")
        raise InvalidPaginationTokenError()
    return key


def _list_row_key(list_item):
    """The resume key of a list row: the coordinates the caller receives as PK / SK."""
    return {name: list_item[name] for name in RESUME_KEY_ATTRIBUTES}


def _get_caller_identity(event):
    """Extract caller identity from AppSync event for RBAC filtering."""
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or []
    if isinstance(groups, str):
        groups = [groups]
    # AppSync ties identity.username to the Cognito sub-claim for IAM-authed
    # requests; for Cognito User Pools it's often the email. We try several
    # sources so the filter works in all call paths.
    username = claims.get("cognito:username") or identity.get("username") or claims.get("sub") or ""
    email = claims.get("email") or ""
    return {
        "username": username,
        "email": email,
        "groups": groups,
        "is_admin": "Admin" in groups,
    }


# BEGIN shared_with_entries -- one text in every Lambda that reads SharedWith;
# lma-ai-stack/test/test_shared_with_access.py holds the copies to it.
# The entries of a SharedWith value, read as the AppSync resolvers read them
# (the "SharedWith entries" VTL block and sharedWithEntries in the JS
# resolvers): a list, tuple or set holds one entry per string element, and a
# string -- comma-separated or "[a, b]" -- is split at every "[", "]" and ",".
# Those three characters only ever separate entries, so a list element that
# contains one is not an entry. Each entry is put in its canonical form
# (canonical_recipient) and empty ones dropped; membership is then a
# comparison of whole canonical entries.
#: The Unicode categories canonical_recipient removes from both ends of an
#: entry: separators (Zs, Zl, Zp), control (Cc) and format (Cf) characters, the
#: classes the templates' [\p{Z}\p{Cc}\p{Cf}] names.
RECIPIENT_LAYOUT_CATEGORIES = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})


def canonical_recipient(text: str) -> str:
    """``text`` without separator, control or format characters at either end."""
    import unicodedata

    start, end = 0, len(text)
    while start < end and unicodedata.category(text[start]) in RECIPIENT_LAYOUT_CATEGORIES:
        start += 1
    while end > start and unicodedata.category(text[end - 1]) in RECIPIENT_LAYOUT_CATEGORIES:
        end -= 1
    return text[start:end]


def shared_with_entries(value: object) -> list:
    """The canonical, non-empty entries of a SharedWith value."""
    if isinstance(value, str):
        parts = value.replace("[", ",").replace("]", ",").split(",")
    elif isinstance(value, (list, tuple, set, frozenset)):
        parts = [
            part
            for part in value
            if isinstance(part, str) and not any(separator in part for separator in "[],")
        ]
    else:
        return []
    entries = [canonical_recipient(part) for part in parts]
    return [entry for entry in entries if entry]


# END shared_with_entries


def _call_visible_to(caller, detail_item):
    """Match the previous listCalls.response.vtl filter: allow if caller is
    owner or listed in SharedWith. Admins see everything.
    """
    if caller["is_admin"]:
        return True

    owner = detail_item.get("Owner") or ""
    # Every stored shape, compared whole entry by entry as getCall compares them:
    # the List shareCall writes, a string set (a Python set here), and the
    # comma-separated or "[a, b]" String of older rows.
    shared_with = shared_with_entries(detail_item.get("SharedWith"))

    identities = {i for i in (caller["username"], caller["email"]) if i}
    if owner in identities:
        return True
    return any(sw in identities for sw in shared_with)


def _batch_get_call_details(table, call_ids, consistent=False):
    """BatchGetItem on `c#<CallId>` detail rows. Handles 100-item batches
    and unprocessed keys retry. ``consistent`` asks for strongly consistent reads.
    """
    if not call_ids:
        return {}

    results = {}
    keys = [{"PK": f"c#{cid}", "SK": f"c#{cid}"} for cid in call_ids]

    # Process in chunks of BATCH_GET_LIMIT
    table_name = table.table_name
    client = boto3.resource("dynamodb").meta.client
    for i in range(0, len(keys), BATCH_GET_LIMIT):
        batch = keys[i : i + BATCH_GET_LIMIT]
        request = {table_name: {"Keys": batch}}
        if consistent:
            request[table_name]["ConsistentRead"] = True
        # Retry unprocessed keys a few times
        for _attempt in range(5):
            response = client.batch_get_item(RequestItems=request)
            for item in response.get("Responses", {}).get(table_name, []):
                pk = item.get("PK", "")
                if pk.startswith("c#"):
                    results[pk[2:]] = item
            unprocessed = response.get("UnprocessedKeys", {}).get(table_name)
            if not unprocessed or not unprocessed.get("Keys"):
                break
            request = {table_name: unprocessed}
    return results


def _merge_list_into_call(list_item, detail):
    """Overlay the call-detail item onto the GSI list-item, keeping from the
    GSI projection any attribute the detail row does not carry.

    IMPORTANT: the ``Call`` type in schema.graphql exposes ``PK`` / ``SK`` but
    NOT ``ListPK`` / ``ListSK``.  The legacy ``listCalls`` VTL returned rows
    directly from the list-tracking table so ``PK`` was ``cls#<date>#s#<shard>``
    and ``SK`` was ``ts#<iso>#id#<CallId>``.  The UI's
    ``use-calls-graphql-api.js`` relies on this and builds the delete / share
    payload as ``{ListPK: c.PK, ListSK: c.SK, ...}``.

    If we let ``detail`` overwrite ``PK`` / ``SK`` here, the UI would submit
    ``ListPK = ListSK = c#<CallId>`` and the ``deleteCall`` VTL would issue a
    ``TransactWriteItems`` with two items targeting the same key, which
    DynamoDB rejects (``TransactionCanceledException``) — the net effect users
    see is that the Delete confirmation modal hangs silently.  We therefore
    always restore the list-row coordinates onto ``PK`` / ``SK`` after the
    merge, and also expose them as ``ListPK`` / ``ListSK`` for any future
    consumer that adds those fields to the schema.
    """
    merged = dict(list_item) if list_item else {}
    if detail:
        merged.update(detail)
    if list_item:
        # Restore list-row coordinates clobbered by the detail overlay so the
        # UI continues to derive ListPK / ListSK correctly from PK / SK.
        list_pk = list_item.get("PK")
        list_sk = list_item.get("SK")
        if list_pk is not None:
            merged["PK"] = list_pk
        if list_sk is not None:
            merged["SK"] = list_sk
        merged["ListPK"] = list_pk
        merged["ListSK"] = list_sk
    return merged


def _sk_bound(iso):
    """Build an SK-format lower/upper bound from an ISO-8601 datetime.

    list-tracking items use SK = "ts#<ISO8601>#id#<CallId>".  Because this is
    lexicographic-sortable, we prefix the ISO value with "ts#" to produce a
    boundary value that DynamoDB can compare against the SK range key.
    """
    return f"ts#{iso}"


def _build_key_condition(start_dt, end_dt):
    base = Key("ItemType").eq(ITEM_TYPE_CALL)
    if start_dt and end_dt:
        # Use "{end}#~" as the upper bound so rows at exactly end_dt are
        # included (SK is `ts#<iso>#id#<CallId>`; "~" sorts after "#").
        return base & Key("SK").between(_sk_bound(start_dt), f"{_sk_bound(end_dt)}#~")
    if start_dt:
        return base & Key("SK").gte(_sk_bound(start_dt))
    if end_dt:
        return base & Key("SK").lte(f"{_sk_bound(end_dt)}#~")
    return base


def handler(event, context):
    """Route to the appropriate field handler."""
    field = (event.get("info") or {}).get("fieldName", "")
    logger.info("Resolver invoked for field: %s", field)
    if field == "listCallsDateRange":
        return list_calls_date_range(event)
    if field == "getCallCount":
        return get_call_count(event)
    raise ValueError(f"Unknown field: {field}")


def _query_list_rows(table, query_kwargs):
    """One TypeDateIndex query; a resume key DynamoDB refuses gets the fixed token error."""
    try:
        return table.query(**query_kwargs)
    except ClientError as e:
        code = e.response.get("Error", {}).get("Code")
        if "ExclusiveStartKey" in query_kwargs and code == "ValidationException":
            logger.warning("GSI query refused the resume key: %s", e)
            raise InvalidPaginationTokenError() from e
        logger.error("GSI query failed: %s", e)
        raise


def list_calls_date_range(event):
    """Paginated GSI query + BatchGetItem enrichment + RBAC filter.

    The nextToken returned is the list-row key of the last meeting in
    ``Calls``, so a page resumes exactly after what the caller has already
    received, and the token holds only coordinates the response itself
    carries (each Call's PK / SK). Rows the caller may not see are read past
    on the server: the loop keeps reading until the page is full, the range
    ends, or the read budget is spent. When the budget is spent with a
    partial page, the token resumes after its last meeting; when it is spent
    before any meeting the caller may see, the request fails with a fixed
    message rather than return a position the caller has not been shown.
    """
    args = event.get("arguments") or {}
    start_dt = args.get("startDateTime")
    end_dt = args.get("endDateTime")
    limit = min(int(args.get("limit") or DEFAULT_PAGE_SIZE), MAX_PAGE_SIZE)

    table_name = os.environ["EVENT_SOURCING_TABLE_NAME"]
    table = dynamodb.Table(table_name)

    caller = _get_caller_identity(event)
    logger.info(
        "Caller: username=%s email=%s groups=%s admin=%s",
        caller["username"],
        caller["email"],
        caller["groups"],
        caller["is_admin"],
    )

    resume_key = _resume_key(args.get("nextToken"), start_dt, end_dt)
    collected = []  # list of enriched Call dicts post-RBAC
    last_returned_key = None
    more_rows = True
    pages = 0
    started = time.monotonic()

    while True:
        if pages and (
            pages >= MAX_LIST_PAGES or time.monotonic() - started >= LIST_READ_BUDGET_SECONDS
        ):
            logger.info("Read budget spent after %d page(s), %d call(s)", pages, len(collected))
            break
        query_kwargs = {
            "IndexName": TYPE_DATE_INDEX,
            "KeyConditionExpression": _build_key_condition(start_dt, end_dt),
            # The first page reads only as many rows as the caller asked for;
            # later pages are read only when rows were left out, so they read
            # the largest page to reach the next visible meeting sooner.
            "Limit": limit if pages == 0 else MAX_PAGE_SIZE,
            "ScanIndexForward": False,  # newest first
        }
        if resume_key:
            query_kwargs["ExclusiveStartKey"] = resume_key

        logger.info("GSI query page %d, resuming=%s", pages, resume_key is not None)
        response = _query_list_rows(table, query_kwargs)
        list_items = response.get("Items", [])
        page_last_key = response.get("LastEvaluatedKey")
        pages += 1
        logger.info(
            "Page %d: %d list items, has-more=%s",
            pages,
            len(list_items),
            page_last_key is not None,
        )

        # Fetch call-detail rows in one batch
        call_ids = [it["CallId"] for it in list_items if it.get("CallId")]
        details = _batch_get_call_details(table, call_ids)
        unread = [call_id for call_id in call_ids if call_id not in details]
        if unread:
            # Read again, strongly consistent, before leaving a row out: an
            # eventually consistent read can miss a record written a moment ago.
            details.update(_batch_get_call_details(table, unread, consistent=True))
            missing = sum(1 for call_id in unread if call_id not in details)
            if missing:
                logger.info("Page %d: %d list row(s) without a meeting record", pages, missing)

        rows_after_cut = False
        for position, list_item in enumerate(list_items):
            call_id = list_item.get("CallId")
            detail = details.get(call_id)
            if not detail:
                # createCall writes the record and this row in one transaction,
                # so a row without a record is one whose meeting is gone: deleted
                # without its list row, or removed by its time to live before
                # the row was. It has nothing to open, so it is not listed.
                logger.debug("Leaving out list row %s: no record", list_item.get("SK"))
                continue
            merged = _merge_list_into_call(list_item, detail)
            if not _call_visible_to(caller, merged):
                continue
            collected.append(merged)
            last_returned_key = _list_row_key(list_item)
            if len(collected) >= limit:
                rows_after_cut = position < len(list_items) - 1
                break

        if len(collected) >= limit:
            # The page is full. Rows after the cut, or a further index page,
            # mean the listing goes on; otherwise it has ended here, and must
            # report no token or the UI's loader would keep asking.
            more_rows = rows_after_cut or page_last_key is not None
            break
        if not page_last_key:
            more_rows = False
            break
        resume_key = page_last_key

    if more_rows and last_returned_key is None:
        raise ListingReadBudgetError()

    result = {
        "Calls": collected,
        "nextToken": _encode_token(last_returned_key) if more_rows else None,
    }
    logger.info(
        "Returning %d calls, nextToken=%s, pages=%d",
        len(result["Calls"]),
        "yes" if result["nextToken"] else "no",
        pages,
    )
    return result


# Non-admin count path caps pages so callers with very broad ranges can't
# force unbounded work.  Each page is up to 1 MB of projected attributes
# (~5-10k items at ~100-200B/row) so 50 pages = ~250k-500k items.
MAX_COUNT_PAGES_NON_ADMIN = 50
# Admin count path uses Select="COUNT" which is much cheaper per page; we
# still cap to prevent runaway pagination on pathological ranges.
MAX_COUNT_PAGES_ADMIN = 500


def get_call_count(event):
    """Count matching list items on the GSI, applying RBAC.

    - Admin callers: uses DynamoDB ``Select="COUNT"`` on the GSI — no
      per-item work, cheap regardless of range size.
    - Non-admin callers: queries the GSI with projected attributes
      (``Owner``, ``SharedWith`` are in the INCLUDE projection so no
      BatchGet is needed) and counts only rows the caller is entitled
      to see.

    The response includes a ``truncated`` flag indicating whether the
    page cap was hit before exhausting the range; clients should display
    something like "500+" in that case.
    """
    args = event.get("arguments") or {}
    start_dt = args.get("startDateTime")
    end_dt = args.get("endDateTime")

    table_name = os.environ["EVENT_SOURCING_TABLE_NAME"]
    table = dynamodb.Table(table_name)

    caller = _get_caller_identity(event)
    key_condition = _build_key_condition(start_dt, end_dt)

    total = 0
    pages = 0
    last_key = None

    if caller["is_admin"]:
        query_kwargs = {
            "IndexName": TYPE_DATE_INDEX,
            "KeyConditionExpression": key_condition,
            "Select": "COUNT",
        }
        while pages < MAX_COUNT_PAGES_ADMIN:
            if last_key:
                query_kwargs["ExclusiveStartKey"] = last_key
            response = table.query(**query_kwargs)
            total += response.get("Count", 0)
            last_key = response.get("LastEvaluatedKey")
            pages += 1
            if not last_key:
                break
    else:
        # Non-admin: need per-row Owner / SharedWith inspection.  The GSI
        # projection already includes both so we don't BatchGet.
        query_kwargs = {
            "IndexName": TYPE_DATE_INDEX,
            "KeyConditionExpression": key_condition,
            "Select": "ALL_PROJECTED_ATTRIBUTES",
        }
        while pages < MAX_COUNT_PAGES_NON_ADMIN:
            if last_key:
                query_kwargs["ExclusiveStartKey"] = last_key
            response = table.query(**query_kwargs)
            for item in response.get("Items", []):
                if _call_visible_to(caller, item):
                    total += 1
            last_key = response.get("LastEvaluatedKey")
            pages += 1
            if not last_key:
                break

    truncated = bool(last_key)
    logger.info(
        "Call count: %d (range=%s..%s, admin=%s, pages=%d, truncated=%s)",
        total,
        start_dt,
        end_dt,
        caller["is_admin"],
        pages,
        truncated,
    )
    return {"count": total, "truncated": truncated}
