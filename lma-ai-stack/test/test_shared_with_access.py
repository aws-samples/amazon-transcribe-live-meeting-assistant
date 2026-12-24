# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How the AppSync resolvers read a meeting's SharedWith (no AWS).

SharedWith is stored in several shapes -- a DynamoDB List (shareCall,
shareTranscriptSegment), a string set, and a comma-separated or "[a, b]" String
(older meeting rows; transcript segments and key frames, which take the
meeting's SharedWith as getCall returns it; Virtual Participant rows). Every
resolver that decides who may see or change a meeting reads it as a list of
whole entries, in one of four shared blocks:

* "SharedWith entries" (VTL) -- the read, in every template that checks access
  or publishes the value;
* "SharedWith published" (VTL) and `publishedSharedWith` (APPSYNC_JS) -- the
  value every message published to a subscription.js subscription carries,
  "[a, b]", which is what lets the filter match whole entries by delimiters;
* "SharedWith write condition" (VTL) -- the condition of the three meeting
  writes signed-in users reach, after authorizeCallWrite has read the meeting.

The Python Lambdas that read SharedWith copy one function, `shared_with_entries`,
which reads it on the same rule.

The tests here hold each block to one text, check that every resolver that
should use one does, and check the subscription filter against the published
form. The templates' behaviour is evaluated by AppSync itself in
`test_shared_with_access_evaluated.py`, which runs only when asked to.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
import yaml
from ai_stack_templates import flattened

AI_STACK = Path(__file__).resolve().parents[1]
TEMPLATE = AI_STACK / "deployment" / "lma-ai-stack.yaml"
APPSYNC = AI_STACK / "source" / "appsync"
SCHEMA = APPSYNC / "schema.graphql"

ENTRIES_TEMPLATES = [
    "getCall.response.vtl",
    "getTranscriptSegments.response.vtl",
    "getTranscriptSegmentsWithSentiment.response.vtl",
    "getVirtualParticipant.response.vtl",
    "listVirtualParticipants.response.vtl",
    "authorizeCallWrite.response.vtl",
    "dDbPutCondition.response.vtl",
    "deleteCall.response.vtl",
    "addVideoKeyframe.response.vtl",
    "updateVirtualParticipant.response.vtl",
    "unshareVirtualParticipant.request.vtl",
]
PUBLISHING_TEMPLATES = [
    "dDbPutCondition.response.vtl",
    "deleteCall.response.vtl",
    "addVideoKeyframe.response.vtl",
    "updateVirtualParticipant.response.vtl",
]
PUBLISHING_JS = ["shareMeetings.js", "endVirtualParticipant.js", "notificationPublishWrite.js"]
ENTRIES_JS = [*PUBLISHING_JS, "meetingAccess.js", "participantTranscriptSubscription.js"]
WRITE_TEMPLATES = [
    "updateSpeakerIdentities.request.vtl",
    "updateCallSummaryText.request.vtl",
    "updateCallAgenda.request.vtl",
]


class _CfnLoader(yaml.SafeLoader):
    """YAML loader that tolerates CloudFormation short-form intrinsics."""


def _intrinsic(loader: yaml.Loader, tag_suffix: str, node: yaml.Node):  # noqa: ANN202
    name = f"Fn::{tag_suffix}" if tag_suffix != "Ref" else "Ref"
    if isinstance(node, yaml.ScalarNode):
        return {name: loader.construct_scalar(node)}
    if isinstance(node, yaml.SequenceNode):
        return {name: loader.construct_sequence(node, deep=True)}
    return {name: loader.construct_mapping(node, deep=True)}


_CfnLoader.add_multi_constructor("!", _intrinsic)


@pytest.fixture(scope="module")
def resources() -> dict:
    # The AI stack with its nested templates' resources inlined; see ai_stack_templates.
    return flattened()["Resources"]


# The Unicode classes an entry's canonical form has none of at either end, as
# each runtime names them: a Java pattern in the templates and in util.matches
# in the JS resolvers, general categories in the Lambdas.
VTL_LAYOUT = r"[\p{Z}\p{Cc}\p{Cf}]"
VTL_CANONICAL = f'.replaceAll("^{VTL_LAYOUT}+|{VTL_LAYOUT}+$", "")'
_NOT_IN_ADDRESS = r"[^@\[\],\p{Z}\p{Cc}\p{Cf}]+"
VTL_ADDRESS = f'.matches("{_NOT_IN_ADDRESS}@{_NOT_IN_ADDRESS}\\.{_NOT_IN_ADDRESS}")'
JS_LAYOUT = r"const RECIPIENT_LAYOUT = '[\\p{Z}\\p{Cc}\\p{Cf}]';"
PY_LAYOUT = frozenset({"Zs", "Zl", "Zp", "Cc", "Cf"})

# One character of each kind canonical form removes from the ends of an entry:
# a control character, the no-break, ideographic and ordinary spaces, next
# line, the byte order mark, a zero width space, and a tag character (outside
# the Basic Multilingual Plane).
LAYOUT_CHARACTERS = ["\u0001", "\u00a0", "\u3000", " ", "\u0085", "\ufeff", "\u200b", "\U000e0020"]


def _read(name: str) -> str:
    return (APPSYNC / name).read_text(encoding="utf-8")


def _block(text: str, begin: str, end: str) -> str:
    assert text.count(begin) == 1 and text.count(end) == 1, (begin, end)
    return text[text.index(begin) : text.index(end) + len(end)]


def _vtl_block(name: str, title: str) -> str:
    return _block(_read(name), f"## BEGIN {title}", f"## END {title}")


# ── one text per block ──────────────────────────────────────────────────────


@pytest.mark.parametrize(
    "title,files",
    [
        ("SharedWith entries", ENTRIES_TEMPLATES),
        ("SharedWith published", PUBLISHING_TEMPLATES),
        ("SharedWith write condition", WRITE_TEMPLATES),
    ],
)
def test_each_shared_block_has_one_text(title: str, files: list) -> None:
    blocks = {name: _vtl_block(name, title) for name in files}
    first = blocks[files[0]]
    for name, block in blocks.items():
        assert block == first, f"{name}: the {title!r} block has drifted from {files[0]}"


@pytest.mark.parametrize(
    "title,files",
    [("sharedWithEntries", ENTRIES_JS), ("publishedSharedWith", PUBLISHING_JS)],
)
def test_each_js_block_has_one_text(title: str, files: list) -> None:
    blocks = [_block(_read(name), f"// BEGIN {title}", f"// END {title}") for name in files]
    assert all(block == blocks[0] for block in blocks), title


def test_every_js_resolver_that_has_a_block_is_listed_here() -> None:
    for title, files in (("sharedWithEntries", ENTRIES_JS), ("publishedSharedWith", PUBLISHING_JS)):
        having = sorted(
            p.name for p in APPSYNC.glob("*.js") if f"// BEGIN {title}" in p.read_text()
        )
        assert having == sorted(files), title


def test_every_template_that_has_a_block_is_listed_here() -> None:
    """A new template that copies a block is held to the same text only if it
    is named above."""
    for title, files in (
        ("SharedWith entries", ENTRIES_TEMPLATES),
        ("SharedWith published", PUBLISHING_TEMPLATES),
        ("SharedWith write condition", WRITE_TEMPLATES),
    ):
        having = sorted(
            p.name for p in APPSYNC.glob("*.vtl") if f"## BEGIN {title}" in p.read_text()
        )
        assert having == sorted(files), title


def test_the_entries_block_reads_every_stored_shape() -> None:
    block = _vtl_block(ENTRIES_TEMPLATES[0], "SharedWith entries")
    assert "$util.isList($sharedWithRaw)" in block  # a List, and a string set as AppSync reads it
    assert "$util.isString($sharedWithRaw)" in block
    assert '.split(",")' in block
    assert VTL_CANONICAL in block
    assert ".trim()" not in block


def test_brackets_and_commas_only_separate_entries() -> None:
    """A String is split at every "[", "]" and ","; a List element holding one
    is not an entry. So no entry contains a separator, in the VTL read and in
    the JS one."""
    block = _vtl_block(ENTRIES_TEMPLATES[0], "SharedWith entries")
    assert '$sharedWithRaw.replace("[", ",").replace("]", ",")' in block
    for separator in ("[", "]", ","):
        assert f'!$sharedWithEntry.contains("{separator}")' in block
    js = _block(_read(ENTRIES_JS[0]), "// BEGIN sharedWithEntries", "// END sharedWithEntries")
    assert "value.split('[').join(',').split(']').join(',').split(',')" in js
    assert "['[', ']', ','].some((separator) => entry.includes(separator))" in js


@pytest.mark.parametrize("name", ENTRIES_TEMPLATES)
def test_each_item_is_read_on_its_own_shared_with(name: str) -> None:
    """A Velocity #set whose value is null leaves the variable as it was, so the
    value read is defaulted: in a loop over items, an item without SharedWith
    must not be judged on the previous item's."""
    assignments = re.findall(r"#set\( \$sharedWithRaw = (.+) \)", _read(name))
    assert len(assignments) == 1, assignments
    assert assignments[0].startswith("$util.defaultIfNull(") and assignments[0].endswith(', "")')


# ── every access decision uses the entries ──────────────────────────────────


@pytest.mark.parametrize(
    "name",
    [
        "getCall.response.vtl",
        "getTranscriptSegments.response.vtl",
        "getTranscriptSegmentsWithSentiment.response.vtl",
        "getVirtualParticipant.response.vtl",
        "listVirtualParticipants.response.vtl",
        "authorizeCallWrite.response.vtl",
    ],
)
def test_an_access_check_compares_whole_entries(name: str) -> None:
    text = _read(name)
    assert "$sharedWithEntries.contains(" in text
    assert re.search(r"SharedWith\.contains\(", text) is None


def _inline_templates(resources: dict) -> list:
    out = []
    for logical_id, resource in resources.items():
        if not resource.get("Type", "").startswith("AWS::AppSync::"):
            continue
        props = resource.get("Properties", {})
        for key in ("RequestMappingTemplate", "ResponseMappingTemplate"):
            value = props.get(key)
            if isinstance(value, dict):
                value = value.get("Fn::Sub", "")
            if isinstance(value, str):
                out.append((logical_id, key, value))
    return out


def test_contains_on_shared_with_is_limited_to_list_types(resources: dict) -> None:
    """`contains` on a String compares substrings, so it appears only where the
    value is known to be a List or string set."""
    sources = [(p.name, p.read_text(encoding="utf-8")) for p in APPSYNC.glob("*.vtl")]
    sources += [(f"{lid}.{key}", text) for lid, key, text in _inline_templates(resources)]
    for name, text in sources:
        assert re.search(r"SharedWith\.contains\(", text) is None, name
        for match in re.finditer(r"contains\(#SharedWith", text):
            line = text[text.rindex("\n", 0, match.start()) : text.index("\n", match.end())]
            assert "attribute_type(#SharedWith, :sharedWithList)" in line, (name, line)


def test_the_only_subscription_filter_using_contains_reads_a_list() -> None:
    """unshareCallSubscription.js filters UnshareCallOutput.SharedWith, a
    [String!] -- `contains` there is element membership. Every other filter is
    in subscription.js and matches the published "[a, b]" form."""
    schema = SCHEMA.read_text(encoding="utf-8")
    unshare_output = schema[schema.index("type UnshareCallOutput") :]
    unshare_output = unshare_output[: unshare_output.index("\n}")]
    assert re.search(r"SharedWith:\s*\[String!\]", unshare_output)
    # Any `contains` on SharedWith other than subscription.js's delimited
    # patterns (", <name>, " and ", <name>]"), however the operand is spelled.
    bare_contains = re.compile(r"SharedWith\s*:\s*\{\s*contains\s*:(?!\s*`, )")
    found = []
    for path in APPSYNC.glob("*.js"):
        if bare_contains.search(path.read_text(encoding="utf-8")):
            found.append(path.name)
    assert found == ["unshareCallSubscription.js"], found


# ── the three writes signed-in users reach ──────────────────────────────────


@pytest.mark.parametrize(
    "resolver_id,function_id,template",
    [
        (
            "UpdateSpeakerIdentitiesAppSyncResolver",
            "UpdateSpeakerIdentitiesAppSyncFunction",
            "updateSpeakerIdentities.request.vtl",
        ),
        (
            "UpdateCallSummaryTextAppSyncResolver",
            "UpdateCallSummaryTextAppSyncFunction",
            "updateCallSummaryText.request.vtl",
        ),
        (
            "UpdateCallAgendaAppSyncResolver",
            "UpdateCallAgendaAppSyncFunction",
            "updateCallAgenda.request.vtl",
        ),
    ],
)
def test_a_meeting_write_reads_the_meeting_first(
    resources: dict, resolver_id: str, function_id: str, template: str
) -> None:
    resolver = resources[resolver_id]["Properties"]
    assert resolver["Kind"] == "PIPELINE"
    assert resolver["PipelineConfig"]["Functions"] == [
        {"Fn::GetAtt": "AuthorizeCallWriteAppSyncFunction.FunctionId"},
        {"Fn::GetAtt": f"{function_id}.FunctionId"},
    ]
    write = resources[function_id]["Properties"]
    assert write["RequestMappingTemplateS3Location"].endswith(template)
    assert write["ResponseMappingTemplateS3Location"].endswith("dDbPutCondition.response.vtl")
    assert (
        write["DataSourceName"]
        == resources["AuthorizeCallWriteAppSyncFunction"]["Properties"]["DataSourceName"]
    )


def test_the_read_before_a_write_is_of_the_meeting_row(resources: dict) -> None:
    function = resources["AuthorizeCallWriteAppSyncFunction"]["Properties"]
    assert function["RequestMappingTemplateS3Location"].endswith("authorizeCallWrite.request.vtl")
    assert function["ResponseMappingTemplateS3Location"].endswith("authorizeCallWrite.response.vtl")
    request = _read("authorizeCallWrite.request.vtl")
    assert '"operation" : "GetItem"' in request
    assert '"c#${ctx.args.input.CallId}"' in request
    assert '"consistentRead": true' in request


def test_the_write_condition_restates_each_finding() -> None:
    block = _vtl_block(WRITE_TEMPLATES[0], "SharedWith write condition")
    assert '$ctx.stash.callerAccess == "shared-list"' in block
    assert '$ctx.stash.callerAccess == "shared-text"' in block
    assert (
        "(attribute_type(#SharedWith, :sharedWithList) OR attribute_type(#SharedWith, "
        ":sharedWithSet)) AND contains(#SharedWith, :caller)"
    ) in block
    assert "#SharedWith = :sharedWithAsRead" in block
    assert '#set( $condition = "${condition} AND #Owner = :caller" )' in block
    response = _read("authorizeCallWrite.response.vtl")
    for access in ('"owner"', '"shared-list"', '"shared-text"', '"none"'):
        assert access in response


# ── every subscription filtered on SharedWith is fed the published form ─────


def _subscriptions(schema: str) -> dict:
    """Subscription field -> the mutations it is subscribed to."""
    # The header may carry type-level directives (type Subscription @aws_iam {).
    body = schema[re.search(r"type Subscription\b[^{]*\{", schema).start() :]
    body = body[: body.index("\n}")]
    out = {}
    for match in re.finditer(
        r"(\w+)(?:\([^)]*\))?:\s*\w+\s*@aws_subscribe\(mutations:\s*\[([^\]]*)\]", body
    ):
        out[match.group(1)] = re.findall(r'"(\w+)"', match.group(2))
    return out


def _resolver_for(resources: dict, type_name: str, field: str) -> dict | None:
    for resource in resources.values():
        if resource.get("Type") != "AWS::AppSync::Resolver":
            continue
        props = resource["Properties"]
        if props.get("TypeName") == type_name and props.get("FieldName") == field:
            return props
    return None


def _output_has_shared_with(schema: str, mutation: str) -> bool:
    match = re.search(rf"\b{mutation}\([^)]*\):\s*(\w+)", schema)
    assert match, mutation
    output = schema[schema.index(f"type {match.group(1)} ") :]
    output = output[: output.index("\n}")]
    return re.search(r"^\s*SharedWith:", output, re.MULTILINE) is not None


def _publishes(resources: dict, props: dict) -> bool:
    if props.get("Kind") == "PIPELINE":
        last_id = props["PipelineConfig"]["Functions"][-1]["Fn::GetAtt"].split(".")[0]
        props = resources[last_id]["Properties"]
    response = props.get("ResponseMappingTemplateS3Location", "")
    code = props.get("CodeS3Location", "")
    return any(response.endswith(name) for name in PUBLISHING_TEMPLATES) or any(
        code.endswith(name) for name in PUBLISHING_JS
    )


def test_every_mutation_a_filtered_subscription_receives_publishes_shared_with(
    resources: dict,
) -> None:
    schema = SCHEMA.read_text(encoding="utf-8")
    checked = []
    for subscription, mutations in _subscriptions(schema).items():
        resolver = _resolver_for(resources, "Subscription", subscription)
        if not resolver or not resolver.get("CodeS3Location", "").endswith("/subscription.js"):
            continue
        for mutation in mutations:
            if not _output_has_shared_with(schema, mutation):
                continue
            props = _resolver_for(resources, "Mutation", mutation)
            assert props, mutation
            response = props.get("ResponseMappingTemplateS3Location", "")
            if response.endswith("createCall.response.vtl"):
                # Answers with CallId and Owner only, so the message carries no
                # SharedWith and reaches the owner and Admins alone.
                assert "SharedWith" not in _read("createCall.response.vtl")
                continue
            if mutation == "createVirtualParticipant":
                # A new row is shared with nobody, so its message reaches the
                # owner and Admins alone.
                # A pipeline; its write is CreateVirtualParticipantAppSyncFunction.
                request = resources["CreateVirtualParticipantAppSyncFunction"]["Properties"][
                    "RequestMappingTemplate"
                ]
                if isinstance(request, dict):
                    request = request["Fn::Sub"]
                assert '$util.qr($input.put("SharedWith", ""))' in request
                continue
            assert _publishes(resources, props), f"{mutation} (published to {subscription})"
            checked.append(mutation)
    # The set is large; make sure the parse found it rather than nothing.
    for mutation in (
        "updateCallStatus",
        "addTranscriptSegment",
        "addVideoKeyframe",
        "shareMeetings",
    ):
        assert mutation in checked
    for mutation in ("deleteCall", "updateVirtualParticipant", "endVirtualParticipant"):
        assert mutation in checked


def test_every_subscription_has_a_resolver(resources: dict) -> None:
    """A subscription field without a resolver is sent every message published
    to it, so each one has a resolver that decides who receives them."""
    schema = SCHEMA.read_text(encoding="utf-8")
    subscriptions = _subscriptions(schema)
    assert "onCreateVirtualParticipant" in subscriptions and "onAddChatToken" in subscriptions
    missing = [s for s in subscriptions if _resolver_for(resources, "Subscription", s) is None]
    assert missing == []


def test_new_virtual_participants_are_filtered_as_updates_are(resources: dict) -> None:
    for field in ("onCreateVirtualParticipant", "onUpdateVirtualParticipant"):
        resolver = _resolver_for(resources, "Subscription", field)
        assert resolver["CodeS3Location"].endswith("/subscription.js"), field


# ── the filter against the published form ───────────────────────────────────


def _filter_rules(username: str) -> list:
    """The SharedWith rules subscription.js sets, read from its source."""
    text = _read("subscription.js")
    rules = re.findall(r"\{ SharedWith: \{ (eq|beginsWith|contains): `([^`]*)` \} \}", text)
    assert len(rules) == 4, rules
    return [(op, pattern.replace("${username}", username)) for op, pattern in rules]


def _matches(published: str, username: str) -> bool:
    """AppSync's string operators: eq is equality, beginsWith a prefix test and
    contains a substring test."""
    for op, pattern in _filter_rules(username):
        if op == "eq" and published == pattern:
            return True
        if op == "beginsWith" and published.startswith(pattern):
            return True
        if op == "contains" and pattern in published:
            return True
    return False


def _published(entries: list) -> str:
    """What the "SharedWith published" block writes for these entries."""
    return "[" + ", ".join(entries) + "]"


BOB = "bob@example.com"


@pytest.mark.parametrize(
    "entries,expected",
    [
        ([BOB], True),
        ([BOB, "carol@example.com"], True),
        (["alice@example.com", BOB, "carol@example.com"], True),
        (["alice@example.com", BOB], True),
        (["x" + BOB], False),
        ([BOB + "x"], False),
        (["alice@example.com", "x" + BOB], False),
        (["alice@example.com", BOB + "x"], False),
        (["x" + BOB, "carol@example.com"], False),
        ([BOB + "x", "carol@example.com"], False),
        (["alice@example.com", BOB + "x", "carol@example.com"], False),
        (["alice@example.com"], False),
    ],
)
def test_the_filter_matches_a_whole_entry_of_the_published_form(
    entries: list, expected: bool
) -> None:
    assert _matches(_published(entries), BOB) is expected


def test_the_filter_keeps_the_owner_rule() -> None:
    assert "{ Owner: { eq: username } }" in _read("subscription.js")


def test_the_filter_matches_a_name_holding_a_separator_as_the_owner_only() -> None:
    """No published entry holds "[", "]" or ",", so the SharedWith rules are
    set only for a name without one."""
    text = _read("subscription.js")
    guard = "!['[', ']', ','].some((separator) => username.includes(separator))"
    assert guard in text
    assert text.index(guard) < text.index("{ SharedWith: { eq:")


# ── subscriptions and writes answered by the getCall rule ───────────────────


@pytest.mark.parametrize("field", ["onSendChatMessage", "onAddChatToken", "onVNCPreviewToggle"])
def test_a_subscription_without_shared_with_reads_the_meeting_it_names(
    resources: dict, field: str
) -> None:
    resolver = _resolver_for(resources, "Subscription", field)
    assert resolver["CodeS3Location"].endswith("/meetingAccess.js")
    # The meeting table, which getCall reads.
    get_call = _resolver_for(resources, "Query", "getCall")
    assert resolver["DataSourceName"] == get_call["DataSourceName"]
    code = _read("meetingAccess.js")
    assert "operation: 'GetItem'" in code
    assert "const key = `c#${callId}`;" in code
    assert (
        "meeting.Owner === username || sharedWithEntries(meeting.SharedWith).includes(username)"
        in code
    )


def _type_fields(schema: str, kind: str, name: str) -> list:
    body = re.search(rf"^{kind} {name}\b[^{{]*{{(.*?)^}}", schema, re.M | re.S).group(1)
    return re.findall(r"^\s*(\w+)\s*[:(]", body, re.M)


def test_chat_messages_carry_the_person_who_asked() -> None:
    schema = SCHEMA.read_text(encoding="utf-8")
    for kind, name in (
        ("type", "SendChatMessageOutput"),
        ("input", "AddChatTokenInput"),
        ("type", "ChatToken"),
    ):
        assert "Requester" in _type_fields(schema, kind, name), name
    assert "Requester: input.Requester || null" in _read("addChatToken.js")


def test_chat_subscriptions_are_filtered_on_the_callers_own_username() -> None:
    code = _read("meetingAccess.js")
    assert "const CHAT_SUBSCRIPTIONS = ['onSendChatMessage', 'onAddChatToken'];" in code
    assert "const filter = { Requester: { eq: username } };" in code
    # Set for an Admin as well, before the early return that skips the meeting read.
    admin = code.index("if (isAdmin(ctx.identity)) {")
    assert code.index("setChatFilter(ctx);", admin) < code.index(
        "runtime.earlyReturn(null);", admin
    )


@pytest.mark.parametrize(
    "path",
    [
        "lma-meetingassist-setup-stack/src/strands_meeting_assist_function.py",
        "lma-meetingassist-setup-stack/src/troubleshooting_agent_function.py",
        "lma-ai-stack/source/ui/src/hooks/use-strands-chat-bridge.js",
    ],
)
def test_every_chat_publisher_selects_the_requester(path: str) -> None:
    """AppSync filters a published message on the fields its mutation selected
    (measured), so a publisher that does not select Requester reaches nobody."""
    text = (REPO / path).read_text(encoding="utf-8")
    field = (
        "addChatToken(input: $input)"
        if "addChatToken(input" in text
        else "sendChatMessage(input: $input)"
    )
    selection = text[text.index(field) : text.index("}", text.index(field))]
    assert "Requester" in selection.split(), path


def test_a_vnc_preview_toggle_is_written_after_the_meeting_access_check(resources: dict) -> None:
    resolver = _resolver_for(resources, "Mutation", "toggleVNCPreview")
    assert resolver["Kind"] == "PIPELINE"
    assert resolver["PipelineConfig"]["Functions"] == [
        {"Fn::GetAtt": "MeetingAccessAppSyncFunction.FunctionId"},
        {"Fn::GetAtt": "ToggleVNCPreviewAppSyncFunction.FunctionId"},
    ]
    assert "return ctx.prev.result;" in resolver["Code"]
    check = resources["MeetingAccessAppSyncFunction"]["Properties"]
    write = resources["ToggleVNCPreviewAppSyncFunction"]["Properties"]
    assert check["CodeS3Location"].endswith("/meetingAccess.js")
    assert write["CodeS3Location"].endswith("/toggleVNCPreview.js")
    get_call = _resolver_for(resources, "Query", "getCall")
    assert check["DataSourceName"] == get_call["DataSourceName"]
    # The mutation names the meeting in its input.
    assert "ctx.args.CallId || (ctx.args.input && ctx.args.input.CallId)" in _read(
        "meetingAccess.js"
    )


# ── Virtual Participant writes ──────────────────────────────────────────────

VP_OWNER_WRITES = [
    "shareVirtualParticipant",
    "unshareVirtualParticipant",
    "updateVirtualParticipant",
    "acknowledgeVPFailure",
    "updateScheduledVirtualParticipant",
]


def _write_props(resources: dict, field: str) -> dict:
    """The properties of the resolver, or of the last function of a pipeline
    resolver, which is the one that writes."""
    props = _resolver_for(resources, "Mutation", field)
    assert props, field
    if props.get("Kind") == "PIPELINE":
        last_id = props["PipelineConfig"]["Functions"][-1]["Fn::GetAtt"].split(".")[0]
        props = resources[last_id]["Properties"]
    return props


def _request_template(resources: dict, field: str) -> str:
    props = _write_props(resources, field)
    location = props.get("RequestMappingTemplateS3Location")
    if location:
        return _read(Path(location).name)
    request = props["RequestMappingTemplate"]
    return request["Fn::Sub"] if isinstance(request, dict) else request


def _response_template(resources: dict, field: str) -> str:
    props = _write_props(resources, field)
    return props["ResponseMappingTemplate"]


def test_each_virtual_participant_write_has_the_owner_condition(resources: dict) -> None:
    title = "Virtual Participant owner condition"
    blocks = [
        _block(_request_template(resources, f), f"## BEGIN {title}", f"## END {title}")
        for f in VP_OWNER_WRITES
    ]
    assert all(block == blocks[0] for block in blocks)
    block = blocks[0]
    assert '$ctx.identity.userArn.contains(":assumed-role/")' in block
    assert '$ctx.identity.groups.contains("Admin")' in block
    assert '$util.qr( $conditions.add("#conditionOwner = :conditionCaller") )' in block
    assert '$util.qr( $conditionNames.put("#conditionOwner", "Owner") )' in block


@pytest.mark.parametrize("field", VP_OWNER_WRITES)
def test_a_virtual_participant_write_carries_its_conditions(resources: dict, field: str) -> None:
    template = _request_template(resources, field)
    assert '"expression": "$conditionExpression"' in template
    assert template.index("## END Virtual Participant owner condition") < template.index(
        '#set( $conditionExpression = "" )'
    )
    if field != "updateVirtualParticipant":
        # UpdateItem creates a missing row; sharing one is refused instead.
        assert '#set( $conditions = ["attribute_exists(#conditionId)"] )' in template


@pytest.mark.parametrize("field", [f for f in VP_OWNER_WRITES if f != "updateVirtualParticipant"])
def test_a_refused_virtual_participant_write_says_why(resources: dict, field: str) -> None:
    response = _response_template(resources, field)
    assert '$ctx.error.type == "DynamoDB:ConditionalCheckFailedException"' in response
    assert "is not authorized to change Virtual Participant" in response
    assert "was not found" in response


def test_unsharing_reads_the_row_before_writing_what_remains(resources: dict) -> None:
    resolver = _resolver_for(resources, "Mutation", "unshareVirtualParticipant")
    assert resolver["Kind"] == "PIPELINE"
    assert resolver["PipelineConfig"]["Functions"] == [
        {"Fn::GetAtt": "ReadVirtualParticipantSharingAppSyncFunction.FunctionId"},
        {"Fn::GetAtt": "UnshareVirtualParticipantAppSyncFunction.FunctionId"},
    ]
    read = resources["ReadVirtualParticipantSharingAppSyncFunction"]["Properties"]
    write = resources["UnshareVirtualParticipantAppSyncFunction"]["Properties"]
    assert read["DataSourceName"] == write["DataSourceName"]
    assert '"operation": "GetItem"' in read["RequestMappingTemplate"]
    assert '"consistentRead": true' in read["RequestMappingTemplate"]
    assert (
        '$ctx.stash.put("sharedWithAsRead", $ctx.result.SharedWith)'
        in (read["ResponseMappingTemplate"])
    )
    template = _request_template(resources, "unshareVirtualParticipant")
    assert '#set( $sharedWithRaw = $util.defaultIfNull($ctx.stash.sharedWithAsRead, "") )' in (
        template
    )
    assert "!$sharedWithRemoved.contains($sharedWithEntry)" in template
    assert '"#conditionSharedWith = :conditionSharedWithAsRead"' in template
    assert '"attribute_not_exists(#conditionSharedWith)"' in template


def test_a_virtual_participant_is_shared_with_entries_free_of_separators(resources: dict) -> None:
    template = _request_template(resources, "shareVirtualParticipant")
    block = _block(
        template, "## BEGIN SharedWith entries written", "## END SharedWith entries written"
    )
    assert (
        '$recipientText.contains("[") || $recipientText.contains("]") || '
        '$recipientText.contains(",")'
    ) in block
    assert "BadRequest" in block


def test_a_meeting_is_shared_with_entries_free_of_separators(resources: dict) -> None:
    template = _request_template(resources, "shareCall")
    if isinstance(template, dict):
        template = template["Fn::Sub"]
    assert (
        '$recipient.contains("[") || $recipient.contains("]") || $recipient.contains(",")'
    ) in template
    assert template.index("BadRequest") < template.index('"TransactWriteItems"')


# ── what a new Virtual Participant's message carries ────────────────────────

REPO = AI_STACK.parent
SOURCE_SUFFIXES = {".py", ".js", ".jsx", ".ts"}
SKIPPED_PARTS = {"node_modules", "dist", "build", ".aws-sam"}


def _create_vp_selections() -> list:
    """(path, selection set) of every createVirtualParticipant and
    joinAgainVirtualParticipant mutation the repository sends. A subscription
    message carries only the fields the mutation selected, and the
    onCreateVirtualParticipant filter reads Owner."""
    found = []
    for directory in ("lma-ai-stack/source", "lib", "lma-virtual-participant-stack", "utilities"):
        for path in (REPO / directory).rglob("*"):
            if path.suffix not in SOURCE_SUFFIXES or SKIPPED_PARTS & set(path.parts):
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            for match in re.finditer(
                r"(?:createVirtualParticipant|joinAgainVirtualParticipant)\(input: \$\w+\)\s*\{",
                text,
            ):
                depth, end = 1, match.end()
                while depth:
                    depth += {"{": 1, "}": -1}.get(text[end], 0)
                    end += 1
                found.append((path.relative_to(REPO).as_posix(), text[match.end() : end - 1]))
    return found


def test_every_virtual_participant_create_selects_owner_and_shared_with() -> None:
    selections = _create_vp_selections()
    paths = {path for path, _ in selections}
    for expected in (
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tools/schedule_meeting.py",
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tools/start_meeting_now.py",
        "lma-ai-stack/source/ui/src/components/virtual-participant-layout/VirtualParticipantList.jsx",
        "lma-ai-stack/source/ui/src/components/virtual-participant-layout/join-again.js",
        "lib/lma_sdk/lma_sdk/operations/virtual_participant.py",
    ):
        assert expected in paths, expected
    for path, selection in selections:
        fields = set(re.findall(r"\b\w+\b", selection))
        assert {"Owner", "SharedWith"} <= fields, path


# ── the Python Lambdas that read SharedWith ─────────────────────────────────

LAMBDA_FUNCTIONS = AI_STACK / "source" / "lambda_functions"
PYTHON_READERS = [
    "agenda_deriver/index.py",
    "live_guidance_analyzer/index.py",
    "call_cost_resolver/index.py",
    "chat_attachments_resolver/index.py",
    "list_calls_gsi_resolver/index.py",
    "mcp_analytics/tools/get_virtual_participant_status.py",
    "meeting_archive/index.py",
    "meeting_consent_resolver/index.py",
    "meeting_preparation_resolver/index.py",
    "meeting_whiteboards/index.py",
    "meeting_controls_resolver/index.py",
    "microvm_vnc_token/vp_access.py",
    "participant_meeting_resolver/index.py",
    "speaker_name_resolver/index.py",
    "strands_chat_interface/lambda_function.py",
    "summary_regenerator/index.py",
    "troubleshooting_resolver/index.py",
    "video_keyframes_resolver/index.py",
    "vnc_edge_token/vp_access.py",
]
PY_BEGIN = "# BEGIN shared_with_entries"
PY_END = "# END shared_with_entries"
LAYERS = AI_STACK / "source" / "lambda_layers"
#: The layer modules that read SharedWith: lma_access, the one copy of the access
#: rule that the REST dispatcher (lma_api) and the realtime publisher
#: (lma_realtime) share.
LAYER_READERS = ["configuration_layer/lma_access/__init__.py"]


def _python_block(rel: str) -> str:
    return _block((LAMBDA_FUNCTIONS / rel).read_text(encoding="utf-8"), PY_BEGIN, PY_END)


def _layer_block(rel: str) -> str:
    return _block((LAYERS / rel).read_text(encoding="utf-8"), PY_BEGIN, PY_END)


def _lambda_sources() -> list:
    return [
        p
        for p in LAMBDA_FUNCTIONS.rglob("*.py")
        if not p.name.startswith("test_") and not SKIPPED_PARTS & set(p.parts)
    ]


def test_each_python_reader_has_one_text() -> None:
    """Each Lambda is packaged on its own, so the rule is copied into each one
    that reads SharedWith; the copies are held to one text."""
    blocks = {rel: _python_block(rel) for rel in PYTHON_READERS}
    blocks.update({rel: _layer_block(rel) for rel in LAYER_READERS})
    first = blocks[PYTHON_READERS[0]]
    for rel, block in blocks.items():
        assert block == first, f"{rel}: shared_with_entries has drifted from {PYTHON_READERS[0]}"


def test_every_python_reader_is_listed_here() -> None:
    having = sorted(
        p.relative_to(LAMBDA_FUNCTIONS).as_posix()
        for p in _lambda_sources()
        if PY_BEGIN in p.read_text(encoding="utf-8")
    )
    assert having == sorted(PYTHON_READERS)


def test_every_layer_reader_is_listed_here() -> None:
    having = sorted(
        p.relative_to(LAYERS).as_posix()
        for p in LAYERS.rglob("*.py")
        if not p.name.startswith("test_") and PY_BEGIN in p.read_text(encoding="utf-8")
    )
    assert having == sorted(LAYER_READERS)


def test_the_layer_rule_publishes_shared_with_as_the_templates_do() -> None:
    """lma_access.published_shared_with is the "SharedWith published" block:
    the canonical entries in "[a, b]" form, and a value without entries kept."""
    namespace: dict = {}
    source = (LAYERS / LAYER_READERS[0]).read_text(encoding="utf-8")
    exec(compile(source, LAYER_READERS[0], "exec"), namespace)  # noqa: S102 - the repository's own source
    published = namespace["published_shared_with"]
    assert published([OTHER_LISTED, LISTED]) == f"[{OTHER_LISTED}, {LISTED}]"
    assert published(f" {OTHER_LISTED} ,{LISTED}") == f"[{OTHER_LISTED}, {LISTED}]"
    assert published(f"[{LISTED}]") == f"[{LISTED}]"
    assert published("") == ""
    assert published(None) is None
    assert _matches(published(f"{OTHER_LISTED},{LISTED}"), LISTED)
    assert not _matches(published(f"{OTHER_LISTED},{LISTED}"), "ob@example.com")


def test_no_lambda_splits_shared_with_outside_the_shared_rule() -> None:
    """The ad hoc forms the shared rule stands in for appear nowhere else."""
    for path in _lambda_sources():
        text = path.read_text(encoding="utf-8")
        if PY_BEGIN in text:
            text = text.replace(_block(text, PY_BEGIN, PY_END), "")
        for form in ('.strip("[]")', '[1:-1].split(","', 'shared.split(",")'):
            assert form not in text, (path.relative_to(LAMBDA_FUNCTIONS).as_posix(), form)


@pytest.fixture(scope="module")
def shared_with_entries():
    namespace: dict = {}
    exec(_python_block(PYTHON_READERS[0]), namespace)  # noqa: S102 - the repository's own source
    return namespace["shared_with_entries"]


LISTED = "bob@example.com"
OTHER_LISTED = "alice@example.com"


@pytest.mark.parametrize(
    "value,expected",
    [
        ([OTHER_LISTED, LISTED], [OTHER_LISTED, LISTED]),
        ((f" {LISTED} ",), [LISTED]),
        (f"{OTHER_LISTED},{LISTED}", [OTHER_LISTED, LISTED]),
        (f"{OTHER_LISTED}, {LISTED}", [OTHER_LISTED, LISTED]),
        (f"[{OTHER_LISTED}, {LISTED}]", [OTHER_LISTED, LISTED]),
        (f"[{LISTED}]", [LISTED]),
        (LISTED, [LISTED]),
        ("", []),
        ("[]", []),
        (None, []),
        ({"S": LISTED}, []),
        ([LISTED, None, 7, ""], [LISTED]),
    ],
)
def test_the_python_rule_reads_every_stored_shape(shared_with_entries, value, expected) -> None:
    assert shared_with_entries(value) == expected


def test_the_python_rule_reads_a_string_set(shared_with_entries) -> None:
    assert sorted(shared_with_entries({OTHER_LISTED, LISTED})) == [OTHER_LISTED, LISTED]


# The values test_shared_with_access_evaluated.py evaluates getCall against,
# with whether the listed user is an entry: the Python rule agrees with it.
@pytest.mark.parametrize(
    "value,expected",
    [
        ([f"{OTHER_LISTED}, {LISTED}"], False),
        ([f"[{LISTED}]"], False),
        ([f"{LISTED}]", OTHER_LISTED], False),
        ([f"x], {LISTED}", LISTED], True),
        (f"[x], {LISTED}]", True),
        (f"{OTHER_LISTED}][{LISTED}", True),
        (f"[[{LISTED}]]", True),
    ],
)
def test_the_python_rule_never_reads_a_separator_into_an_entry(
    shared_with_entries, value, expected: bool
) -> None:
    entries = shared_with_entries(value)
    assert (LISTED in entries) is expected
    assert not any(separator in entry for entry in entries for separator in "[],")


# ── entries in canonical form ───────────────────────────────────────────────


@pytest.fixture(scope="module")
def canonical_recipient():
    namespace: dict = {}
    exec(_python_block(PYTHON_READERS[0]), namespace)  # noqa: S102 - the repository's own source
    assert namespace["RECIPIENT_LAYOUT_CATEGORIES"] == PY_LAYOUT
    return namespace["canonical_recipient"]


def test_every_runtime_names_the_same_layout_characters() -> None:
    """The templates, the JS resolvers and the Lambdas remove the same Unicode
    classes from the ends of an entry, so one stored entry is read alike. The
    Java pattern's \\p{Z} is the three separator categories."""
    assert VTL_CANONICAL in _vtl_block(ENTRIES_TEMPLATES[0], "SharedWith entries")
    js = _block(_read(ENTRIES_JS[0]), "// BEGIN sharedWithEntries", "// END sharedWithEntries")
    assert JS_LAYOUT in js
    assert "entries.map((entry) => canonicalRecipient(entry))" in js
    assert PY_LAYOUT == {"Zs", "Zl", "Zp", "Cc", "Cf"}


@pytest.mark.parametrize("char", LAYOUT_CHARACTERS)
def test_the_python_rule_reads_entries_in_canonical_form(shared_with_entries, char) -> None:
    for value in (
        [f"{char}{LISTED}"],
        [f"{LISTED}{char}{char}"],
        f"{OTHER_LISTED},{char}{LISTED}{char}",
        f"[{OTHER_LISTED}, {char}{LISTED}]",
    ):
        assert LISTED in shared_with_entries(value), ascii(value)
    assert shared_with_entries([char, f"{char}{char}"]) == []


@pytest.mark.parametrize("char", LAYOUT_CHARACTERS)
def test_an_entry_holding_a_layout_character_inside_matches_nobody(
    shared_with_entries, canonical_recipient, char
) -> None:
    entry = f"bob{char}@example.com"
    assert canonical_recipient(entry) == entry
    assert LISTED not in shared_with_entries([entry])


def test_canonical_form_keeps_every_other_character(canonical_recipient) -> None:
    for text in (LISTED, "bob\U0001f600", "\U0001f600bob", "-bob-", "a.b+c@example.com"):
        assert canonical_recipient(text) == text


def _meeting_recipients_check(template: str) -> str:
    start = template.index("#set( $meetingRecipients = [] )")
    return template[start : template.index("meetingSharedWith names more than", start)]


def test_every_share_writer_stores_recipients_in_canonical_form(resources: dict) -> None:
    share = _block(
        _request_template(resources, "shareVirtualParticipant"),
        "## BEGIN SharedWith entries written",
        "## END SharedWith entries written",
    )
    assert f'$util.defaultIfNull($recipient, ""){VTL_CANONICAL}' in share
    assert f"!$recipientText{VTL_ADDRESS}" in share
    assert "must be an email address" in share
    assert ".trim()" not in share
    create = resources["CreateVirtualParticipantAppSyncFunction"]["Properties"][
        "RequestMappingTemplate"
    ]
    create = create["Fn::Sub"] if isinstance(create, dict) else create
    for template in (create, _read("updateScheduledVirtualParticipant.request.vtl")):
        check = _meeting_recipients_check(template)
        assert f'$util.defaultIfNull($meetingRecipient, ""){VTL_CANONICAL}' in check
        assert f"!$meetingRecipientText{VTL_ADDRESS}" in check
        assert ".trim()" not in check


def test_unshare_compares_the_names_given_in_canonical_form(resources: dict) -> None:
    template = _request_template(resources, "unshareVirtualParticipant")
    start = template.index("#set( $sharedWithRemoved = [] )")
    removed = template[start : template.index("#set( $sharedWithKept = [] )", start)]
    assert f'$util.defaultIfNull($recipient, ""){VTL_CANONICAL}' in removed
    assert ".trim()" not in removed
