# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Static contract tests for the AppSync API (no AWS).

The GraphQL surface is defined in three places that have to agree:

1. `source/appsync/schema.graphql` — the SDL that `AppSyncSchema` uploads.
2. `deployment/lma-ai-stack.yaml` — 74 `AWS::AppSync::Resolver` resources, each
   naming a `TypeName` / `FieldName` pair and (usually) a mapping-template file.
3. `source/ui/src/graphql/` and the UI components — the operations the React app
   actually sends.

Nothing checks that they agree. A resolver attached to a field that the schema
does not declare fails at deploy time; a UI operation selecting a field the
schema does not declare fails at run time, per request, with an error the user
sees but CI never does. The integration suite's `test_appsync_reachable` proves
the endpoint answers, not that any particular field resolves.

These tests parse all three and assert the invariants. They need no AWS, no
credentials and no deployed stack, and run in under a second.

Run via `make test-appsync` or pytest directly.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

import pytest
from ai_stack_templates import all_template_paths, flattened

# graphql-core is a dev dependency of lib/lma_sdk, installed by
# `make setup-cli-dev`. Imported unconditionally on purpose: skipping the whole
# module when it is absent would let CI report green without having checked
# anything.
from graphql import (
    GraphQLObjectType,
    GraphQLScalarType,
    build_ast_schema,
    get_named_type,
    parse,
    validate,
)
from graphql.language.ast import (
    InterfaceTypeDefinitionNode,
    ObjectTypeDefinitionNode,
    ObjectTypeExtensionNode,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
AI_STACK = REPO_ROOT / "lma-ai-stack"
TEMPLATE = AI_STACK / "deployment" / "lma-ai-stack.yaml"
# Every AI stack template file, the nested ones included; see ai_stack_templates.
_ALL_TEMPLATES_TEXT = "\n".join(path.read_text() for path in all_template_paths())
APPSYNC_DIR = AI_STACK / "source" / "appsync"
SCHEMA = APPSYNC_DIR / "schema.graphql"
UI_SRC = AI_STACK / "source" / "ui" / "src"

# AppSync supplies these scalars and auth directives implicitly, so the SDL in
# the repo never declares them and graphql-core cannot build it as-is. Declaring
# them here is the whole shim: nothing else about the schema is altered, so a
# field name or type that graphql-core resolves is one AppSync resolves too.
APPSYNC_PRELUDE = """
scalar AWSDate
scalar AWSTime
scalar AWSDateTime
scalar AWSTimestamp
scalar AWSEmail
scalar AWSJSON
scalar AWSURL
scalar AWSPhone
scalar AWSIPAddress
directive @aws_subscribe(mutations: [String!]!) on FIELD_DEFINITION
directive @aws_auth(cognito_groups: [String!]) on FIELD_DEFINITION
directive @aws_cognito_user_pools(
    cognito_groups: [String!]
) on OBJECT | FIELD_DEFINITION
directive @aws_iam on OBJECT | FIELD_DEFINITION
directive @aws_api_key on OBJECT | FIELD_DEFINITION
directive @aws_oidc on OBJECT | FIELD_DEFINITION
directive @aws_lambda on OBJECT | FIELD_DEFINITION
"""


# ── schema ──────────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def schema_sdl() -> str:
    return SCHEMA.read_text()


@pytest.fixture(scope="module")
def schema(schema_sdl: str):
    """The executable schema, for validating operations against."""
    return build_ast_schema(
        parse(APPSYNC_PRELUDE + schema_sdl),
        # AppSync accepts SDL that graphql-core's strict rules reject (unknown
        # directive locations, repeated auth directives). Field and type
        # resolution — which is all these tests rely on — is unaffected.
        assume_valid_sdl=True,
    )


@pytest.fixture(scope="module")
def schema_fields(schema_sdl: str) -> dict[str, set[str]]:
    """Map of type name -> declared field names, from the SDL directly.

    Read from the AST rather than the built schema so a type that only appears
    in an `extend` block is still accounted for.
    """
    fields: dict[str, set[str]] = {}
    for node in parse(schema_sdl).definitions:
        if isinstance(
            node,
            (
                ObjectTypeDefinitionNode,
                ObjectTypeExtensionNode,
                InterfaceTypeDefinitionNode,
            ),
        ):
            fields.setdefault(node.name.value, set()).update(
                field.name.value for field in (node.fields or [])
            )
    return fields


@pytest.fixture(scope="module")
def field_nodes(schema_sdl: str) -> dict[tuple[str, str], object]:
    """Map of (type name, field name) -> AST node, so directives stay readable.

    `schema_fields` above keeps only names; the group-restriction tests need the
    directives attached to each field, which the built schema does not expose
    for AppSync's auth directives.
    """
    nodes: dict[tuple[str, str], object] = {}
    for node in parse(schema_sdl).definitions:
        if isinstance(node, (ObjectTypeDefinitionNode, ObjectTypeExtensionNode)):
            for field in node.fields or []:
                nodes[(node.name.value, field.name.value)] = field
    return nodes


# ── administrative operations are pinned to the Admin group ─────────────────

# Each of these changes, or reads, something that is account-wide: one stored
# configuration record drives every meeting in the deployment, and the user
# operations act on the Cognito pool itself. They are pinned to the "Admin"
# group in the SDL, and the resolver behind each one re-checks the same claim, so
# the directive is one of two independent places the constraint lives. This test
# is what holds the SDL half in place.
ADMIN_ONLY_FIELDS = [
    ("Mutation", "updateAsrConfig"),
    ("Mutation", "updateChatButtonConfig"),
    ("Mutation", "updateLLMPromptTemplate"),
    ("Mutation", "updateNovaSonicConfig"),
    ("Mutation", "installMCPServer"),
    ("Mutation", "uninstallMCPServer"),
    ("Mutation", "updateMCPServer"),
    ("Mutation", "updateMCPServerCredentials"),
    # The MCP server library. Both fields also accept IAM-signed callers (the
    # LMA SDK and CLI): the export as getNovaSonicConfig does, since it carries
    # no credentials; the import by design, for an operator's principal granted
    # appsync:GraphQL on the deployment's API (who may call it is documented in
    # docs/mcp-servers.md, "Exporting and Importing the Server Library"). The
    # stack's own roles with broad grants are denied it;
    # test_mcp_library_import_scope.py holds that.
    # mcp_server_manager re-checks the Admin group for a user-pool caller.
    ("Query", "exportMCPServerLibrary"),
    ("Mutation", "importMCPServerLibrary"),
    # The meeting assistant's skills library: every write, and the export of the
    # whole library. Each also accepts IAM-signed callers (the LMA SDK and CLI),
    # as the MCP server library does, and skills_manager re-checks the Admin
    # group for a user-pool caller. The stack's own roles with broad grants are
    # denied the writes; test_mcp_library_import_scope.py holds that.
    ("Mutation", "createSkill"),
    ("Mutation", "updateSkill"),
    ("Mutation", "deleteSkill"),
    ("Mutation", "importSkill"),
    ("Mutation", "importSkillLibrary"),
    ("Query", "exportSkillLibrary"),
    ("Mutation", "initOAuthFlow"),
    ("Mutation", "handleOAuthCallback"),
    ("Mutation", "createUser"),
    ("Mutation", "setUserRole"),
    ("Mutation", "deleteUser"),
    ("Mutation", "setUserAccountNames"),
    ("Query", "listAllAdvanceConsents"),
    ("Mutation", "withdrawAdvanceConsentAsAdmin"),
    ("Mutation", "deleteAdvanceConsentRecords"),
    ("Query", "getLLMPromptTemplate"),
    ("Query", "getNovaSonicConfig"),
    ("Query", "listUsers"),
    # The price table behind every meeting's cost estimate.
    ("Mutation", "updateCallPricing"),
    ("Query", "getCallPricing"),
    # Custom vocabulary suggestions: an accept changes the Amazon Transcribe
    # custom vocabulary every meeting is transcribed with.
    ("Query", "listVocabularySuggestions"),
    ("Mutation", "acceptVocabularySuggestions"),
    ("Mutation", "rejectVocabularySuggestions"),
    # The configuration history: who changed the account-wide configuration and
    # what it held, and putting an earlier state of it back.
    ("Query", "listConfigurationRevisions"),
    ("Query", "getConfigurationRevision"),
    ("Query", "diffConfigurationRevisions"),
    ("Mutation", "restoreConfigurationRevision"),
    ("Mutation", "labelConfigurationRevision"),
    ("Mutation", "createConfigurationProfile"),
    ("Mutation", "deleteConfigurationProfile"),
    ("Mutation", "activateConfigurationProfile"),
    ("Query", "listConfigurationProfiles"),
    # The configuration editor: every section of the account-wide configuration,
    # read and saved together.
    ("Query", "getConfiguration"),
    ("Mutation", "updateConfiguration"),
    # Troubleshooting agent diagnoses, of the deployment or of one meeting or
    # Virtual Participant.
    ("Mutation", "startTroubleshooting"),
    ("Query", "getTroubleshootingJob"),
]

# Reads every Admin and User performs in the course of using the product, so the
# group argument names both roles and narrowing it would remove a feature (which
# roles every field admits is held to role-matrix.json by test_role_matrix.py):
#
# * getChatButtonConfig -- the Meeting Assist chat panel renders its quick-action
#   buttons from this record for whoever is viewing the meeting.
# * getAsrConfig -- the Stream Audio and Upload Audio forms read which engine is
#   selected, because the capture sample rate and the speaker-count field depend
#   on it. The Virtual Participant task role reads it with SigV4 as well, which
#   is a separate authorization mode and would be unaffected either way.
# * listInstalledMCPServers / getMCPServer -- which servers are installed is
#   account-wide information the meeting assistant's users are meant to see;
#   managing them is what belongs to the Admin group. `redact_server` in
#   mcp_server_manager projects AuthConfig away on this path, and
#   test_mcp_server_manager.py pins both that and the open read.
# * listSkills / getSkill / exportSkill -- the meeting assistant's skills, as
#   listInstalledMCPServers is: account-wide guidance that shapes the answers
#   every user gets, holding no credential. Writing them belongs to the Admin
#   group. test_skills_manager.py pins the open read.
# * getMeetingConsentDefaults -- the Create Virtual Participant form reads the
#   deployment's consent mode, rule and per-meeting-choice switch to show which
#   consent choices apply. It returns those three values and the retention
#   sentences a consent notice's {retention} is filled with, which describe the
#   deployment's Retention settings and no meeting.
# * listSummaryProfiles -- the forms that choose a meeting's summary profile list
#   the profiles a meeting may name: each one's name, label, description and
#   whether it lists structured action items. Never its prompts.
#   meeting_preparation_resolver/test_index.py pins the shape.
UNRESTRICTED_READS = [
    ("Query", "getChatButtonConfig"),
    ("Query", "getAsrConfig"),
    ("Query", "getMeetingConsentDefaults"),
    ("Query", "listInstalledMCPServers"),
    ("Query", "getMCPServer"),
    ("Query", "listSkills"),
    ("Query", "getSkill"),
    ("Query", "exportSkill"),
    ("Query", "listSummaryProfiles"),
    ("Query", "getVirtualParticipantVideoRecording"),
]

# Everything else the schema declares. Listed so that the three lists together
# have to account for every field: without this, a new administrative mutation
# added later with no group argument would pass the suite by simply not being
# mentioned anywhere, which is the drift these tests exist to catch. Membership
# here is a claim that the operation acts on one meeting, on the caller's own
# data, or is reached only by a service role with SigV4 -- not that it is
# unimportant. Moving a field onto one of the lists above is the deliberate act
# that adding it here avoids.
OTHER_FIELDS = [
    # What the realtime API published since a cursor: served by the REST API
    # only (a native route; AppSync has no resolver for it), after the same
    # meeting check as subscribing, each item filtered as its live message was.
    ("Query", "changesSince"),
    # Writes on the event-sourcing path, reached by the Kinesis consumer and the
    # Virtual Participant with SigV4 (`type Mutation @aws_iam`).
    ("Mutation", "createCall"),
    ("Mutation", "updateCallStatus"),
    ("Mutation", "updateCallAggregation"),
    ("Mutation", "updateRecordingUrl"),
    ("Mutation", "updateVideoRecordingUrl"),
    ("Mutation", "updateCaptureContext"),
    ("Mutation", "updateTranscriptionPause"),
    ("Mutation", "addCallDetectedLanguage"),
    ("Mutation", "startCallSession"),
    ("Mutation", "updateAgent"),
    ("Mutation", "addCallSummaryText"),
    ("Mutation", "addTranscriptSegment"),
    ("Mutation", "addVideoKeyframe"),
    ("Mutation", "addChatAttachment"),
    # A meeting notification, published by a backend with SigV4 (the hosted MCP
    # server after checking the MCP caller may see the meeting); recipients come
    # from the meeting in the resolver.
    ("Mutation", "publishMeetingNotification"),
    ("Mutation", "addChatToken"),
    # A signed upload for the caller's own meeting assistant conversation about one
    # meeting, authorized in the resolver by getCall's rule (Admins and Users only).
    ("Mutation", "createAssistantAttachmentUpload"),
    # One meeting at a time, authorized per meeting by the resolver against its
    # owner and share list rather than by group.
    ("Mutation", "updateSpeakerIdentities"),
    ("Mutation", "resolveSpeakerNames"),
    # The summary of one meeting: updateCallSummaryText carries the owner/share
    # rule as a DynamoDB condition, and regenerateCallSummary is a Lambda
    # resolver that applies the same rule in `caller_may_edit`.
    ("Mutation", "updateCallSummaryText"),
    ("Mutation", "regenerateCallSummary"),
    # The agenda of one meeting, under the same owner/share condition as the
    # summary write.
    ("Mutation", "updateCallAgenda"),
    # Lambda resolver applying the same rule in `caller_may_edit`.
    ("Mutation", "deriveCallAgenda"),
    # The preparation of one meeting: one Lambda resolver applies the same
    # owner/share rule and restates it in the write's DynamoDB condition.
    ("Mutation", "updateCallMeetingContext"),
    ("Mutation", "updateCallChecklist"),
    ("Mutation", "updateCallChecklistItem"),
    ("Mutation", "updateCallLabels"),
    ("Mutation", "updateCallAudience"),
    ("Mutation", "updateCallSummaryProfile"),
    ("Mutation", "updateCallGuidance"),
    # The participant list of one meeting: the same Lambda resolver, on the
    # narrower owner-or-Admin rule, restated in the write's DynamoDB condition.
    ("Mutation", "updateCallParticipants"),
    # Account status of, and Participant accounts for, the people on one
    # meeting's list: the user management Lambda checks the caller owns the
    # meeting (or is an Admin) and that each address is on its list.
    ("Query", "getMeetingParticipantAccounts"),
    ("Mutation", "createParticipantAccounts"),
    # The participant list's account search: Admin and User; the user
    # management Lambda answers at most ten accounts, by prefix, with their
    # display name and address only, and counts a User's searches a day.
    ("Query", "searchAccounts"),
    # A Participant's read-only view: the Participant group only, and each
    # meeting only when its SharedWith names the caller (participant_meeting_resolver).
    ("Query", "listParticipantMeetings"),
    ("Query", "getParticipantMeeting"),
    ("Query", "getParticipantMeetingTranscript"),
    ("Query", "getParticipantMeetingRecordings"),
    # Recording links for Admins and Users, each meeting only for the callers
    # getCall answers (participant_meeting_resolver's can_open).
    ("Query", "getMeetingRecordingLinks"),
    # Consent given in advance: every signed-in role, each acting on the
    # caller's own records only, kept under the email address the user pool
    # holds for them (advance_consent_resolver).
    ("Query", "listMyAdvanceConsents"),
    ("Query", "getAdvanceConsentInvitation"),
    ("Mutation", "giveAdvanceConsent"),
    ("Mutation", "withdrawAdvanceConsent"),
    ("Mutation", "askToBeAddedToMeeting"),
    ("Mutation", "updateMyAccountNames"),
    # A digest of one meeting: a Lambda resolver applying the same rule in
    # `caller_may_edit`.
    ("Mutation", "requestMeetingDigest"),
    # The whiteboards of one meeting: one Lambda resolver applies the getCall rule
    # to the reads and restates the owner/share rule in each write transaction.
    ("Query", "listMeetingWhiteboards"),
    ("Query", "getMeetingWhiteboard"),
    ("Query", "listMeetingWhiteboardVersions"),
    ("Mutation", "createMeetingWhiteboard"),
    ("Mutation", "updateMeetingWhiteboard"),
    ("Mutation", "deleteMeetingWhiteboard"),
    ("Mutation", "updateCallWhiteboards"),
    ("Mutation", "requestWhiteboardUpdate"),
    # A meeting's playbook: the same Lambda resolver lets the meeting's owner and
    # Admins apply one (and refuses Participants), and answers the options with
    # the getCall rule when a meeting is named.
    ("Query", "meetingPlaybookOptions"),
    ("Mutation", "applyMeetingPlaybook"),
    # The consent record of one meeting: one Lambda resolver applies each
    # operation's rule against the meeting's owner and share list, and the
    # evidence mutation accepts backend roles only.
    ("Mutation", "startMeetingConsent"),
    ("Mutation", "recordMeetingConsentNotice"),
    ("Mutation", "setMeetingConsentParticipants"),
    ("Mutation", "recordMeetingConsentEvent"),
    ("Mutation", "attestMeetingConsent"),
    ("Mutation", "addMeetingConsentEvidence"),
    ("Mutation", "verifyMeetingConsentEvidence"),
    # An archive of one meeting's files: a Lambda resolver applying getCall's
    # rule, which reads an archive back only for the caller who started it.
    ("Mutation", "prepareMeetingArchive"),
    ("Query", "getMeetingArchive"),
    ("Mutation", "deleteCall"),
    ("Mutation", "shareCall"),
    ("Mutation", "unshareCall"),
    ("Mutation", "deleteTranscriptSegment"),
    ("Mutation", "shareTranscriptSegment"),
    ("Mutation", "shareMeetings"),
    ("Mutation", "deleteMeetings"),
    ("Mutation", "createUploadMeeting"),
    ("Mutation", "sendChatMessage"),
    ("Mutation", "acknowledgeVPFailure"),
    # A user's own Virtual Participants.
    ("Mutation", "createVirtualParticipant"),
    ("Mutation", "updateVirtualParticipant"),
    ("Mutation", "updateScheduledVirtualParticipant"),
    ("Mutation", "endVirtualParticipant"),
    # Lambda resolver: the Virtual Participant's owner or an Admin; the launch is
    # built from the row and the caller (start.py).
    ("Mutation", "startVirtualParticipant"),
    # Lambda resolver: the Virtual Participant's owner or an Admin, who must also
    # be the meeting's owner or an Admin (rejoin.py).
    ("Mutation", "rejoinVirtualParticipant"),
    # Lambda resolver: the source Virtual Participant's owner or an Admin; the
    # new one belongs to the caller (join_again.py).
    ("Mutation", "joinAgainVirtualParticipant"),
    # Lambda resolver (meeting_reopen_resolver): the meeting's owner or an Admin.
    ("Mutation", "reopenMeeting"),
    ("Mutation", "deleteVirtualParticipants"),
    ("Mutation", "shareVirtualParticipant"),
    ("Mutation", "unshareVirtualParticipant"),
    ("Mutation", "toggleVNCPreview"),
    ("Mutation", "createMicrovmVncToken"),
    ("Mutation", "createVncEdgeToken"),
    # A user acting on their own account: their voice, their credentials, their
    # browser profile, their API keys. First-party by design -- nobody may
    # consent, enroll or store credentials on another person's behalf -- so a
    # group argument would be the wrong control here.
    ("Mutation", "grantVoiceConsent"),
    ("Mutation", "enrolMyVoice"),
    ("Mutation", "revokeVoiceConsent"),
    ("Mutation", "generateMCPApiKey"),
    ("Mutation", "revokeMCPApiKey"),
    ("Mutation", "setMyZoomCredentials"),
    ("Mutation", "deleteMyZoomCredentials"),
    ("Mutation", "deleteMyChromeProfile"),
    # The caller's own view of one meeting's notifications (after the meeting's
    # access check), and their own muted categories.
    ("Mutation", "updateMyMeetingNotificationState"),
    ("Mutation", "updateMyNotificationPreferences"),
    ("Query", "getMyMeetingNotificationState"),
    ("Query", "getMyNotificationPreferences"),
    # Reads scoped to the caller, to one meeting, or to the caller's own record.
    ("Query", "getCall"),
    # One meeting's cost estimate, authorized in the resolver by getCall's rule.
    ("Query", "getCallCost"),
    # One meeting's live guidance status, authorized in the resolver by the
    # digest's rule (owner, users it is shared with, Admins).
    ("Query", "meetingGuidanceStatus"),
    ("Query", "voiceEnrollmentTerms"),
    ("Query", "getTranscriptSegments"),
    ("Query", "getTranscriptSegmentsWithSentiment"),
    # One meeting's key frames, authorized in the resolver by getCall's rule.
    ("Query", "getVideoKeyframes"),
    # One meeting's chat attachments, authorized in the resolver by getCall's rule.
    ("Query", "getChatAttachments"),
    # A file of one requester's meeting assistant conversation, for the meeting
    # assistant: backend roles only (@aws_iam alone).
    ("Query", "getAssistantAttachment"),
    # One meeting's consent record, authorized in the resolver by getCall's rule.
    ("Query", "getMeetingConsent"),
    # One meeting's notifications, after meetingAccess.js applies getCall's rule.
    ("Query", "listMeetingNotifications"),
    ("Query", "listCallsDateRange"),
    ("Query", "getCallCount"),
    ("Query", "queryKnowledgeBase"),
    ("Query", "listVirtualParticipants"),
    ("Query", "getVirtualParticipant"),
    ("Query", "parseMeetingInvitation"),
    ("Query", "listMCPApiKeys"),
    ("Query", "getMyZoomCredentialsStatus"),
    ("Query", "getMyChromeProfileStatus"),
]


def _cognito_groups(field) -> tuple[str, ...] | None:
    """The `cognito_groups` argument of a field's `@aws_cognito_user_pools`.

    `None` when the field carries no such directive, and an empty tuple when it
    carries the directive without a group argument.
    """
    for directive in field.directives:
        if directive.name.value != "aws_cognito_user_pools":
            continue
        for argument in directive.arguments:
            if argument.name.value == "cognito_groups":
                # A list in every current use, but the directive also accepts a
                # bare string. `values` is absent on a StringValueNode, and
                # reading it blindly would raise AttributeError from inside the
                # helper instead of failing the assertion with a message.
                values = getattr(argument.value, "values", None)
                if values is None:
                    return (argument.value.value,)
                return tuple(value.value for value in values)
        return ()
    return None


@pytest.mark.parametrize("type_name,field_name", ADMIN_ONLY_FIELDS, ids=lambda part: str(part))
def test_administrative_operation_is_restricted_to_the_admin_group(
    type_name: str, field_name: str, field_nodes: dict[tuple[str, str], object]
) -> None:
    field = field_nodes.get((type_name, field_name))
    assert field is not None, f"{SCHEMA.name} no longer declares {type_name}.{field_name}"
    groups = _cognito_groups(field)
    assert groups is not None, (
        f"{type_name}.{field_name} carries no @aws_cognito_user_pools directive"
    )
    assert "Admin" in groups, (
        f"{type_name}.{field_name} is an administrative operation, so its "
        f'@aws_cognito_user_pools directive must name cognito_groups: ["Admin"]; '
        f"it names {list(groups)}"
    )


@pytest.mark.parametrize("type_name,field_name", UNRESTRICTED_READS, ids=lambda part: str(part))
def test_read_used_by_every_admin_and_user_is_available_to_both(
    type_name: str, field_name: str, field_nodes: dict[tuple[str, str], object]
) -> None:
    """Narrowing one of these to the Admin group would remove a feature for most users."""
    field = field_nodes.get((type_name, field_name))
    assert field is not None, f"{SCHEMA.name} no longer declares {type_name}.{field_name}"
    groups = _cognito_groups(field) or ()
    assert {"Admin", "User"} <= set(groups), (
        f"{type_name}.{field_name} is read by every Admin and User, so its "
        f'@aws_cognito_user_pools directive must name both "Admin" and "User"; it names {list(groups)}'
    )


def test_every_mutation_and_query_field_is_classified(
    schema_fields: dict[str, set[str]],
) -> None:
    """The three lists above must account for every field the schema declares.

    Each of the other tests here is parametrized over one of those lists, so an
    operation nobody listed is an operation nothing checks. Adding a field to the
    schema therefore fails this test until somebody says which kind it is -- which
    is the point: for an administrative operation, the answer is a group argument
    and a resolver-side check, and the alternative to being asked is shipping
    without either.
    """
    classified = {(type_name, field) for type_name, field in ADMIN_ONLY_FIELDS}
    classified |= {(type_name, field) for type_name, field in UNRESTRICTED_READS}
    classified |= {(type_name, field) for type_name, field in OTHER_FIELDS}

    declared = {
        (type_name, field)
        for type_name in ("Mutation", "Query")
        for field in schema_fields.get(type_name, set())
    }

    assert declared, "no Mutation or Query fields found -- the SDL parser is not seeing the schema"

    unclassified = declared - classified
    assert not unclassified, (
        "these fields are in the schema but on none of the lists in this file; add "
        "each to ADMIN_ONLY_FIELDS, UNRESTRICTED_READS or OTHER_FIELDS according to "
        f"who should be able to call it: {sorted(unclassified)}"
    )

    stale = classified - declared
    assert not stale, (
        f"these fields are listed in this file but the schema no longer declares them: "
        f"{sorted(stale)}"
    )


def test_no_field_is_classified_twice() -> None:
    """Two lists asserting opposite things about one field would contradict."""
    everything = ADMIN_ONLY_FIELDS + UNRESTRICTED_READS + OTHER_FIELDS
    duplicates = {field for field in everything if everything.count(field) > 1}
    assert not duplicates, f"listed more than once: {sorted(duplicates)}"


# ── resolvers declared in the template ──────────────────────────────────────

# Resource blocks are indented two spaces under `Resources:`; splitting on that
# boundary is enough to attribute properties to the right logical ID without
# needing the CloudFormation intrinsic-tolerant YAML loader.
_RESOURCE_SPLIT = re.compile(r"\n  (?=\w+:\n)")


@dataclass(frozen=True)
class Resolver:
    """One `AWS::AppSync::Resolver` as declared in the template."""

    logical_id: str
    type_name: str
    field_name: str
    files: tuple[str, ...]
    block: str

    def __repr__(self) -> str:  # shows up in pytest parametrize IDs
        return f"{self.type_name}.{self.field_name}"

    @property
    def mapping_source(self) -> str:
        """Everything this resolver's mapping templates contain.

        Inline templates live in the template block; the rest are separate files
        under `source/appsync/`, named by `*S3Location` and uploaded at package
        time. Both are read, because a field name is as easy to get wrong in one
        as in the other.
        """
        parts = [self.block]
        for location in self.files:
            path = (TEMPLATE.parent / location).resolve()
            if path.is_file():
                parts.append(path.read_text())
        return "\n".join(parts)

    @property
    def input_references(self) -> set[str]:
        """Input field names this resolver's mapping templates read.

        Two things that look like field reads are not. A name followed by `(` is
        a method call on the input map itself -- `put(...)`, `entrySet()`,
        `keySet()`, `get(...)` -- excluded by the lookahead; `\\b` before it
        stops the name matching short of the parenthesis. And a name the
        template puts into the map itself is readable from it afterwards without
        being part of the input type.
        """
        source = self.mapping_source
        references = set(re.findall(r"\$ctx\.args\.input\.(\w+)\b(?!\s*\()", source))
        return references - set(re.findall(r'\$ctx\.args\.input\.put\(\s*"(\w+)"', source))


def _load_resolvers() -> list[Resolver]:
    resolvers: list[Resolver] = []
    for block in _RESOURCE_SPLIT.split(_ALL_TEMPLATES_TEXT):
        if "Type: AWS::AppSync::Resolver" not in block:
            continue
        logical_id = block.split(":", 1)[0].strip()
        type_name = re.search(r"^      TypeName: (\S+)", block, re.M)
        field_name = re.search(r"^      FieldName: (\S+)", block, re.M)
        assert type_name and field_name, f"{logical_id} is missing TypeName/FieldName"
        files = tuple(re.findall(r"^      \w*S3Location: (\S+)", block, re.M))
        resolvers.append(
            Resolver(logical_id, type_name.group(1), field_name.group(1), files, block)
        )
    return resolvers


RESOLVERS = _load_resolvers()
RESOLVERS_READING_INPUT = [resolver for resolver in RESOLVERS if resolver.input_references]


def _resolver(type_name: str, field_name: str) -> Resolver:
    matches = [r for r in RESOLVERS if (r.type_name, r.field_name) == (type_name, field_name)]
    assert len(matches) == 1, f"expected exactly one resolver on {type_name}.{field_name}"
    return matches[0]


def test_template_declares_the_expected_resolver_count() -> None:
    """Guards the parser itself.

    Every other resolver test is parametrized over `RESOLVERS`, so a regex that
    silently stops matching would turn this file green by collecting nothing.
    """
    assert len(RESOLVERS) >= 70, f"only parsed {len(RESOLVERS)} resolvers from {TEMPLATE.name}"


@pytest.mark.parametrize("resolver", RESOLVERS, ids=repr)
def test_resolver_field_is_declared_in_the_schema(
    resolver: Resolver, schema_fields: dict[str, set[str]]
) -> None:
    """A resolver on an undeclared field is rejected when the stack deploys."""
    assert resolver.type_name in schema_fields, (
        f"{resolver.logical_id} attaches to type {resolver.type_name!r}, "
        f"which {SCHEMA.name} does not declare"
    )
    assert resolver.field_name in schema_fields[resolver.type_name], (
        f"{resolver.logical_id} attaches to "
        f"{resolver.type_name}.{resolver.field_name}, which {SCHEMA.name} "
        f"does not declare"
    )


@pytest.mark.parametrize("resolver", RESOLVERS, ids=repr)
def test_resolver_mapping_template_files_exist(resolver: Resolver) -> None:
    """`*S3Location` paths are relative to the template and resolved at package time."""
    for location in resolver.files:
        path = (TEMPLATE.parent / location).resolve()
        assert path.is_file(), f"{resolver.logical_id} references missing file {location}"


#: Fields served by a Lambda whose result holds an AWSJSON value, and the test
#: that runs the handler and checks each such value reaches the client encoded
#: once. AppSync serializes an AWSJSON value as JSON whatever it is, so a handler
#: that returns the value's JSON text, under `$util.toJson($ctx.result)`, has it
#: arrive encoded twice: the client's one parse gives text, not the object.
LAMBDA_AWSJSON_FIELDS = {
    ("Query", "exportMCPServerLibrary"): "mcp_server_manager/test_awsjson_encoding.py",
    ("Query", "listInstalledMCPServers"): "mcp_server_manager/test_awsjson_encoding.py",
    ("Query", "getMCPServer"): "mcp_server_manager/test_awsjson_encoding.py",
    ("Mutation", "createSkill"): "skills_manager/test_awsjson_encoding.py",
    ("Mutation", "updateSkill"): "skills_manager/test_awsjson_encoding.py",
    ("Mutation", "deleteSkill"): "skills_manager/test_awsjson_encoding.py",
    ("Query", "listSkills"): "skills_manager/test_awsjson_encoding.py",
    ("Query", "getSkill"): "skills_manager/test_awsjson_encoding.py",
    ("Query", "exportSkill"): "skills_manager/test_awsjson_encoding.py",
    ("Query", "exportSkillLibrary"): "skills_manager/test_awsjson_encoding.py",
    ("Query", "meetingPlaybookOptions"): "meeting_whiteboards/test_awsjson_encoding.py",
}


# Read with the AI stack's nested templates inlined, so a resolver whose data
# source is declared in one (named through `!GetAtt <Stack>.Outputs.<Name>`)
# resolves to that data source; see ai_stack_templates.
_FLAT_RESOURCES = flattened()["Resources"]


def _getatt_target(value) -> str | None:
    target = value.get("Fn::GetAtt") if isinstance(value, dict) else None
    if isinstance(target, list):
        return str(target[0])
    if isinstance(target, str):
        return target.split(".", 1)[0]
    return None


def _lambda_backed(resolver: Resolver) -> bool:
    """Whether a Lambda data source serves the resolver, directly or in its pipeline."""
    properties = _FLAT_RESOURCES[resolver.logical_id].get("Properties") or {}
    pipeline = (properties.get("PipelineConfig") or {}).get("Functions") or []
    candidates = [properties] + [
        _FLAT_RESOURCES[function_id].get("Properties") or {}
        for function_id in map(_getatt_target, pipeline)
        if function_id in _FLAT_RESOURCES
    ]
    return any(
        ((_FLAT_RESOURCES.get(_getatt_target(c.get("DataSourceName"))) or {}).get("Properties") or {})
        .get("Type")
        == "AWS_LAMBDA"
        for c in candidates
    )


def test_lambda_backed_detection_sees_data_sources_in_nested_templates() -> None:
    """Guards the selector below, which must find a Lambda data source wherever it is declared.

    getAsrConfig's data source is declared in a nested template. The resolver of
    a meeting preparation field such as updateCallLabels is in the AI stack's own
    template, but its data source (the meeting preparation Lambda's) is in the
    nested one. listInstalledMCPServers is the control: its resolver and its data
    source are both in the AI stack's own template. All three are Lambda-backed.
    """
    assert _lambda_backed(_resolver("Query", "getAsrConfig"))
    assert _lambda_backed(_resolver("Mutation", "updateCallLabels"))
    assert _lambda_backed(_resolver("Query", "listInstalledMCPServers"))


def _holds_awsjson(graphql_type, seen: tuple[str, ...] = ()) -> bool:
    named = get_named_type(graphql_type)
    if isinstance(named, GraphQLScalarType):
        return named.name == "AWSJSON"
    if isinstance(named, GraphQLObjectType) and named.name not in seen:
        return any(
            _holds_awsjson(field.type, seen + (named.name,)) for field in named.fields.values()
        )
    return False


def test_every_lambda_backed_awsjson_field_has_an_encoding_test(schema) -> None:
    """A Lambda field whose result holds AWSJSON is run through its template in a test.

    The static view cannot tell an object from its JSON text in a handler's
    return value, so the check is the evaluated one named here; this test makes
    sure a new field of that kind gets one.
    """
    found = {
        (resolver.type_name, resolver.field_name)
        for resolver in RESOLVERS
        if _lambda_backed(resolver)
        and _holds_awsjson(schema.type_map[resolver.type_name].fields[resolver.field_name].type)
    }
    assert found, "found no Lambda field holding AWSJSON; the data source parser is broken"
    assert found == set(LAMBDA_AWSJSON_FIELDS), (
        "for a new Lambda field whose result holds AWSJSON, add a test that runs the "
        "handler and parses each AWSJSON value once (as in "
        "mcp_server_manager/test_awsjson_encoding.py), and list it in LAMBDA_AWSJSON_FIELDS"
    )
    functions = AI_STACK / "source" / "lambda_functions"
    for (type_name, field_name), test_file in LAMBDA_AWSJSON_FIELDS.items():
        text = (functions / test_file).read_text()
        assert f'("{type_name}", "{field_name}")' in text, (
            f"{test_file} has no case for {type_name}.{field_name}"
        )


def test_resolvers_reading_the_input_argument_were_found() -> None:
    """Guards the inline-template extractor, as the resolver-count test does."""
    assert len(RESOLVERS_READING_INPUT) >= 5, (
        f"only found {len(RESOLVERS_READING_INPUT)} resolvers reading $ctx.args.input"
    )


@pytest.mark.parametrize("resolver", RESOLVERS_READING_INPUT, ids=repr)
def test_resolver_reads_only_declared_input_fields(resolver: Resolver, schema) -> None:
    """A mapping template reading an undeclared input field reads null forever.

    The field can never arrive -- AppSync rejects an operation that sends it --
    so the attribute the template meant to write is silently never written, with
    no error anywhere. A rename on either side lands here instead.
    """
    root = {"Mutation": schema.mutation_type, "Query": schema.query_type}[resolver.type_name]
    argument = root.fields[resolver.field_name].args["input"]
    input_type = argument.type
    while hasattr(input_type, "of_type"):
        input_type = input_type.of_type
    declared = set(input_type.fields)
    undeclared = resolver.input_references - declared
    assert not undeclared, (
        f"{resolver.logical_id} reads {sorted(undeclared)} from "
        f"{input_type.name}, which {SCHEMA.name} does not declare"
    )


def test_update_virtual_participant_writes_status_only_when_one_is_supplied() -> None:
    """A caller updating one unrelated field must leave the lifecycle status alone.

    `status` is optional on the input for exactly this reason: a caller that owns
    only the CallId, or only the manual-action prompt, sends that field by itself
    and the row keeps whatever status the VP's own lifecycle last wrote.
    """
    resolver = _resolver("Mutation", "updateVirtualParticipant")
    status_set = re.search(
        r"#if\( !\$util\.isNullOrBlank\(\$ctx\.args\.input\.status\) \)\s*\n\s*"
        r'\$util\.qr\( \$expSet\.put\("#status", ":status"\) \)',
        resolver.block,
    )
    assert status_set, "the #status SET is not guarded on status being supplied"


def test_update_virtual_participant_clear_flags_remove_their_attributes() -> None:
    """Clearing has to be expressible, and distinguishable from omission.

    An omitted input field means "leave this attribute as it is", so a detail
    written during one phase of a VP's life can only be taken off the row again
    through an explicit flag that maps to a DynamoDB REMOVE.
    """
    resolver = _resolver("Mutation", "updateVirtualParticipant")
    assert "REMOVE" in resolver.block, "the resolver builds no REMOVE clause"
    for flag, attributes in (
        ("clearErrorMessage", ["errorMessage"]),
        (
            "clearManualAction",
            [
                "manualActionType",
                "manualActionMessage",
                "manualActionTimeoutSeconds",
                "manualActionStartTime",
                # The status the prompt interrupted is bookkeeping for the
                # prompt, so it goes when the prompt goes.
                "statusBeforeManualAction",
            ],
        ),
    ):
        branch = re.search(
            r"#if\( \$util\.defaultIfNull\(\$ctx\.args\.input\."
            + flag
            + r", false\) == true \)(.*?)#(?:else|end)",
            resolver.block,
            re.S,
        )
        assert branch, f"{flag} does not gate a branch of the mapping template"
        for attribute in attributes:
            assert f'$expRemove.add("#{attribute}")' in branch.group(1), (
                f"{flag} does not remove {attribute}"
            )


def test_clearing_a_prompt_is_conditional_on_the_row_the_caller_read() -> None:
    """Both forms of the clear decide what to do from a read, so both are guarded.

    With a status the caller is restoring the status a prompt interrupted, which
    holds only while that prompt is still current. Without one it is clearing
    opportunistically, having seen a row that was not prompting — so the
    condition is the converse, and a prompt raised since does not have its
    description removed from under it. Either way the writer with current
    information wins.
    """
    resolver = _resolver("Mutation", "updateVirtualParticipant")
    # `clearManualAction` gates two blocks: the REMOVE clause earlier in the
    # template, and the condition. Both are wanted elsewhere, so select by
    # content rather than by position.
    gates = re.findall(
        r"#if\(\s*\$util\.defaultIfNull\(\$ctx\.args\.input\.clearManualAction, false\)"
        r" == true\s*\)(.*?)\n        #end",
        resolver.block,
        re.S,
    )
    bodies = [gate for gate in gates if "$conditions.add" in gate]
    assert len(bodies) == 1, "expected exactly one clearManualAction-gated condition block"
    body = bodies[0]
    assert "MANUAL_ACTION_REQUIRED" in body, "the condition does not name the prompting status"
    # The condition's expression names are a separate block from the update's, so
    # a name shared between them would be undeclared in one of the two.
    assert '$conditionNames.put("#conditionStatus", "status")' in body

    resume, opportunistic = (
        re.search(
            r"#if\( !\$util\.isNullOrBlank\(\$ctx\.args\.input\.status\) \)\s*\n\s*"
            r"\$util\.qr\( \$conditions\.add\(\"([^\"]+)\"\) \)",
            body,
        ),
        re.search(
            r"#else\s*\n\s*\$util\.qr\( \$conditions\.add\(\"([^\"]+)\"\) \)",
            body,
        ),
    )
    assert resume and opportunistic, "the two condition expressions are not both set"
    assert resume.group(1) == "#conditionStatus = :promptingStatus"
    # Parenthesised, because it is ANDed with any other condition on the write.
    assert opportunistic.group(1) == (
        "(attribute_not_exists(#conditionStatus) OR #conditionStatus <> :promptingStatus)"
    )


def test_progress_status_is_conditional_on_the_row_not_having_been_ended() -> None:
    """A progress status does not land on a row whose end has been recorded.

    The end request writes `endReason` and stops the task, so a non-terminal
    status arriving afterwards (a write already in flight when the stop came)
    would otherwise leave an ended participant showing as in progress. Terminal
    statuses stay unconditioned, so the participant can still record how it
    ended, and the condition keys on `endReason` rather than on a terminal
    status, so a FAILED written by the launcher or the task reaper — which do
    not write `endReason` — does not stop a running participant reporting.
    """
    resolver = _resolver("Mutation", "updateVirtualParticipant")
    guard = re.search(
        r"#set\( \$terminalStatuses = \[([^\]]*)\] \)\s*\n\s*"
        r"#if\( !\$util\.isNullOrBlank\(\$ctx\.args\.input\.status\) && "
        r"!\$terminalStatuses\.contains\(\$ctx\.args\.input\.status\) \)(.*?)#end",
        resolver.block,
        re.S,
    )
    assert guard, "the progress-status condition is not gated on a non-terminal status"
    terminal = set(re.findall(r'"(\w+)"', guard.group(1)))
    assert terminal == {"COMPLETED", "FAILED", "ENDED", "CANCELLED"}
    assert '$conditionNames.put("#conditionEndReason", "endReason")' in guard.group(2)
    assert '$conditions.add("attribute_not_exists(#conditionEndReason)")' in guard.group(2)

    # The end request is the one writer of endReason. The launcher state
    # machine's and the task reaper's FAILED writes, in the VP stack template,
    # do not carry it: none of that template's update expressions names it,
    # either directly or through an expression attribute name.
    manager = (
        TEMPLATE.parent.parent / "source/lambda_functions/virtual_participant_manager/index.py"
    ).read_text()
    assert "endReason = :end_reason" in manager
    vp_template = (
        TEMPLATE.parent.parent.parent / "lma-virtual-participant-stack/template.yaml"
    ).read_text()
    update_expressions = re.findall(r"UpdateExpression[\"']?\s*[:=]\s*\(?\s*([^\n]+)", vp_template)
    assert len(update_expressions) >= 3, "the VP stack's status writes were not found"
    for expression in update_expressions:
        assert "endReason" not in expression, expression
    assert not re.search(r"[\"']endReason[\"']", vp_template), (
        "the VP stack template maps an expression attribute name to endReason"
    )

    # Every condition is emitted, ANDed, in the one condition block.
    assert "${conditionExpression} AND " in resolver.block
    assert re.search(
        r"#if\( !\$conditions\.isEmpty\(\) \)\s*\n\s*,\"condition\": \{\s*\n\s*"
        r"\"expression\": \"\$conditionExpression\"",
        resolver.block,
    ), "the condition block does not carry the combined expression"


def test_the_prompt_template_resolvers_both_name_the_field_they_serve() -> None:
    """One Lambda answers both the read and the write, and dispatches on this.

    The read moved off a DynamoDB data source because the shared configuration
    table stores a record's body compressed and an AppSync JavaScript resolver
    cannot decompress one. The function refuses a request that names no field
    rather than inferring one from the argument shape, so a resolver that
    stopped forwarding `ctx.info.fieldName` would fail every call -- which is
    better than a read being treated as a write, and is what this pins.
    """
    for type_name, field_name in (
        ("Query", "getLLMPromptTemplate"),
        ("Mutation", "updateLLMPromptTemplate"),
        ("Query", "getCallCost"),
        ("Query", "getCallPricing"),
        ("Mutation", "updateCallPricing"),
    ):
        resolver = _resolver(type_name, field_name)
        assert "ctx.info.fieldName" in resolver.mapping_source, (
            f"{resolver.logical_id} does not forward ctx.info.fieldName, which the "
            "function it invokes requires"
        )
        assert "operation: 'Invoke'" in resolver.mapping_source, (
            f"{resolver.logical_id} is no longer a Lambda invocation"
        )


# Files in appsync/ that are not resolver code and are never deployed.
NOT_DEPLOYED = {
    # Who may call each field; read by the tests that hold the schema to it.
    "role-matrix.json",
}


def test_every_appsync_source_file_is_referenced_by_the_template() -> None:
    """An unreferenced resolver file is never uploaded, so it silently does nothing."""
    referenced = set(re.findall(r"\.\./source/appsync/([\w.\-]+)", _ALL_TEMPLATES_TEXT))
    on_disk = {path.name for path in APPSYNC_DIR.iterdir() if path.is_file()} - NOT_DEPLOYED
    assert not (on_disk - referenced), (
        f"files in {APPSYNC_DIR.name}/ that no template resource references: "
        f"{sorted(on_disk - referenced)}"
    )


def test_subscriptions_are_wired_to_declared_mutations(schema_sdl: str) -> None:
    """`@aws_subscribe(mutations: [...])` naming an absent mutation fails schema creation."""
    document = parse(schema_sdl)
    mutations: set[str] = set()
    subscriptions = []
    for node in document.definitions:
        if not isinstance(node, (ObjectTypeDefinitionNode, ObjectTypeExtensionNode)):
            continue
        if node.name.value == "Mutation":
            mutations.update(field.name.value for field in (node.fields or []))
        elif node.name.value == "Subscription":
            subscriptions.extend(node.fields or [])

    assert mutations, "no Mutation type found — the SDL parser is not seeing the schema"
    assert subscriptions, "no Subscription type found — the SDL parser is not seeing the schema"

    unknown = []
    for field in subscriptions:
        for directive in field.directives:
            if directive.name.value != "aws_subscribe":
                continue
            for argument in directive.arguments:
                for value in argument.value.values:
                    if value.value.strip() not in mutations:
                        unknown.append(f"{field.name.value} -> {value.value}")
    assert not unknown, f"@aws_subscribe names mutations the schema does not declare: {unknown}"


# ── operations the UI sends ─────────────────────────────────────────────────

# Comments are stripped before extraction: a backtick pair inside a JSDoc block
# (`...` around inline code) otherwise yields a "literal" starting with a word
# like `query`.
_BLOCK_COMMENT = re.compile(r"/\*.*?\*/", re.S)
_LINE_COMMENT = re.compile(r"^\s*//.*$", re.M)

# A template literal whose content opens with an operation keyword, an optional
# operation name, then a variable list or a selection set. Interpolated literals
# (`${...}`) are not GraphQL documents on their own and are skipped.
_OPERATION_LITERAL = re.compile(
    r"`(\s*(?:query|mutation|subscription)\s+\w*\s*[({][^`]*)`",
    re.S,
)


def _ui_operations() -> list[tuple[str, str]]:
    """Every GraphQL document embedded in the UI, as (label, body) pairs."""
    operations: list[tuple[str, str]] = []
    for path in sorted(UI_SRC.rglob("*.js")) + sorted(UI_SRC.rglob("*.jsx")):
        if ".test." in path.name:
            # Unit tests quote documents of their own to exercise the clients
            # (the document reader's refusals among them); they send nothing.
            continue
        source = _LINE_COMMENT.sub("", _BLOCK_COMMENT.sub("", path.read_text()))
        for body in _OPERATION_LITERAL.findall(source):
            if "${" in body:
                continue
            named = re.search(r"\b(?:query|mutation|subscription)\s+(\w+)", body)
            label = f"{path.relative_to(UI_SRC)}::{named.group(1) if named else 'anonymous'}"
            operations.append((label, body))
    return operations


UI_OPERATIONS = _ui_operations()


def test_ui_operations_were_found() -> None:
    """Guards the extractor, for the same reason as the resolver-count test."""
    assert len(UI_OPERATIONS) >= 90, f"only extracted {len(UI_OPERATIONS)} UI operations"


@pytest.mark.parametrize(
    "body", [body for _, body in UI_OPERATIONS], ids=[label for label, _ in UI_OPERATIONS]
)
def test_ui_operation_validates_against_the_schema(body: str, schema) -> None:
    """Each UI document selects only fields, arguments and types the schema declares."""
    errors = validate(schema, parse(body))
    assert not errors, "\n".join(error.message for error in errors)


# ── operations the hosted MCP server sends ──────────────────────────────────

MCP_TOOLS_DIR = AI_STACK / "source" / "lambda_functions" / "mcp_analytics" / "tools"

# A triple-quoted Python string whose content opens with an operation keyword
# and a name: the GraphQL documents the MCP tools send to AppSync.
_PY_OPERATION = re.compile(r'"""\s*((?:query|mutation)\s+\w+\s*[({].*?)"""', re.S)


def _subscribed_call_fields() -> str:
    source = (MCP_TOOLS_DIR / "call_fields.py").read_text()
    return re.search(r'SUBSCRIBED_CALL_FIELDS = """(.*?)"""', source, re.S).group(1)


# The publish helper the MCP tools call (guidance.push) sends its mutation from
# the configuration layer, with the MCP server function's role.
NOTIFICATIONS_HELPER = (
    AI_STACK
    / "source"
    / "lambda_layers"
    / "configuration_layer"
    / "lma_notifications"
    / "__init__.py"
)


def _mcp_operations() -> list[tuple[str, str]]:
    operations = []
    for path in [*sorted(MCP_TOOLS_DIR.glob("*.py")), NOTIFICATIONS_HELPER]:
        if path.name.startswith("test_"):
            continue
        for body in _PY_OPERATION.findall(path.read_text()):
            # A document that selects the Call fields onUpdateCall subscribers
            # need names them by a placeholder (tools/call_fields.py).
            body = body.replace("__SUBSCRIBED_CALL_FIELDS__", _subscribed_call_fields())
            named = re.search(r"\b(?:query|mutation)\s+(\w+)", body)
            operations.append((f"{path.name}::{named.group(1)}", body))
    return operations


MCP_OPERATIONS = _mcp_operations()


def test_mcp_operations_were_found() -> None:
    """Guards the extractor: the meeting tools send at least these."""
    names = {label.split("::")[1] for label, _ in MCP_OPERATIONS}
    for name in (
        "ListMeetingNotifications",
        "PublishMeetingNotification",
        "UpdateCallAgenda",
        "UpdateScheduledVirtualParticipant",
        "EndVirtualParticipant",
        "GetCallCost",
        "GetVideoKeyframes",
        "GetChatAttachments",
        "GetMeetingConsent",
        "UpdateCallMeetingContext",
        "UpdateCallChecklist",
        "UpdateCallChecklistItem",
        "UpdateCallLabels",
        "UpdateCallAudience",
    ):
        assert name in names, name


@pytest.mark.parametrize(
    "body", [body for _, body in MCP_OPERATIONS], ids=[label for label, _ in MCP_OPERATIONS]
)
def test_mcp_operation_validates_against_the_schema(body: str, schema) -> None:
    """Each MCP tool document selects only fields, arguments and types the schema declares."""
    errors = validate(schema, parse(body))
    assert not errors, "\n".join(error.message for error in errors)


def test_mcp_signed_mutations_are_the_ones_its_role_may_call() -> None:
    """Every mutation an MCP tool sends is named in the function's appsync:GraphQL grant."""
    block = next(
        b
        for b in _RESOURCE_SPLIT.split(_ALL_TEMPLATES_TEXT)
        if b.startswith("MCPServerAnalyticsFunction:")
    )
    granted = set(re.findall(r"/types/Mutation/fields/(\w+)", block))
    sent = set()
    for _, body in MCP_OPERATIONS:
        if body.lstrip().startswith("mutation"):
            sent.update(re.findall(r"\{\s*(\w+)\s*\(", body)[:1])
    assert sent, "no mutations found in the MCP tools"
    assert sent <= granted, f"sent but not granted: {sorted(sent - granted)}"


# ── meeting notifications reach the meeting page as the meeting's messages do ──


def test_meeting_notifications_are_filtered_on_owner_and_shared_with() -> None:
    """onMeetingNotification uses subscription.js, and the page selects both fields."""
    subscription = _resolver("Subscription", "onMeetingNotification")
    assert "CodeS3Location: ../source/appsync/subscription.js" in subscription.block
    page = (UI_SRC / "graphql" / "queries" / "onMeetingNotification.js").read_text()
    selection = page[page.index("onMeetingNotification(") :]
    assert re.search(r"\bOwner\b", selection) and re.search(r"\bSharedWith\b", selection)
    assert re.search(r"\bCallId\b", selection)


def test_meeting_notifications_are_published_by_backend_roles_only(field_nodes) -> None:
    """The mutation carries no Cognito directive, so a signed-in user cannot call it."""
    assert _cognito_groups(field_nodes[("Mutation", "publishMeetingNotification")]) is None


def test_the_publish_pipeline_reads_the_meeting_first_and_writes_last() -> None:
    resolver = _resolver("Mutation", "publishMeetingNotification")
    order = re.findall(r"!GetAtt (\w+)AppSyncFunction\.FunctionId", resolver.block)
    assert order == [
        "NotificationPublishMeeting",
        "NotificationPublishRate",
        "NotificationPublishDedup",
        "NotificationPublishWrite",
    ]


@pytest.mark.parametrize(
    "type_name, field",
    [
        ("Query", "listMeetingNotifications"),
        ("Query", "getMyMeetingNotificationState"),
        ("Mutation", "updateMyMeetingNotificationState"),
    ],
)
def test_a_meetings_notifications_are_read_after_its_access_check(type_name, field) -> None:
    """meetingAccess.js decides from the meeting as it is now, before any read or write."""
    resolver = _resolver(type_name, field)
    order = re.findall(r"!GetAtt (\w+)\.FunctionId", resolver.block)
    assert order[0] == "MeetingAccessAppSyncFunction", order


def test_the_published_recipients_come_from_the_meeting_and_are_never_stored() -> None:
    meeting = (APPSYNC_DIR / "notificationPublishMeeting.js").read_text()
    write = (APPSYNC_DIR / "notificationPublishWrite.js").read_text()
    # The meeting row is read, and its access stashed for the answer.
    assert "key: util.dynamodb.toMapValues({ PK: key, SK: key })" in meeting
    assert "Owner: meeting.Owner" in meeting
    # The write stores the publisher's fields only.
    fields = re.search(r"REQUIRED_FIELDS = \[(.*?)\];.*?OPTIONAL_FIELDS = \[(.*?)\];", write, re.S)
    stored = fields.group(1) + fields.group(2)
    assert "Owner" not in stored and "SharedWith" not in stored
    # And the input type offers no way to name them.
    sdl = SCHEMA.read_text()
    publish_input = sdl[sdl.index("input PublishMeetingNotificationInput {") :]
    publish_input = publish_input[: publish_input.index("}")]
    assert "Owner" not in publish_input and "SharedWith" not in publish_input


def _block_between(text: str, begin: str, end: str) -> str:
    return text[text.index(begin) + len(begin) : text.index(end)]


def test_mutation_actions_are_the_same_on_the_server_and_in_the_page() -> None:
    """A MUTATION button names an action both sides know, or the publish is refused."""
    server = _block_between(
        (APPSYNC_DIR / "notificationPublishMeeting.js").read_text(),
        "// BEGIN notificationMutationActions",
        "// END notificationMutationActions",
    )
    page = _block_between(
        (UI_SRC / "components" / "meeting-notifications" / "notification-actions.js").read_text(),
        "// BEGIN notificationMutationActions",
        "// END notificationMutationActions",
    )
    # The top-level keys of each object: four spaces in the resolver, two in the page.
    server_names = re.findall(r"^    (\w+): \[", server, re.M)
    page_names = re.findall(r"^  (\w+): \{", page, re.M)
    assert server_names, "no action found in the resolver's list"
    assert sorted(server_names) == sorted(page_names)
    # A name inherited by every object is never taken for an action.
    assert (
        "Object.keys(MUTATION_ACTIONS).includes(name)"
        in (APPSYNC_DIR / "notificationPublishMeeting.js").read_text()
    )


def test_the_user_view_is_keyed_by_the_callers_identity() -> None:
    for name in ("myMeetingNotificationState.js", "myNotificationPreferences.js"):
        text = (APPSYNC_DIR / name).read_text()
        assert "ctx.identity && ctx.identity.username" in text, name
        assert "args.Username" not in text and "input.Username" not in text, name


def test_the_notifications_read_stays_inside_the_notification_rows() -> None:
    text = (APPSYNC_DIR / "listMeetingNotifications.js").read_text()
    assert "begins_with(SK, :prefix)" in text and "':prefix': 'n#'" in text


def test_enum_bodies_carry_no_comments(schema_sdl: str) -> None:
    """AppSync rejects a # comment inside an enum body that graphql-core accepts."""
    for match in re.finditer(r"^enum (\w+)\s*\{(.*?)^\}", schema_sdl, re.M | re.S):
        assert "#" not in match.group(2), f"enum {match.group(1)} has a comment in its body"


def test_transcript_bound_categories_are_the_publish_helpers() -> None:
    """The resolver refuses, and keeps the expiry of, the categories the helper and the transcript deletion treat as quoting the transcript."""
    import importlib.util

    text = (APPSYNC_DIR / "notificationPublishMeeting.js").read_text()
    block = _block_between(text, "// BEGIN transcriptBoundCategories", "// END transcriptBoundCategories")
    in_resolver = set(re.findall(r"'([a-z][a-z0-9_-]*)'", block))
    spec = importlib.util.spec_from_file_location("lma_notifications_for_contract", NOTIFICATIONS_HELPER)
    helper = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(helper)
    assert in_resolver == set(helper.TRANSCRIPT_BOUND_CATEGORIES)
