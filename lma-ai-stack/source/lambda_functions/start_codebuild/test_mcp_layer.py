# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.

"""Whether a stack create or update builds the MCP servers layer (mcp_layer.py)."""

from __future__ import annotations

import importlib
import sys
import types

import mcp_layer
import pytest

LAYER = "LMA-AISTACK-ABC-mcp-servers"
FUNCTION = "STRANDS-LMA-MeetingAssist"
PROPS = {
    "ServersTable": "servers",
    "AccountId": "123456789012",
    "LayerName": LAYER,
    "FunctionName": FUNCTION,
}
PINNED = "arn:aws:lambda:us-east-1:123456789012:layer:LMA-strands-layer:1"


def item(package=None, package_type=None) -> dict:
    record = {"AccountId": {"S": "123456789012"}, "ServerId": {"S": "s"}}
    if package is not None:
        record["NpmPackage"] = {"S": package}
    if package_type is not None:
        record["PackageType"] = {"S": package_type}
    return record


def layer_arn(version: int, name: str = LAYER) -> str:
    return f"arn:aws:lambda:us-east-1:123456789012:layer:{name}:{version}"


class NotFound(Exception):
    """Stands in for Lambda's ResourceNotFoundException."""


class Conflict(Exception):
    """Stands in for Lambda's ResourceConflictException."""


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    slept = []
    monkeypatch.setattr(mcp_layer.time, "sleep", slept.append)
    return slept


class FakeDynamoDB:
    def __init__(self, pages):
        self.pages = list(pages)
        self.calls = []

    def query(self, **params):
        self.calls.append(params)
        return self.pages.pop(0)


class FakeLambda:
    def __init__(self, layers=None, function_exists=True, statuses=(), conflicts=0):
        self.layers = list(layers or [])
        self.function_exists = function_exists
        self.statuses = list(statuses)
        self.conflicts = conflicts
        self.updates = []
        self.exceptions = types.SimpleNamespace(
            ResourceNotFoundException=NotFound, ResourceConflictException=Conflict
        )

    def get_function_configuration(self, FunctionName):  # noqa: N803 - boto3's names
        assert FunctionName == FUNCTION
        if not self.function_exists:
            raise NotFound()
        status = self.statuses.pop(0) if self.statuses else "Successful"
        return {"Layers": [{"Arn": arn} for arn in self.layers], "LastUpdateStatus": status}

    def update_function_configuration(self, FunctionName, Layers):  # noqa: N803
        if self.conflicts:
            self.conflicts -= 1
            raise Conflict()
        self.updates.append(Layers)
        self.layers = list(Layers)


def test_package_lines_follow_the_build_filters_and_order():
    items = [
        item("untyped-first"),
        item("pypi-pkg", "pypi"),
        item(package_type="pypi"),  # no NpmPackage: jq -r prints null
        item("http-server", "streamable-http"),
        item("@scope/npm-pkg", "npm"),
    ]
    assert mcp_layer.package_lines(items) == ["pypi-pkg", "null", "@scope/npm-pkg", "untyped-first"]


def test_query_reads_every_page():
    dynamodb = FakeDynamoDB(
        [{"Items": [item("a", "pypi")], "LastEvaluatedKey": {"k": 1}}, {"Items": [item("b")]}]
    )
    assert len(mcp_layer.query_servers(dynamodb, "servers", "123456789012")) == 2
    assert dynamodb.calls[1]["ExclusiveStartKey"] == {"k": 1}
    assert dynamodb.calls[0]["ExpressionAttributeValues"] == {":accountId": {"S": "123456789012"}}


def test_no_servers_builds_nothing():
    fake = FakeLambda(layers=[PINNED])
    decision = mcp_layer.decide(PROPS, FakeDynamoDB([{"Items": []}]), fake)
    assert decision.action == "skip"
    assert fake.updates == []


def test_only_http_servers_build_nothing():
    dynamodb = FakeDynamoDB([{"Items": [item("https-thing", "streamable-http")]}])
    assert mcp_layer.decide(PROPS, dynamodb, FakeLambda()).action == "skip"


def test_a_create_skips_before_the_function_exists():
    decision = mcp_layer.decide(
        PROPS, FakeDynamoDB([{"Items": []}]), FakeLambda(function_exists=False)
    )
    assert decision.action == "skip"
    assert "absent" in decision.reason


def test_no_servers_detach_a_layer_an_earlier_build_attached():
    """Its unpinned copies would otherwise shadow the function's pinned layers."""
    fake = FakeLambda(layers=[PINNED, layer_arn(3)])
    decision = mcp_layer.decide(PROPS, FakeDynamoDB([{"Items": []}]), fake)
    assert decision.action == "skip"
    assert "detached" in decision.reason
    assert fake.updates == [[PINNED]]


def test_a_layer_of_another_name_is_kept():
    similar = layer_arn(9, name=LAYER + "-extra")
    fake = FakeLambda(layers=[similar])
    assert mcp_layer.ensure_detached(fake, FUNCTION, LAYER) == "none"
    assert fake.updates == []


def test_a_detach_waits_for_an_update_in_progress(no_sleep):
    fake = FakeLambda(layers=[PINNED, layer_arn(3)], statuses=["InProgress", "InProgress"])
    assert mcp_layer.ensure_detached(fake, FUNCTION, LAYER) == "detached"
    assert fake.updates == [[PINNED]]
    assert len(no_sleep) == 2


def test_a_detach_retries_a_conflict(no_sleep):
    fake = FakeLambda(layers=[PINNED, layer_arn(3)], conflicts=2)
    assert mcp_layer.ensure_detached(fake, FUNCTION, LAYER) == "detached"
    assert fake.updates == [[PINNED]]
    assert len(no_sleep) == 2


def test_a_detach_gives_up_after_its_attempts():
    fake = FakeLambda(layers=[PINNED, layer_arn(3)], conflicts=mcp_layer.DETACH_ATTEMPTS)
    with pytest.raises(Conflict):
        mcp_layer.ensure_detached(fake, FUNCTION, LAYER)


def test_a_detach_stops_retrying_at_its_deadline(no_sleep):
    fake = FakeLambda(layers=[PINNED, layer_arn(3)], conflicts=1)
    with pytest.raises(Conflict):
        mcp_layer.ensure_detached(fake, FUNCTION, LAYER, deadline=mcp_layer.time.monotonic())
    assert no_sleep == []


def test_the_handler_keeps_time_for_its_response(starter, monkeypatch):
    seen = []
    monkeypatch.setattr(starter, "needs_build", lambda event, deadline: seen.append(deadline))
    context = types.SimpleNamespace(get_remaining_time_in_millis=lambda: 60_000)
    starter.handler(event(McpLayer=PROPS), context)
    left = seen[0] - starter.time.monotonic()
    assert 60 - starter.RESPONSE_RESERVE_SECONDS - 2 < left <= 60 - starter.RESPONSE_RESERVE_SECONDS


def test_a_failed_detach_still_skips_the_build():
    logged = []
    fake = FakeLambda(layers=[PINNED, layer_arn(3)], conflicts=mcp_layer.DETACH_ATTEMPTS)
    decision = mcp_layer.decide(PROPS, FakeDynamoDB([{"Items": []}]), fake, logged.append)
    assert decision.action == "skip"
    assert "detach failed" in decision.reason and logged


@pytest.mark.parametrize(
    "servers",
    [[item("pkg", "pypi")], [item("pkg")], [item("@s/pkg", "npm"), item("h", "streamable-http")]],
)
def test_a_server_with_a_package_builds(servers):
    fake = FakeLambda(layers=[PINNED, layer_arn(3)])
    decision = mcp_layer.decide(PROPS, FakeDynamoDB([{"Items": servers}]), fake)
    assert decision.action == "build"
    assert fake.updates == []


def test_servers_that_cannot_be_read_build():
    class Broken:
        def query(self, **_params):
            raise RuntimeError("throttled")

    logged = []
    decision = mcp_layer.decide(PROPS, Broken(), FakeLambda(), logged.append)
    assert decision.action == "build"
    assert logged and "building" in logged[0]


# --------------------------------------------------------------------------- #
# The handler's routing (crhelper replaced by a recorder)
# --------------------------------------------------------------------------- #


class RecordingHelper:
    def __init__(self, **_kwargs):
        self.calls = []
        self.Data = {}
        self.funcs = {}

    def _register(self, name):
        def decorator(func):
            self.funcs[name] = func
            return func

        return decorator

    def __getattr__(self, name):
        if name in ("create", "update", "delete", "poll_create", "poll_update"):
            return self._register(name)
        raise AttributeError(name)

    def init_failure(self, error):
        raise error

    def __call__(self, event, context):
        self.calls.append(event)
        func = self.funcs.get(event["RequestType"].lower())
        if func:
            func(event, context)


@pytest.fixture()
def starter(monkeypatch):
    monkeypatch.setitem(sys.modules, "crhelper", types.SimpleNamespace(CfnResource=RecordingHelper))
    monkeypatch.setenv("AWS_DEFAULT_REGION", "us-east-1")
    sys.modules.pop("lambda_start_codebuild", None)
    module = importlib.import_module("lambda_start_codebuild")
    yield module
    sys.modules.pop("lambda_start_codebuild", None)


def event(request_type="Update", **properties) -> dict:
    return {
        "RequestType": request_type,
        "ResourceType": "Custom::CodeBuildRun",
        "ResourceProperties": {"BuildProjectName": "p", **properties},
    }


def test_a_run_without_mcp_layer_properties_always_builds(starter):
    assert starter.needs_build(event()) is True


def test_a_poll_is_never_decided_again(starter):
    polled = event(McpLayer=PROPS)
    polled["CrHelperPoll"] = True
    assert starter.needs_build(polled) is True


def test_delete_goes_to_the_polling_helper(starter):
    assert starter.needs_build(event("Delete", McpLayer=PROPS)) is True


def test_a_skipped_build_responds_without_polling(starter, monkeypatch):
    monkeypatch.setattr(starter, "DYNAMODB", FakeDynamoDB([{"Items": []}]))
    monkeypatch.setattr(starter, "LAMBDA", FakeLambda())
    starter.handler(event(McpLayer=PROPS), None)
    assert starter.HELPER.calls == []
    assert len(starter.NO_BUILD_HELPER.calls) == 1
    assert starter.NO_BUILD_HELPER.Data["Action"] == "skip"


def test_a_needed_build_goes_to_the_polling_helper(starter, monkeypatch):
    monkeypatch.setattr(starter, "DYNAMODB", FakeDynamoDB([{"Items": [item("pkg", "pypi")]}]))
    monkeypatch.setattr(starter, "LAMBDA", FakeLambda())
    monkeypatch.setattr(
        starter,
        "CLIENT",
        types.SimpleNamespace(start_build=lambda projectName: {"build": {"id": "b:1"}}),
    )
    starter.handler(event(McpLayer=PROPS), None)
    assert len(starter.HELPER.calls) == 1
    assert starter.NO_BUILD_HELPER.calls == []


def test_a_function_left_with_only_the_mcp_layer_keeps_it():
    """An earlier build could leave the MCP layer as the function's only layer; it
    then supplies Strands and boto3, so it is not removed to leave no layers."""
    fake = FakeLambda(layers=[layer_arn(3)])
    assert mcp_layer.ensure_detached(fake, FUNCTION, LAYER) == "kept"
    assert fake.updates == []


class FakeSSM:
    def __init__(self, fail=False):
        self.fail = fail
        self.puts = []

    def put_parameter(self, **params):
        if self.fail:
            raise RuntimeError("denied")
        self.puts.append(params)


def test_a_skip_records_that_no_mcp_layer_is_kept():
    ssm = FakeSSM()
    props = {**PROPS, "ParameterName": "LMA-MCPServersLayerArn"}
    fake = FakeLambda(layers=[PINNED, layer_arn(3)])
    decision = mcp_layer.decide(props, FakeDynamoDB([{"Items": []}]), fake, ssm_client=ssm)
    assert decision.action == "skip"
    assert ssm.puts == [
        {"Name": "LMA-MCPServersLayerArn", "Type": "String", "Value": "none", "Overwrite": True}
    ]
    assert "recorded none" in decision.reason


def test_a_build_records_nothing_itself():
    """The build records the layer it attaches; the decision writes only on a skip."""
    ssm = FakeSSM()
    props = {**PROPS, "ParameterName": "LMA-MCPServersLayerArn"}
    dynamodb = FakeDynamoDB([{"Items": [item("some-server", "pypi")]}])
    assert mcp_layer.decide(props, dynamodb, FakeLambda(), ssm_client=ssm).action == "build"
    assert ssm.puts == []


def test_a_failed_record_still_skips():
    logged = []
    props = {**PROPS, "ParameterName": "LMA-MCPServersLayerArn"}
    decision = mcp_layer.decide(
        props, FakeDynamoDB([{"Items": []}]), FakeLambda(), logged.append, ssm_client=FakeSSM(True)
    )
    assert decision.action == "skip"
    assert "record failed" in decision.reason
    assert any("could not record" in line for line in logged)
