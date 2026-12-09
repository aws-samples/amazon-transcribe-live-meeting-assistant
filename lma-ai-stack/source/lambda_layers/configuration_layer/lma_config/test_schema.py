#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Tests for the section schemas and the validator that applies them.

What is asserted, most consequential first:

* **Every registered section ships a schema, and every schema names a
  registered section.** A section with no schema could not be saved at all;
  a schema with no section would be an editor form for nothing.
* **What the release ships is valid against what the release checks.** The
  shipped baseline is built by the seeder from its ``defaults/`` files; if any of
  it failed its own schema, a Reset followed by a save of the defaults would be
  refused.
* **No schema uses a keyword the validator does not implement.** An ignored
  keyword is a constraint that looks enforced and is not.
* **The validator reports exactly what the shared fixture says**, the same file
  the web UI's copy is tested against.
"""

from __future__ import annotations

import importlib.util
import json
import math
import re
import sys
from pathlib import Path

import pytest

from lma_config import errors, schema, sections

HERE = Path(__file__).resolve().parent
AI_STACK = HERE.parents[3]
CASES = AI_STACK / "test" / "fixtures" / "configuration_schema_cases.json"
SEEDER = AI_STACK / "source" / "lambda_functions" / "configuration_seeder"


def _seeder():
    """The configuration seeder's module, for the baseline it builds."""
    spec = importlib.util.spec_from_file_location(
        "seeder_for_schema_tests", SEEDER / "lambda_function.py"
    )
    module = importlib.util.module_from_spec(spec)
    sys.path.insert(0, str(SEEDER))
    try:
        spec.loader.exec_module(module)
    finally:
        sys.path.remove(str(SEEDER))
    return module


def test_every_registered_section_ships_a_schema_and_nothing_else_does():
    shipped = {path.stem for path in schema.SCHEMA_DIR.glob("*.json")}
    assert shipped == set(sections.registered_sections())


@pytest.mark.parametrize("name", sorted(sections.registered_sections()))
def test_every_schema_uses_only_keywords_the_validator_implements(name):
    assert schema.unknown_keywords(schema.section_schema(name)) == []


@pytest.mark.parametrize("name", sorted(sections.registered_sections()))
def test_every_schema_describes_an_object_and_declares_how_it_merges(name):
    document = schema.section_schema(name)
    assert document["type"] == "object"
    assert document.get("mergeStrategy") in ("merge", "replace")
    # A section is a delta over the baseline, so nothing at its top level can be
    # required: a profile that changes one setting stores that one setting.
    assert "required" not in document
    assert document.get("sectionLabel"), "the editor heads each section with this"


@pytest.mark.parametrize(
    "fragment",
    [{"propertyNames": {"maxLength": 40}}, {"items": [{"type": "string"}]}, {"maximun": 3}],
    ids=["names-max-length", "items-as-a-list", "misspelt"],
)
def test_a_constraint_the_validator_would_ignore_is_reported(fragment):
    assert schema.unknown_keywords({"type": "object", **fragment})


@pytest.mark.parametrize("name", sorted(sections.registered_sections()))
def test_no_pattern_uses_a_class_escape_the_two_languages_read_differently(name):
    """Python's \\d, \\w, \\s and \\b match non-ASCII characters; JavaScript's do not.

    The patterns spell their classes out, such as [0-9], so the server and the
    editor agree on what they accept.
    """
    text = json.dumps(schema.section_schema(name))
    for escape in ("\\\\d", "\\\\D", "\\\\w", "\\\\W", "\\\\s", "\\\\S", "\\\\b", "\\\\B"):
        assert escape not in text, f"{name} uses {escape}"


DISPLAY_NAME_VALUES = AI_STACK.parent / "test-fixtures" / "display-name-values.json"


def test_the_display_name_accepts_only_what_teams_shows_and_the_placeholder():
    """The table the web UI's copy of the validator runs too."""
    table = json.loads(DISPLAY_NAME_VALUES.read_text())
    display_name = schema.section_schema("virtual_participant")["properties"]["displayName"]
    for value in table["accepted"]:
        assert schema.check(display_name, value) == [], value
    for value in table["refused"]:
        assert schema.check(display_name, value), value


def test_the_shipped_display_name_and_its_examples_pass_the_schema():
    display_name = schema.section_schema("virtual_participant")["properties"]["displayName"]
    defaults = json.loads((Path(schema.__file__).parent / "setting_defaults.json").read_text())
    shipped = defaults["virtual_participant"]["displayName"]["default"]
    assert shipped == "LMA - {LMA_USER}"
    for value in [shipped, *display_name["examples"]]:
        assert schema.check(display_name, value) == [], value


INTRO_MESSAGE_VALUES = AI_STACK.parent / "test-fixtures" / "intro-message-values.json"


def test_the_introduction_message_accepts_one_line_of_bounded_length():
    """The table the web UI's copy of the validator runs too."""
    table = json.loads(INTRO_MESSAGE_VALUES.read_text(encoding="utf-8"))
    intro = schema.section_schema("virtual_participant")["properties"]["introMessage"]
    assert intro["maxLength"] == table["maxLength"]
    for value in [*table["accepted"], "x" * table["maxLength"]]:
        assert schema.check(intro, value) == [], value
    for value in [*table["refused"], "x" * (table["maxLength"] + 1)]:
        assert schema.check(intro, value), value


def test_the_introduction_message_is_a_single_line_field():
    """A multi-line box would take Enter as a line break, which the pattern refuses.

    Without a ``format`` the Configuration page renders a single-line input,
    which cannot hold a line break and offers the schema's example.
    """
    intro = schema.section_schema("virtual_participant")["properties"]["introMessage"]
    assert "format" not in intro
    assert "rows" not in intro
    assert intro["examples"]


def test_the_shipped_introduction_message_is_empty_and_the_parameter_default_fits():
    """Empty is the shipped default, so the IntroMessage parameter is posted until one is saved.

    The parameter's default, which is the built-in one, has to be a value the
    setting accepts too, so an administrator can start from it.
    """
    intro = schema.section_schema("virtual_participant")["properties"]["introMessage"]
    defaults = json.loads(
        (Path(schema.__file__).parent / "setting_defaults.json").read_text(encoding="utf-8")
    )
    shipped = defaults["virtual_participant"]["introMessage"]
    assert shipped == {"type": "string", "default": "", "formerParameter": "IntroMessage"}
    template = (AI_STACK.parent / "lma-virtual-participant-stack" / "template.yaml").read_text(
        encoding="utf-8"
    )
    block = re.search(
        r"\n  IntroMessage:\n    Type: String\n    Default: >-\n((?:      .*\n)+)", template
    )
    assert block, "the IntroMessage parameter is not found in the Virtual Participant template"
    parameter_default = " ".join(
        line.strip() for line in block.group(1).splitlines() if line.strip()
    )
    for value in ["", parameter_default, *intro["examples"]]:
        assert schema.check(intro, value) == [], value


def test_the_chat_buttons_are_the_one_section_a_profile_replaces_whole():
    replaced = {
        name
        for name in sections.registered_sections()
        if schema.section_schema(name)["mergeStrategy"] == "replace"
    }
    assert replaced == {sections.CHAT_BUTTONS.name}


@pytest.mark.parametrize("domain", ["default", "healthcare"])
def test_the_shipped_baseline_is_valid_against_the_schemas(domain):
    body = _seeder().shipped_default_body(domain)
    assert set(body) == set(sections.registered_sections())
    for name, values in body.items():
        schema.validate_section(name, values)


def test_an_empty_section_is_valid_for_every_section():
    """What Reset section to defaults stores."""
    for name in sections.registered_sections():
        schema.validate_section(name, {})


def test_validate_section_names_the_section_in_every_problem():
    with pytest.raises(errors.InvalidConfiguration) as raised:
        schema.validate_section(
            "nova_sonic_config", {"promptMode": "sometimes", "voiceId": "", "bogus": 1}
        )
    assert raised.value.problems == [
        'nova_sonic_config › promptMode: must be one of "base", "inject", "replace"; '
        'got "sometimes"',
        "nova_sonic_config › voiceId: must not be empty",
        "nova_sonic_config › bogus: is not a setting this section has",
    ]
    assert str(raised.value).startswith("the configuration was not saved: 3 problems: ")


def test_a_section_that_is_not_an_object_is_refused():
    with pytest.raises(errors.InvalidConfiguration) as raised:
        schema.validate_section("asr_engine", ["streamingEngineMicrovm"])
    assert raised.value.problems == ["asr_engine: must be an object; got a list"]


def test_an_unregistered_section_is_refused():
    with pytest.raises(errors.UnknownConfigurationSection):
        schema.validate_section("not_a_section", {})


def test_the_message_spells_out_the_first_ten_problems_and_counts_the_rest():
    values = {"regions": {"default": {f"svc/{n}": {"units": -1} for n in range(12)}}}
    with pytest.raises(errors.InvalidConfiguration) as raised:
        schema.validate_section("call_pricing", values)
    assert len(raised.value.problems) == 12
    assert str(raised.value).endswith("; and 2 more")


@pytest.mark.parametrize("price", [math.inf, -math.inf, math.nan])
def test_a_price_that_is_not_a_finite_number_is_refused(price):
    """Python's json module reads NaN and Infinity, which JSON itself has no form for."""
    with pytest.raises(errors.InvalidConfiguration):
        schema.validate_section(
            "call_pricing", {"regions": {"default": {"transcribe/streaming": {"seconds": price}}}}
        )


@pytest.mark.parametrize(
    "values",
    [
        {"regions": {"default": {"transcribe/streaming": {"seconds": "0.1"}}}},
        {"regions": {"default": {"transcribe/streaming": {"seconds": True}}}},
        {"regions": {"Mars-1": {}}},
        {"pricedRegions": "us-east-1"},
        {"notes": {"transcribe/streaming": 3}},
        {"currency": "EUR"},
        {"discount": 0.1},
    ],
    ids=[
        "text-price",
        "boolean-price",
        "bad-region",
        "list-as-text",
        "note-not-text",
        "currency",
        "unknown",
    ],
)
def test_a_price_table_the_estimator_could_not_use_is_refused(values):
    with pytest.raises(errors.InvalidConfiguration):
        schema.validate_section("call_pricing", values)


def test_a_price_override_for_one_unit_is_valid():
    schema.validate_section(
        "call_pricing",
        {"regions": {"us-west-2": {"bedrock/amazon.nova-lite-v1:0": {"inputTokens": 7e-08}}}},
    )


def test_a_price_source_naming_its_offer_and_date_is_valid():
    schema.validate_section(
        "call_pricing",
        {
            "sources": {
                "eu-west-1": {
                    "transcribe/streaming": {
                        "basis": "price-list-api",
                        "offer": "transcribe",
                        "offerVersion": "20260911124646",
                        "usageType": "EU-StreamingAudio",
                        "retrieved": "2026-11-09",
                        "url": "https://aws.amazon.com/transcribe/pricing/",
                        "detail": "Flat.",
                    }
                }
            }
        },
    )


@pytest.mark.parametrize(
    "source",
    [
        {"basis": "a hunch"},
        {"retrieved": "last week"},
        {"url": "http://example.com/"},
        {"price": 1},
        "the price list",
    ],
    ids=["basis", "date", "url", "unknown-key", "not-an-object"],
)
def test_a_price_source_the_estimate_could_not_name_is_refused(source):
    with pytest.raises(errors.InvalidConfiguration):
        schema.validate_section(
            "call_pricing", {"sources": {"default": {"transcribe/streaming": source}}}
        )


def test_a_summary_prompt_turned_off_is_valid():
    schema.validate_section(
        "summary_prompt_templates", {"2#DETAILS": "NONE", "9#MINE": "Prompt {transcript}"}
    )


def test_a_summary_prompt_key_must_carry_its_number():
    with pytest.raises(errors.InvalidConfiguration):
        schema.validate_section("summary_prompt_templates", {"SUMMARY": "text"})


def test_a_chat_button_prompt_must_be_text():
    with pytest.raises(errors.InvalidConfiguration):
        schema.validate_section("chat_buttons", {"1#Summarize": {"prompt": "x"}})


_FIXTURE = json.loads(CASES.read_text(encoding="utf-8"))["cases"]


def test_the_shared_fixture_has_cases():
    assert len(_FIXTURE) >= 20


@pytest.mark.parametrize("case", _FIXTURE, ids=[case["name"] for case in _FIXTURE])
def test_the_validator_reports_what_the_shared_fixture_expects(case):
    assert schema.check(case["schema"], case["value"]) == case["problems"]


def test_a_copy_is_served_so_a_caller_cannot_change_the_schema():
    first = schema.section_schema("asr_engine")
    first["properties"].clear()
    assert schema.section_schema("asr_engine")["properties"]


def test_a_setting_above_its_baseline_limit_is_reported():
    retention = schema.section_schema("retention")
    assert schema.limited_settings(retention) == [
        "meetingRecordExpirationInDays",
        "transcriptionExpirationInDays",
    ]
    assert schema.limit_problems(
        retention,
        {"meetingRecordExpirationInDays": 91, "transcriptionExpirationInDays": 90},
        {"meetingRecordExpirationInDays": 90, "transcriptionExpirationInDays": 90},
        ("retention",),
    ) == [
        "retention › meetingRecordExpirationInDays: must be at most 90, the limit this "
        "deployment sets; got 91"
    ]


def test_a_limit_the_baseline_does_not_hold_reports_nothing():
    retention = schema.section_schema("retention")
    assert schema.limit_problems(retention, {"meetingRecordExpirationInDays": 900}, {}) == []
    assert schema.limit_problems(retention, {"meetingRecordExpirationInDays": 900}, None) == []
