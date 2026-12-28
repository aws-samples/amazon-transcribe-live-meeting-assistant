# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""
Unit tests for the meeting invitation parser Lambda.

Covers validate_parsed_data — the pure post-processing step that cleans the
meeting ID / password the LLM extracts — and the handler's rejection of platforms
the Virtual Participant has no handler for. Bedrock is never called here: the
regex/cleanup logic is deterministic, and the handler tests stub the parse step.
"""

import json
import os
import sys
import unittest
from pathlib import Path

# Set env before import so the module-level Bedrock client construction is cheap
# and deterministic (the client is built but never invoked in these tests).
os.environ.setdefault("AWS_REGION", "us-east-1")

# The configuration layer the deployed function carries, for lma_config.
LAYER = Path(__file__).resolve().parents[2] / "lambda_layers" / "configuration_layer"
if str(LAYER) not in sys.path:
    sys.path.insert(0, str(LAYER))

import index  # noqa: E402


class TestWebexMeetingId(unittest.TestCase):
    """Webex meeting-ID / password extraction in validate_parsed_data."""

    def test_jphp_launch_url_is_preserved(self):
        """A j.php?MTID launch link must be kept intact as the meeting ID.

        The MTID is an opaque token, not a numeric meeting number, so the full
        URL is the only thing the virtual participant can navigate to.
        """
        url = "https://amazon.webex.com/amazon-en/j.php?MTID=me6d2028ce7e787c6eacc187f8f738e6a"
        out = index.validate_parsed_data({"meetingPlatform": "WEBEX", "meetingId": url})
        self.assertEqual(out["meetingId"], url)
        # No explicit password parameter -> no password invented.
        self.assertFalse(out.get("meetingPassword"))

    def test_jphp_launch_url_with_whitespace_is_stripped(self):
        url = "https://amazon.webex.com/amazon-en/j.php?MTID=abc123"
        out = index.validate_parsed_data({"meetingPlatform": "WEBEX", "meetingId": f"  {url}  "})
        self.assertEqual(out["meetingId"], url)

    def test_jphp_url_password_param_extracted(self):
        url = "https://amazon.webex.com/amazon-en/j.php?MTID=abc&password=Secret123"
        out = index.validate_parsed_data({"meetingPlatform": "WEBEX", "meetingId": url})
        self.assertEqual(out["meetingId"], url)
        self.assertEqual(out["meetingPassword"], "Secret123")

    def test_jphp_url_pwd_param_extracted(self):
        url = "https://example.webex.com/x/j.php?MTID=abc&pwd=Hunter2"
        out = index.validate_parsed_data({"meetingPlatform": "WEBEX", "meetingId": url})
        self.assertEqual(out["meetingPassword"], "Hunter2")

    def test_jphp_url_does_not_overwrite_existing_password(self):
        url = "https://example.webex.com/x/j.php?MTID=abc&password=FromUrl"
        out = index.validate_parsed_data(
            {"meetingPlatform": "WEBEX", "meetingId": url, "meetingPassword": "Existing"}
        )
        self.assertEqual(out["meetingPassword"], "Existing")

    def test_personal_room_url_extracts_numeric_id(self):
        out = index.validate_parsed_data(
            {
                "meetingPlatform": "WEBEX",
                "meetingId": "https://meet1648.webex.com/meet/pr2552362251",
            }
        )
        self.assertEqual(out["meetingId"], "2552362251")

    def test_personal_room_url_without_pr_prefix(self):
        out = index.validate_parsed_data(
            {"meetingPlatform": "WEBEX", "meetingId": "https://meet1648.webex.com/meet/2552362251"}
        )
        self.assertEqual(out["meetingId"], "2552362251")

    def test_bare_pr_id_strips_prefix(self):
        out = index.validate_parsed_data({"meetingPlatform": "WEBEX", "meetingId": "pr2552362251"})
        self.assertEqual(out["meetingId"], "2552362251")


class TestMeetingIdGeneralCleanup(unittest.TestCase):
    """Cross-platform cleanup that also affects the value space above."""

    def test_spaces_removed_from_meeting_id(self):
        out = index.validate_parsed_data({"meetingPlatform": "ZOOM", "meetingId": "961 8750 1703"})
        self.assertEqual(out["meetingId"], "96187501703")

    def test_zoom_url_extracts_numeric_id(self):
        out = index.validate_parsed_data(
            {"meetingPlatform": "ZOOM", "meetingId": "https://zoom.us/j/96187501703"}
        )
        self.assertEqual(out["meetingId"], "96187501703")

    def test_teams_new_format_extracts_id_and_passcode(self):
        out = index.validate_parsed_data(
            {
                "meetingPlatform": "TEAMS",
                "meetingId": "https://teams.microsoft.com/meet/243574196567966?p=ixpjsDWNj8cLxyHlQD",
            }
        )
        self.assertEqual(out["meetingId"], "243574196567966")
        self.assertEqual(out["meetingPassword"], "ixpjsDWNj8cLxyHlQD")


class TestMeetingPassword(unittest.TestCase):
    """Passwords are passed to the meeting client exactly as it expects them."""

    def parse(self, platform, password):
        return index.validate_parsed_data(
            {"meetingPlatform": platform, "meetingId": "96187501703", "meetingPassword": password}
        )["meetingPassword"]

    def test_zoom_numeric_passcode_grouping_spaces_removed(self):
        self.assertEqual(self.parse("ZOOM", "1234 5678"), "12345678")
        self.assertEqual(self.parse("ZOOM", " 123 456\t789 "), "123456789")

    def test_zoom_alphanumeric_passcode_kept(self):
        self.assertEqual(self.parse("ZOOM", "aB3x9Q"), "aB3x9Q")
        self.assertEqual(self.parse("ZOOM", "ab 12"), "ab 12")

    def test_surrounding_whitespace_removed_on_every_platform(self):
        self.assertEqual(self.parse("WEBEX", "  Xy7pQ  "), "Xy7pQ")
        self.assertEqual(self.parse("TEAMS", " ixpjsDWNj8 "), "ixpjsDWNj8")

    def test_inner_spaces_kept_for_other_platforms(self):
        self.assertEqual(self.parse("WEBEX", "1234 5678"), "1234 5678")

    def test_missing_or_blank_password_is_none(self):
        self.assertIsNone(self.parse("ZOOM", None))
        self.assertIsNone(self.parse("ZOOM", "   "))


if __name__ == "__main__":
    unittest.main()


# The table of Meet inputs every implementation of the Meet code rule runs.
SHARED_MEET_CASES = (
    Path(__file__).resolve().parents[4] / "test-fixtures" / "google-meet-inputs.json"
)


class TestGoogleMeetId(unittest.TestCase):
    """normalize_google_meet_id, which applies the same rule as the Virtual Participant."""

    def test_each_shared_meet_input_reduces_to_the_tables_code(self):
        cases = json.loads(SHARED_MEET_CASES.read_text())["cases"]
        self.assertGreater(len(cases), 20)
        for case in cases:
            self.assertEqual(
                index.normalize_google_meet_id(case["input"]), case["code"], case["input"]
            )

    def test_a_value_that_is_not_text_is_not_meet(self):
        self.assertIsNone(index.normalize_google_meet_id(12345))


class TestPlatformSupport(unittest.TestCase):
    """The handler fills the form only with platforms the Virtual Participant can join."""

    def _handle(self, data):
        original = index.parse_meeting_invitation
        index.parse_meeting_invitation = lambda _text: {"success": True, "data": data}
        try:
            return json.loads(index.handler({"arguments": {"invitationText": "invite"}}, None))
        finally:
            index.parse_meeting_invitation = original

    def test_supported_platforms_are_the_ones_with_handlers(self):
        # Kept in step with the platform switch in the Virtual Participant's index.ts.
        self.assertEqual(
            sorted(index.VP_SUPPORTED_PLATFORMS), ["CHIME", "GOOGLE_MEET", "TEAMS", "WEBEX", "ZOOM"]
        )

    def test_google_meet_is_named_in_the_prompt(self):
        prompt = index.create_parsing_prompt("Join at https://meet.google.com/abc-defg-hij")
        self.assertIn("GOOGLE_MEET", prompt)
        self.assertIn("abc-defg-hij", prompt)

    def test_a_meet_invitation_fills_the_form_with_the_meeting_code(self):
        result = self._handle(
            {
                "meetingName": "Design review",
                "meetingPlatform": "GOOGLE_MEET",
                "meetingId": "https://meet.google.com/abc-defg-hij?authuser=0",
                # The dial-in PIN a Meet invitation lists is not a password.
                "meetingPassword": "123 456 789#",
            }
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["data"]["meetingPlatform"], "GOOGLE_MEET")
        self.assertEqual(result["data"]["meetingId"], "abc-defg-hij")
        self.assertIsNone(result["data"]["meetingPassword"])

    def test_a_meet_link_with_no_platform_is_recognised_as_meet(self):
        """The UI falls back to ZOOM when the parser gives no platform.

        A Zoom form holding a Meet link would fail for a reason that has nothing
        to do with Meet, so the link alone identifies the platform.
        """
        for platform in (None, "", "MEET", "HANGOUTS"):
            result = self._handle(
                {
                    "meetingName": "Sync",
                    "meetingPlatform": platform,
                    "meetingId": "https://MEET.GOOGLE.com/abc-defg-hij",
                }
            )
            self.assertTrue(result["success"], platform)
            self.assertEqual(result["data"]["meetingPlatform"], "GOOGLE_MEET", platform)
            self.assertEqual(result["data"]["meetingId"], "abc-defg-hij", platform)

    def test_a_meet_nickname_link_leaves_the_meeting_id_empty_and_says_why(self):
        """The form refuses a /lookup/ link, so it is not put in the meeting ID field."""
        for platform in ("GOOGLE_MEET", None):
            result = self._handle(
                {
                    "meetingName": "Standup",
                    "meetingPlatform": platform,
                    "meetingId": "https://meet.google.com/lookup/team-standup?authuser=1",
                }
            )
            self.assertTrue(result["success"], platform)
            self.assertEqual(result["data"]["meetingPlatform"], "GOOGLE_MEET", platform)
            self.assertIsNone(result["data"]["meetingId"], platform)
            self.assertEqual(result["data"]["meetingIdNote"], index.MEET_NICKNAME_NOTE)

    def test_another_meet_link_without_a_code_leaves_the_meeting_id_empty(self):
        result = self._handle(
            {"meetingPlatform": "GOOGLE_MEET", "meetingId": "https://meet.google.com/landing"}
        )
        self.assertIsNone(result["data"]["meetingId"])
        self.assertEqual(result["data"]["meetingIdNote"], index.MEET_NOT_A_CODE_NOTE)

    def test_a_meet_code_carries_no_note(self):
        result = self._handle({"meetingPlatform": "GOOGLE_MEET", "meetingId": "abc-defg-hij"})
        self.assertNotIn("meetingIdNote", result["data"])

    def test_an_unsupported_platform_is_refused(self):
        original = index.VP_SUPPORTED_PLATFORMS
        index.VP_SUPPORTED_PLATFORMS = ["ZOOM"]
        try:
            result = self._handle({"meetingPlatform": "TEAMS", "meetingId": "243574196567966"})
        finally:
            index.VP_SUPPORTED_PLATFORMS = original
        self.assertFalse(result["success"])
        self.assertIn("TEAMS", result["error"])
        self.assertNotIn("data", result)

    def test_a_supported_platform_still_parses(self):
        result = self._handle(
            {"meetingName": "Standup", "meetingPlatform": "ZOOM", "meetingId": "961 8750 1703"}
        )
        self.assertTrue(result["success"])
        self.assertEqual(result["data"]["meetingPlatform"], "ZOOM")
        # ...and the existing cleanup still runs on it.
        self.assertEqual(result["data"]["meetingId"], "96187501703")

    def test_a_null_platform_and_null_meeting_id_do_not_raise(self):
        """A free-text invitation with nothing extractable must still parse.

        The Meet-link check reads `meetingId`, and without the `or ""` guard a null
        id turns a successful parse into "Internal error: 'NoneType' object has no
        attribute 'lower'" — the worst kind of regression to introduce while adding
        a guard, since it fires on the least informative input.
        """
        original = index.parse_meeting_invitation
        index.parse_meeting_invitation = lambda _text: {
            "success": True,
            "data": {"meetingName": "Chat", "meetingPlatform": None, "meetingId": None},
        }
        try:
            result = json.loads(index.handler({"arguments": {"invitationText": "hello"}}, None))
        finally:
            index.parse_meeting_invitation = original

        self.assertTrue(result["success"])
        self.assertIsNone(result["data"]["meetingPlatform"])


class TestBedrockRequestShape(unittest.TestCase):
    """What is sent to Bedrock, and how the answer is read back.

    Two settings differ between model generations and neither is visible until a
    deployment selects the other kind. The reasoning-capable Claude models reject
    an inferenceConfig that carries a temperature, and they may answer with a
    reasoning block ahead of the text block, so reading the answer by position
    stops working. The model is whichever one the Amazon Bedrock Models section
    names, so both kinds reach this function.
    """

    def setUp(self):
        self.requests = []
        self.blocks = [{"text": '{"meetingPlatform": "ZOOM"}'}]
        self.stop_reason = "end_turn"
        self._real_bedrock = index.bedrock
        self._real_read_setting = index.read_setting

        test_case = self

        class FakeBedrock:
            def converse(self, **kwargs):
                test_case.requests.append(kwargs)
                return {
                    "output": {"message": {"content": test_case.blocks}},
                    "stopReason": test_case.stop_reason,
                }

        index.bedrock = FakeBedrock()

    def tearDown(self):
        index.bedrock = self._real_bedrock
        index.read_setting = self._real_read_setting

    def _configure_summary_model(self, model_id):
        """Stand in for an administrator's choice in the Amazon Bedrock Models section."""
        index.read_setting = lambda _section, _setting, **_kwargs: model_id

    def test_a_temperature_is_sent_to_a_model_that_accepts_one(self):
        """Parsing an invitation is extraction, so the same text should parse alike."""
        self._configure_summary_model("us.anthropic.claude-haiku-4-5-20251001-v1:0")
        index.call_bedrock("a prompt")
        self.assertEqual(self.requests[0]["inferenceConfig"]["temperature"], 0)

    def test_no_temperature_is_sent_to_a_model_that_rejects_one(self):
        """Claude 5 and later refuse the request rather than ignoring the setting."""
        self._configure_summary_model("global.anthropic.claude-haiku-5-5")
        index.call_bedrock("a prompt")
        self.assertNotIn("temperature", self.requests[0]["inferenceConfig"])

    def test_the_budget_leaves_room_for_reasoning_tokens(self):
        """Reasoning is billed against maxTokens and is produced before any text."""
        index.call_bedrock("a prompt")
        self.assertGreaterEqual(self.requests[0]["inferenceConfig"]["maxTokens"], 2048)

    def test_the_answer_is_read_past_a_reasoning_block(self):
        self.blocks = [
            {"reasoningContent": {"reasoningText": {"text": "this looks like a Zoom link"}}},
            {"text": '{"meetingPlatform": "ZOOM"}'},
        ]
        self.assertEqual(index.call_bedrock("a prompt"), '{"meetingPlatform": "ZOOM"}')

    def test_the_answer_is_still_read_from_a_lone_text_block(self):
        """Whether a reasoning block appears is prompt-dependent, so both shapes work."""
        self.blocks = [{"text": '{"meetingPlatform": "ZOOM"}'}]
        self.assertEqual(index.call_bedrock("a prompt"), '{"meetingPlatform": "ZOOM"}')

    def test_a_response_of_nothing_but_reasoning_is_rejected(self):
        """What a reasoning model returns when the whole budget went on reasoning.

        Raising keeps the handler's error path in charge; an empty string here
        would be reported as a successfully parsed invitation with no fields.
        """
        self.blocks = [{"reasoningContent": {"reasoningText": {"text": "thinking"}}}]
        self.stop_reason = "max_tokens"
        with self.assertRaises(ValueError):
            index.call_bedrock("a prompt")


class TestAgenda(unittest.TestCase):
    """The agenda an invitation lists, filled into the Virtual Participant form."""

    def test_the_prompt_asks_for_the_listed_agenda_and_nothing_invented(self):
        prompt = index.create_parsing_prompt("Weekly sync")
        self.assertIn("- agenda:", prompt)
        self.assertIn("Do NOT make up agenda items", prompt)

    def test_an_agenda_string_is_kept_line_for_line(self):
        out = index.validate_parsed_data({"agenda": "  Budget\nHiring  "})
        self.assertEqual(out["agenda"], "Budget\nHiring")

    def test_a_list_answer_becomes_one_item_per_line(self):
        out = index.validate_parsed_data({"agenda": ["Budget", " ", "Hiring"]})
        self.assertEqual(out["agenda"], "Budget\nHiring")

    def test_no_agenda_is_none(self):
        for value in (None, "", "   ", [], 7, {"a": 1}):
            self.assertIsNone(index.validate_parsed_data({"agenda": value})["agenda"])
        self.assertIsNone(index.validate_parsed_data({})["agenda"])

    def test_the_agenda_is_bounded_to_what_the_form_can_submit(self):
        out = index.validate_parsed_data({"agenda": "x" * (index.MAX_AGENDA_CHARS + 10)})
        self.assertEqual(len(out["agenda"]), index.MAX_AGENDA_CHARS)


class TestGovernmentCloudMeetings(unittest.TestCase):
    """ZoomGov and Teams GCC High / DoD meetings keep their whole join link."""

    ZOOMGOV = "https://agency.zoomgov.com/j/1601234567?pwd=Ab1Cd2Ef3Gh4Ij5Kl6Mn7Op8Qr9St0.1"
    GCCH_MEET = "https://gov.teams.microsoft.us/meet/243574196567966?p=ixpjsDWNj8cLxyHlQD"
    DOD_MEETUP = (
        "https://dod.teams.microsoft.us/l/meetup-join/19%3ameeting_X%40thread.v2/0?context=%7b%7d"
    )

    def test_gov_hosts_are_classed_by_platform(self):
        self.assertEqual(index.gov_meeting_platform(self.ZOOMGOV), "ZOOM")
        self.assertEqual(index.gov_meeting_platform("https://www.zoomgov.mil/j/1621234567"), "ZOOM")
        self.assertEqual(index.gov_meeting_platform(self.GCCH_MEET), "TEAMS")
        self.assertEqual(
            index.gov_meeting_platform("https://teams.microsoft.us/l/meetup-join/x"), "TEAMS"
        )
        self.assertEqual(index.gov_meeting_platform(self.DOD_MEETUP), "TEAMS")
        for value in (
            "https://zoom.us/j/1601234567",
            "https://teams.microsoft.com/meet/1?p=a",
            "https://zoomgov.com.example.com/j/1",
            "https://teams.microsoft.us.example.com/meet/1",
            "1601234567",
            None,
        ):
            self.assertIsNone(index.gov_meeting_platform(value), value)

    def test_zoomgov_link_is_kept_whole(self):
        out = index.validate_parsed_data({"meetingPlatform": "ZOOM", "meetingId": self.ZOOMGOV})
        self.assertEqual(out["meetingId"], self.ZOOMGOV)
        self.assertEqual(out["meetingPlatform"], "ZOOM")

    def test_gcch_new_format_link_is_kept_whole(self):
        out = index.validate_parsed_data({"meetingPlatform": "TEAMS", "meetingId": self.GCCH_MEET})
        self.assertEqual(out["meetingId"], self.GCCH_MEET)
        self.assertIsNone(out.get("meetingPassword"))

    def test_link_from_invitation_replaces_a_number_the_model_extracted(self):
        text = f"Join ZoomGov Meeting\n{self.ZOOMGOV}.\nMeeting ID: 160 123 4567\nPasscode: 123456"
        out = index.validate_parsed_data(
            {"meetingPlatform": "ZOOM", "meetingId": "1601234567", "meetingPassword": "123456"},
            text,
        )
        self.assertEqual(out["meetingId"], self.ZOOMGOV)
        self.assertEqual(out["meetingPassword"], "123456")

        text = f"Microsoft Teams meeting\nJoin: {self.GCCH_MEET}\nMeeting ID: 243 574 196 567 966"
        out = index.validate_parsed_data(
            {
                "meetingPlatform": "TEAMS",
                "meetingId": "243574196567966",
                "meetingPassword": "ixpjsDWNj8cLxyHlQD",
            },
            text,
        )
        self.assertEqual(out["meetingId"], self.GCCH_MEET)

    def test_platform_is_taken_from_a_gov_link_when_the_model_gave_none(self):
        out = index.validate_parsed_data({"meetingId": None}, f"Click here: <{self.DOD_MEETUP}>")
        self.assertEqual(out["meetingPlatform"], "TEAMS")
        self.assertEqual(out["meetingId"], self.DOD_MEETUP)

    def test_commercial_invitations_are_unchanged(self):
        out = index.validate_parsed_data(
            {"meetingPlatform": "ZOOM", "meetingId": "https://zoom.us/j/96187501703"},
            "Join https://zoom.us/j/96187501703",
        )
        self.assertEqual(out["meetingId"], "96187501703")
        out = index.validate_parsed_data(
            {
                "meetingPlatform": "TEAMS",
                "meetingId": "https://teams.microsoft.com/meet/243574196567966?p=abc",
            },
            "Join https://teams.microsoft.com/meet/243574196567966?p=abc",
        )
        self.assertEqual(out["meetingId"], "243574196567966")

    def test_a_gov_link_of_another_platform_is_not_taken(self):
        out = index.validate_parsed_data(
            {"meetingPlatform": "ZOOM", "meetingId": "96187501703"},
            f"Zoom: 96187501703. Backup: {self.GCCH_MEET}",
        )
        self.assertEqual(out["meetingId"], "96187501703")
        self.assertEqual(out["meetingPlatform"], "ZOOM")


class TestHandlerLogging(unittest.TestCase):
    INVITATION = "Join Zoom https://zoom.us/j/96187501703 Passcode: 987654xyz"

    def run_handler(self, model_text):
        from unittest.mock import MagicMock, patch

        bedrock = MagicMock()
        bedrock.converse.return_value = {"output": {"message": {"content": [{"text": model_text}]}}}
        with (
            patch.object(index, "bedrock", bedrock),
            patch.object(index, "read_setting", return_value="us.anthropic.claude-test"),
            self.assertLogs(index.logger, level="DEBUG") as captured,
        ):
            response = json.loads(
                index.handler({"arguments": {"invitationText": self.INVITATION}}, None)
            )
        return response, "\n".join(captured.output)

    def test_parsed_invitation_is_logged_without_its_content(self):
        parsed = {
            "meetingName": "Quarterly planning",
            "meetingPlatform": "ZOOM",
            "meetingId": "96187501703",
            "meetingPassword": "987654xyz",
            "agenda": None,
        }
        response, output = self.run_handler(json.dumps(parsed))
        self.assertTrue(response["success"])
        self.assertEqual(response["data"]["meetingPassword"], "987654xyz")
        self.assertNotIn("987654xyz", output)
        self.assertNotIn("Quarterly planning", output)
        self.assertNotIn("96187501703", output)
        self.assertIn(f"{len(self.INVITATION)} characters", output)
        self.assertIn("success=True, platform=ZOOM", output)
        self.assertIn("meetingPassword", output)

    def test_unparseable_model_response_is_logged_without_its_content(self):
        response, output = self.run_handler("Passcode is 987654xyz, no JSON here")
        self.assertFalse(response["success"])
        self.assertNotIn("987654xyz", output)
        self.assertIn("success=False", output)

    def test_null_arguments_return_the_missing_text_error(self):
        response = json.loads(index.handler({"arguments": None}, None))
        self.assertFalse(response["success"])
        self.assertIn("required", response["error"])
