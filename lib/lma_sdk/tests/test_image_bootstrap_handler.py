# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""The ImageBootstrap custom resource: copy, garbage collection, rollback, Delete."""

import json

import pytest
from botocore.exceptions import ClientError
from lma_sdk._core.image_bootstrap import handler as bootstrap
from lma_sdk._core.image_bootstrap import oci_ecr

from tests.image_fakes import (
    ACCOUNT,
    REGION,
    REPO_URI,
    FakeEcr,
    FakeS3,
    image_blobs,
    publish_to_s3,
    sha,
)

STACK_ID = f"arn:aws:cloudformation:{REGION}:{ACCOUNT}:stack/LMA-Test-TRANSCRIBER/abc"
BUCKET = "artifacts-us-west-2"


class FakeCfn:
    def __init__(self, statuses=("CREATE_IN_PROGRESS",), updated="t1"):
        self.statuses = list(statuses)
        self.updated = updated

    def describe_stacks(self, StackName):
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return {"Stacks": [{"StackStatus": status, "LastUpdatedTime": self.updated}]}


class FakeLambda:
    def __init__(self):
        self.invocations = []

    def invoke(self, **kw):
        self.invocations.append(kw)
        return {}


class Context:
    invoked_function_arn = f"arn:aws:lambda:{REGION}:{ACCOUNT}:function:boot"
    log_stream_name = "stream"

    def __init__(self, seconds=900.0):
        self.seconds = seconds

    def get_remaining_time_in_millis(self):
        return int(self.seconds * 1000)


@pytest.fixture
def aws(monkeypatch):
    clients = {
        "ecr": FakeEcr(),
        "s3": FakeS3(),
        "cloudformation": FakeCfn(),
        "lambda": FakeLambda(),
    }
    monkeypatch.setattr(bootstrap, "client", lambda service, region: clients[service])
    monkeypatch.setattr(bootstrap, "IAM_RETRY_INTERVAL", 0)
    sent = []
    monkeypatch.setattr(bootstrap, "send", lambda event, result, context=None: sent.append(result))
    clients["sent"] = sent
    return clients


def _props(s3, images, prefix="lma/0.5.0/images"):
    key, hexdigest, _ = publish_to_s3(s3, BUCKET, prefix, images)
    return {
        "ServiceToken": "arn",
        "Mode": "copy",
        "RepositoryUri": REPO_URI,
        "SourceBucket": BUCKET,
        "ManifestKey": key,
        "ManifestSha256": hexdigest,
    }


def _event(request, props, old=None, physical=None):
    event = {
        "RequestType": request,
        "StackId": STACK_ID,
        "RequestId": "r1",
        "LogicalResourceId": "ImageBootstrap",
        "ResponseURL": "https://example.com/response",
        "ResourceProperties": props,
    }
    if old is not None:
        event["OldResourceProperties"] = old
    if physical:
        event["PhysicalResourceId"] = physical
    return event


def test_create_copies_the_images_and_answers_with_the_repository(aws):
    images = {"websocket-transcriber": image_blobs("transcriber")}
    props = _props(aws["s3"], images)

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Status"] == "SUCCESS", out
    assert out["Data"] == {"RepositoryUri": REPO_URI, "ImageCount": "1"}
    assert out["PhysicalResourceId"] == bootstrap.generation_id({sha(images["websocket-transcriber"][0])})
    assert set(aws["ecr"].images) == {sha(images["websocket-transcriber"][0])}
    assert aws["sent"][0].status == "SUCCESS"


def test_update_deletes_only_images_of_neither_generation(aws):
    aws["cloudformation"].statuses = ["UPDATE_IN_PROGRESS"]
    old_images = {"vp": image_blobs("old")}
    new_images = {"vp": image_blobs("new")}
    stale, stale_blobs = image_blobs("stale")
    aws["ecr"].seed_image(stale, stale_blobs, [oci_ecr.content_tag(sha(stale))])
    old_props = _props(aws["s3"], old_images, "lma/0.4.9/images")
    bootstrap.handler(_event("Create", old_props), Context())
    new_props = _props(aws["s3"], new_images, "lma/0.5.0/images")

    out = bootstrap.handler(_event("Update", new_props, old=old_props, physical="p"), Context())

    assert out["Status"] == "SUCCESS", out
    assert set(aws["ecr"].images) == {sha(old_images["vp"][0]), sha(new_images["vp"][0])}
    assert "1 images of older generations deleted" in out["Reason"]


def test_update_deletes_nothing_when_the_previous_list_is_unreadable(aws):
    aws["cloudformation"].statuses = ["UPDATE_IN_PROGRESS"]
    stale, stale_blobs = image_blobs("stale")
    aws["ecr"].seed_image(stale, stale_blobs, [oci_ecr.content_tag(sha(stale))])
    new_props = _props(aws["s3"], {"vp": image_blobs("new")})
    old_props = dict(new_props, ManifestKey="lma/0.4.0/images/manifests/sha256-" + "0" * 64 + ".json",
                     ManifestSha256="0" * 64)

    out = bootstrap.handler(_event("Update", new_props, old=old_props, physical="p"), Context())

    assert out["Status"] == "SUCCESS"
    assert sha(stale) in aws["ecr"].images
    assert "nothing deleted" in out["Reason"]


def test_update_deletes_nothing_when_the_stack_moved_on(aws):
    aws["cloudformation"].statuses = ["UPDATE_IN_PROGRESS", "UPDATE_IN_PROGRESS"]
    stale, stale_blobs = image_blobs("stale")
    aws["ecr"].seed_image(stale, stale_blobs, [oci_ecr.content_tag(sha(stale))])
    props = _props(aws["s3"], {"vp": image_blobs("new")})
    old = _props(aws["s3"], {"vp": image_blobs("old")}, "lma/0.4.9/images")
    original = aws["cloudformation"].describe_stacks
    calls = {"n": 0}

    def moving(StackName):
        calls["n"] += 1
        response = original(StackName)
        if calls["n"] > 1:
            response["Stacks"][0]["LastUpdatedTime"] = "t2"
        return response

    aws["cloudformation"].describe_stacks = moving

    out = bootstrap.handler(_event("Update", props, old=old, physical="p"), Context())

    assert out["Status"] == "SUCCESS"
    assert sha(stale) in aws["ecr"].images
    assert "nothing deleted" in out["Reason"]


@pytest.mark.parametrize(
    "status",
    ["DELETE_IN_PROGRESS", "UPDATE_COMPLETE_CLEANUP_IN_PROGRESS", "UPDATE_ROLLBACK_COMPLETE_CLEANUP_IN_PROGRESS",
     "ROLLBACK_IN_PROGRESS"],
)
def test_delete_is_a_no_op_in_every_status(aws, status):
    aws["cloudformation"].statuses = [status]
    image, blobs = image_blobs("kept")
    aws["ecr"].seed_image(image, blobs, ["x"])

    out = bootstrap.handler(_event("Delete", {"Mode": "copy"}, physical="images-1"), Context())

    assert out["Status"] == "SUCCESS"
    assert out["PhysicalResourceId"] == "images-1"
    assert aws["ecr"].calls == []


def test_a_copy_error_during_an_update_rollback_is_answered_with_success(aws):
    aws["cloudformation"].statuses = ["UPDATE_ROLLBACK_IN_PROGRESS"]
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    props["ManifestSha256"] = "f" * 64  # the list will not match

    out = bootstrap.handler(_event("Update", props, old=props, physical="p"), Context())

    assert out["Status"] == "SUCCESS"
    assert "ignored so that the rollback completes" in out["Reason"]


def test_the_same_error_outside_a_rollback_fails_the_resource(aws):
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    props["ManifestSha256"] = "f" * 64

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Status"] == "FAILED"


def test_a_copy_that_reaches_the_deadline_continues_in_a_new_invocation(aws, monkeypatch):
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    # The first blob starts, then the deadline is too close for the rest.
    remaining = iter([10_000.0] + [1.0] * 100)
    monkeypatch.setattr(bootstrap, "deadline_of", lambda context, event: lambda: next(remaining))
    monkeypatch.setattr(bootstrap, "COPY_WORKERS", 1)

    out = bootstrap.handler(_event("Create", props), Context())

    assert out == {"Status": "CONTINUED"}
    assert aws["sent"] == []
    [invocation] = aws["lambda"].invocations
    assert invocation["InvocationType"] == "Event"
    payload = json.loads(invocation["Payload"])
    assert payload[bootstrap.CONTINUATION_KEY]["invocation"] == 2
    assert "_lmaInvocationStart" not in payload

    # The continuation finishes the copy and answers.
    monkeypatch.setattr(bootstrap, "deadline_of", lambda context, event: lambda: 10_000.0)
    out = bootstrap.handler(payload, Context())
    assert out["Status"] == "SUCCESS"
    assert len(aws["sent"]) == 1


def test_a_continuation_beyond_the_invocation_limit_fails(aws):
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    event = _event("Create", props)
    event[bootstrap.CONTINUATION_KEY] = {
        "invocation": bootstrap.MAX_INVOCATIONS + 1,
        "startedAt": bootstrap.now(),
    }

    out = bootstrap.handler(event, Context())

    assert out["Status"] == "FAILED"
    assert "invocations" in out["Reason"]


def test_a_continuation_whose_stack_moved_on_stops(aws):
    aws["cloudformation"].statuses = ["UPDATE_ROLLBACK_IN_PROGRESS"]
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    event = _event("Create", props)
    event[bootstrap.CONTINUATION_KEY] = {
        "invocation": 2,
        "startedAt": bootstrap.now(),
        "stackStatus": "CREATE_IN_PROGRESS",
    }

    out = bootstrap.handler(event, Context())

    # During a rollback the error is answered with success, and nothing is copied.
    assert out["Status"] == "SUCCESS"
    assert "moved" in out["Reason"]
    assert aws["ecr"].images == {}


def test_access_denied_on_create_is_retried_while_iam_propagates(aws, monkeypatch):
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    aws["ecr"].deny = {"check"}
    attempts = {"n": 0}
    original = aws["ecr"].batch_check_layer_availability

    def flaky(**kw):
        attempts["n"] += 1
        if attempts["n"] == 2:
            aws["ecr"].deny = set()
        return original(**kw)

    aws["ecr"].batch_check_layer_availability = flaky

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Status"] == "SUCCESS", out
    assert attempts["n"] >= 2


def test_access_denied_on_an_unchanged_update_is_not_retried(aws):
    aws["cloudformation"].statuses = ["UPDATE_IN_PROGRESS"]
    props = _props(aws["s3"], {"vp": image_blobs("vp")})
    aws["ecr"].deny = {"check"}

    out = bootstrap.handler(_event("Update", props, old=props, physical="p"), Context())

    assert out["Status"] == "FAILED"
    assert "AccessDenied" in out["Reason"]


def test_an_empty_manifest_key_copies_nothing(aws):
    props = {"Mode": "copy", "RepositoryUri": REPO_URI, "ManifestKey": ""}

    out = bootstrap.handler(_event("Create", props), Context())

    assert out["Status"] == "SUCCESS"
    assert out["Data"]["ImageCount"] == "0"


def test_an_unknown_mode_fails(aws):
    out = bootstrap.handler(_event("Create", {"Mode": "verify", "RepositoryUri": REPO_URI}), Context())
    assert out["Status"] == "FAILED"


def test_send_truncates_the_reason_and_puts_to_the_https_url(monkeypatch):
    sent = []

    class Response:
        status = 200

        def __enter__(self):
            return self

        def __exit__(self, *_):
            return False

    monkeypatch.setattr(bootstrap.urllib.request, "urlopen", lambda request, timeout: sent.append(request) or Response())
    result = bootstrap.Result("FAILED", "p", "x" * 5000)

    bootstrap.send(_event("Create", {}), result, Context())

    [request] = sent
    body = json.loads(request.data)
    assert request.get_method() == "PUT"
    assert len(body["Reason"]) <= bootstrap.MAX_REASON
    assert body["Status"] == "FAILED" and body["LogicalResourceId"] == "ImageBootstrap"


def test_send_refuses_a_url_that_is_not_https(monkeypatch):
    monkeypatch.setattr(bootstrap.urllib.request, "urlopen", lambda *a, **k: pytest.fail("called"))
    event = dict(_event("Create", {}), ResponseURL="http://example.com/")
    bootstrap.send(event, bootstrap.Result("SUCCESS", "p", "ok"))


def test_stack_status_unreadable_on_delete_is_still_a_no_op(monkeypatch):
    class Broken:
        def describe_stacks(self, StackName):
            raise ClientError({"Error": {"Code": "AccessDenied", "Message": "no"}}, "DescribeStacks")

    monkeypatch.setattr(bootstrap, "client", lambda service, region: Broken())
    monkeypatch.setattr(bootstrap, "send", lambda *a, **k: None)

    out = bootstrap.handler(_event("Delete", {}, physical="p"), Context())

    assert out["Status"] == "SUCCESS"
