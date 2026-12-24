#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""The meeting assistant's get_meeting_frames tool.

What has to hold: the frames a question is about are chosen by its wording
(the last few, a range, a moment); each comes with what was said while it was
on screen; the pictures go to the model only when it reads images, at most a
few at a time; image markdown is offered only where the answer can display it;
a meeting without frames is said to have none; and the pictures sent are
counted for the cost estimate.
"""

from __future__ import annotations

import os
from typing import Any, Dict, List

import pytest

os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

import meeting_frames  # noqa: E402
import strands_stand_in  # noqa: E402 -- scripts/testing, on the path via conftest.py
import strands_meeting_assist_function as handler_module  # noqa: E402


def frame(seconds: float, frame_id: str | None = None) -> Dict[str, Any]:
    fid = frame_id or f"{int(seconds * 1000):010d}-ab12cd"
    return {
        "FrameId": fid,
        "Timestamp": seconds,
        "ImageSignedUrl": f"https://bucket.s3.amazonaws.com/{fid}.jpg?X-Amz-Signature=x",
    }


FRAMES = [frame(30), frame(95), frame(240), frame(600)]
SEGMENTS = [
    {"StartTime": 31, "Speaker": "Alice", "Channel": "CALLER", "Transcript": "This is the budget slide."},
    {"StartTime": 100, "Speaker": "Bob", "Channel": "CALLER", "Transcript": "Hiring is next."},
    {"StartTime": 250, "Speaker": "Assistant", "Channel": "AGENT_ASSISTANT", "Transcript": "Noted."},
]

# ── times ───────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "text, seconds",
    [("12:30", 750), ("1:02:03", 3723), ("754", 754), ("754s", 754), (" [05:07] ", 307), (90, 90.0)],
)
def test_meeting_times_are_read_in_the_forms_people_use(text, seconds):
    assert meeting_frames.parse_meeting_time(text) == seconds


@pytest.mark.parametrize("text", ["", None, "soon", "12:3", "-5", True])
def test_anything_else_is_no_time(text):
    assert meeting_frames.parse_meeting_time(text) is None


# ── choosing frames ─────────────────────────────────────────────────────────


def ids(selected):
    return [f["Timestamp"] for f, _ in selected]


def test_the_last_frames_are_the_most_recent_with_when_each_left_the_screen():
    selected = meeting_frames.select_frames(FRAMES, last=2)
    assert ids(selected) == [240, 600]
    assert [until for _, until in selected] == [600, None]


def test_with_no_question_shape_the_last_frame_is_chosen():
    assert ids(meeting_frames.select_frames(FRAMES)) == [600]


def test_the_frame_on_screen_at_a_moment_is_the_last_one_up_by_then():
    assert ids(meeting_frames.select_frames(FRAMES, at=100)) == [95]
    assert ids(meeting_frames.select_frames(FRAMES, at=10)) == [30], "before the first frame: the first"


def test_a_range_takes_every_frame_on_screen_during_it():
    # 95 went up before 100 and was still up at 100; 600 went up after 300.
    assert ids(meeting_frames.select_frames(FRAMES, start=100, end=300)) == [95, 240]
    # From 500 on: the frame that went up at 240 was still on screen until 600.
    assert ids(meeting_frames.select_frames(FRAMES, start=500)) == [240, 600]
    assert ids(meeting_frames.select_frames(FRAMES, start=700)) == [600]


def test_no_more_than_the_cap_are_chosen_and_frames_come_back_in_time_order():
    many = [frame(t) for t in range(200, 0, -10)]
    selected = meeting_frames.select_frames(many, last=50)
    assert len(selected) == meeting_frames.MAX_FRAMES
    assert ids(selected) == sorted(ids(selected))


# ── the result handed to the model ──────────────────────────────────────────


def result_for(selected, images=None, send_images=True, show_inline=True):
    return meeting_frames.build_tool_result(
        selected,
        SEGMENTS,
        images if images is not None else {f["FrameId"]: b"jpeg" for f, _ in selected},
        total_frames=len(FRAMES),
        send_images=send_images,
        show_inline=show_inline,
    )


def texts(result):
    return "\n".join(b["text"] for b in result["content"] if "text" in b)


def test_each_frame_comes_with_what_was_said_while_it_was_up_and_its_picture():
    result = result_for(meeting_frames.select_frames(FRAMES, last=2)[:1])  # the 240 frame
    assert result["status"] == "success"
    body = texts(result)
    assert "from 04:00 to 10:00" in body
    assert "[04:10] MeetingAssistant: Noted." in body
    assert "budget slide" not in body, "only what was said while this frame was up"
    assert meeting_frames.images_in(result) == 1
    image = [b for b in result["content"] if "image" in b][0]["image"]
    assert image == {"format": "jpeg", "source": {"bytes": b"jpeg"}}


def test_image_markdown_is_offered_only_where_the_answer_can_show_it():
    selected = meeting_frames.select_frames(FRAMES, last=1)
    inline = texts(result_for(selected, show_inline=True))
    assert "![Shared screen at 10:00](keyframe:0000600000-ab12cd)" in inline
    plain = texts(result_for(selected, show_inline=False))
    assert "keyframe:" not in plain
    assert "text only" in plain


def test_a_model_that_cannot_read_images_is_sent_none_and_told_so():
    result = result_for(meeting_frames.select_frames(FRAMES, last=2), send_images=False)
    assert meeting_frames.images_in(result) == 0
    assert "cannot be shown to this model" in texts(result)


def test_only_the_newest_few_pictures_are_sent_and_the_rest_are_said_to_be_left_out():
    many = [frame(t) for t in range(10, 110, 10)]
    selected = meeting_frames.select_frames(many, last=10)
    chosen = meeting_frames.frames_for_pictures(selected, send_images=True)
    assert [f["Timestamp"] for f in chosen] == [70, 80, 90, 100]
    # Only those four are downloaded, as the tool does.
    result = meeting_frames.build_tool_result(
        selected, [], {f["FrameId"]: b"x" for f in chosen},
        total_frames=10, send_images=True, show_inline=True,
    )
    assert meeting_frames.images_in(result) == meeting_frames.MAX_IMAGES
    body = texts(result)
    assert body.count("at most 4 are sent at once") == 6
    assert "could not be read" not in body


def test_a_picture_that_could_not_be_read_is_said_to_be_missing():
    result = result_for(meeting_frames.select_frames(FRAMES, last=1), images={})
    assert meeting_frames.images_in(result) == 0
    assert "could not be read" in texts(result)


def test_a_meeting_without_frames_is_said_to_have_none():
    result = meeting_frames.build_tool_result(
        [], SEGMENTS, {}, total_frames=0, send_images=True, show_inline=True
    )
    assert texts(result) == meeting_frames.NO_FRAMES


def test_the_model_is_told_not_to_identify_people():
    assert "do not identify people" in texts(result_for(meeting_frames.select_frames(FRAMES)))


@pytest.mark.parametrize(
    "model, reads",
    [
        ("global.anthropic.claude-haiku-4-5-20251001-v1:0", True),
        ("us.amazon.nova-lite-v1:0", True),
        ("global.amazon.nova-2-lite-v1:0", True),
        ("amazon.nova-micro-v1:0", False),
    ],
)
def test_which_models_are_sent_pictures(model, reads):
    # Measured: Bedrock rejects an image block sent to Nova Micro.
    assert meeting_frames.model_accepts_images(model) is reads


# ── reading frames ──────────────────────────────────────────────────────────


def test_every_page_of_frames_is_read():
    pages = [
        {"getVideoKeyframes": {"VideoKeyframes": [frame(1)], "nextToken": "t1"}},
        {"getVideoKeyframes": {"VideoKeyframes": [frame(2)], "nextToken": None}},
    ]
    calls: List[Dict[str, Any]] = []

    def execute(_doc, variables):
        calls.append(variables)
        return pages[len(calls) - 1]

    assert [f["Timestamp"] for f in meeting_frames.load_keyframes(execute, "m-1")] == [1, 2]
    assert [c["nextToken"] for c in calls] == [None, "t1"]
    assert all(c["callId"] == "m-1" for c in calls)


def test_only_https_links_are_downloaded():
    assert meeting_frames.download_image("file:///etc/passwd") is None
    assert meeting_frames.download_image(None) is None


# ── the tool, through the handler module ────────────────────────────────────


class FakeDynamo:
    """Stands in for the boto3 DynamoDB resource: one meeting record, by key."""

    def __init__(self, record: Dict[str, Any]):
        self.record = record

    def Table(self, _name):  # noqa: N802 - boto3's name
        record = self.record

        class _Table:
            @staticmethod
            def get_item(**_kwargs):
                return {"Item": record} if record else {}

        return _Table()


@pytest.fixture
def tool(monkeypatch):
    strands_stand_in.install(monkeypatch)
    monkeypatch.setattr(handler_module, "LMA_API_CONFIGURED", False)  # no thinking steps
    monkeypatch.setattr(handler_module.meeting_frames, "load_keyframes", lambda _run, _cid: list(FRAMES))
    monkeypatch.setattr(handler_module.meeting_frames, "download_image", lambda url: b"jpeg-bytes")
    monkeypatch.setattr(handler_module, "query_transcript_items", lambda *_a, **_kw: list(SEGMENTS))
    # The meeting record the speaker names are read from: a meeting with none.
    monkeypatch.setattr(handler_module, "dynamodb", FakeDynamo({}))
    metered: List[Any] = []
    monkeypatch.setattr(handler_module.call_metering, "record", lambda *a, **kw: metered.append((a, kw)) or True)

    def make(model_id="global.anthropic.claude-haiku-4-5-20251001-v1:0", show_inline=True):
        return handler_module.create_meeting_frames_tool(
            call_id="m-1", dynamodb_table_name="calls", model_id=model_id, show_inline=show_inline
        ), metered

    return make


def test_the_tool_sends_the_last_two_slides_and_counts_the_pictures(tool):
    get_meeting_frames, metered = tool()
    result = get_meeting_frames(last=2)
    assert meeting_frames.images_in(result) == 2
    assert metered == [
        (("m-1", "MeetingAssistant", "bedrock/global.anthropic.claude-haiku-4-5-20251001-v1:0", {"images": 2}),
         {"source": "strands-meeting-assist"}),
    ]


def test_the_tool_reads_a_moment_given_as_minutes_and_seconds(tool):
    get_meeting_frames, _ = tool()
    result = get_meeting_frames(at_time="1:40")
    assert "Frame 0000095000-ab12cd" in texts(result)


def test_with_a_text_only_model_the_tool_sends_no_pictures_and_meters_none(tool):
    get_meeting_frames, metered = tool(model_id="amazon.nova-micro-v1:0")
    result = get_meeting_frames(last=1)
    assert meeting_frames.images_in(result) == 0
    assert metered == []


def test_a_read_failure_is_an_error_result_not_an_exception(tool, monkeypatch):
    get_meeting_frames, _ = tool()

    def boom(*_a):
        raise RuntimeError("AppSync unavailable")

    monkeypatch.setattr(handler_module.meeting_frames, "load_keyframes", boom)
    result = get_meeting_frames(last=1)
    assert result["status"] == "error"



def test_a_moment_before_anything_was_shared_is_said_to_be_one():
    selected = meeting_frames.select_frames(FRAMES, at=10)
    result = meeting_frames.build_tool_result(
        selected, [], {}, total_frames=4, send_images=False, show_inline=False, at_time=10
    )
    assert "Nothing had been shared yet at 00:10" in texts(result)
    later = meeting_frames.build_tool_result(
        meeting_frames.select_frames(FRAMES, at=100), [], {},
        total_frames=4, send_images=False, show_inline=False, at_time=100,
    )
    assert "Nothing had been shared" not in texts(later)


def test_a_range_with_no_frame_in_it_is_told_apart_from_a_meeting_with_none():
    selected = meeting_frames.select_frames(FRAMES, start=0, end=20)
    assert selected == []
    result = meeting_frames.build_tool_result(
        selected, [], {}, total_frames=4, send_images=False, show_inline=False, first_frame_at=30
    )
    assert "None of the meeting's 4 key frame(s) was on screen in that range" in texts(result)
    assert "the first went up at 00:30" in texts(result)
    assert meeting_frames.NO_FRAMES not in texts(result)
    none = meeting_frames.build_tool_result([], [], {}, total_frames=0, send_images=False, show_inline=False)
    assert texts(none) == meeting_frames.NO_FRAMES



def test_transcript_times_read_from_dynamodb_as_decimals_are_used():
    from decimal import Decimal

    segments = [
        {"StartTime": Decimal("250.5"), "Speaker": "Bob", "Channel": "CALLER", "Transcript": "On this slide."},
        {"StartTime": Decimal("31"), "Speaker": "Alice", "Channel": "CALLER", "Transcript": "Earlier."},
        {"StartTime": None, "Speaker": "X", "Channel": "CALLER", "Transcript": "No time."},
    ]
    text = meeting_frames.transcript_between(segments, 240, 600)
    assert text == "[04:10] Bob: On this slide."

# ── slide text first ────────────────────────────────────────────────────────


def with_text(f: Dict[str, Any], text: str) -> Dict[str, Any]:
    return {**f, "SlideText": text}


def test_a_frame_whose_text_was_read_is_given_as_text_without_its_picture():
    selected = meeting_frames.select_frames([with_text(frame(30), "Agenda item 2: Support")], last=1)
    result = result_for(selected)
    assert "Text on it:\nAgenda item 2: Support" in texts(result)
    assert meeting_frames.images_in(result) == 0


def test_the_picture_is_sent_when_asked_to_look_or_when_the_text_is_missing():
    framed = [with_text(frame(30), "Revenue by quarter"), frame(90)]
    pictures = {"0000030000-ab12cd": b"a", "0000090000-ab12cd": b"b"}
    looked = meeting_frames.build_tool_result(
        meeting_frames.select_frames(framed, last=2), [], pictures,
        total_frames=2, send_images=True, show_inline=False, look=True,
    )
    assert meeting_frames.images_in(looked) == 2
    unread = meeting_frames.build_tool_result(
        meeting_frames.select_frames(framed, last=2), [], pictures,
        total_frames=2, send_images=True, show_inline=False,
    )
    assert meeting_frames.images_in(unread) == 1, "only the frame whose text has not been read"
    assert "Its text has not been read yet." in texts(unread)


def test_a_frame_with_no_text_says_so():
    result = result_for(meeting_frames.select_frames([with_text(frame(30), "")], last=1))
    assert "It has no readable text." in texts(result)


def test_the_tool_downloads_only_the_pictures_it_sends(tool, monkeypatch):
    monkeypatch.setattr(
        handler_module.meeting_frames, "load_keyframes",
        lambda _run, _cid: [with_text(f, "text") for f in FRAMES],
    )
    downloads: List[str] = []
    monkeypatch.setattr(
        handler_module.meeting_frames, "download_image", lambda url: downloads.append(url) or b"x"
    )
    get_meeting_frames, metered = tool()
    assert meeting_frames.images_in(get_meeting_frames(last=2)) == 0
    assert downloads == [] and metered == []
    assert meeting_frames.images_in(get_meeting_frames(last=2, look_at_pictures=True)) == 2
    assert len(downloads) == 2


# ── camera frames ───────────────────────────────────────────────────────────


def camera(f: Dict[str, Any]) -> Dict[str, Any]:
    return {**f, "SlideText": "", "ContentKind": "CAMERA"}


def test_camera_frames_are_not_chosen_and_a_slide_stays_up_until_the_camera_replaced_it():
    frames = [frame(30), camera(frame(95)), frame(240), camera(frame(600))]
    selected = meeting_frames.select_frames(frames, last=5)
    assert ids(selected) == [30, 240]
    assert [until for _, until in selected] == [95, 600]
    assert ids(meeting_frames.select_frames(frames, at=100)) == [30]
    # Frames with no ContentKind -- read before it was stored -- are kept.
    assert ids(meeting_frames.select_frames(FRAMES, last=5)) == [30, 95, 240, 600]


def test_a_frames_title_is_given_with_it():
    titled = {**with_text(frame(30), "Budget"), "ContentKind": "SCREEN", "Title": "Q3 budget"}
    result = result_for(meeting_frames.select_frames([titled], last=1))
    assert "Shows: Q3 budget" in texts(result)


def test_the_tool_counts_only_frames_of_shared_content(tool, monkeypatch):
    monkeypatch.setattr(
        handler_module.meeting_frames, "load_keyframes",
        lambda _run, _cid: [camera(frame(10)), frame(30), camera(frame(95))],
    )
    get_meeting_frames, _ = tool()
    text = texts(get_meeting_frames(start_time="1:40", end_time="2:00"))
    assert "None of the meeting's 1 key frame(s)" in text
    assert "the first went up at 00:30" in text


def test_the_frames_query_asks_for_what_each_frame_shows():
    assert "ContentKind" in meeting_frames.KEYFRAMES_QUERY
    assert "Title" in meeting_frames.KEYFRAMES_QUERY
