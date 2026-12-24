# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""How the AI stack's Python functions are packaged (no AWS).

`lma publish` builds every Python function of the AI stack and its nested stacks
(lib/lma_sdk/lma_sdk/_core/lambda_build.py). Most are container images that run from
the stack's own image repository (lma-ai-lambda-images.yaml) by digest. A few stay
zip packages, each for a reason an upgrade depends on:

* A function behind a custom resource. CloudFormation cannot change a custom
  resource's ServiceToken, and a function whose package type changes is replaced
  with a new ARN; keeping it a zip keeps the ARN, so no custom resource needs a new
  logical id and no earlier release's handler is sent a Delete.
* TranscriptDeletionFunction. Each meeting's retention deletion is an EventBridge
  Scheduler schedule, made when the meeting ends and due days or years later, that
  names the function's ARN; a replaced function would leave every schedule made
  before the update pointing at a function that no longer exists.

The layers' contents are built into each function that names them in its metadata,
so no template declares a layer. See docs/deployment-artifacts.md.
"""

from __future__ import annotations

import re

import pytest
from ai_stack_templates import DEPLOYMENT, all_template_paths, flattened, load

#: Zip functions that are not behind a custom resource, and why.
ZIP_FOR_OTHER_REASONS = {
    "TranscriptDeletionFunction": "retention schedules name its ARN",
    # On the request path of every LMA API call and WebSocket frame: small zips
    # of the configuration layer's lma_api, lma_realtime and lma_access (and,
    # for the authorizer, PyJWT), compiled to bytecode by the publish.
    "ApiAuthorizerFunction": "every REST request and WebSocket connection runs it",
    "ApiDispatcherFunction": "every REST request runs it",
    "TranscriberBackendApiFunction": "every API request of the transcriber, at START among them, runs it",
    "VirtualParticipantBackendApiFunction": "every API request of the Virtual Participant runs it",
    "RealtimeHandlerFunction": "every WebSocket frame runs it",
}
LAYER_DIRECTORIES = {p.name for p in (DEPLOYMENT.parent / "source" / "lambda_layers").iterdir()}
#: The longest root stack name the stack name check allows.
LONGEST_STACK_NAME = 25
REPOSITORY_URIS = {
    "lma-ai-stack.yaml": "${LambdaImagesStack.Outputs.RepositoryUri}",
    "lma-ai-lambda-resolvers.yaml": "${LambdaImageRepositoryUri}",
    "lma-ai-meeting-events.yaml": "${LambdaImageRepositoryUri}",
    "lma-ai-aws-context.yaml": "${LambdaImageRepositoryUri}",
}


def _functions() -> list:
    found = []
    for path in all_template_paths():
        for name, resource in (load(path).get("Resources") or {}).items():
            if resource.get("Type") in ("AWS::Serverless::Function", "AWS::Lambda::Function"):
                found.append(pytest.param(path.name, name, resource, id=f"{path.name}:{name}"))
    return found


FUNCTIONS = _functions()
FLAT = flattened()["Resources"]


def _service_token_functions() -> set:
    names = set()
    for resource in FLAT.values():
        rtype = resource.get("Type", "")
        if not (rtype.startswith("Custom::") or rtype == "AWS::CloudFormation::CustomResource"):
            continue
        token = (resource.get("Properties") or {}).get("ServiceToken")
        if isinstance(token, dict) and "Fn::GetAtt" in token:
            names.add(str(token["Fn::GetAtt"]).split(".")[0])
    return names


def _is_inline(properties: dict) -> bool:
    return "ZipFile" in (properties.get("Code") or {}) or "InlineCode" in properties


def test_the_functions_are_found() -> None:
    images = [
        p for p in FUNCTIONS if (p.values[2].get("Properties") or {}).get("PackageType") == "Image"
    ]
    assert len(images) >= 50


@pytest.mark.parametrize("template, name, resource", FUNCTIONS)
def test_each_function_is_an_image_or_a_zip_for_a_reason(template, name, resource) -> None:
    properties = resource.get("Properties") or {}
    if _is_inline(properties):
        return
    if properties.get("PackageType") == "Image":
        assert not {"Runtime", "Handler", "CodeUri", "Layers"} & set(properties), name
        (command,) = properties["ImageConfig"]["Command"]
        assert re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*", command), command
        image = resource["Metadata"]["LmaImage"]
        source = (DEPLOYMENT / image["Source"]).resolve()
        assert (source / f"{command.split('.')[0]}.py").is_file(), (name, command)
        architecture = (properties.get("Architectures") or ["x86_64"])[0]
        uri = properties["ImageUri"]["Fn::Sub"]
        assert uri == f"{REPOSITORY_URIS[template]}@<IMAGE_DIGEST:{source.name}.{architecture}>"
        assert set(image.get("Layers") or []) <= LAYER_DIRECTORIES
        return
    reasons = _service_token_functions() | set(ZIP_FOR_OTHER_REASONS)
    assert name in reasons, (
        f"{name} is a zip package. Make it a container image (PackageType: Image and "
        f"Metadata.LmaImage), or, if it must keep its ARN across an update, say why in "
        f"ZIP_FOR_OTHER_REASONS"
    )
    assert "Layers" not in properties
    layers = ((resource.get("Metadata") or {}).get("LmaZip") or {}).get("Layers") or []
    assert set(layers) <= LAYER_DIRECTORIES


def test_every_custom_resource_function_keeps_its_package_type() -> None:
    """An update that replaced one would change a ServiceToken, which CloudFormation
    refuses for an existing custom resource."""
    images = {
        name
        for name, resource in FLAT.items()
        if (resource.get("Properties") or {}).get("PackageType") == "Image"
    }
    assert not _service_token_functions() & images


def test_no_template_declares_a_layer() -> None:
    for path in all_template_paths():
        for name, resource in (load(path).get("Resources") or {}).items():
            assert "LayerVersion" not in str(resource.get("Type")), f"{path.name}:{name}"


@pytest.mark.parametrize("template, name, resource", FUNCTIONS)
def test_a_named_image_function_has_a_name_no_zip_release_used(template, name, resource) -> None:
    """Replacing a function that has a fixed name needs a new name, or CloudFormation
    refuses the update. The image functions' names end in -img and are made from
    the root stack's name, so they fit Lambda's 64 characters for any stack name the
    stack name check allows."""
    properties = resource.get("Properties") or {}
    if properties.get("PackageType") != "Image" or "FunctionName" not in properties:
        return
    value = properties["FunctionName"]["Fn::Sub"]
    assert re.fullmatch(r"\$\{LMAStackName\}-[A-Za-z]+-img", value), value
    assert len(value.replace("${LMAStackName}", "x" * LONGEST_STACK_NAME)) <= 64


def test_each_function_arn_a_policy_spells_out_names_a_function_of_the_stack() -> None:
    names = {
        resource["Properties"]["FunctionName"]["Fn::Sub"]
        for resource in FLAT.values()
        if isinstance((resource.get("Properties") or {}).get("FunctionName"), dict)
        and "Fn::Sub" in resource["Properties"]["FunctionName"]
    }
    text = repr(FLAT)
    spelled = set(re.findall(r":function:(\$\{LMAStackName\}-[A-Za-z-]+)", text))
    assert spelled and spelled <= names, sorted(spelled - names)


def test_the_nested_stacks_run_their_images_from_the_images_stack() -> None:
    parent = load(DEPLOYMENT / "lma-ai-stack.yaml")["Resources"]
    for stack in ("LambdaResolversStack", "MeetingEventsStack"):
        passed = parent[stack]["Properties"]["Parameters"]
        assert passed["LambdaImageRepositoryUri"] == {
            "Fn::GetAtt": "LambdaImagesStack.Outputs.RepositoryUri"
        }
    images = load(DEPLOYMENT / "lma-ai-lambda-images.yaml")
    # Read from the bootstrap, so a function naming an image is created only once
    # every image is in the repository.
    assert images["Outputs"]["RepositoryUri"]["Value"] == {
        "Fn::GetAtt": "ImageBootstrap.RepositoryUri"
    }
    bootstrap = images["Resources"]["ImageBootstrap"]["Properties"]
    assert bootstrap["Mode"] == "copy"
    assert bootstrap["RepositoryUri"] == {"Fn::GetAtt": "ImageRepository.RepositoryUri"}
    repository = images["Resources"]["ImageRepository"]["Properties"]
    assert repository["ImageTagMutability"] == "IMMUTABLE"
    assert repository["EmptyOnDelete"] is True
