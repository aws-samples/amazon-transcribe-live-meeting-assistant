# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The transcript deletion setting, as its readers see it."""

import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from lma_config import parameters, transcript_deletion  # noqa: E402


class _Store:
    def __init__(self, values):
        self.values = values

    def get_section(self, name):
        assert name == "retention"
        return SimpleNamespace(values=self.values)


@pytest.mark.parametrize(
    "choice, minutes",
    [
        ("off", None),
        ("immediately", 0),
        ("after_15_minutes", 15),
        ("after_30_minutes", 30),
        ("after_60_minutes", 60),
    ],
)
def test_each_choice_is_its_delay(choice, minutes):
    store = _Store({"transcriptDeletionAfterSummary": choice})
    assert transcript_deletion.deletion_delay_minutes(store=store) == minutes


def test_nothing_saved_is_off():
    assert transcript_deletion.deletion_delay_minutes(store=_Store({})) is None


def test_a_value_that_is_not_a_choice_is_off():
    store = _Store({"transcriptDeletionAfterSummary": "after_a_while"})
    assert transcript_deletion.deletion_delay_minutes(store=store) is None


def test_no_configuration_table_is_off(monkeypatch):
    monkeypatch.setattr(parameters, "_SHARED_STORE", None)
    monkeypatch.delenv("CONFIGURATION_TABLE_NAME", raising=False)
    assert transcript_deletion.deletion_delay_minutes() is None


def test_an_unreadable_section_is_not_taken_for_off():
    class Broken:
        def get_section(self, name):
            raise RuntimeError("unavailable")

    with pytest.raises(RuntimeError):
        transcript_deletion.deletion_delay_minutes(store=Broken())


def test_the_schema_offers_exactly_the_choices_the_reader_knows():
    from lma_config import section_schema

    offered = section_schema("retention")["properties"]["transcriptDeletionAfterSummary"]["enum"]
    assert offered == list(transcript_deletion.DELAY_MINUTES)


@pytest.mark.parametrize("choice", ["everything", "raw_content"])
def test_each_scope_is_read_as_saved(choice):
    store = _Store({"transcriptDeletionScope": choice})
    assert transcript_deletion.deletion_scope(store=store) == choice


def test_no_scope_saved_is_everything():
    assert transcript_deletion.deletion_scope(store=_Store({})) == "everything"


def test_a_scope_that_is_not_a_choice_is_everything():
    store = _Store({"transcriptDeletionScope": "some_of_it"})
    assert transcript_deletion.deletion_scope(store=store) == "everything"


def test_no_configuration_table_deletes_everything(monkeypatch):
    monkeypatch.setattr(parameters, "_SHARED_STORE", None)
    monkeypatch.delenv("CONFIGURATION_TABLE_NAME", raising=False)
    assert transcript_deletion.deletion_scope() == "everything"


def test_the_schema_offers_exactly_the_scopes_the_reader_knows():
    from lma_config import section_schema

    offered = section_schema("retention")["properties"]["transcriptDeletionScope"]["enum"]
    assert offered == list(transcript_deletion.SCOPES)
    assert offered[0] == "everything"


DELETED_AT = "2026-12-01T10:00:00.000Z"


@pytest.mark.parametrize(
    "meeting, scope, drawn_deleted",
    [
        (None, None, False),
        ({}, None, False),
        ({"TranscriptDeletionScope": "raw_content"}, None, False),
        ({"TranscriptDeletedAt": DELETED_AT}, "everything", True),
        ({"TranscriptDeletedAt": DELETED_AT, "TranscriptDeletionScope": "x"}, "everything", True),
        (
            {"TranscriptDeletedAt": DELETED_AT, "TranscriptDeletionScope": "everything"},
            "everything",
            True,
        ),
        (
            {"TranscriptDeletedAt": DELETED_AT, "TranscriptDeletionScope": "raw_content"},
            "raw_content",
            False,
        ),
    ],
)
def test_the_recorded_scope_says_what_a_deletion_kept(meeting, scope, drawn_deleted):
    assert transcript_deletion.recorded_scope(meeting) == scope
    assert transcript_deletion.drawn_content_deleted(meeting) is drawn_deleted
