#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Record what AppSync renders for each resolver template, as fixtures for the Python ports.

The ports in ``lma_api.ops`` (configuration layer) replace AppSync's DynamoDB,
NONE and pipeline resolvers, and the dispatcher builds the payloads AppSync's
Lambda request templates built. To hold them to AppSync after AppSync is gone,
this script runs each template through AppSync's evaluate API
(``EvaluateMappingTemplate`` for VTL, ``EvaluateCode`` for APPSYNC_JS) against
the contexts listed in ``lma-ai-stack/test/fixtures/appsync_evaluated/cases/``,
and writes what came back next to them as ``<family>.json``. The evaluate API
touches no resource; it needs credentials and a Region, nothing else.

``lma-ai-stack/test/test_api_ops_match_appsync.py`` then runs each port on the
recorded context, offline, and compares.

Each template is evaluated twice: as it is, for its output, error message,
stash and logs, and with every ``$util.error``/``util.error`` preceded by
``appendError`` of the same arguments, because the evaluate API reports an
error's message but not its type, and ``appendError`` reports both.

Usage::

    AWS_PROFILE=default AWS_REGION=us-west-2 \\
        python3 scripts/api/record_appsync_fixtures.py [family ...]

A family is a module of the cases directory (``meetings``, ``notifications``,
...); with none, every family is recorded.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import random
import re
import sys
import time
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import inventory_appsync  # noqa: E402

REPO = inventory_appsync.REPO
APPSYNC = inventory_appsync.APPSYNC
FIXTURES = REPO / "lma-ai-stack" / "test" / "fixtures" / "appsync_evaluated"
CASES = FIXTURES / "cases"

#: The values the inline templates' !Sub fills in, in the fixtures. The ports
#: read the same names from Runtime.config / Runtime.tables.
SUB_VALUES = {
    "EventSourcingTable": "EventSourcingTable",
    "VirtualParticipantTable": "VirtualParticipantTable",
    "MeetingRecordExpirationInDays": "90",
    "AWS::Region": "us-east-1",
    "AWS::Partition": "aws",
    "AWS::AccountId": "123456789012",
    "AWS::URLSuffix": "amazonaws.com",
}

JS_RUNTIME = {"name": "APPSYNC_JS", "runtimeVersion": "1.0.0"}


# ── templates ───────────────────────────────────────────────────────────────


def _resources() -> dict:
    import ai_stack_templates  # noqa: PLC0415  (on the path via inventory_appsync)

    return ai_stack_templates.flattened()["Resources"]


_RESOURCES: dict | None = None


def template_source(key: str) -> tuple[str, str]:
    """(runtime, text) of the template a fixture key names.

    ``getCall.response.vtl`` or ``meetingAccess.js`` name a file in
    ``source/appsync``; ``CreateCallResolver.RequestMappingTemplate`` names an
    inline template of a resolver or function (``.Code`` for inline JS).
    """
    global _RESOURCES
    path = APPSYNC / key
    if path.is_file():
        return ("APPSYNC_JS" if key.endswith(".js") else "VTL"), path.read_text(encoding="utf-8")
    resource, _, prop = key.partition(".")
    if _RESOURCES is None:
        _RESOURCES = _resources()
    props = (_RESOURCES.get(resource) or {}).get("Properties") or {}
    if prop not in ("RequestMappingTemplate", "ResponseMappingTemplate", "Code"):
        raise SystemExit(f"{key}: not a template file or <Resource>.<TemplateProperty>")
    text = inventory_appsync.template_text(props, prop, prop + "S3Location", SUB_VALUES)
    if text is None:
        raise SystemExit(f"{key}: {resource} has no {prop}")
    return ("APPSYNC_JS" if prop == "Code" else "VTL"), text


def _balanced(text: str, start: int) -> int:
    """The index just past the parenthesis group opening at ``start``."""
    depth, index, quote = 0, start, None
    while index < len(text):
        char = text[index]
        if quote:
            if char == "\\":
                index += 1
            elif char == quote:
                quote = None
        elif char in "\"'`":
            quote = char
        elif char == "(":
            depth += 1
        elif char == ")":
            depth -= 1
            if depth == 0:
                return index + 1
        index += 1
    raise ValueError("unbalanced parentheses")


def with_error_types(runtime: str, text: str) -> str:
    """The template with each error call preceded by appendError of its arguments."""
    if runtime == "APPSYNC_JS":
        helper = (
            "\nfunction __lmaError(message, type, data, info) {"
            " util.appendError(message, type, data, info); util.error(message, type, data, info); }\n"
        )
        body = re.sub(r"(?<![\w.$])util\.error\(", "__lmaError(", text)
        imports = list(re.finditer(r"^import .*?;\s*$", body, re.M))
        cut = imports[-1].end() if imports else 0
        return body[:cut] + helper + body[cut:]
    out, index = [], 0
    pattern = re.compile(r"\$utils?\.error\(")
    while True:
        match = pattern.search(text, index)
        if not match:
            out.append(text[index:])
            return "".join(out)
        end = _balanced(text, match.end() - 1)
        arguments = text[match.end() - 1 : end]
        out.append(text[index : match.start()])
        out.append(f"$util.appendError{arguments}$util.error{arguments}")
        index = end


# ── evaluation ──────────────────────────────────────────────────────────────


def _without_trailing_commas(text: str) -> str:
    """AppSync reads a rendered request leniently: a comma before ``}`` or ``]``
    is allowed. Removed here (outside strings) so the JSON can be compared."""
    out, index, quote = [], 0, False
    while index < len(text):
        char = text[index]
        if quote:
            out.append(char)
            if char == "\\":
                out.append(text[index + 1 : index + 2])
                index += 1
            elif char == '"':
                quote = False
        elif char == '"':
            quote = True
            out.append(char)
        elif char == ",":
            rest = text[index + 1 :].lstrip()
            if not rest.startswith(("}", "]")):
                out.append(char)
        else:
            out.append(char)
        index += 1
    return "".join(out)


def _parse(text):
    if text is None:
        return None
    for candidate in (text, _without_trailing_commas(text)):
        try:
            return json.loads(candidate)
        except ValueError:
            continue
    return {"__raw__": text}


def evaluate(client, runtime: str, text: str, function: str, context: dict) -> dict:
    payload = json.dumps(context)
    for attempt in range(12):
        try:
            if runtime == "APPSYNC_JS":
                return client.evaluate_code(
                    runtime=JS_RUNTIME, code=text, context=payload, function=function
                )
            return client.evaluate_mapping_template(template=text, context=payload)
        except client.exceptions.ClientError as error:  # throttling
            throttled = "Throttl" in str(error) or "TooManyRequests" in str(error)
            if not throttled or attempt == 11:
                raise
            time.sleep(min(2**attempt, 20) * (0.5 + random.random()))
    raise RuntimeError("unreachable")


def record_case(client, case: dict) -> dict:
    runtime, text = template_source(case["template"])
    function = case.get("function", "request")
    plain = evaluate(client, runtime, text, function, case["context"])
    typed = evaluate(client, runtime, with_error_types(runtime, text), function, case["context"])
    result: dict = {}
    error = plain.get("error")
    if error:
        appended = _parse(typed.get("outErrors")) or []
        error_type = None
        for entry in appended if isinstance(appended, list) else []:
            if entry.get("message") == error.get("message"):
                error_type = entry.get("type")
        result["error"] = {"message": error.get("message"), "type": error_type}
        if error.get("codeErrors"):
            result["error"]["codeErrors"] = error["codeErrors"]
    else:
        result["output"] = _parse(plain.get("evaluationResult"))
    stash = _parse(plain.get("stash"))
    if stash:
        result["stash"] = stash
    out_errors = _parse(plain.get("outErrors"))
    if out_errors:
        result["outErrors"] = out_errors
    logs = [line for line in plain.get("logs") or [] if case.get("keep_logs")]
    if logs:
        result["logs"] = logs
    return {**case, "function": function, "runtime": runtime, "evaluated": result}


def load_cases(family: str) -> list:
    path = CASES / f"{family}.py"
    spec = importlib.util.spec_from_file_location(f"appsync_cases_{family}", path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)  # the repository's own case lists
    cases = list(module.CASES)
    ids = [case["id"] for case in cases]
    duplicates = sorted({i for i in ids if ids.count(i) > 1})
    if duplicates:
        raise SystemExit(f"{family}: duplicate case ids {duplicates}")
    return cases


def families() -> list:
    return sorted(p.stem for p in CASES.glob("*.py") if not p.name.startswith("_"))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("families", nargs="*", help="case modules to record (default: all)")
    args = parser.parse_args(argv)
    import boto3  # noqa: PLC0415

    region = os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION") or "us-west-2"
    from botocore.config import Config  # noqa: PLC0415

    client = boto3.client(
        "appsync",
        region_name=region,
        config=Config(retries={"mode": "adaptive", "max_attempts": 10}),
    )
    for family in args.families or families():
        cases = load_cases(family)
        recorded = [record_case(client, case) for case in cases]
        document = {
            "_comment": (
                "GENERATED FILE - do not edit. What AppSync's evaluate API rendered for "
                f"each case of cases/{family}.py. Re-record with "
                f"python3 scripts/api/record_appsync_fixtures.py {family}."
            ),
            "sub_values": SUB_VALUES,
            "cases": recorded,
        }
        out = FIXTURES / f"{family}.json"
        out.write_text(json.dumps(document, indent=1, ensure_ascii=False) + "\n", encoding="utf-8")
        errors = sum(1 for case in recorded if "error" in case["evaluated"])
        print(f"{family}: {len(recorded)} cases ({errors} errors) -> {out.relative_to(REPO)}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
