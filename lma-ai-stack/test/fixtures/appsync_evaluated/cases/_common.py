# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Callers and stored shapes shared by the case lists.

Each case list (a module of this directory) defines ``CASES``: dicts with an
``id``, the ``template`` key (a file of lma-ai-stack/source/appsync, or
``<Resource>.<TemplateProperty>`` for an inline template), the ``function``
(``request`` or ``response``) and the ``context`` to evaluate it against.
scripts/api/record_appsync_fixtures.py records what AppSync renders for each.
"""

from __future__ import annotations

OWNER = "owner@example.com"
LISTED = "bob@example.com"
OTHER_LISTED = "alice@example.com"
ADMIN = "admin@example.com"
STRANGER = "carol@example.com"
PARTICIPANT = "pat@example.com"

ACCOUNT = "123456789012"
BACKEND_ARN = f"arn:aws:sts::{ACCOUNT}:assumed-role/LambdaRole/session"


def cognito(username: str, *groups: str) -> dict:
    """A user pool identity as AppSync gives it (and lma_api.identity builds it)."""
    return {
        "sub": f"sub-{username}",
        "issuer": "https://cognito-idp.us-east-1.amazonaws.com/us-east-1_example",
        "username": username,
        "claims": {
            "sub": f"sub-{username}",
            "cognito:username": username,
            "cognito:groups": list(groups),
            "token_use": "id",
        },
        "sourceIp": ["203.0.113.10"],
        "defaultAuthStrategy": "ALLOW",
        "groups": list(groups),
    }


def backend(arn: str = BACKEND_ARN) -> dict:
    return {
        "accountId": ACCOUNT,
        "cognitoIdentityAuthProvider": None,
        "cognitoIdentityAuthType": None,
        "cognitoIdentityId": None,
        "cognitoIdentityPoolId": None,
        "sourceIp": ["10.0.0.1"],
        "userArn": arn,
        "username": "AROAEXAMPLE:session",
    }


CALLERS = {
    "owner": cognito(OWNER, "User"),
    "listed": cognito(LISTED, "User"),
    "admin": cognito(ADMIN, "Admin"),
    "stranger": cognito(STRANGER, "User"),
    "participant": cognito(LISTED, "Participant"),
    "participant-owner": cognito(OWNER, "Participant"),
    "suffix-of-entry": cognito("ob@example.com", "User"),
    "no-groups": {**cognito(LISTED), "groups": None},
    "backend": backend(),
    "iam-user": backend(f"arn:aws:iam::{ACCOUNT}:user/someone"),
}

#: Every shape SharedWith is stored in (a string set reaches a template as a list).
SHAPES = {
    "list": [OTHER_LISTED, LISTED],
    "comma-separated": f"{OTHER_LISTED},{LISTED}",
    "comma-and-space": f"{OTHER_LISTED}, {LISTED}",
    "bracketed": f"[{OTHER_LISTED}, {LISTED}]",
    "single": LISTED,
    "separator-inside": [f"{OTHER_LISTED}, {LISTED}"],
    "layout-around": [f"\u200b{LISTED}\u00a0"],
    "empty": "",
    "absent": None,
}


def info(field: str, parent: str = "Query", selection: list | None = None) -> dict:
    return {
        "fieldName": field,
        "parentTypeName": parent,
        "variables": {},
        "selectionSetList": selection or [],
        "selectionSetGraphQL": "",
    }


def case(case_id: str, template: str, function: str, context: dict, **extra) -> dict:
    return {"id": case_id, "template": template, "function": function, "context": context, **extra}
