# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the media types a recording is accepted, stored and served as."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import lma_media_types as media_types  # noqa: E402 -- the layer, on sys.path above


@pytest.mark.parametrize(
    ("content_type", "media_format"), sorted(media_types.CONTENT_TYPE_MEDIA_FORMATS.items())
)
def test_every_accepted_content_type_names_a_supported_format(content_type, media_format):
    assert media_format in media_types.SUPPORTED_MEDIA_FORMATS
    assert media_types.media_format_for(content_type) == media_format


def test_every_supported_format_has_a_stored_content_type():
    assert set(media_types.FORMAT_CONTENT_TYPES) == set(media_types.SUPPORTED_MEDIA_FORMATS)
    for media_format, content_type in media_types.FORMAT_CONTENT_TYPES.items():
        assert media_types.CONTENT_TYPE_MEDIA_FORMATS[content_type] == media_format


@pytest.mark.parametrize(
    "content_type",
    [
        "audio/mpeg",
        "audio/mp3",
        "audio/mp4",
        "audio/x-m4a",
        "audio/wav",
        "audio/x-wav",
        "audio/webm",
        "video/mp4",
        "video/webm",
        "audio/flac",
        "audio/ogg",
    ],
)
def test_common_browser_media_types_are_accepted(content_type):
    assert media_types.media_format_for(content_type) is not None


@pytest.mark.parametrize(
    "content_type",
    ["audio/x-weird", "audio/aac", "text/html", "audio/", "", None, 7],
)
def test_other_content_types_name_no_format(content_type):
    assert media_types.media_format_for(content_type) is None


def test_parameters_and_case_are_ignored():
    assert media_types.base_content_type(" Audio/WebM; codecs=opus ") == "audio/webm"
    assert media_types.media_format_for("Audio/WebM; codecs=opus") == "webm"


@pytest.mark.parametrize(
    ("media_format", "requested", "stored"),
    [
        ("wav", "audio/x-wav", "audio/x-wav"),
        ("m4a", "audio/mp4", "audio/mp4"),
        ("mp3", "audio/wav", "audio/mpeg"),
        ("mp4", None, "video/mp4"),
        ("bin", "audio/wav", "application/octet-stream"),
    ],
)
def test_stored_content_type_matches_the_format(media_format, requested, stored):
    assert media_types.stored_content_type(media_format, requested) == stored


@pytest.mark.parametrize(
    ("key", "content_type"),
    [
        ("lma-audio-recordings/m1.wav", "audio/wav"),
        ("lma-audio-recordings/m1.MP3", "audio/mpeg"),
        ("lma-video-recordings/m1_2026.mp4", "video/mp4"),
        ("lma-video-recordings/m1.webm", "video/webm"),
        ("lma-audio-recordings/m1.html", "application/octet-stream"),
        ("lma-audio-recordings/m1", "application/octet-stream"),
    ],
)
def test_recording_response_type_follows_the_key_extension(key, content_type):
    assert media_types.recording_response_headers(key)[0] == content_type


def test_recording_response_disposition_is_inline_and_names_the_key():
    _, disposition = media_types.recording_response_headers('lma-audio-recordings/a "b"\\é.wav')
    assert disposition == (
        "inline; filename=\"a _b___.wav\"; filename*=UTF-8''a%20%22b%22%5C%C3%A9.wav"
    )


def test_recording_get_params_set_both_response_headers():
    params = media_types.recording_get_params("bucket", "lma-audio-recordings/m1.wav")
    assert params == {
        "Bucket": "bucket",
        "Key": "lma-audio-recordings/m1.wav",
        "ResponseContentType": "audio/wav",
        "ResponseContentDisposition": ("inline; filename=\"m1.wav\"; filename*=UTF-8''m1.wav"),
    }


def test_a_quicktime_movie_is_accepted_as_mp4():
    """Amazon Transcribe transcribes a QuickTime movie as mp4, so a .mov upload
    is accepted under its own type and its extension, and keyed as mp4."""
    assert media_types.media_format_for("video/quicktime") == "mp4"
    assert media_types.media_format_for_extension("MOV") == "mp4"
    assert media_types.media_format_for_extension("mov") == "mp4"


@pytest.mark.parametrize("extension", sorted(media_types.SUPPORTED_MEDIA_FORMATS))
def test_each_supported_format_names_itself_as_an_extension(extension):
    assert media_types.media_format_for_extension(extension) == extension


@pytest.mark.parametrize("extension", ["aac", "txt", "", None, 3])
def test_other_extensions_name_no_format(extension):
    assert media_types.media_format_for_extension(extension) is None
