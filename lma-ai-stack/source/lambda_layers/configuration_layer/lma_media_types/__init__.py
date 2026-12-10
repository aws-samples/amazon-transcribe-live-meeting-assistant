# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The media types a meeting recording is accepted, stored and served as.

One list, read by three places:

- ``createUploadMeeting`` accepts an upload only when its content type is one
  of ``CONTENT_TYPE_MEDIA_FORMATS``, and keys it with the format it names.
- The upload finalizer stores the promoted recording with the content type of
  that format (``stored_content_type``) and no other metadata.
- Every signer of a recording link sets the response's Content-Type and
  Content-Disposition itself (``recording_response_headers``), from the key's
  extension, rather than serving whatever the object holds.
"""

from __future__ import annotations

import posixpath
import re
from typing import Optional, Tuple
from urllib.parse import quote

#: The media formats Amazon Transcribe accepts as StartTranscriptionJob's
#: MediaFormat, which are the formats an uploaded recording may have.
SUPPORTED_MEDIA_FORMATS = frozenset({"mp3", "mp4", "wav", "flac", "ogg", "amr", "webm", "m4a"})

#: The content types an upload is accepted with, and the format each names.
#: Browsers report the same format under several types.
CONTENT_TYPE_MEDIA_FORMATS = {
    "audio/mpeg": "mp3",
    "audio/mp3": "mp3",
    "audio/mpeg3": "mp3",
    "audio/x-mpeg-3": "mp3",
    "audio/mp4": "m4a",
    "audio/m4a": "m4a",
    "audio/x-m4a": "m4a",
    "video/mp4": "mp4",
    # A QuickTime movie (.mov) is the MPEG-4 file family: Amazon Transcribe
    # transcribes it as mp4.
    "video/quicktime": "mp4",
    "audio/wav": "wav",
    "audio/wave": "wav",
    "audio/x-wav": "wav",
    "audio/vnd.wave": "wav",
    "audio/flac": "flac",
    "audio/x-flac": "flac",
    "audio/ogg": "ogg",
    "audio/opus": "ogg",
    "video/ogg": "ogg",
    "audio/amr": "amr",
    "audio/webm": "webm",
    "video/webm": "webm",
}

#: The file name extensions an upload is accepted with, and the format each
#: names: each supported format's own, and ``mov`` for a QuickTime movie.
EXTENSION_MEDIA_FORMATS = {**{fmt: fmt for fmt in SUPPORTED_MEDIA_FORMATS}, "mov": "mp4"}

#: The content type a recording of each format is stored and served with, for
#: the formats an upload can have and the ones live recordings are written in.
FORMAT_CONTENT_TYPES = {
    "mp3": "audio/mpeg",
    "mp4": "video/mp4",
    "m4a": "audio/mp4",
    "wav": "audio/wav",
    "flac": "audio/flac",
    "ogg": "audio/ogg",
    "amr": "audio/amr",
    "webm": "video/webm",
}

#: The content type a recording link serves a file of any other extension with.
GENERIC_CONTENT_TYPE = "application/octet-stream"


def base_content_type(content_type: object) -> str:
    """The media type without parameters, lower case: ``audio/webm`` for
    ``"Audio/WebM; codecs=opus"``; empty for anything not a string."""
    if not isinstance(content_type, str):
        return ""
    return content_type.split(";", 1)[0].strip().lower()


def media_format_for_extension(extension: object) -> Optional[str]:
    """The media format a file name extension names (``mp4`` for ``MOV``), or
    None when the extension is not one an upload is accepted with."""
    if not isinstance(extension, str):
        return None
    return EXTENSION_MEDIA_FORMATS.get(extension.strip().lower())


def media_format_for(content_type: object) -> Optional[str]:
    """The media format an accepted content type names, or None when the type
    is not one an upload is accepted with."""
    return CONTENT_TYPE_MEDIA_FORMATS.get(base_content_type(content_type))


def stored_content_type(media_format: str, requested: object = None) -> str:
    """The content type a recording of ``media_format`` is stored with: the
    upload's own type when it is an accepted type naming that format, else the
    format's usual type."""
    requested_type = base_content_type(requested)
    if CONTENT_TYPE_MEDIA_FORMATS.get(requested_type) == media_format:
        return requested_type
    return FORMAT_CONTENT_TYPES.get(media_format, GENERIC_CONTENT_TYPE)


def _extension(key: str) -> str:
    name = posixpath.basename(key or "")
    return name.rsplit(".", 1)[-1].lower() if "." in name else ""


def recording_response_headers(key: str) -> Tuple[str, str]:
    """The (ResponseContentType, ResponseContentDisposition) a link to the
    recording at ``key`` is signed with.

    The type follows the key's extension; any other extension is served as
    ``application/octet-stream``. The disposition is ``inline``, so the player
    can play it, and names the file as the key does: the plain ``filename`` in
    printable ASCII without quotes or backslashes, ``filename*`` exactly.
    """
    content_type = FORMAT_CONTENT_TYPES.get(_extension(key), GENERIC_CONTENT_TYPE)
    name = posixpath.basename(key or "") or "recording"
    plain = re.sub(r'[^\x20-\x7e]|["\\]', "_", name).strip() or "recording"
    disposition = f"inline; filename=\"{plain}\"; filename*=UTF-8''{quote(name, safe='')}"
    return content_type, disposition


def recording_get_params(bucket: str, key: str) -> dict:
    """The get_object parameters a recording link is signed with."""
    content_type, disposition = recording_response_headers(key)
    return {
        "Bucket": bucket,
        "Key": key,
        "ResponseContentType": content_type,
        "ResponseContentDisposition": disposition,
    }
