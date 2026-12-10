#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""AppSync resolver for ``Query.getVideoKeyframes``: a meeting's key frames, with
short-lived links to their images.

The frames are items under the meeting (``kf#<CallId>``, written by the call
event processor); their images are private objects in the recordings bucket.
This answers the same callers ``getCall`` answers -- an Admin, the meeting's
owner, somebody it is shared with, or a backend role signing with IAM -- and for
them signs a GET for each image, so the people who can read the transcript can
see the pictures without the browser's identity being given read access to the
bucket. See docs/meeting-video.md.

``frameId`` returns that one frame, and ``frameIds`` the frames it names, up to
:data:`MAX_FRAME_IDS`, in the order named and leaving out any that do not
exist: the meeting summary reads every slide it shows in one request, and the
meeting page's chat every frame an answer refers to.

A link is signed only for an object in this deployment's recordings bucket under
the meeting's own key-frame folder, the folder meeting deletion removes; a
stored URL pointing anywhere else is returned unsigned.
"""

from __future__ import annotations

import base64
import binascii
import json
import logging
import os
import re
import time
from typing import Any, Dict, List, Literal, Mapping, Optional
from urllib.parse import unquote, urlparse

import boto3
from botocore.config import Config as BotoCoreConfig
from botocore.exceptions import ClientError

# Stdlib logging rather than aws_lambda_powertools: this function carries no
# layer and uses the runtime's own boto3.
LOGGER = logging.getLogger()
LOGGER.setLevel(os.environ.get("LOG_LEVEL", "INFO"))

CLIENT_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 3})
REGION = os.environ.get("AWS_REGION", "us-east-1")
DYNAMODB = boto3.client("dynamodb", config=CLIENT_CONFIG)
EVENT_SOURCING_TABLE = os.environ.get("EVENT_SOURCING_TABLE", "")
RECORDINGS_BUCKET = os.environ.get("RECORDINGS_BUCKET", "")
KEYFRAMES_PREFIX = os.environ.get("KEYFRAMES_PREFIX", "lma-video-keyframes/")
ADMIN_GROUP = os.environ.get("ADMIN_GROUP", "Admin")
LINK_SECONDS = int(os.environ.get("LINK_SECONDS", "3600"))

DEFAULT_LIMIT = 100
MAX_LIMIT = 500
#: The most frames one ``frameIds`` request reads: one BatchGetItem's limit.
MAX_FRAME_IDS = 100
#: Rounds of BatchGetItem for the keys DynamoDB leaves unprocessed under load,
#: and the wait before the second, doubling for each one after.
BATCH_ATTEMPTS = 4
RETRY_BASE_SECONDS = 0.05
FRAME_ID = re.compile(r"^[A-Za-z0-9_-]{1,64}$")
#: The longest frame id a page token may name, as the call event processor stores them.
MAX_TOKEN_FRAME_ID = 64


def _s3_client(addressing_style: Literal["virtual", "path"]) -> Any:
    """SigV4 links on the deployment's regional endpoint, in its partition."""
    return boto3.client(
        "s3",
        region_name=REGION,
        config=BotoCoreConfig(
            signature_version="s3v4",
            s3={"addressing_style": addressing_style, "us_east_1_regional_endpoint": "regional"},
            retries={"mode": "adaptive", "max_attempts": 3},
        ),
    )


# Virtual-hosted links, except for a bucket whose name has dots: that name does
# not match S3's TLS certificate as a host name, so its links are path-style.
S3 = _s3_client("path" if "." in RECORDINGS_BUCKET else "virtual")


class ForbiddenError(Exception):
    """The caller may not see the meeting."""


class BadRequestError(Exception):
    """An argument that cannot be used."""


def posixify_filename(filename: str) -> str:
    """The folder name producers use for a meeting; the same rule as meeting deletion."""
    name = re.sub(r"[^a-zA-Z0-9_.]", "_", filename)
    name = re.sub(r"^_+", "", name)
    return re.sub(r"_+$", "", name)


def key_in_folder(key: Any, folder: str) -> bool:
    """True when ``key`` names an object inside ``folder``, a prefix ending in "/".

    The rule is applied to the key's "/"-separated segments: every segment must
    be non-empty and neither "." nor "..". A meeting's folder name is its CallId
    made safe as a file name, which keeps dots, so a run of dots inside a
    segment is part of a name and is accepted. The same helper is copied into
    each function that checks such a key; lma-ai-stack/test/
    test_key_in_folder_copies_agree.py keeps the copies identical.
    """
    if not isinstance(key, str) or not folder.endswith("/") or not key.startswith(folder):
        return False
    return all(segment not in ("", ".", "..") for segment in key.split("/"))


def caller_of(event: Mapping[str, Any]) -> Dict[str, Any]:
    """Who is asking, from the AppSync ``identity`` block only.

    The rule ``getCall``'s resolver applies, as call_cost_resolver reads it: a
    request signed with IAM by one of LMA's own roles carries an assumed-role
    ``userArn`` and no user-pool claims, and is the backend.
    """
    identity = event.get("identity") or {}
    claims = identity.get("claims") or {}
    groups = claims.get("cognito:groups") or identity.get("groups") or []
    if isinstance(groups, str):
        groups = [g.strip() for g in groups.split(",") if g.strip()]
    user_arn = str(identity.get("userArn") or "")
    return {
        "username": str(identity.get("username") or ""),
        "subject": claims.get("sub") or identity.get("sub") or "",
        "is_admin": ADMIN_GROUP in groups,
        "is_backend": not claims and ":assumed-role/" in user_arn,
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


def require_call_access(caller: Mapping[str, Any], call_id: str) -> None:
    """The ``getCall`` rule: Admin, owner, shared-with, or the backend.

    call_cost_resolver has an identical copy of this check (each function is
    packaged on its own); keep the two the same. SharedWith is
    read as a list, which is how meeting sharing writes it, as a string set, and
    as the comma-separated or "[a, b]" string a meeting created shared carries.
    """
    if caller["is_admin"] or caller["is_backend"]:
        return
    response = DYNAMODB.get_item(
        TableName=EVENT_SOURCING_TABLE,
        Key={"PK": {"S": f"c#{call_id}"}, "SK": {"S": f"c#{call_id}"}},
        ProjectionExpression="#o, SharedWith",
        ExpressionAttributeNames={"#o": "Owner"},
    )
    item = response.get("Item") or {}
    owner = (item.get("Owner") or {}).get("S", "")
    shared_raw = item.get("SharedWith") or {}
    shared = shared_with_entries(
        shared_raw.get("S") or shared_raw.get("SS") or [v.get("S") for v in shared_raw.get("L", [])]
    )
    username = caller["username"]
    if username and (owner == username or username in shared):
        return
    # The same answer for a meeting that does not exist as for one the caller
    # may not see, so the field cannot be used to test which meetings exist.
    LOGGER.info("refused key frames of %s to %s", call_id, caller["subject"] or "(none)")
    raise ForbiddenError("Unauthorized: you do not have access to this meeting")


def object_key(url: Any, call_id: str) -> Optional[str]:
    """The key of a stored image URL, when it is in this meeting's key-frame folder."""
    if not isinstance(url, str) or not RECORDINGS_BUCKET:
        return None
    parsed = urlparse(url)
    if parsed.scheme != "https" or not parsed.hostname:
        return None
    # The whole bucket name, which may itself contain dots, ahead of the S3
    # host: https://<bucket>.s3.<region>.<suffix>/<key>, as the producers write.
    if not parsed.hostname.startswith(f"{RECORDINGS_BUCKET}.s3."):
        return None
    key = unquote(parsed.path.lstrip("/"))
    folder = f"{KEYFRAMES_PREFIX}{posixify_filename(call_id)}/"
    if not key_in_folder(key, folder):
        return None
    return key


def sign(key: Optional[str]) -> Optional[str]:
    if key is None:
        return None
    return S3.generate_presigned_url(
        "get_object",
        Params={"Bucket": RECORDINGS_BUCKET, "Key": key},
        ExpiresIn=LINK_SECONDS,
    )


def _value(attr: Mapping[str, Any]) -> Any:
    """One DynamoDB attribute value, for the scalar types a key frame item holds."""
    if "S" in attr:
        return attr["S"]
    if "N" in attr:
        number = float(attr["N"])
        return int(number) if number.is_integer() and "." not in attr["N"] else number
    if "BOOL" in attr:
        return attr["BOOL"]
    if "NULL" in attr:
        return None
    if "SS" in attr:
        return list(attr["SS"])
    if "L" in attr:
        return [_value(v) for v in attr["L"]]
    return None


FIELDS = (
    "PK",
    "SK",
    "CreatedAt",
    "UpdatedAt",
    "ExpiresAfter",
    "CallId",
    "FrameId",
    "Timestamp",
    "VideoOffset",
    "ImageUrl",
    "ThumbnailUrl",
    "Width",
    "Height",
    "Source",
    "ShareDetected",
    "ChangeScore",
    "SlideText",
    "ContentKind",
    "Title",
    "DuplicateOf",
    "Owner",
    "SharedWith",
)


def to_keyframe(item: Mapping[str, Any], call_id: str) -> Dict[str, Any]:
    """One item in the ``VideoKeyframe`` GraphQL shape, with signed image links."""
    frame = {name: _value(item[name]) for name in FIELDS if name in item}
    shared = frame.get("SharedWith")
    if isinstance(shared, list):
        # The type is a String, as on the call and the transcript segments.
        frame["SharedWith"] = ", ".join(str(s) for s in shared)
    frame["ImageSignedUrl"] = sign(object_key(frame.get("ImageUrl"), call_id))
    frame["ThumbnailSignedUrl"] = sign(object_key(frame.get("ThumbnailUrl"), call_id))
    return frame


def encode_token(last_key: Optional[Mapping[str, Any]]) -> Optional[str]:
    if not last_key:
        return None
    return base64.urlsafe_b64encode(json.dumps(last_key).encode()).decode()


def decode_token(token: Optional[str], call_id: str) -> Optional[Dict[str, Any]]:
    if not token:
        return None
    try:
        key = json.loads(base64.urlsafe_b64decode(token.encode()))
    except (binascii.Error, ValueError, UnicodeDecodeError) as error:
        raise BadRequestError("nextToken is not valid") from error
    if not isinstance(key, dict) or key.get("PK") != {"S": f"kf#{call_id}"}:
        raise BadRequestError("nextToken is not valid for this meeting")
    sort_key = key.get("SK")
    if not isinstance(sort_key, dict) or not isinstance(sort_key.get("S"), str):
        raise BadRequestError("nextToken is not valid")
    # A token this resolver answered names a frame: "f#" and a frame id of at
    # most MAX_TOKEN_FRAME_ID characters (keyframe_input.MAX_FRAME_ID_LENGTH).
    frame_part = sort_key["S"][len("f#") :]
    if not sort_key["S"].startswith("f#") or not frame_part or len(frame_part) > MAX_TOKEN_FRAME_ID:
        raise BadRequestError("nextToken is not valid")
    return {"PK": key["PK"], "SK": {"S": sort_key["S"]}}


def frames_by_id(call_id: str, frame_ids: Any) -> List[Dict[str, Any]]:
    """The named frames of the meeting, in the order named, each once.

    A frame that does not exist is left out. Keys DynamoDB leaves unprocessed are
    asked for again, a few times; any still left are logged and left out, which
    the summary shows as the slide's text, as for a frame that is gone.
    """
    if not isinstance(frame_ids, list) or not all(
        isinstance(frame_id, str) and FRAME_ID.match(frame_id) for frame_id in frame_ids
    ):
        raise BadRequestError("frameIds must be a list of frame ids")
    wanted = list(dict.fromkeys(frame_ids))
    if len(wanted) > MAX_FRAME_IDS:
        raise BadRequestError(f"frameIds names more than {MAX_FRAME_IDS} frames")
    if not wanted:
        return []
    found: Dict[str, Mapping[str, Any]] = {}
    request: Dict[str, Any] = {
        EVENT_SOURCING_TABLE: {
            "Keys": [
                {"PK": {"S": f"kf#{call_id}"}, "SK": {"S": f"f#{frame_id}"}} for frame_id in wanted
            ]
        }
    }
    for attempt in range(BATCH_ATTEMPTS):
        if attempt:
            # Keys are left unprocessed mostly under throttling, so wait a little
            # longer each round before asking again: 50, 100, 200 ms.
            time.sleep(RETRY_BASE_SECONDS * 2 ** (attempt - 1))
        response = DYNAMODB.batch_get_item(RequestItems=request)
        for found_item in response.get("Responses", {}).get(EVENT_SOURCING_TABLE, []):
            found[found_item["SK"]["S"][len("f#") :]] = found_item
        request = response.get("UnprocessedKeys") or {}
        if not request:
            break
    if request:
        LOGGER.warning(
            "%d key frames of %s were not read after %d attempts",
            len(request.get(EVENT_SOURCING_TABLE, {}).get("Keys", [])),
            call_id,
            BATCH_ATTEMPTS,
        )
    return [to_keyframe(found[frame_id], call_id) for frame_id in wanted if frame_id in found]


def get_video_keyframes(arguments: Mapping[str, Any]) -> Dict[str, Any]:
    """A page of the meeting's key frames in time order."""
    call_id = arguments.get("callId")
    if not isinstance(call_id, str) or not call_id:
        raise BadRequestError("callId is required")
    limit = arguments.get("limit")
    if limit is None:
        limit = DEFAULT_LIMIT
    if not isinstance(limit, int) or isinstance(limit, bool):
        raise BadRequestError("limit must be a whole number")
    limit = max(1, min(MAX_LIMIT, limit))
    after = arguments.get("afterFrameId")
    if after is not None and (not isinstance(after, str) or not FRAME_ID.match(after)):
        raise BadRequestError("afterFrameId is not a frame id")
    frame_id = arguments.get("frameId")
    frame_ids = arguments.get("frameIds")
    if frame_ids is not None:
        if frame_id is not None:
            raise BadRequestError("give frameId or frameIds, not both")
        return {"VideoKeyframes": frames_by_id(call_id, frame_ids), "nextToken": None}
    if frame_id is not None:
        if not isinstance(frame_id, str) or not FRAME_ID.match(frame_id):
            raise BadRequestError("frameId is not a frame id")
        found = DYNAMODB.get_item(
            TableName=EVENT_SOURCING_TABLE,
            Key={"PK": {"S": f"kf#{call_id}"}, "SK": {"S": f"f#{frame_id}"}},
        ).get("Item")
        return {"VideoKeyframes": [to_keyframe(found, call_id)] if found else [], "nextToken": None}

    query: Dict[str, Any] = {
        "TableName": EVENT_SOURCING_TABLE,
        "ScanIndexForward": True,
        "Limit": limit,
        "ExpressionAttributeValues": {":pk": {"S": f"kf#{call_id}"}},
    }
    if after:
        query["KeyConditionExpression"] = "PK = :pk AND SK > :after"
        query["ExpressionAttributeValues"][":after"] = {"S": f"f#{after}"}
    else:
        query["KeyConditionExpression"] = "PK = :pk"
    start = decode_token(arguments.get("nextToken"), call_id)
    if start:
        query["ExclusiveStartKey"] = start

    try:
        response = DYNAMODB.query(**query)
    except ClientError as error:
        # A start key DynamoDB refuses is answered as the token it came from;
        # the store's own text is logged, not returned.
        code = error.response.get("Error", {}).get("Code")
        if start and code == "ValidationException":
            LOGGER.info("refused a nextToken for key frames of %s: %s", call_id, error)
            raise BadRequestError("nextToken is not valid") from error
        raise
    frames = [to_keyframe(item, call_id) for item in response.get("Items", [])]
    return {"VideoKeyframes": frames, "nextToken": encode_token(response.get("LastEvaluatedKey"))}


def handler(event: Dict[str, Any], _context: Any) -> Dict[str, Any]:
    """AppSync Lambda resolver entry point (``callCostLambda.js``-style payload)."""
    field = ((event.get("info") or {}).get("fieldName")) or ""
    arguments = event.get("arguments") or {}
    if field != "getVideoKeyframes":
        raise BadRequestError(f"unsupported field {field}")
    call_id = arguments.get("callId")
    if not isinstance(call_id, str) or not call_id:
        raise BadRequestError("callId is required")
    require_call_access(caller_of(event), call_id)
    return get_video_keyframes(arguments)
