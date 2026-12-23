#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Every AppSync resolver the templates declare, classified by how it is served.

The REST dispatcher and the realtime publisher (the ``lma_api`` and
``lma_realtime`` packages of the configuration layer) serve the same fields
AppSync serves today. This script reads the three templates that declare
resolvers -- ``lma-ai-stack.yaml``, its nested ``lma-ai-lambda-resolvers.yaml``
and ``virtual-participant-enhancements.yaml`` (which no stack nests, so its
three resolvers are listed with ``deployed: false``) -- and writes one row per
resolver to ``scripts/api/appsync_inventory.json``:

* where it is declared, its kind (unit or pipeline), runtime and data source;
* for a Lambda data source, the function it invokes, the payload profile its
  request template builds and the shape its response template gives the result;
* for a DynamoDB data source, the table;
* for a pipeline, its functions in order, each with its data source;
* ``port``: ``lambda`` (the dispatcher invokes the same function with the same
  payload), ``ops`` (a Python port in ``lma_api.ops`` serves it), ``publish``
  (a NONE data source: nothing is written, the result is published),
  ``subscription`` (served by ``lma_realtime``) or ``none`` (not deployed).

``generate_api_specs.py`` builds the dispatcher's route table from these rows.

A request or response template this script cannot classify is an error (exit
2), never a default: a new resolver whose payload differs from every known
profile needs a profile, and a response template that does more than pass the
result through needs a shaper.

Usage::

    python3 scripts/api/inventory_appsync.py           # (re)write the JSON
    python3 scripts/api/inventory_appsync.py --check   # fail on drift
    python3 scripts/api/inventory_appsync.py --summary # counts by kind

Exit codes: 0 written / no drift; 1 drift; 2 a template could not be read or
classified.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections import Counter
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
AI_STACK = REPO / "lma-ai-stack"
DEPLOYMENT = AI_STACK / "deployment"
APPSYNC = AI_STACK / "source" / "appsync"
INVENTORY_OUT = Path(__file__).resolve().parent / "appsync_inventory.json"

sys.path.insert(0, str(AI_STACK / "test"))
import ai_stack_templates  # noqa: E402  (the AI stack tests' template reader)

AI_TEMPLATE = DEPLOYMENT / "lma-ai-stack.yaml"
#: Templates no stack nests. Their resolvers are inventoried (they are in the
#: source tree and counted) but are not deployed and get no route.
UNDEPLOYED_TEMPLATES = (DEPLOYMENT / "virtual-participant-enhancements.yaml",)


class InventoryError(Exception):
    """A resolver or template the inventory cannot classify."""


# ── template text ───────────────────────────────────────────────────────────


def _sub_body(value) -> str | None:
    """The text of an inline template, a plain string or the body of a !Sub."""
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, dict) and set(value) == {"Fn::Sub"}:
        body = value["Fn::Sub"]
        return body[0] if isinstance(body, list) else body
    raise InventoryError(f"unsupported inline template value: {value!r:.80}")


def render_sub(text: str, values: dict | None = None) -> str:
    """A !Sub body as CloudFormation renders it: ``${!x}`` becomes ``${x}`` and
    ``${Name}`` the value given for it (``<Name>`` when none is given)."""
    values = values or {}

    def replace(match: re.Match) -> str:
        name = match.group(1)
        if name.startswith("!"):
            return "${" + name[1:] + "}"
        return str(values.get(name, f"<{name}>"))

    return re.sub(r"\$\{([^}]+)\}", replace, text)


def source_ref(props: dict, inline_key: str, file_key: str) -> dict | None:
    """``{"file": name}`` or ``{"inline": True}`` for one template. Inline text is
    not recorded, so editing it does not make the inventory drift; its
    classification is what the inventory records."""
    location = props.get(file_key)
    if location:
        path = (DEPLOYMENT / location).resolve()
        if not path.is_file():
            raise InventoryError(f"{location}: template file not found")
        return {"file": path.relative_to(APPSYNC).as_posix()}
    raw = props.get(inline_key)
    if raw is None:
        return None
    _sub_body(raw)  # raises on a shape the inventory cannot read
    return {"inline": True}


def template_text(props: dict, inline_key: str, file_key: str, values: dict | None = None):
    """The rendered text of one template of a resolver or function (or None)."""
    location = props.get(file_key)
    if location:
        return (DEPLOYMENT / location).read_text(encoding="utf-8")
    raw = props.get(inline_key)
    if raw is None:
        return None
    body = _sub_body(raw)
    return render_sub(body, values) if isinstance(raw, dict) else body


# ── classification ──────────────────────────────────────────────────────────


def normalize(text: str, field: str | None = None) -> str:
    """Template text without comments or layout, for comparing shapes."""
    text = re.sub(r"/\*.*?\*/", " ", text, flags=re.S)
    text = re.sub(r"(?m)^\s*##.*$", " ", text)
    text = re.sub(r"(?m)^\s*//.*$", " ", text)
    text = text.replace("$utils.", "$util.").replace("$context", "$ctx")
    text = text.replace("$ctx.arguments", "$ctx.args")
    if field:
        text = re.sub(rf"(['\"]){re.escape(field)}\1", "'<F>'", text)
    text = re.sub(r"\s+", "", text)
    return text.replace('"', "'").replace(",}", "}")


def _js_function(text: str, name: str) -> str:
    match = re.search(rf"export function {name}\s*\([^)]*\)\s*\{{(.*?)\n\}}", text, re.S)
    if not match:
        raise InventoryError(f"no `export function {name}` found")
    return match.group(1)


#: The payload profiles of the Lambda request templates: what the resolver
#: function receives. Each normalized form is the template's text with
#: comments, whitespace and the field-name literal removed.
PAYLOAD_PROFILES: dict[str, tuple[str, ...]] = {
    # {arguments, identity, info: {fieldName}}
    "std": (
        normalize(
            '{"version":"2018-05-29","operation":"Invoke","payload":{"arguments":'
            '$util.toJson($ctx.args),"identity":$util.toJson($ctx.identity),"info":'
            '{"fieldName":$util.toJson($ctx.info.fieldName)}}}'
        ),
        normalize(
            '{"version":"2018-05-29","operation":"Invoke","payload":{"arguments":'
            '$util.toJson($ctx.args),"identity":$util.toJson($ctx.identity),"info":'
            "{\"fieldName\":'<F>'}}}"
        ),
        normalize(
            "return {operation:'Invoke',payload:{arguments:ctx.arguments,identity:"
            "ctx.identity,info:{fieldName:ctx.info.fieldName}}};"
        ),
    ),
    # {arguments, identity}
    "args_identity": (
        normalize(
            '{"version":"2018-05-29","operation":"Invoke","payload":{"arguments":'
            '$util.toJson($ctx.args),"identity":$util.toJson($ctx.identity)}}'
        ),
        normalize(
            "return {operation:'Invoke',payload:{arguments:ctx.arguments,identity:ctx.identity}};"
        ),
    ),
    # std plus request.userAgent
    "std_user_agent": (
        normalize(
            '{"version":"2018-05-29","operation":"Invoke","payload":{"arguments":'
            '$util.toJson($ctx.args),"identity":$util.toJson($ctx.identity),"info":'
            '{"fieldName":$util.toJson($ctx.info.fieldName)},"request":{"userAgent":'
            '$util.toJson($ctx.request.headers.get("user-agent"))}}}'
        ),
    ),
    # {field, arguments, identity}
    "field_args_identity": (
        normalize(
            '{"version":"2018-05-29","operation":"Invoke","payload":{"field":\'<F>\','
            '"arguments":$util.toJson($ctx.args),"identity":$util.toJson($ctx.identity)}}'
        ),
    ),
    # {operation: fieldName, arguments: {input}, identity, source, request}
    "vp_operation": (
        normalize(
            "const { input } = ctx.arguments; const { fieldName } = ctx.info;"
            " console.log(fieldName, input.id || input.sourceVpId); return { operation:"
            " 'Invoke', payload: { operation: fieldName, arguments: { input }, identity:"
            " ctx.identity, source: ctx.source, request: ctx.request } };"
        ),
        normalize(
            "const { input } = ctx.arguments; console.log('<F>', JSON.stringify(input.ids));"
            " return { operation: 'Invoke', payload: { operation: '<F>', arguments: { input },"
            " identity: ctx.identity, source: ctx.source, request: ctx.request } };"
        ),
    ),
    # the whole resolver context
    "context": (normalize("return { operation: 'Invoke', payload: ctx };"),),
}

#: How a Lambda resolver's response template shapes the function's result.
RESPONSE_SHAPES: dict[str, tuple[str, ...]] = {
    # an invocation error becomes the field's error; otherwise the result
    "error_passthrough": (
        normalize(
            "#if( $ctx.error ) $util.error($ctx.error.message, $ctx.error.type) #end"
            " $util.toJson($ctx.result)"
        ),
        # updateMCPServer renders the result twice; AppSync reads the first value.
        normalize(
            "#if( $ctx.error ) $util.error($ctx.error.message, $ctx.error.type) #end"
            " $util.toJson($ctx.result) $util.toJson($ctx.result)"
        ),
        normalize(
            "if (ctx.error) { util.error(ctx.error.message, ctx.error.type); } return ctx.result;"
        ),
        normalize(
            "const { result, error } = ctx; if (error) { util.error(error.message, error.type,"
            " result); } return result;"
        ),
    ),
    # as error_passthrough, and a result naming errorType is an error too
    "result_error_type": (
        normalize(
            "#if( $ctx.error ) $util.error($ctx.error.message, $ctx.error.type) #end"
            " #if( $ctx.result.errorType ) $util.error($ctx.result.message,"
            " $ctx.result.errorType) #end $util.toJson($ctx.result)"
        ),
    ),
}

#: Response templates (by file) with a shaper of their own in lma_api.
RESPONSE_SHAPE_FILES = {
    "dDbPutCondition.response.vtl": "shared_with_published",
}

#: JS resolvers whose response function does more than pass the result on.
JS_RESPONSE_SHAPES = {
    "shareMeetings.js": "share_meetings",
    "endVirtualParticipant.js": "vp_status_body",
    "deleteVirtualParticipants.js": "vp_status_body_plain",
}


def classify_payload(text: str, field: str) -> str:
    form = normalize(text, field)
    for profile, forms in PAYLOAD_PROFILES.items():
        if form in forms:
            return profile
    raise InventoryError(f"{field}: request template matches no payload profile: {form[:200]}")


def classify_response(text: str, field: str, ref: dict | None) -> str:
    if ref and ref.get("file") in RESPONSE_SHAPE_FILES:
        return RESPONSE_SHAPE_FILES[ref["file"]]
    form = normalize(text, field)
    for shape, forms in RESPONSE_SHAPES.items():
        if form in forms:
            return shape
    raise InventoryError(f"{field}: response template matches no known shape: {form[:200]}")


# ── reading the templates ───────────────────────────────────────────────────


def _getatt_name(value) -> str | None:
    if isinstance(value, dict) and "Fn::GetAtt" in value:
        target = value["Fn::GetAtt"]
        return target.split(".")[0] if isinstance(target, str) else target[0]
    if isinstance(value, str):
        return value
    return None


def _ref_name(value) -> str | None:
    if isinstance(value, dict) and "Ref" in value:
        return value["Ref"]
    return None


def _origins() -> dict[str, str]:
    """Logical id -> the template file (relative to the repo) that declares it."""
    origins = {}
    paths = [AI_TEMPLATE, *ai_stack_templates.nested_templates().values()]
    for path in paths:
        for name in ai_stack_templates.load(path).get("Resources") or {}:
            origins[name] = path.relative_to(REPO).as_posix()
    return origins


def _resolver_sets() -> list[tuple[dict, dict[str, str], bool]]:
    """(resources, origin by logical id, deployed) for each resolver source."""
    origins = _origins()
    sets = [(ai_stack_templates.flattened()["Resources"], origins, True)]
    for path in UNDEPLOYED_TEMPLATES:
        resources = ai_stack_templates.load(path).get("Resources") or {}
        sets.append((resources, {n: path.relative_to(REPO).as_posix() for n in resources}, False))
    return sets


def _data_source(resources: dict, name: str | None) -> dict:
    if not name:
        return {"name": None, "type": None}
    resource = resources.get(name)
    if not resource or resource.get("Type") != "AWS::AppSync::DataSource":
        raise InventoryError(f"data source {name} not found")
    props = resource["Properties"]
    found = {"name": name, "type": props["Type"]}
    if props["Type"] == "AWS_LAMBDA":
        found["function"] = _getatt_name(props["LambdaConfig"]["LambdaFunctionArn"])
    elif props["Type"] == "AMAZON_DYNAMODB":
        found["table"] = _ref_name(props["DynamoDBConfig"]["TableName"])
    return found


def _templates(props: dict) -> dict:
    found = {
        "request": source_ref(props, "RequestMappingTemplate", "RequestMappingTemplateS3Location"),
        "response": source_ref(
            props, "ResponseMappingTemplate", "ResponseMappingTemplateS3Location"
        ),
        "code": source_ref(props, "Code", "CodeS3Location"),
    }
    return {key: value for key, value in found.items() if value is not None}


def _lambda_shapes(props: dict, field: str, runtime: str) -> dict:
    """The payload profile and response shape of a Lambda resolver."""
    if runtime == "APPSYNC_JS":
        code = template_text(props, "Code", "CodeS3Location")
        ref = source_ref(props, "Code", "CodeS3Location")
        profile = classify_payload(_js_function(code, "request"), field)
        if ref.get("file") in JS_RESPONSE_SHAPES:
            shape = JS_RESPONSE_SHAPES[ref["file"]]
        else:
            shape = classify_response(_js_function(code, "response"), field, None)
        return {"payload": profile, "response_shape": shape}
    request = template_text(props, "RequestMappingTemplate", "RequestMappingTemplateS3Location")
    response = template_text(props, "ResponseMappingTemplate", "ResponseMappingTemplateS3Location")
    if request is None and response is None:
        # A direct Lambda resolver: AppSync sends the whole context and returns
        # the result, an invocation error being the field's error.
        return {"payload": "direct", "response_shape": "error_passthrough"}
    ref = source_ref(props, "ResponseMappingTemplate", "ResponseMappingTemplateS3Location")
    return {
        "payload": classify_payload(request, field),
        "response_shape": classify_response(response, field, ref),
    }


def inventory() -> list[dict]:
    """One row per AppSync resolver, sorted by type and field."""
    rows = []
    for resources, origins, deployed in _resolver_sets():
        functions = {
            name: res
            for name, res in resources.items()
            if res.get("Type") == "AWS::AppSync::FunctionConfiguration"
        }
        for name, resource in resources.items():
            if resource.get("Type") != "AWS::AppSync::Resolver":
                continue
            props = resource["Properties"]
            type_name, field = props["TypeName"], props["FieldName"]
            kind = props.get("Kind", "UNIT")
            runtime = "APPSYNC_JS" if props.get("Runtime") else "VTL"
            row = {
                "type": type_name,
                "field": field,
                "resource": name,
                "template": origins[name],
                "deployed": deployed,
                "kind": kind,
                "runtime": runtime,
                **_templates(props),
            }
            if resource.get("Condition"):
                row["condition"] = resource["Condition"]
            if kind == "PIPELINE":
                row["data_source"] = {"name": None, "type": None}
                steps = []
                for ref in props["PipelineConfig"]["Functions"]:
                    fn_name = _getatt_name(ref)
                    fn_props = functions[fn_name]["Properties"]
                    steps.append(
                        {
                            "name": fn_name,
                            "runtime": "APPSYNC_JS" if fn_props.get("Runtime") else "VTL",
                            "data_source": _data_source(
                                resources, _getatt_name(fn_props.get("DataSourceName"))
                            ),
                            **_templates(fn_props),
                        }
                    )
                row["functions"] = steps
            else:
                row["data_source"] = _data_source(
                    resources, _getatt_name(props.get("DataSourceName"))
                )
            ds_type = row["data_source"]["type"]
            if not deployed:
                row["port"] = "none"
            elif type_name == "Subscription":
                row["port"] = "subscription"
            elif kind == "PIPELINE" or ds_type == "AMAZON_DYNAMODB":
                row["port"] = "ops"
            elif ds_type == "NONE":
                row["port"] = "publish"
            elif ds_type == "AWS_LAMBDA":
                row["port"] = "lambda"
                row.update(_lambda_shapes(props, field, runtime))
            else:
                raise InventoryError(f"{type_name}.{field}: unknown data source type {ds_type}")
            rows.append(row)
    rows.sort(key=lambda r: (r["type"], r["field"]))
    return rows


def summary(rows: list[dict]) -> dict:
    """Counts by the categories of the migration design's resolver table."""

    def category(row: dict) -> str:
        if row["type"] == "Subscription":
            return f"subscription/{row['data_source']['type']}"
        if row["kind"] == "PIPELINE":
            return f"pipeline/{row['runtime']}"
        return f"unit/{row['data_source']['type']}/{row['runtime']}"

    counts = Counter(category(row) for row in rows)
    return {
        "total": len(rows),
        "deployed": sum(1 for row in rows if row["deployed"]),
        "by_category": dict(sorted(counts.items())),
        "by_port": dict(sorted(Counter(row["port"] for row in rows).items())),
        "by_template": dict(sorted(Counter(row["template"] for row in rows).items())),
    }


def render() -> str:
    rows = inventory()
    document = {
        "_comment": (
            "GENERATED FILE - do not edit. Every AppSync resolver the templates "
            "declare and how the REST dispatcher serves it. Regenerate with "
            "python3 scripts/api/inventory_appsync.py."
        ),
        "summary": summary(rows),
        "resolvers": rows,
    }
    return json.dumps(document, indent=2, sort_keys=True) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--check", action="store_true", help="fail (exit 1) on drift")
    parser.add_argument("--summary", action="store_true", help="print the counts")
    args = parser.parse_args(argv)
    try:
        rendered = render()
    except InventoryError as error:
        print(f"ERROR: {error}", file=sys.stderr)
        return 2
    if args.summary:
        print(json.dumps(json.loads(rendered)["summary"], indent=2))
        return 0
    if args.check:
        if not INVENTORY_OUT.exists() or INVENTORY_OUT.read_text(encoding="utf-8") != rendered:
            print(
                f"DRIFT: {INVENTORY_OUT.relative_to(REPO)} is out of date with the templates.\n"
                "Regenerate: python3 scripts/api/inventory_appsync.py",
                file=sys.stderr,
            )
            return 1
        print(f"OK: {INVENTORY_OUT.name} matches the templates")
        return 0
    INVENTORY_OUT.write_text(rendered, encoding="utf-8")
    print(
        f"Wrote {INVENTORY_OUT.relative_to(REPO)} ({len(json.loads(rendered)['resolvers'])} resolvers)"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main())
