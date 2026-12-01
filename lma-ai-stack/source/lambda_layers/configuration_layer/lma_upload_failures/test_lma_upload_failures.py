# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The sentence an uploaded meeting that could not be transcribed is given.

The service's text is classified, never quoted: every answer is one of the
module's own sentences, whatever the text named.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
from botocore.exceptions import ClientError, NoCredentialsError, ParamValidationError

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import lma_upload_failures as uf  # noqa: E402

DOCS = HERE.parents[4] / "docs" / "upload-audio.md"


def service_error(code: str, message: str) -> ClientError:
    return ClientError({"Error": {"Code": code, "Message": message}}, "StartTranscriptionJob")


# Messages in the shape Amazon Transcribe gives them for a failed batch job.
@pytest.mark.parametrize(
    ("failure_reason", "expected"),
    [
        ("The media format provided does not match the detected media format.", uf.FORMAT),
        ("Unsupported media format", uf.FORMAT),
        ("Failed to parse audio file.", uf.FORMAT),
        ("Invalid sample rate for audio file.", uf.FORMAT),
        ("Invalid number of channels: number of channels too large.", uf.FORMAT),
        ("Unable to determine the length of the media file.", uf.FORMAT),
        ("Invalid file size: file size too large. Maximum audio file size is 2GB.", uf.SIZE),
        ("Invalid audio duration: audio file is too long.", uf.DURATION),
        ("Unable to access the S3 URI s3://bucket/lma-uploads-pending/x/y.mp3", uf.ACCESS),
        ("Language identification failed: no language was identified.", uf.LANGUAGE_NOT_IDENTIFIED),
        ("The requested language is not supported for this feature.", uf.LANGUAGE),
        # Identification of something other than the language.
        ("Channel identification failed.", uf.FAILED),
        ("Speaker identification failed.", uf.FAILED),
        ("Something nobody has seen before.", uf.FAILED),
        ("", uf.FAILED),
        (None, uf.FAILED),
    ],
)
def test_a_failed_job_is_given_the_sentence_for_its_reason(failure_reason, expected) -> None:
    assert uf.job_failure_reason(failure_reason) == expected


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            service_error(
                "BadRequestException",
                "1 validation error detected: Value 'xx-XX' at 'languageCode' failed to satisfy "
                "constraint",
            ),
            uf.LANGUAGE,
        ),
        (service_error("BadRequestException", "Invalid media format for the job."), uf.FORMAT),
        (
            service_error(
                "AccessDeniedException",
                "User: arn:aws:sts::123456789012:assumed-role/x is not authorized",
            ),
            uf.ACCESS,
        ),
        (service_error("BadRequestException", "BadRequest"), uf.NOT_STARTED),
        # A request parameter's validation message is not about the file.
        (
            service_error(
                "BadRequestException",
                "Value at 'transcriptionJobName' failed to satisfy constraint: Member must "
                "have length less than or equal to 200",
            ),
            uf.NOT_STARTED,
        ),
        (
            service_error("BadRequestException", "Member must have size at most 64"),
            uf.NOT_STARTED,
        ),
        # botocore's own errors describe the request, not the file.
        (ParamValidationError(report="Invalid length for parameter X"), uf.NOT_STARTED),
        (NoCredentialsError(), uf.NOT_STARTED),
        (ValueError("CallId 'a b' is not a valid TranscriptionJobName"), uf.NOT_STARTED),
    ],
)
def test_a_job_that_could_not_start_is_given_the_sentence_for_its_error(error, expected) -> None:
    assert uf.start_failure_reason(error) == expected


def test_an_error_left_for_retries_until_the_last_attempt_reads_as_busy() -> None:
    error = service_error("LimitExceededException", "too many jobs")
    assert uf.start_failure_reason(error, retryable=True) == uf.BUSY


def test_the_service_text_is_never_quoted() -> None:
    """Whatever the error names -- an ARN, a bucket, a parameter -- the answer is
    one of the module's sentences."""
    texts = [
        "arn:aws:kms:us-east-1:123456789012:key/abc access denied",
        "s3://lma-recordings-bucket/lma-uploads-pending/call/file.mp3 format",
        "Value 'xx-XX' at 'languageCode'",
    ]
    for text in texts:
        assert uf.job_failure_reason(text) in uf.USER_MESSAGES
        assert uf.start_failure_reason(service_error("BadRequestException", text)) in (
            uf.USER_MESSAGES
        )


def test_every_sentence_is_short_and_ends_as_a_sentence() -> None:
    for sentence in uf.USER_MESSAGES:
        assert len(sentence) <= 160, sentence
        assert sentence.endswith("."), sentence
        assert "arn:" not in sentence and "s3://" not in sentence


def test_the_upload_page_lists_every_sentence() -> None:
    """docs/upload-audio.md says what each reason means and what to do."""
    text = " ".join(DOCS.read_text(encoding="utf-8").split())
    missing = [sentence for sentence in uf.USER_MESSAGES if sentence not in text]
    assert not missing, missing
