# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The backend API functions: who may invoke each one, and which fields each serves.

The WebSocket transcriber and the Virtual Participant run inside the VPC and
reach the LMA API by invoking a function of their own
(``<Caller>BackendApiFunction`` in ``lma-ai-api.yaml``, ``lma_api/backend.py``)
instead of the REST API. Each function serves one caller, named by its
configuration, and the fields that caller may call are listed there too.

``fixtures/backend_api_functions.json`` pins each function's fields (the
transcriber's START read and consent fields; every IAM field less the
administrator mutations for the Virtual Participant), so widening one is a
reviewed change to the fixture. This test also holds each
caller's role to invoking its own function only, and no other role in the
templates to invoking them at all. No AWS: the templates are read as data.

Regenerate the fixture after an intended change with
``python3 lma-ai-stack/test/test_backend_api_functions.py --write``.
"""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest
import test_api_iam_grants as grants

REPO = grants.REPO
FIXTURE = Path(__file__).resolve().parent / "fixtures" / "backend_api_functions.json"

#: function -> (caller template, the resource granting the invoke, the
#: container's environment owner, the main stack's nested stack).
CALLERS = {
    "TranscriberBackendApiFunction": (
        "transcriber",
        "TranscriberWebsocketTaskDefTaskRoleDefaultPolicy",
        "TranscriberWebsocketTaskDef",
        "WEBSOCKETTRANSCRIBERSTACK",
    ),
    "VirtualParticipantBackendApiFunction": (
        "vp",
        "TaskRole",
        "TaskDefinition",
        "VIRTUALPARTICIPANTSTACK",
    ),
}

#: The dispatcher's settings a backend function does not take: the browser's
#: origins and the ID-token fields serve signed-in users only.
USER_ONLY_SETTINGS = {"LMA_API_ALLOWED_ORIGINS", "LMA_API_ID_TOKEN_FIELDS"}
BACKEND_SETTINGS = {
    "LMA_BACKEND_CALLER",
    "LMA_BACKEND_IDENTITY_ARN",
    "LMA_BACKEND_FIELDS",
    "LMA_BACKEND_DENIED_FIELDS",
}


@pytest.fixture(scope="module")
def templates() -> dict:
    loaded = {name: grants._load(path) for name, path in grants.TEMPLATES.items()}
    loaded["main"] = grants._load(REPO / "lma-main.yaml")
    return loaded


def _api(templates: dict) -> dict:
    return templates["lma-ai-api.yaml"]["Resources"]


def _env(resource: dict) -> dict:
    return resource["Properties"]["Environment"]["Variables"]


def _names(value: str) -> set:
    return {name.strip() for name in value.split(",") if name.strip()}


def _served_fields(env: dict) -> set:
    fields = env["LMA_BACKEND_FIELDS"].strip()
    allowed = set(grants.IAM_FIELDS) if fields == "*" else _names(fields)
    return (allowed - _names(env["LMA_BACKEND_DENIED_FIELDS"])) & grants.IAM_FIELDS


def _backend_functions(templates: dict) -> set:
    return {
        name
        for name, resource in _api(templates).items()
        if resource["Type"] == "AWS::Serverless::Function"
        and resource["Properties"].get("Handler") == "index.backend_handler"
    }


def _container_env(template: dict, task_definition: str) -> dict:
    (container,) = template["Resources"][task_definition]["Properties"]["ContainerDefinitions"]
    return {item["Name"]: item["Value"] for item in container["Environment"]}


def test_every_backend_function_is_pinned(templates) -> None:
    assert _backend_functions(templates) == set(CALLERS)
    assert set(json.loads(FIXTURE.read_text(encoding="utf-8"))) == set(CALLERS)


@pytest.mark.parametrize("function", sorted(CALLERS))
def test_each_function_serves_exactly_its_pinned_fields(templates, function) -> None:
    pinned = json.loads(FIXTURE.read_text(encoding="utf-8"))[function]
    env = _env(_api(templates)[function])
    assert sorted(_served_fields(env)) == pinned["fields"]
    # A listed field the API does not admit IAM callers to would be refused by
    # the group floor anyway; listing one is a mistake.
    if env["LMA_BACKEND_FIELDS"].strip() != "*":
        assert _names(env["LMA_BACKEND_FIELDS"]) <= grants.IAM_FIELDS


@pytest.mark.parametrize("function", sorted(CALLERS))
def test_each_function_names_its_caller_as_an_assumed_role_session(templates, function) -> None:
    env = _env(_api(templates)[function])
    pinned = json.loads(FIXTURE.read_text(encoding="utf-8"))[function]
    assert env["LMA_BACKEND_CALLER"] == pinned["caller"]
    assert env["LMA_BACKEND_IDENTITY_ARN"] == {
        "Fn::Sub": "arn:${AWS::Partition}:sts::${AWS::AccountId}:assumed-role/"
        f"${{ApiDispatcherRole}}/{pinned['caller']}"
    }


@pytest.mark.parametrize("function", sorted(CALLERS))
def test_each_function_runs_the_dispatcher_with_its_settings(templates, function) -> None:
    api = _api(templates)
    dispatcher, backend = api["ApiDispatcherFunction"]["Properties"], api[function]["Properties"]
    for key in ("CodeUri", "Runtime", "Role", "Timeout", "MemorySize", "Architectures"):
        assert backend[key] == dispatcher[key], key
    shared = {
        k: v for k, v in _env(api["ApiDispatcherFunction"]).items() if k not in USER_ONLY_SETTINGS
    }
    assert {k: v for k, v in _env(api[function]).items() if k not in BACKEND_SETTINGS} == shared
    log_group = backend["LoggingConfig"]["LogGroup"]["Ref"]
    statements = json.dumps(api["ApiDispatcherRole"]["Properties"]["Policies"])
    assert json.dumps({"Fn::GetAtt": f"{log_group}.Arn"}) in statements


def test_the_rest_apis_function_serves_no_backend_caller(templates) -> None:
    dispatcher = _api(templates)["ApiDispatcherFunction"]["Properties"]
    assert dispatcher["Handler"] == "index.handler"
    assert not BACKEND_SETTINGS & set(_env(_api(templates)["ApiDispatcherFunction"]))


@pytest.mark.parametrize("function", sorted(CALLERS))
def test_each_caller_may_invoke_its_own_function_and_no_other(templates, function) -> None:
    template, grant, task_definition, stack = CALLERS[function]
    statements = list(
        grants._statements(templates[template]["Resources"][grant], "lambda:InvokeFunction")
    )
    api_statements = [s for s in statements if "LMAApiFunctionArn" in json.dumps(s)]
    assert [s["Resource"] for s in api_statements] == [{"Ref": "LMAApiFunctionArn"}]
    assert api_statements[0]["Effect"] == "Allow"
    passed = templates["main"]["Resources"][stack]["Properties"]["Parameters"]
    assert passed["LMAApiFunctionArn"] == {"Fn::GetAtt": f"AISTACK.Outputs.{function}Arn"}
    ai_outputs = templates["lma-ai-stack.yaml"]["Outputs"]
    assert ai_outputs[f"{function}Arn"]["Value"] == {
        "Fn::GetAtt": f"ApiStack.Outputs.{function}Arn"
    }
    assert _api_outputs(templates)[f"{function}Arn"]["Value"] == {"Fn::GetAtt": f"{function}.Arn"}
    env = _container_env(templates[template], task_definition)
    assert env["LMA_API_FUNCTION"] == {"Ref": "LMAApiFunctionArn"}
    assert json.dumps(env["LMA_API_TRANSPORT"]).count('"lambda"') == 1


def _api_outputs(templates: dict) -> dict:
    return templates["lma-ai-api.yaml"]["Outputs"]


def test_no_other_stack_is_given_a_backend_function(templates) -> None:
    """Only the caller's own stack is passed its function's ARN."""
    for name, resource in templates["main"]["Resources"].items():
        given = json.dumps(resource.get("Properties", {}).get("Parameters", {}), default=str)
        for function, (_, _, _, stack) in CALLERS.items():
            if name != stack:
                assert f"{function}Arn" not in given, (name, function)
    for name, template in templates.items():
        if name in ("lma-ai-api.yaml", "lma-ai-stack.yaml", "main"):
            continue
        text = json.dumps(template["Resources"], default=str)
        assert "BackendApiFunction" not in text, name


if __name__ == "__main__" and sys.argv[1:] == ["--write"]:
    loaded = {name: grants._load(path) for name, path in grants.TEMPLATES.items()}
    api = loaded["lma-ai-api.yaml"]["Resources"]
    out = {}
    for function in sorted(CALLERS):
        env = _env(api[function])
        out[function] = {
            "caller": env["LMA_BACKEND_CALLER"],
            "fields": sorted(_served_fields(env)),
        }
    FIXTURE.write_text(json.dumps(out, indent=2) + "\n", encoding="utf-8")
    print(f"Wrote {FIXTURE}")
