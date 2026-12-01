# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Why an uploaded meeting could not be transcribed, in words for the meeting page.

An uploaded recording is transcribed by an Amazon Transcribe batch job. When the
job cannot be started (``upload_meeting_processor``) or fails once it has
started (``upload_meeting_finalizer``), the meeting is ended and its record's
``FailureReason`` says why, in one of the short sentences below. The meeting
page shows it to everyone who can read the meeting.

The sentence is chosen from the error code and the service's message, and never
quotes them: the service's text can name buckets, object keys, key ARNs and
request parameters, and it is written for an operator rather than for the person
who uploaded the file. The service's text is still kept, for an operator, as the
``ErrorMessage`` of the meeting's ``uj#<callId>`` UploadJob item and in the two
functions' logs.

Pure Python with no dependencies, so any function that attaches this layer can
import it, and tests can put the layer directory on ``sys.path``.
"""

from __future__ import annotations

from typing import Any, Optional

#: The sentences a meeting's FailureReason can hold. docs/upload-audio.md lists
#: them, with what to do about each.
FORMAT = "The file is not in an audio or video format Amazon Transcribe supports, or it is damaged."
SIZE = "The file is larger than Amazon Transcribe accepts (2 GB)."
DURATION = "The recording is too short or too long for Amazon Transcribe (at most 4 hours)."
LANGUAGE = (
    "The transcription language could not be used for this file. Check the language "
    "settings and upload the file again."
)
LANGUAGE_NOT_IDENTIFIED = (
    "Amazon Transcribe could not identify the language spoken in the file. Choose its "
    "language and upload the file again."
)
ACCESS = (
    "Amazon Transcribe could not read the uploaded file. An administrator can find the "
    "details in the upload functions' logs."
)
BUSY = "Amazon Transcribe was too busy to start transcribing the file. Upload the file again later."
TRANSCRIPT_UNREADABLE = "The transcript could not be read once transcription had finished."
NOT_STARTED = "Amazon Transcribe could not start transcribing the file."
FAILED = "Amazon Transcribe could not transcribe the file."

USER_MESSAGES = frozenset(
    {
        FORMAT,
        SIZE,
        DURATION,
        LANGUAGE,
        LANGUAGE_NOT_IDENTIFIED,
        ACCESS,
        BUSY,
        TRANSCRIPT_UNREADABLE,
        NOT_STARTED,
        FAILED,
    }
)

#: StartTranscriptionJob error codes of a request the service refused to make
#: on the stack's behalf.
_ACCESS_CODES = frozenset(
    {"AccessDeniedException", "AccessDenied", "KMSAccessDeniedException", "UnauthorizedOperation"}
)

#: A job's failure to identify the language, tried ahead of _RULES for a job that
#: started, when the text also names the language (identification can be of other
#: things, such as channels). At the start, the same words name a language
#: setting that could not be used, which LANGUAGE says.
_NOT_IDENTIFIED_WORDS = ("identify the language", "identification", "identified")

#: The words of the service's text that choose a sentence, tried in this order:
#: the first rule with a word in the text wins. The media format before the
#: duration, because a file whose length cannot be read is a damaged file. The
#: size and duration rules name whole phrases: a request parameter's validation
#: message speaks of a "length" or "size" too, and is not about the file.
_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    (LANGUAGE, ("language",)),
    (ACCESS, ("access", "permission", "s3 uri", "kms", "forbidden", "not authorized")),
    (
        FORMAT,
        (
            "media format",
            "format",
            "sample rate",
            "channels",
            "parse",
            "corrupt",
            "codec",
            "decode",
            "unsupported",
            "media file",
        ),
    ),
    (SIZE, ("file size", "too large")),
    (DURATION, ("duration", "too short", "too long")),
)


def _classified(text: str) -> Optional[str]:
    lowered = (text or "").lower()
    for sentence, words in _RULES:
        if any(word in lowered for word in words):
            return sentence
    return None


def _service_error(error: Any) -> Optional[tuple[str, str]]:
    """The code and message of an answer from the service (a botocore ClientError).

    None for anything else -- an error botocore raised without asking the service,
    or one raised before the request -- whose text describes the request, not the
    file, and is not classified.
    """
    response = getattr(error, "response", None)
    if not isinstance(response, dict):
        return None
    details = response.get("Error") or {}
    return str(details.get("Code") or ""), str(details.get("Message") or "")


def start_failure_reason(error: Any, retryable: bool = False) -> str:
    """The FailureReason of a meeting whose transcription job could not be started.

    ``error`` is what StartTranscriptionJob (or the processor before it) raised.
    ``retryable`` says the processor would have retried it -- throttling, the
    account's quota of concurrent jobs, a service or connection failure -- and
    the meeting is ended only because this was the last attempt.
    """
    if retryable:
        return BUSY
    service_error = _service_error(error)
    if service_error is None:
        return NOT_STARTED
    code, message = service_error
    if code in _ACCESS_CODES:
        return ACCESS
    return _classified(message) or NOT_STARTED


def job_failure_reason(failure_reason: Optional[str]) -> str:
    """The FailureReason of a meeting whose transcription job failed after it started.

    ``failure_reason`` is the job's own FailureReason, as the Transcribe Job State
    Change event carries it.
    """
    text = (failure_reason or "").lower()
    if "language" in text and any(word in text for word in _NOT_IDENTIFIED_WORDS):
        return LANGUAGE_NOT_IDENTIFIED
    return _classified(text) or FAILED
