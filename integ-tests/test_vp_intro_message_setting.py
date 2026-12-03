# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Virtual Participant › Introduction message, on a deployed stack.

See docs/virtual-participant.md#chat-introduction-message for the behaviour
asserted. No meeting and no Virtual Participant are needed. The Virtual
Participant section of the active configuration profile is changed for the
length of the module and put back in its teardown
(meeting_consent_probe.ConsentSettingsOverride), so a run that fails part-way
leaves the deployment's setting as it found it.

``test_the_deployment_ships_the_setting_empty``
    The configuration seeder of the deployed stack wrote the setting into the
    deployment's default profile, empty, so a deployment posts the
    ``IntroMessage`` parameter's text (or the built-in default) until an
    administrator saves one. The unit tests hold the shipped defaults file; only
    a deployed stack shows that its seeder wrote it.
``test_a_saved_message_is_what_a_starting_vp_reads``
    A message saved to the active profile, placeholders and all, is in the
    configuration document resolved as a Virtual Participant resolves it when
    it starts (one consistent read of the whole document; stack-settings.ts),
    and saving it empty again resolves to empty, which the Virtual Participant
    treats as not set.

What a Virtual Participant then posts in a meeting chat is not asserted here:
it needs a live meeting. The choice between the setting, the parameter and the
default is covered by the Virtual Participant's unit tests
(intro-message-setting.test.ts and stack-settings.test.ts).
"""

from __future__ import annotations

import pytest
from lma_sdk import LMAClient

SECTION = "virtual_participant"
SETTING = "introMessage"
MESSAGE = 'Integration test: LMA is taking notes for {LMA_USER}. Type "LMA {LMA_HANDLE} leave" to remove me.'


@pytest.fixture(scope="module")
def vp_settings(client: LMAClient):
    """The Virtual Participant section, saved now and put back at the end."""
    from meeting_consent_probe import ConsentSettingsOverride, Stack

    override = ConsentSettingsOverride(
        Stack.find(client.stack_name, client.region), section=SECTION
    )
    override.save()
    try:
        yield override
    finally:
        override.restore()


def _resolved_as_the_vp_reads_it(override) -> dict:
    override.store.invalidate()
    document = override.store.get_document(consistent_read=True)
    return dict(document.body.get(SECTION) or {})


def test_the_deployment_ships_the_setting_empty(vp_settings) -> None:
    baseline = vp_settings.store.read_profile("default", consistent_read=True)
    assert baseline.exists, "the deployment has no default configuration profile"
    section = baseline.body.get(SECTION) or {}
    assert SETTING in section, (
        f"the default profile's {SECTION} section has no {SETTING}: the deployed configuration "
        "seeder predates the setting, or did not run on the last stack update"
    )
    assert section[SETTING] == "", (
        f"the shipped {SETTING} is {section[SETTING]!r}, not empty"
    )


def test_a_saved_message_is_what_a_starting_vp_reads(vp_settings) -> None:
    vp_settings.apply(**{SETTING: MESSAGE})
    assert vp_settings.resolved()[SETTING] == MESSAGE
    assert _resolved_as_the_vp_reads_it(vp_settings)[SETTING] == MESSAGE

    vp_settings.apply(**{SETTING: ""})
    assert _resolved_as_the_vp_reads_it(vp_settings)[SETTING] == ""
