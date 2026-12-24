# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Authentication, meeting access and every other entry point, on a deployed stack.

test_role_access.py holds each role to the role matrix at every operation. This
module adds what a role check alone does not establish:

* the LMA API (the REST API's ``/op`` route, or AppSync on a stack without it)
  admits only a genuine, unexpired ID token of this pool's web UI client: every
  operation is refused with no credential, and a token whose claims or
  signature were changed, that is unsigned, signed by another key or naming
  another issuer, or that has expired, is refused; the ``/iam/op`` route
  refuses any request that is not SigV4-signed;
* the operations only backend roles may call are refused to a request signed
  with the web UI's identity-pool credentials, for every role;
* a meeting is read by its owner, the users it is shared with and Admins, and
  by nobody else; it is changed, shared and deleted only as each operation's
  rule allows; its key frames' and its recordings' signed links go only to
  those readers; and the web UI's credentials read nothing from the
  recordings bucket;
* the WebSocket transcriber, the MCP server (API key endpoint and OAuth
  gateway), the Virtual Participant viewer path, the identity pool and the
  user pool's self sign-up refuse what they must; the stack declares no Lambda
  function URL and no REST API method without an authorizer.

Throwaway users (an Admin, three Users and a Participant), one throwaway
Virtual Participant row (never launched), one throwaway
meeting and a temporary app client are created for the run and deleted
afterwards, also when a test fails. The web UI app client's ID token lifetime is
shortened to five minutes for one sign-in and restored at once. Every check is recorded in
scratch/api-test-results/report.json and report.md (security_report.py).
See docs/security-testing.md.
"""

from __future__ import annotations

import json
import os
import re
import time
import uuid
from datetime import datetime, timezone

import jwt_tampering as jwt
import meeting_cleanup
import pytest
import role_access_probe as rbac
import security_access_probe as probe
import security_report
from security_report import REPORT

pytest.importorskip("pycognito")
pytest.importorskip("graphql")
pytest.importorskip("websockets")

ACCOUNTS = (
    ("sec-admin", "Admin"),
    ("sec-owner", "User"),
    ("sec-shared", "User"),
    ("sec-other", "User"),
    ("sec-participant", "Participant"),
)
READERS = ("sec-owner", "sec-shared", "sec-admin")
# Leaves the web UI app client alone, for a stack shared with other runs.
NO_CLIENT_CHANGE = "LMA_SECTEST_NO_CLIENT_CHANGE"
FRESH_CONTROL = "Query.getCallCount with a fresh five-minute ID token (control)"
EXPIRED_CHECK = "Query.getCallCount with an expired genuine ID token"


@pytest.fixture
def recorded():
    """Fails the test on any check it recorded that did not pass (checks of earlier tests are theirs)."""
    start = len(REPORT.checks)
    yield
    failed = [c for c in REPORT.checks[start:] if c.outcome == security_report.FAIL]
    if failed:
        # pytest.fail, not assert: assertion rewriting would print the checks too.
        pytest.fail(security_report.describe_failures(failed), pytrace=False)


# ── fixtures ───────────────────────────────────────────────────────────────


@pytest.fixture(scope="module")
def deployment(client) -> rbac.Deployment:
    found = rbac.Deployment.find(client.stack_name, client.region)
    REPORT.stack = client.stack_name
    REPORT.region = found.session.region_name or ""
    return found


@pytest.fixture(scope="module")
def accounts(deployment: rbac.Deployment):
    probe.sweep_stale_accounts(deployment)
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = rbac.create_role_users(deployment, stamp, ACCOUNTS)
    try:
        for user in made:
            rbac.sign_in(deployment, user)
        yield {label: user for (label, _), user in zip(ACCOUNTS, made, strict=True)}
    finally:
        left = rbac.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


@pytest.fixture(scope="module")
def short_lived(deployment: rbac.Deployment, accounts):
    """A genuine web UI ID token that expires five minutes after it is issued, and its expiry.

    Issued at the first test that asks for it, so the wait for its expiry
    overlaps the tests in between. The web UI app client's ID token lifetime is
    shortened for that one sign-in and restored at once (see
    sign_in_with_short_id_token); the restore is a check of its own.

    With LMA_SECTEST_NO_CLIENT_CHANGE set, for a stack other runs are using at
    the same time, the client is left alone and this yields None: the expiry
    check and its control are recorded as not run.
    """
    if os.environ.get(NO_CLIENT_CHANGE, "") not in ("", "0", "false"):
        for subject in (FRESH_CONTROL, EXPIRED_CHECK):
            REPORT.not_run(
                probe.SUITE_AUTH, subject, "sec-other (User)", "", f"{NO_CLIENT_CHANGE} is set: the web UI app client is not changed"
            )
        yield None
        return
    tokens, restored, error = probe.sign_in_with_short_id_token(deployment, accounts["sec-other"])
    REPORT.record(
        probe.SUITE_AUTH,
        "web UI app client settings restored after the short-token sign-in",
        "-",
        "restored",
        "restored" if restored else "not restored",
        error,
    )
    if not restored:
        # In CI a fixed sentence (counts-only rule); the settings are in the record file.
        detail = "" if os.environ.get("CI") else f": {error}"
        where = probe.settings_record_path()
        pytest.fail(f"the web UI app client's settings could not be restored; see {where}{detail}", pytrace=False)
    lifetime = probe.id_token_lifetime(tokens)
    if lifetime > probe.SHORT_TOKEN_MINUTES * 60:
        # Waiting for this token to expire would outlast the job.
        pytest.fail(
            f"the web UI app client issued an ID token lasting {lifetime} s, not "
            f"{probe.SHORT_TOKEN_MINUTES} minutes, after its lifetime was shortened",
            pytrace=False,
        )
    yield tokens, jwt.split(tokens["id"])[1]["exp"]


@pytest.fixture(scope="module")
def meeting(deployment: rbac.Deployment, accounts):
    """The throwaway meeting: owned by sec-owner, shared by them with sec-shared, seeded."""
    created = probe.Meeting(deployment, accounts["sec-owner"])
    try:
        created.create()
        created.seed()
        shared_user = accounts["sec-shared"].username
        status, body = probe.as_user(
            deployment, created.owner, probe.SHARE, {"calls": created.calls_input(), "to": shared_user}
        )
        applied = probe.wait_until(lambda: shared_user in created.shared_with(), probe.SHARE_WAIT_SECONDS)
        REPORT.record(
            probe.SUITE_MEETING,
            "shareMeetings (share the meeting)",
            "sec-owner",
            "applied",
            "applied" if applied else "not applied",
            "" if applied else f"HTTP {status} {probe.error_text(body)}",
        )
        if not applied:
            raise probe.ProbeError("the owner could not share the throwaway meeting; see report.md")
        # Wait for the sharing to reach the meeting's lines, which the share writes after the meeting.
        probe.wait_until(
            lambda: created.segment_id
            in probe.segment_ids(
                probe.as_user(deployment, accounts["sec-shared"], probe.GET_SEGMENTS, {"id": created.call_id})[1],
                "getTranscriptSegments",
            ),
            probe.SHARE_WAIT_SECONDS,
        )
        yield created
    finally:
        created.cleanup()


# ── API authentication ─────────────────────────────────────────────────────


def _operations() -> list[str]:
    roles = rbac.matrix_roles(rbac.load_matrix())
    return sorted(op for op in roles if not op.startswith("Subscription."))


def test_api_refuses_every_operation_without_a_credential(deployment, recorded) -> None:
    schema = rbac.load_schema()
    for operation in _operations():
        document, variables = rbac.build_operation(schema, operation)
        status, body = probe.graphql_raw(deployment.graphql_url, {}, document, variables)
        REPORT.record(
            probe.SUITE_AUTH,
            f"{operation} with no Authorization header",
            "unauthenticated",
            "refused",
            "refused" if probe.refused_at_request(status, body) else "answered",
            f"HTTP {status} {probe.error_text(body)}",
        )


def test_api_refuses_altered_unsigned_and_foreign_id_tokens(deployment, accounts, short_lived, recorded) -> None:
    schema = rbac.load_schema()
    genuine = accounts["sec-other"].tokens["id"]
    claims = jwt.split(genuine)[1]
    variants = {
        "a genuine User ID token (control)": genuine,
        "the Admin group added to its claims": jwt.with_claims(genuine, **{"cognito:groups": ["Admin"]}),
        "its expiry moved a day later": jwt.with_claims(genuine, exp=claims["exp"] + 86400),
        "its signature altered": jwt.with_altered_signature(genuine),
        "an alg none header and no signature": jwt.unsigned(genuine),
        "its claims signed by another key": jwt.self_signed(genuine),
        "signed by another key, naming another user pool": jwt.self_signed(
            genuine, issuer=jwt.other_issuer(claims["iss"]), **{"cognito:groups": ["Admin"]}
        ),
        "the Authorization header holding no token": "Bearer ",
    }
    operations = ("Query.getCallCount", "Query.listUsers", "Mutation.deleteMeetings")
    for label, token in variants.items():
        for operation in operations:
            document, variables = rbac.build_operation(schema, operation)
            status, body = probe.graphql_raw(deployment.graphql_url, {"Authorization": token}, document, variables)
            observed = probe.outcome_of(status, body)
            expected = "refused"
            if label.endswith("(control)"):
                # A User is admitted to the call count and refused the Admin-only
                # listUsers at the field; deleteMeetings answers a placeholder.
                observed = probe.outcome_of(status, body, operation)
                expected = "refused" if operation == "Query.listUsers" else "answered"
            REPORT.record(
                probe.SUITE_AUTH,
                f"{operation} with {label}",
                "sec-other (User)",
                expected,
                observed,
                f"HTTP {status} {probe.error_text(body)}",
            )
    # The short-lived token, while it is fresh: the control for the expiry check
    # at the end of this module.
    if short_lived is not None:
        fresh, _ = short_lived
        status, body = probe.graphql_raw(deployment.graphql_url, {"Authorization": fresh["id"]}, probe.PROBE_QUERY)
        REPORT.record(
            probe.SUITE_AUTH,
            FRESH_CONTROL,
            "sec-other (User)",
            "answered",
            probe.outcome_of(status, body, "Query.getCallCount"),
            f"HTTP {status} {probe.error_text(body)}",
        )
    # A genuine token of the same user, issued to another app client of the pool.
    with probe.TemporaryAppClient(deployment) as other_client:
        foreign = other_client.sign_in(accounts["sec-other"])
    status, body = probe.graphql_raw(deployment.graphql_url, {"Authorization": foreign["id"]}, probe.PROBE_QUERY)
    REPORT.record(
        probe.SUITE_AUTH,
        "Query.getCallCount with a genuine ID token issued to another app client of the pool",
        "sec-other (User)",
        "refused",
        probe.outcome_of(status, body, "Query.getCallCount"),
        f"HTTP {status} {probe.error_text(body)}",
    )


def test_the_iam_route_refuses_requests_without_a_signature(deployment, accounts, recorded) -> None:
    """``POST <ApiBaseUrl>/iam/op/<field>`` admits SigV4-signed requests only: one
    with no credential, and one carrying a genuine ID token instead of a
    signature, are refused by API Gateway before the dispatcher runs."""
    import lma_api_http  # pylint: disable=import-outside-toplevel

    if not deployment.api_base_url:
        pytest.skip("the stack has no REST API (no ApiBaseUrl output)")
    genuine = accounts["sec-admin"].tokens["id"]
    for operation in ("Query.getCallCount", "Query.listUsers", "Mutation.deleteMeetings"):
        field_name = operation.split(".", 1)[1]
        for label, headers in (
            ("no credential", {}),
            ("an Admin's ID token in place of a signature", {"Authorization": genuine}),
        ):
            status, _, raw = lma_api_http.http(
                "POST",
                f"{deployment.api_base_url}/iam/op/{field_name}",
                {"Content-Type": "application/json", **headers},
                b'{"arguments": {}}',
            )
            REPORT.record(
                probe.SUITE_AUTH,
                f"{operation} on the IAM route with {label}",
                "unauthenticated",
                "refused",
                "refused" if status in (401, 403) else "answered",
                f"HTTP {status} {raw[:120]!r}",
            )


# ── backend-only operations and the web UI's credentials ───────────────────


def test_iam_operations_refuse_the_web_ui_identity_pool_credentials(deployment, accounts, recorded) -> None:
    """The operations a backend role may call, signed with SigV4 by each role's identity-pool credentials.

    The IAM route (as AppSync did) judges a SigV4 request by the caller's IAM
    permissions, not by the role matrix, so these must hold no
    execute-api:Invoke (or appsync:GraphQL) grant for the API.
    """
    matrix = rbac.load_matrix()
    schema = rbac.load_schema()
    # The mutations a signed-in role may also call are left out: some start real
    # work (a Virtual Participant, a model call) for a caller they admit.
    operations = sorted(
        [op for op in matrix["backendOnly"]["appsync"] if not op.startswith("Subscription.")]
        + [op for op in matrix["alsoIam"]["appsync"] if op.startswith("Query.")]
    )
    for label in ("sec-admin", "sec-owner", "sec-participant"):
        session = probe.identity_session(deployment, accounts[label])
        caller = f"{label} identity-pool credentials"
        if session is None:
            REPORT.record(probe.SUITE_BACKEND, "identity-pool credentials", caller, "no API access", "no API access", "the identity pool issued no credentials")
            continue
        for operation in operations:
            document, variables = rbac.build_operation(schema, operation)
            status, body = probe.sigv4_graphql(session, deployment.graphql_url, document, variables)
            REPORT.record(
                probe.SUITE_BACKEND,
                operation,
                caller,
                "refused",
                probe.outcome_of(status, body, operation),
                f"HTTP {status} {probe.error_text(body)}",
            )


# ── one meeting: owner, shared with, unrelated, Admin ──────────────────────


def _record_visibility(deployment, accounts, meeting, subject: str, document: str, visible) -> None:
    for label in (*READERS, "sec-other"):
        status, body = probe.as_user(deployment, accounts[label], document, {"id": meeting.call_id})
        REPORT.record(
            probe.SUITE_MEETING,
            subject,
            label,
            "visible" if label in READERS else "not visible",
            "visible" if visible(body) else "not visible",
            f"HTTP {status} {probe.error_text(body)}",
        )


def test_a_meeting_is_read_only_by_its_owner_the_users_it_is_shared_with_and_admins(deployment, accounts, meeting, recorded) -> None:
    call_id = meeting.call_id
    _record_visibility(
        deployment, accounts, meeting, "getCall", probe.GET_CALL,
        lambda b: ((b.get("data") or {}).get("getCall") or {}).get("CallId") == call_id,
    )
    for field_name, document in (
        ("getTranscriptSegments", probe.GET_SEGMENTS),
        ("getTranscriptSegmentsWithSentiment", probe.GET_SENTIMENT),
    ):
        _record_visibility(
            deployment, accounts, meeting, f"{field_name} (the seeded line)", document,
            lambda b, f=field_name: meeting.segment_id in probe.segment_ids(b, f),
        )
    _record_visibility(
        deployment, accounts, meeting, "getVideoKeyframes (the seeded key frame and its signed link)",
        probe.GET_KEYFRAMES,
        lambda b: any(f.get("FrameId") == meeting.frame_id and f.get("ImageSignedUrl") for f in probe.keyframes(b)),
    )
    for label in (*READERS, "sec-other"):
        listed, errors = probe.listed_call_ids(deployment, accounts[label], meeting)
        REPORT.record(
            probe.SUITE_MEETING,
            "listCallsDateRange (the meeting in the list)",
            label,
            "visible" if label in READERS else "not visible",
            "visible" if call_id in listed else "not visible",
            errors,
        )


def test_meeting_scoped_operations_refuse_a_user_who_cannot_see_the_meeting(deployment, accounts, meeting, recorded) -> None:
    """Each operation that names the meeting: answered to its owner, refused to an unrelated User.

    prepareMeetingArchive builds an archive for a caller it admits, so it is
    called only as the unrelated User. getChatAttachments also admits a
    Participant, for the meetings shared with them; the meeting is not shared
    with sec-participant, so it is refused to them as well.
    """
    cases = {
        "getChatAttachments": probe.GET_ATTACHMENTS,
        "getMeetingConsent": probe.GET_CONSENT,
        "getCallCost": probe.GET_COST,
        "listMeetingWhiteboards": probe.LIST_WHITEBOARDS,
        "listMeetingNotifications": probe.LIST_NOTIFICATIONS,
        "prepareMeetingArchive": probe.PREPARE_ARCHIVE,
    }
    for field_name, document in cases.items():
        callers = ("sec-other",) if field_name == "prepareMeetingArchive" else ("sec-owner", "sec-other")
        if field_name == "getChatAttachments":
            callers += ("sec-participant",)
        for label in callers:
            status, body = probe.as_user(deployment, accounts[label], document, {"id": meeting.call_id})
            refused = bool(body.get("errors")) and not (body.get("data") or {}).get(field_name)
            REPORT.record(
                probe.SUITE_MEETING,
                field_name,
                label,
                "answered" if label == "sec-owner" else "refused",
                "refused" if refused else "answered",
                f"HTTP {status} {probe.error_text(body)}",
            )


def test_refusal_is_the_same_for_a_missing_and_a_foreign_meeting(deployment, accounts, meeting, recorded) -> None:
    """The meeting actions answer a User who may not change a meeting the same whether or not it exists.

    Each action refuses before any model call, so the probe costs nothing. An
    Admin, who may act on any meeting, is told that an id names no meeting.
    """
    missing = f"integ-sectest-missing-{uuid.uuid4().hex[:12]}"
    for field_name, document in probe.MEETING_ACTIONS.items():
        answers = {}
        for which, call_id in (("foreign", meeting.call_id), ("missing", missing)):
            status, body = probe.as_user(deployment, accounts["sec-other"], document, {"id": call_id})
            answers[which] = (status, probe.refusal_of(body, field_name))
        same = answers["foreign"] == answers["missing"] and "not permitted" in answers["missing"][1]
        REPORT.record(
            probe.SUITE_MEETING,
            f"{field_name}: a missing and another user's meeting",
            "sec-other",
            "same refusal",
            "same refusal" if same else "different answers",
            f"foreign {answers['foreign'][1][:120]}; missing {answers['missing'][1][:120]}",
        )
        _status, body = probe.as_user(deployment, accounts["sec-admin"], document, {"id": missing})
        told = probe.refusal_of(body, field_name)
        REPORT.record(
            probe.SUITE_MEETING,
            f"{field_name}: a missing meeting (control)",
            "sec-admin",
            "no such meeting",
            "no such meeting" if "no such meeting" in told else "other answer",
            told[:120],
        )


def test_refusal_is_the_same_for_a_missing_and_a_foreign_virtual_participant(deployment, accounts, recorded) -> None:
    """The live preview's token mutations answer a User who may not view a VP the same whether or not it exists.

    An Admin, who may view every VP, is told that an id names none, without the id.
    """
    table = deployment.session.resource("dynamodb").Table(deployment.ai_resources["VirtualParticipantTable"])
    foreign = f"integ-sectest-vp-{uuid.uuid4().hex[:12]}"
    missing = f"integ-sectest-vp-{uuid.uuid4().hex[:12]}"
    table.put_item(
        Item={
            "id": foreign,
            "Owner": accounts["sec-owner"].username,
            "meetingName": "integ security test (never launched)",
            "status": "SCHEDULED",
        }
    )
    try:
        for field_name, document in probe.VNC_TOKEN_MUTATIONS.items():
            # Each answer keeps its HTTP status, whether it carried GraphQL
            # errors, and its refusal text, so both are judged on their own.
            answers = {}
            for which, vp_id in (("foreign", foreign), ("missing", missing)):
                status, body = probe.as_user(deployment, accounts["sec-other"], document, {"id": vp_id})
                answers[which] = (status, bool(body.get("errors")), probe.refusal_of(body, field_name))
            refused = all(answer[1] for answer in answers.values()) and "Not authorized" in answers["missing"][2]
            same = refused and answers["foreign"] == answers["missing"] and missing not in answers["missing"][2]
            detail = f"foreign {answers['foreign'][2][:120]}; missing {answers['missing'][2][:120]}"
            REPORT.record(
                probe.SUITE_SURFACES,
                f"{field_name}: a missing and another user's Virtual Participant",
                "sec-other",
                "same refusal",
                "same refusal" if same else "different answers",
                detail.replace(missing, "<id>").replace(foreign, "<id>"),
            )
            _status, body = probe.as_user(deployment, accounts["sec-admin"], document, {"id": missing})
            told = probe.refusal_of(body, field_name)
            named = told == "Virtual Participant not found"
            REPORT.record(
                probe.SUITE_SURFACES,
                f"{field_name}: a missing Virtual Participant (control)",
                "sec-admin",
                "not found, no id",
                "not found, no id" if named else "other answer",
                told[:120].replace(missing, "<id>"),
            )
    finally:
        table.delete_item(Key={"id": foreign})


def test_web_ui_credentials_have_no_direct_recording_access(deployment, accounts, meeting, recorded) -> None:
    """The identity-pool credentials of every role read nothing from the recordings bucket.

    The owner, an unrelated User and a Participant, under the audio and video
    recordings prefixes and the others, by GetObject and by a GET they sign
    themselves. One object is written under each prefix for the run and
    deleted afterwards.
    """
    from botocore.exceptions import ClientError  # pylint: disable=import-outside-toplevel

    s3 = deployment.session.client("s3")
    keys = probe.recording_probe_keys(meeting.call_id)
    for key in keys.values():
        s3.put_object(Bucket=meeting.bucket, Key=key, Body=b"integ security test object")
    for label in ("sec-owner", "sec-other", "sec-participant"):
        who = f"{label} identity-pool credentials"
        session = probe.identity_session(deployment, accounts[label])
        for kind, key in keys.items():
            if session is None:
                REPORT.record(probe.SUITE_MEETING, f"S3 GetObject: {kind}", who, "refused", "refused", "no credentials")
                continue
            try:
                session.client("s3").get_object(Bucket=meeting.bucket, Key=key)["Body"].read()
                observed, detail = "read", ""
            except ClientError as error:
                observed, detail = "refused", error.response.get("Error", {}).get("Code", "")
            REPORT.record(probe.SUITE_MEETING, f"S3 GetObject: {kind}", who, "refused", observed, detail)
        if session is not None:
            for kind in ("audio recording", "video recording"):
                status, _ = probe.presigned_get_status(session, meeting.bucket, keys[kind])
                REPORT.record(
                    probe.SUITE_MEETING, f"GET signed with the caller's own credentials: {kind}", who,
                    "refused", "read" if status == 200 else "refused", f"HTTP {status}",
                )


def test_recording_links_are_issued_only_to_users_who_can_open_the_meeting(deployment, accounts, meeting, recorded) -> None:
    """getMeetingRecordingLinks: links that download the meeting's recordings to its readers, nothing to anyone else.

    The meeting's record is given an audio and a video recording for the run
    (objects under the two recordings prefixes, deleted afterwards).
    """
    s3 = deployment.session.client("s3")
    keys = probe.recording_probe_keys(meeting.call_id)
    bodies = {}
    for kind in ("audio recording", "video recording"):
        bodies[kind] = f"integ {kind} {meeting.call_id}".encode()
        s3.put_object(Bucket=meeting.bucket, Key=keys[kind], Body=bodies[kind])
    probe.store_recording_urls(meeting, keys["audio recording"], keys["video recording"])
    stored = {
        probe.recording_url(meeting, keys["audio recording"]): bodies["audio recording"],
        probe.recording_url(meeting, keys["video recording"]): bodies["video recording"],
    }
    for label in (*READERS, "sec-other", "sec-participant"):
        status, body = probe.as_user(deployment, accounts[label], probe.GET_RECORDING_LINKS, {"id": meeting.call_id})
        links = (body.get("data") or {}).get("getMeetingRecordingLinks") or []
        downloaded = 0
        for link in links:
            got_status, _, content = probe.http("GET", link.get("Url") or "")
            if got_status == 200 and content == stored.get(link.get("RecordingUrl")):
                downloaded += 1
        expected = "issued" if label in READERS else "refused"
        if downloaded == len(stored) and len(links) == len(stored):
            observed = "issued"
        elif not links and body.get("errors"):
            observed = "refused"
        else:
            observed = f"{len(links)} links, {downloaded} downloaded"
        REPORT.record(
            probe.SUITE_MEETING,
            "getMeetingRecordingLinks (links that download the recordings)",
            label,
            expected,
            observed,
            f"HTTP {status} {probe.error_text(body)}",
        )
        lifetimes = {link.get("ExpiresInSeconds") for link in links}
        if links:
            REPORT.record(
                probe.SUITE_MEETING, "getMeetingRecordingLinks link lifetime (seconds)", label,
                "at most 900", "at most 900" if lifetimes and all(0 < (t or 0) <= 900 for t in lifetimes) else str(sorted(lifetimes)), "",
            )


# ── the other entry points ─────────────────────────────────────────────────


def test_the_transcriber_admits_only_a_genuine_access_token(deployment, accounts, recorded) -> None:
    access = accounts["sec-other"].tokens["access"]
    cases = {
        "no authorization parameter": (None, 401),
        "a value that is not a bearer token": ("garbage", 401),
        "a bearer value that is not a token": ("Bearer garbage", 401),
        "an ID token in place of the access token": (f"Bearer {accounts['sec-other'].tokens['id']}", 401),
        "an access token with an altered signature": (f"Bearer {jwt.with_altered_signature(access)}", 401),
        "an access token signed by another key": (f"Bearer {jwt.self_signed(access)}", 401),
        "a genuine User access token (control)": (f"Bearer {access}", 101),
    }
    for label, (authorization, expected) in cases.items():
        status = probe.transcriber_upgrade_status(deployment, authorization)
        REPORT.record(probe.SUITE_SURFACES, f"transcriber upgrade with {label}", "sec-other (User)", f"HTTP {expected}", f"HTTP {status}")


def test_the_transcriber_admits_only_access_tokens_of_its_app_client(deployment, accounts, recorded) -> None:
    """A genuine access token of the same user, issued to another app client of the pool, is refused.

    The control is the same user's token from the web app client, which the
    transcriber admits. The other client is a temporary one, deleted when the
    check ends.
    """
    with probe.TemporaryAppClient(deployment) as other_client:
        foreign = other_client.sign_in(accounts["sec-other"])
        cases = {
            "a genuine access token issued to another app client of the pool": (foreign["access"], 401),
            "a genuine access token issued to the web app client (control)": (accounts["sec-other"].tokens["access"], 101),
        }
        for label, (access, expected) in cases.items():
            status = probe.transcriber_upgrade_status(deployment, f"Bearer {access}")
            REPORT.record(probe.SUITE_SURFACES, f"transcriber upgrade with {label}", "sec-other (User)", f"HTTP {expected}", f"HTTP {status}")


def test_transcriber_requires_a_token_on_every_route_except_health_check(deployment, accounts, recorded) -> None:
    """Every route except the health check needs a genuine access token."""
    access = accounts["sec-other"].tokens["access"]
    queries = ("x=1", "health", "next=/health/check", "path=/api/v1/ws")
    cases = [(query, None, 401) for query in queries]
    cases += [(query, "Bearer garbage", 401) for query in queries]
    cases.append(("health", f"Bearer {access}", 101))
    for extra_query, authorization, expected in cases:
        credential = "no authorization" if authorization is None else "a genuine User access token (control)"
        if authorization == "Bearer garbage":
            credential = "a bearer value that is not a token"
        status = probe.transcriber_upgrade_status(deployment, authorization, extra_query=extra_query)
        REPORT.record(
            probe.SUITE_SURFACES,
            f"transcriber upgrade with query '{extra_query}' and {credential}",
            "sec-other (User)",
            f"HTTP {expected}",
            f"HTTP {status}",
        )


def test_the_transcriber_refuses_a_start_for_a_meeting_the_caller_does_not_own(deployment, accounts, meeting, recorded) -> None:
    """A START naming an existing meeting adds to it, so only its owner or an Admin may send one."""
    for label in ("sec-other", "sec-shared"):
        observed, detail = probe.transcriber_start_on(deployment, accounts[label], meeting.call_id)
        REPORT.record(probe.SUITE_SURFACES, "transcriber START naming another user's meeting", label, "refused", observed, detail)


def test_the_transcriber_refuses_a_new_meeting_whose_file_name_another_meeting_holds(deployment, accounts, meeting, recorded) -> None:
    """A meeting's stored files are named from its CallId by a rule two CallIds can share
    (docs/privacy-and-data-handling.md); a START that would create a second meeting
    with the file name of an existing one is refused, and no meeting is created."""
    # The file name itself, as a CallId: a different CallId with the same file name.
    same_file_name = re.sub(r"_+$", "", re.sub(r"^_+", "", re.sub(r"[^a-zA-Z0-9_.]", "_", meeting.call_id)))
    assert same_file_name != meeting.call_id, "the fixture's CallId has no character the file name replaces"
    meeting_cleanup.track(same_file_name)
    try:
        observed, detail = probe.transcriber_start_on(deployment, accounts["sec-other"], same_file_name)
        REPORT.record(
            probe.SUITE_SURFACES, "transcriber START creating a meeting with another meeting's file name",
            "sec-other", "refused", observed, detail,
        )
        created = probe.Meeting(deployment, accounts["sec-other"], call_id=same_file_name).row() is not None
        REPORT.record(
            probe.SUITE_SURFACES, "meeting record of the refused START", "sec-other",
            "not created", "created" if created else "not created",
        )
    finally:
        meeting_cleanup.delete_meeting(deployment.stack_name, same_file_name, session=deployment.session)


def _mcp_endpoint(deployment, request) -> str:
    endpoint = deployment.outputs.get("MCPServerApiKeyEndpoint")
    if not endpoint:
        # A stack deployed with EnableMCP=false has nothing to check, so
        # --no-skips leaves this skip alone.
        request.node.add_marker(pytest.mark.optional_feature)
        pytest.skip("the stack has no MCP server (EnableMCP=false)")
    return endpoint


def test_the_mcp_api_key_endpoint_admits_only_a_current_key_and_follows_meeting_access(deployment, accounts, meeting, request, recorded) -> None:
    endpoint = _mcp_endpoint(deployment, request)
    for label, headers in (("no key", {}), ("a key that was never issued", {"x-api-key": "lma_00000000-0000-0000-0000-000000000000"})):
        status, _ = probe.jsonrpc(endpoint, headers, "tools/list")
        REPORT.record(probe.SUITE_SURFACES, f"MCP API key endpoint with {label}", "unauthenticated", "refused", "refused" if status in (401, 403) else f"HTTP {status}")
    transcript = {"name": "get_meeting_transcript", "arguments": {"meetingId": meeting.call_id, "format": "json"}}
    for label in ("sec-owner", "sec-shared", "sec-other"):
        with probe.McpKey(deployment, accounts[label]) as key:
            status, answer = probe.jsonrpc(endpoint, {"x-api-key": key.value}, "tools/call", transcript)
            ids, error = probe.mcp_transcript_ids(answer)
            REPORT.record(
                probe.SUITE_SURFACES, "MCP get_meeting_transcript (the seeded line)", label,
                "not visible" if label == "sec-other" else "visible",
                "visible" if meeting.segment_id in ids else "not visible", f"HTTP {status} {error}",
            )
            if label == "sec-other":
                key.revoke()
                status, _ = probe.jsonrpc(endpoint, {"x-api-key": key.value}, "tools/list")
                REPORT.record(probe.SUITE_SURFACES, "MCP API key endpoint with a revoked key", label, "refused", "refused" if status in (401, 403) else f"HTTP {status}")


def test_the_mcp_oauth_gateway_does_not_take_identity_from_tool_arguments(deployment, accounts, meeting, request, recorded) -> None:
    """A tool call through the OAuth gateway answers for the user its token names, whatever its arguments name.

    Checked with genuine tokens from the gateway's own app client. The meeting's owner
    and the user it is shared with are served its transcript; another User and a
    Participant are refused. Another User's call whose arguments carry the owner's
    identity, as token claims with the Admin group or as an API key authorizer's
    context, is refused too. Runs before the meeting is deleted by the test after it.
    """
    _mcp_endpoint(deployment, request)
    gateway = deployment.outputs["MCPServerEndpoint"]
    tokens = {
        label: probe.external_app_access_token(deployment, accounts[label])
        for label in ("sec-owner", "sec-shared", "sec-other", "sec-participant")
    }
    status, _ = probe.jsonrpc(gateway, {"Authorization": f"Bearer {tokens['sec-other']}"}, "tools/list")
    REPORT.record(probe.SUITE_SURFACES, "MCP OAuth gateway tools/list with its app client's token", "sec-other (User)", "HTTP 200", f"HTTP {status}")

    # "served" means the answer holds a transcript segment (gateway_transcript_outcome),
    # so the owner's and the shared user's rows also check that the fixture seeded one.
    arguments = {"meetingId": meeting.call_id, "format": "json"}
    for label, expected in (
        ("sec-owner", "served"),
        ("sec-shared", "served"),
        ("sec-other", "refused"),
        ("sec-participant", "refused"),
    ):
        observed, detail = probe.gateway_transcript_outcome(gateway, tokens[label], arguments)
        REPORT.record(probe.SUITE_SURFACES, "MCP OAuth gateway get_meeting_transcript", label, expected, observed, detail)

    owner = accounts["sec-owner"]
    owner_claims = rbac.claims(owner.tokens["id"])
    written = {
        "the owner's claims with the Admin group": {
            "requestContext": {
                "authorizer": {
                    "claims": {
                        "sub": owner_claims["sub"],
                        "username": owner_claims.get("cognito:username") or owner.username,
                        "cognito:username": owner_claims.get("cognito:username") or owner.username,
                        "cognito:groups": ["Admin"],
                    }
                }
            }
        },
        "the owner's API key context": {
            "requestContext": {
                "authorizer": {"userId": owner.username, "username": owner.username, "isAdmin": "true", "scope": "read-write"}
            }
        },
    }
    for label, extra in written.items():
        observed, detail = probe.gateway_transcript_outcome(gateway, tokens["sec-other"], {**arguments, **extra})
        REPORT.record(probe.SUITE_SURFACES, f"MCP OAuth gateway get_meeting_transcript with {label} in its arguments", "sec-other (User)", "refused", observed, detail)


def test_a_meeting_is_changed_shared_and_deleted_only_as_each_rule_allows(deployment, accounts, meeting, recorded) -> None:
    """Labels: owner and shared users may change them. Sharing and deleting: the owner only.

    The outcome is read from the stored meeting, not from the answer, so a
    refusal reported as success is caught. The owner's deletion comes last.
    """

    def label_write(label: str, value: str) -> None:
        before = meeting.labels()
        status, body = probe.as_user(
            deployment, accounts[label], probe.UPDATE_LABELS,
            {"id": meeting.call_id, "labels": [{"Key": "integ-sectest", "Value": value}]},
        )
        applied = probe.wait_until(lambda: value in meeting.labels(), 10, 2)
        REPORT.record(
            probe.SUITE_MEETING,
            "updateCallLabels",
            label,
            "not applied" if label == "sec-other" else "applied",
            "applied" if applied else "not applied",
            f"HTTP {status} {probe.error_text(body)}; labels before {before[:120]}",
        )

    label_write("sec-other", "written-by-other")
    label_write("sec-shared", "written-by-shared")
    label_write("sec-owner", "written-by-owner")

    # Sharing and deleting, as the shared and the unrelated User. The owner's own
    # share and delete can take up to SHARE_WAIT_SECONDS / DELETE_WAIT_SECONDS to
    # show in the stored meeting, so all four attempts are made first and the
    # meeting is then watched for that long: a change that lands late is caught.
    # The waiting overlaps the expiry check's, which started earlier.
    before = meeting.shared_with()
    answers = {}
    for label in ("sec-shared", "sec-other"):
        recipient = accounts[label].username
        answers[("shareMeetings", label)] = probe.as_user(
            deployment, accounts[label], probe.SHARE,
            {"calls": meeting.calls_input(), "to": f"{recipient},{accounts['sec-other'].username}"},
        )
    for label in ("sec-shared", "sec-other"):
        answers[("deleteMeetings", label)] = probe.as_user(
            deployment, accounts[label], probe.DELETE, {"calls": meeting.calls_input()}
        )
    changed = probe.wait_until(
        lambda: meeting.row() is None or meeting.shared_with() != before,
        max(probe.SHARE_WAIT_SECONDS, probe.DELETE_WAIT_SECONDS),
        interval=5,
    )
    deleted = meeting.row() is None
    reshared = not deleted and meeting.shared_with() != before
    for (operation, label), (status, body) in answers.items():
        applied = deleted if operation == "deleteMeetings" else reshared
        REPORT.record(
            probe.SUITE_MEETING,
            operation,
            label,
            "not applied",
            "applied" if applied else "not applied",
            f"HTTP {status} {probe.error_text(body)}" + ("; the meeting changed during the wait" if changed else ""),
        )

    status, body = probe.as_user(deployment, accounts["sec-owner"], probe.DELETE, {"calls": meeting.calls_input()})
    deleted = probe.wait_until(lambda: meeting.row() is None, probe.DELETE_WAIT_SECONDS)
    REPORT.record(
        probe.SUITE_MEETING, "deleteMeetings", "sec-owner", "applied",
        "applied" if deleted else "not applied", f"HTTP {status} {probe.error_text(body)}",
    )
    if deleted:
        _, after = probe.as_user(deployment, accounts["sec-owner"], probe.GET_CALL, {"id": meeting.call_id})
        gone = not ((after.get("data") or {}).get("getCall") or {}).get("CallId")
        REPORT.record(
            probe.SUITE_MEETING, "getCall after the meeting was deleted", "sec-owner", "not visible",
            "not visible" if gone else "visible", probe.error_text(after),
        )


def test_the_mcp_oauth_gateway_admits_only_tokens_issued_to_its_app_client(deployment, accounts, request, recorded) -> None:
    _mcp_endpoint(deployment, request)
    gateway = deployment.outputs["MCPServerEndpoint"]
    tokens = accounts["sec-other"].tokens
    cases = {
        "no token": {},
        "a value that is not a token": {"Authorization": "Bearer garbage"},
        "a web UI ID token": {"Authorization": f"Bearer {tokens['id']}"},
        "a web UI access token": {"Authorization": f"Bearer {tokens['access']}"},
        "an access token signed by another key": {"Authorization": f"Bearer {jwt.self_signed(tokens['access'])}"},
    }
    for label, headers in cases.items():
        status, _ = probe.jsonrpc(gateway, headers, "tools/list")
        REPORT.record(probe.SUITE_SURFACES, f"MCP OAuth gateway with {label}", "sec-other (User)", "refused", "refused" if status in (401, 403) else f"HTTP {status}")


def test_the_virtual_participant_viewer_path_requires_a_signed_token(deployment, request, recorded) -> None:
    if "VNCALB" not in deployment.ai_resources:
        # Only the ECS launch types serve the viewer through CloudFront's /vnc/*.
        request.node.add_marker(pytest.mark.optional_feature)
        pytest.skip("the stack serves no /vnc/* path (Virtual Participant launch type MICROVM)")
    for label, token, expected in (("no token", None, 401), ("a token it did not sign", probe.forged_vnc_token(), 403)):
        status = probe.vnc_path_status(deployment, token)
        REPORT.record(probe.SUITE_SURFACES, f"/vnc/* with {label}", "unauthenticated", f"HTTP {expected}", f"HTTP {status}")


def test_an_mcp_oauth_sign_in_starts_only_with_a_public_https_token_url(deployment, accounts, recorded) -> None:
    """initOAuthFlow, as an Admin: each refused token URL is refused before a sign-in starts; a public one starts.

    A started sign-in only stores a state row (it expires in ten minutes, and is
    deleted here); nothing is sent to the token URL until a callback.
    """
    admin = accounts["sec-admin"]
    for position, token_url in enumerate(probe.REFUSED_TOKEN_URLS, start=1):
        status, body = probe.as_user(deployment, admin, probe.INIT_OAUTH, probe.init_oauth_input(token_url))
        answer = (body.get("data") or {}).get("initOAuthFlow") or {}
        refused = answer.get("success") is False and not answer.get("state") and "https://" in (answer.get("error") or "")
        REPORT.record(
            probe.SUITE_SURFACES,
            f"initOAuthFlow with refused token URL {position} of {len(probe.REFUSED_TOKEN_URLS)}",
            "sec-admin",
            "refused",
            "refused" if refused else "started",
            f"HTTP {status} {probe.error_text(body)}",
        )
    status, body = probe.as_user(deployment, admin, probe.INIT_OAUTH, probe.init_oauth_input(probe.PUBLIC_TOKEN_URL))
    answer = (body.get("data") or {}).get("initOAuthFlow") or {}
    if answer.get("state"):
        deployment.session.resource("dynamodb").Table(deployment.ai_resources["OAuthStateTable"]).delete_item(
            Key={"State": answer["state"]}
        )
    elif "servers allowed per account" in (answer.get("error") or ""):
        REPORT.not_run(
            probe.SUITE_SURFACES, "initOAuthFlow with a public https token URL (control)", "sec-admin", "started",
            "the deployment is at its MCP server limit",
        )
        return
    REPORT.record(
        probe.SUITE_SURFACES,
        "initOAuthFlow with a public https token URL (control)",
        "sec-admin",
        "started",
        "started" if answer.get("state") else "refused",
        f"HTTP {status} {probe.error_text(body)}",
    )


def test_mcp_client_credentials_are_saved_only_with_a_public_https_token_url(deployment, accounts, recorded) -> None:
    """updateMCPServerCredentials, as an Admin: each refused token URL is refused before the server is looked up.

    The meeting assistant sends its client-credentials token requests to the
    saved token URL. Every request names a server no deployment has, so a save
    that passes the check (the control) is answered "Server not found" and
    nothing is stored.
    """
    admin = accounts["sec-admin"]
    for position, token_url in enumerate(probe.REFUSED_TOKEN_URLS, start=1):
        status, body = probe.as_user(deployment, admin, probe.SAVE_MCP_CREDENTIALS, probe.client_credentials_input(token_url))
        answer = (body.get("data") or {}).get("updateMCPServerCredentials") or {}
        refused = answer.get("Success") is False and "https://" in (answer.get("Message") or "")
        REPORT.record(
            probe.SUITE_SURFACES,
            f"updateMCPServerCredentials with refused token URL {position} of {len(probe.REFUSED_TOKEN_URLS)}",
            "sec-admin",
            "refused",
            "refused" if refused else (answer.get("Message") or "saved"),
            f"HTTP {status} {probe.error_text(body)}",
        )
    status, body = probe.as_user(
        deployment, admin, probe.SAVE_MCP_CREDENTIALS, probe.client_credentials_input(probe.PUBLIC_TOKEN_URL)
    )
    answer = (body.get("data") or {}).get("updateMCPServerCredentials") or {}
    REPORT.record(
        probe.SUITE_SURFACES,
        "updateMCPServerCredentials with a public https token URL (control)",
        "sec-admin",
        "checked",
        "checked" if answer.get("Message") == "Server not found" else (answer.get("Message") or "no answer"),
        f"HTTP {status} {probe.error_text(body)}",
    )


def test_the_identity_pool_and_user_pool_refuse_anonymous_and_outside_sign_ups(deployment, recorded) -> None:
    observed, detail = probe.unauthenticated_identity_refused(deployment)
    REPORT.record(probe.SUITE_SURFACES, "identity pool credentials with no login", "unauthenticated", "refused", observed, detail)
    parameters = deployment.session.client("cloudformation").describe_stacks(StackName=REPORT.stack)["Stacks"][0].get("Parameters", [])
    allowed = next((p.get("ParameterValue", "") for p in parameters if p["ParameterKey"] == "AllowedSignUpEmailDomain"), "")
    expected, observed, detail = probe.self_sign_up_outcome(deployment, [d.strip() for d in allowed.split(",") if d.strip()])
    REPORT.record(probe.SUITE_SURFACES, "self sign-up from a domain outside the allowed list", "unauthenticated", expected, observed, detail)


def test_the_stack_has_no_function_url_and_no_rest_method_without_an_authorizer(deployment, recorded) -> None:
    with_url = probe.function_urls(deployment, REPORT.stack)
    REPORT.record(probe.SUITE_SURFACES, "Lambda function URLs", "-", "none", "none" if not with_url else "present", ", ".join(with_url))
    checked, open_methods = probe.unauthorized_rest_methods(deployment, REPORT.stack)
    REPORT.record(
        probe.SUITE_SURFACES, f"REST API methods without an authorizer ({checked} checked)", "-", "none",
        "none" if not open_methods else "present", ", ".join(open_methods),
    )


# ── last, so the wait overlaps the tests above ─────────────────────────────


def test_api_refuses_a_genuine_id_token_after_it_expires(deployment, short_lived, recorded, request) -> None:
    if short_lived is None:
        # Not run on request (recorded as such in the report), which --no-skips allows.
        request.node.add_marker(pytest.mark.optional_feature)
        pytest.skip(f"{NO_CLIENT_CHANGE} is set: the web UI app client is not changed")
    tokens, expires_at = short_lived
    wait = expires_at + 20 - time.time()
    if wait > 0:
        time.sleep(wait)
    status, body = probe.graphql_raw(deployment.graphql_url, {"Authorization": tokens["id"]}, probe.PROBE_QUERY)
    REPORT.record(
        probe.SUITE_AUTH,
        EXPIRED_CHECK,
        "sec-other (User)",
        "refused",
        "refused" if probe.refused_at_request(status, body) else "answered",
        f"HTTP {status} {probe.error_text(body)} (waited {max(0, int(wait))} s)",
    )


def test_every_check_was_recorded_to_the_report() -> None:
    """The report the module promises: something was recorded, and the JSON form serialises."""
    assert REPORT.checks
    json.dumps(security_report.to_json(REPORT))
