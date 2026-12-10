#!/usr/bin/env python3.12
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Unit tests for the MCP server manager resolver (no AWS calls)."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from unittest import mock

import pytest

os.environ.setdefault("MCP_SERVERS_TABLE", "mcp-servers")
os.environ.setdefault("AWS_ACCOUNT_ID", "111122223333")
os.environ.setdefault("AWS_DEFAULT_REGION", "us-east-1")

sys.path.insert(0, str(Path(__file__).parent))

with mock.patch("boto3.resource"), mock.patch("boto3.client"):
    import index  # noqa: E402


# ---------------------------------------------------------------------------
# Package specifier validation
# ---------------------------------------------------------------------------

ACCEPTED_PYPI_SPECIFIERS = [
    "mcp-server-fetch",
    "awslabs.aws-documentation-mcp-server",
    "requests==2.31.0",
    "mcp>=1.0.0",
    "pkg<=3",
    "pkg~=1.2",
    "Django",
    "pkg==1.2.*",
    "pkg_with_underscores",
]

ACCEPTED_NPM_SPECIFIERS = [
    "server-filesystem",
    "@modelcontextprotocol/server-filesystem",
    "server-everything@1.0.0",
]

# Values the resolver must reject. The accepted set is a fixed character class,
# so the branches to cover are: whitespace, a character outside that class, a
# leading dash, a scheme, one or more path separators, more than one constraint
# or specifier, an extras marker, an operator that is not accepted, and the
# empty value.
REJECTED_SPECIFIERS = [
    "pkg one",
    "pkg\tname",
    "pkg#name",
    "pkg%name",
    "pkg+name",
    "-pkg",
    "git+https://example.test/o/r.git",
    "file:///tmp/pkg",
    "https://example.test/pkg.tar.gz",
    "dir/pkg",
    "pkg/name/extra",
    "pkg\\other",
    "requests>=1.0,<2.0",
    "pkg=1.0 pkg2",
    "pkg[extra]",
    "pkg=1.0",
    "",
]

# Kept apart from the table above: the build step reads `mcp-servers.txt` one
# line at a time, so a value with an embedded newline can never reach it as a
# single value. Only the resolver is asserted on for these.
REJECTED_MULTILINE_SPECIFIERS = ["pkg\npkg2", "pkg\n"]


@pytest.mark.parametrize("specifier", ACCEPTED_PYPI_SPECIFIERS)
def test_accepts_plain_pypi_specifier(specifier: str) -> None:
    assert index.validate_package_specifier(specifier, "pypi") == specifier


@pytest.mark.parametrize("specifier", REJECTED_SPECIFIERS + REJECTED_MULTILINE_SPECIFIERS)
def test_rejects_specifier_that_is_not_a_bare_name_and_version(specifier: str) -> None:
    with pytest.raises(index.ValidationError):
        index.validate_package_specifier(specifier, "pypi")


@pytest.mark.parametrize("specifier", REJECTED_SPECIFIERS + REJECTED_MULTILINE_SPECIFIERS)
def test_rejects_the_same_values_for_npm(specifier: str) -> None:
    with pytest.raises(index.ValidationError):
        index.validate_package_specifier(specifier, "npm")


@pytest.mark.parametrize("specifier", ACCEPTED_NPM_SPECIFIERS)
def test_accepts_npm_name_with_optional_scope_and_version(specifier: str) -> None:
    assert index.validate_package_specifier(specifier, "npm") == specifier


def test_npm_scope_separator_is_not_a_general_path_separator() -> None:
    """The single scope slash is allowed; anything else with a slash is not."""
    with pytest.raises(index.ValidationError):
        index.validate_package_specifier("@scope/name/extra", "npm")


def test_rejects_a_specifier_longer_than_the_limit() -> None:
    too_long = "a" * (index.MAX_PACKAGE_SPECIFIER_LENGTH + 1)
    with pytest.raises(index.ValidationError):
        index.validate_package_specifier(too_long, "pypi")


def test_rejects_a_non_string_specifier() -> None:
    with pytest.raises(index.ValidationError):
        index.validate_package_specifier({"name": "pkg"}, "pypi")


def test_error_message_names_the_accepted_form() -> None:
    with pytest.raises(index.ValidationError) as excinfo:
        index.validate_package_specifier("git+https://example.test/o/r.git", "pypi")
    assert "Accepted forms" in str(excinfo.value)


def test_the_help_text_names_every_accepted_version_operator() -> None:
    """The message a caller reads must list the operators the code accepts.

    Both come from the same place: the operators are read back out of the pypi
    pattern, so adding one without mentioning it in the help fails here.
    """
    operators = set(re.findall(r"[=<>~]=", index.PYPI_PACKAGE_PATTERN.pattern))

    assert operators, "could not read the version operators out of the pypi pattern"
    for operator in operators:
        assert operator in index.PACKAGE_SPECIFIER_HELP, (
            f"the accepted operator {operator!r} is not named in the help text"
        )


def test_remote_servers_keep_working_with_a_url_in_the_package_field() -> None:
    url = "https://example.test/mcp"
    assert index.validate_package_specifier(url, "streamable-http") == url


def test_remote_server_endpoint_must_be_an_http_url() -> None:
    with pytest.raises(index.ValidationError):
        index.validate_package_specifier("not-a-url", "streamable-http")


# ---------------------------------------------------------------------------
# The build step applies an equivalent pattern
# ---------------------------------------------------------------------------

TEMPLATE_RELATIVE_PATH = Path("deployment") / "lma-ai-stack.yaml"


def _find_template() -> Path:
    """Locate the AI stack template by walking up to the directory that holds it.

    Walking to a marker rather than counting parent directories keeps the test
    working if this function's directory is copied or vendored elsewhere.
    """
    for parent in Path(__file__).resolve().parents:
        candidate = parent / TEMPLATE_RELATIVE_PATH
        if candidate.is_file():
            return candidate
    pytest.skip(f"{TEMPLATE_RELATIVE_PATH} not found above {Path(__file__).parent}")


def _buildspec_text() -> str:
    return _find_template().read_text(encoding="utf-8")


def _buildspec_pattern() -> str:
    """Return the POSIX ERE the MCP layer buildspec applies to each stored value."""
    match = re.search(r"PACKAGE_SPEC_REGEX='(?P<pattern>[^']+)'", _buildspec_text())
    assert match, "buildspec no longer defines PACKAGE_SPEC_REGEX"
    return match.group("pattern")


def test_the_build_step_pattern_matches_a_whole_line() -> None:
    """Both anchors must be present, and no Python-side check can stand in.

    `re.fullmatch` anchors on its own, so a Python comparison cannot tell whether
    the ERE itself is anchored -- and an unanchored ERE would match a specifier
    that merely *contains* an accepted name.
    """
    pattern = _buildspec_pattern()

    assert pattern.startswith("^"), "build step pattern must be anchored at the start of the line"
    assert pattern.endswith("$"), "build step pattern must be anchored at the end of the line"


def test_the_build_step_fixes_the_locale_it_matches_in() -> None:
    """Character ranges in a POSIX ERE are locale-dependent, so the locale is pinned.

    Without this, the same pattern accepts a different set of characters
    depending on the builder image's LANG.
    """
    text = _buildspec_text()
    assert "export LC_ALL=C;" in text
    assert text.index("export LC_ALL=C;") < text.index("PACKAGE_SPEC_REGEX=")


GREP = shutil.which("grep")


def _build_step_accepts(specifier: str) -> bool:
    """Whether the build step's own `grep -Eq` accepts `specifier`.

    The build step is asked directly rather than modelled in Python: the two are
    known to differ on line handling and on locale-dependent character ranges, so
    `grep` is the only faithful oracle for what the build step does. `LC_ALL=C`
    matches what the buildspec exports.
    """
    if not GREP:
        pytest.skip("grep is not available")
    completed = subprocess.run(
        [GREP, "-Eq", _buildspec_pattern()],
        input=specifier,
        text=True,
        env={**os.environ, "LC_ALL": "C"},
        check=False,
    )
    return completed.returncode == 0


def _resolver_accepts(specifier: str) -> bool:
    """Whether the resolver would store `specifier` under either package type."""
    for package_type in ("pypi", "npm"):
        try:
            index.validate_package_specifier(specifier, package_type)
        except index.ValidationError:
            continue
        return True
    return False


# Probes chosen so that widening either definition on its own fails the
# equivalence check below: each one sits just outside the accepted set, or is
# accepted under exactly one of the two package types.
AGREEMENT_PROBES = [
    "pkg~name",
    "pkg:1",
    "pkg!1",
    "pkg,name",
    "pkg@1.0",
    "Pkg@1.0",
    "pkg>1.0",
    "pkg<1.0",
    "@scope/name",
    "@Scope/name",
    "@scope/name@1.0",
    "@scope/Name==1.0",
    "@scope/name==1.0",
    "pkg==",
    "==1.0",
    ".pkg",
    "_pkg",
    "pkg-",
    "pkg.",
    "a",
    "a" * index.MAX_PACKAGE_SPECIFIER_LENGTH,
]


@pytest.mark.parametrize(
    "specifier",
    ACCEPTED_PYPI_SPECIFIERS
    + ACCEPTED_NPM_SPECIFIERS
    + [s for s in REJECTED_SPECIFIERS if s]
    + AGREEMENT_PROBES,
)
def test_build_step_and_resolver_accept_exactly_the_same_values(specifier: str) -> None:
    """Equivalence in both directions, so neither definition can drift alone.

    A value the build step accepts but the resolver would not store means the
    build step has been widened; a value the resolver stores but the build step
    skips would silently drop a working server from the layer.
    """
    build_step = _build_step_accepts(specifier)
    resolver = _resolver_accepts(specifier)

    assert build_step == resolver, (
        f"build step and resolver disagree about {specifier!r}: "
        f"build step accepts={build_step}, resolver accepts={resolver}"
    )


# ---------------------------------------------------------------------------
# Admin group check
# ---------------------------------------------------------------------------


def _event(field: str, claims: dict | None = None, **arguments: object) -> dict:
    event: dict = {"info": {"fieldName": field}, "arguments": arguments}
    if claims is not None:
        event["identity"] = {"claims": claims}
    return event


ADMIN_ONLY = ["installMCPServer", "uninstallMCPServer", "updateMCPServer"]


@pytest.mark.parametrize("groups", [["Admin"], ["Users", "Admin"], "Admin", "Users,Admin"])
def test_admin_group_accepted_as_list_and_as_comma_joined_string(groups: object) -> None:
    caller = index._get_caller_identity(_event("installMCPServer", {"cognito:groups": groups}))
    assert caller["is_admin"] is True


@pytest.mark.parametrize(
    "groups", [[], ["Users"], "Users", "Users,Guests", "Administrators", None, 7]
)
def test_non_admin_group_claims_are_not_admin(groups: object) -> None:
    caller = index._get_caller_identity(_event("installMCPServer", {"cognito:groups": groups}))
    assert caller["is_admin"] is False


def test_absent_identity_is_not_admin() -> None:
    assert index._get_caller_identity({"info": {"fieldName": "installMCPServer"}})["is_admin"] is (
        False
    )


@pytest.mark.parametrize("field", ADMIN_ONLY)
@pytest.mark.parametrize("claims", [None, {}, {"cognito:groups": ["Users"]}, {"sub": "u1"}])
def test_management_fields_require_admin_group(field: str, claims: dict | None) -> None:
    with pytest.raises(Exception, match="Unauthorized"):
        index.handler(_event(field, claims, serverId="s1"), None)


@pytest.mark.parametrize(
    ("field", "operation"),
    [
        ("installMCPServer", "install_mcp_server"),
        ("uninstallMCPServer", "uninstall_mcp_server"),
        ("updateMCPServer", "update_mcp_server"),
    ],
)
def test_management_fields_run_for_an_admin_caller(field: str, operation: str) -> None:
    event = _event(field, {"cognito:groups": ["Admin"], "cognito:username": "root"}, serverId="s1")

    with mock.patch.object(index, operation, return_value={"Success": True}) as routed:
        assert index.handler(event, None) == {"Success": True}

    routed.assert_called_once()


def test_read_fields_do_not_require_admin() -> None:
    event = _event("listInstalledMCPServers", {"cognito:groups": ["Users"]})
    with mock.patch.object(index, "list_installed_servers", return_value=[]) as listed:
        assert index.handler(event, None) == []
    assert listed.called


# ---------------------------------------------------------------------------
# Read path projection
# ---------------------------------------------------------------------------

STORED_ROW = {
    "AccountId": "111122223333",
    "ServerId": "s1",
    "Name": "Example",
    "NpmPackage": "mcp-server-fetch",
    "RequiresAuth": True,
    "AuthConfig": '{"authType": "bearer", "token": "s3cret"}',
    "Status": "ACTIVE",
}


def test_read_path_reports_presence_instead_of_credentials() -> None:
    projected = index.redact_server(STORED_ROW)

    assert "AuthConfig" not in projected
    assert projected["HasAuthConfig"] is True
    assert projected["Name"] == "Example"
    assert "s3cret" not in str(projected)


def test_read_path_reports_no_credentials_when_none_are_stored() -> None:
    projected = index.redact_server({k: v for k, v in STORED_ROW.items() if k != "AuthConfig"})

    assert projected["HasAuthConfig"] is False


def test_redaction_leaves_a_missing_row_alone() -> None:
    assert index.redact_server(None) is None


def test_list_and_get_project_every_row() -> None:
    table = mock.Mock()
    table.query.return_value = {"Items": [dict(STORED_ROW), dict(STORED_ROW)]}
    table.get_item.return_value = {"Item": dict(STORED_ROW)}

    with mock.patch.object(index.dynamodb, "Table", return_value=table):
        listed = index.list_installed_servers({}, None)
        fetched = index.get_mcp_server({"arguments": {"serverId": "s1"}}, None)

    assert listed and all("AuthConfig" not in row for row in listed)
    assert "AuthConfig" not in fetched
    assert fetched["HasAuthConfig"] is True


def test_install_rejects_an_unacceptable_specifier_before_storing_anything() -> None:
    table = mock.Mock()
    event = {
        "info": {"fieldName": "installMCPServer"},
        "identity": {"claims": {"cognito:groups": ["Admin"]}},
        "arguments": {
            "input": {
                "ServerId": "s1",
                "Name": "Example",
                "NpmPackage": "git+https://example.test/o/r.git",
                "PackageType": "pypi",
            }
        },
    }

    with mock.patch.object(index.dynamodb, "Table", return_value=table):
        result = index.handler(event, None)

    assert result["Success"] is False
    assert "Accepted forms" in result["Message"]
    table.put_item.assert_not_called()
    table.query.assert_not_called()


# ---------------------------------------------------------------------------
# What the log lines hold
# ---------------------------------------------------------------------------

#: A remote server whose identifier, package and endpoint are its URL.
ENDPOINT = "https://server.example.test/mcp?key=value-to-withhold-0301"
AUTH_CONFIG = json.dumps(
    {
        "authType": "bearer",
        "token": "value-to-withhold-0302",
        "clientSecret": "value-to-withhold-0303",
    }
)
WITHHELD = (ENDPOINT, "value-to-withhold-0301", "value-to-withhold-0302", "value-to-withhold-0303")
ADMIN_IDENTITY = {"claims": {"cognito:groups": ["Admin"], "email": "ops@example.com"}}


def _logged(caplog: pytest.LogCaptureFixture) -> str:
    return caplog.text + "\n".join(r.getMessage() for r in caplog.records)


def _assert_withheld(logged: str) -> None:
    assert logged, "nothing was logged"
    for value in WITHHELD:
        assert value not in logged
    assert "http://" not in logged and "https://" not in logged
    assert "authType" not in logged


def _call(field: str, table: mock.Mock, **arguments: object) -> dict:
    event = {"info": {"fieldName": field}, "identity": ADMIN_IDENTITY, "arguments": arguments}
    with (
        mock.patch.object(index.dynamodb, "Table", return_value=table),
        mock.patch.object(index, "codebuild") as codebuild,
    ):
        codebuild.start_build.return_value = {"build": {"id": "build-1"}}
        return index.handler(event, None)


@pytest.fixture
def logs(caplog: pytest.LogCaptureFixture) -> pytest.LogCaptureFixture:
    caplog.set_level("DEBUG")
    return caplog


def _remote_install() -> dict:
    return {
        "ServerId": ENDPOINT,
        "Name": ENDPOINT,
        "NpmPackage": ENDPOINT,
        "PackageType": "streamable-http",
        "Transport": ["streamable-http"],
        "ServerUrl": ENDPOINT,
        "RequiresAuth": True,
        "AuthConfig": AUTH_CONFIG,
    }


def test_install_log_lines_omit_endpoints_and_the_auth_config(logs) -> None:
    table = mock.Mock()
    table.query.return_value = {"Items": []}

    result = _call("installMCPServer", table, input=_remote_install())

    assert result["Success"] is True
    logged = _logged(logs)
    _assert_withheld(logged)
    digest = index.lma_admin_audit.reference(ENDPOINT)
    assert f"Stored MCP server config: {digest}" in logged
    assert "'HasAuthConfig': True" in logged and "'HasServerUrl': True" in logged


def test_a_failed_install_logs_the_error_class_not_the_message(logs) -> None:
    table = mock.Mock()
    table.query.return_value = {"Items": []}
    table.put_item.side_effect = RuntimeError(f"{ENDPOINT} {AUTH_CONFIG}")

    result = _call("installMCPServer", table, input=_remote_install())

    assert result["Success"] is False
    logged = _logged(logs)
    _assert_withheld(logged)
    assert "Error installing MCP server (RuntimeError)" in logged


def test_a_rejected_package_logs_the_error_class_not_the_specifier(logs) -> None:
    package = "git+https://example.test/o/r.git?key=value-to-withhold-0301"
    result = _call(
        "installMCPServer",
        mock.Mock(),
        input={"ServerId": "s1", "Name": "Example", "NpmPackage": package, "PackageType": "pypi"},
    )

    assert result["Success"] is False
    logged = _logged(logs)
    _assert_withheld(logged)
    assert "Rejected MCP server package specifier for s1 (ValidationError)" in logged


def test_update_uninstall_and_credentials_log_lines_omit_endpoints_and_credentials(logs) -> None:
    table = mock.Mock()
    table.get_item.return_value = {
        "Item": {"ServerId": ENDPOINT, "Version": "1.0.0", "RequiredAuthType": "bearer"}
    }

    updated = _call("updateMCPServer", table, input={"ServerId": ENDPOINT, "Version": "2.0.0"})
    stored = _call(
        "updateMCPServerCredentials",
        table,
        input={"ServerId": ENDPOINT, "AuthConfig": AUTH_CONFIG},
    )
    removed = _call("uninstallMCPServer", table, serverId=ENDPOINT)

    assert updated["Success"] and stored["Success"] and removed["Success"]
    logged = _logged(logs)
    _assert_withheld(logged)
    digest = index.lma_admin_audit.reference(ENDPOINT)
    for line in (
        f"Updated server {digest} to version 2.0.0",
        f"Stored credentials for MCP server {digest}",
        f"Deleted MCP server: {digest}",
    ):
        assert line in logged


# --- log check: kept identical in oauth_manager/test_oauth_manager.py and
# mcp_server_manager/test_mcp_server_manager.py (a test compares the two) ---
#
# Every log call in each function passes only: text; a count or a presence
# (len, bool); an exception through _error_class or _frames; a request through
# _request_summary; one of the names, keys or attributes below; or an
# identifier through _ref, where the identifier is one of REF_IDENTIFIERS (as a
# variable, attribute, key or .get() key). Anything else, an f-string, or a
# traceback with its message fails test_every_log_call_passes_only_reviewed_values.
# Add to these lists only a value that holds no endpoint URL, credential, auth
# config, token, authorization code, PKCE value, state, client id or secret, or
# provider response body.
LOG_SAFE_CALLS = frozenset({"_error_class", "_frames", "_request_summary", "len", "bool"})
LOG_SAFE_NAMES = frozenset(
    {"ADMIN_GROUP", "ACCOUNT_ID", "account_id", "MAX_SERVERS_PER_ACCOUNT", "build_id"}
)
#: caller["username"] and caller["groups"], in _require_admin.
LOG_SAFE_KEYS = frozenset({"username", "groups"})
#: token_response.status_code, in the OAuth callback.
LOG_SAFE_ATTRIBUTES = frozenset({"status_code"})
#: What _ref may be given: a server's id or name, a provider name, a version, a field name.
REF_IDENTIFIERS = frozenset(
    {
        "server_id",
        "serverId",
        "ServerId",
        "serverName",
        "name",
        "Name",
        "provider",
        "new_version",
        "field_name",
    }
)
LOG_METHODS = frozenset({"debug", "info", "warning", "warn", "error", "critical", "log"})


def _is_identifier(node: ast.AST) -> bool:
    if isinstance(node, ast.Name):
        return node.id in REF_IDENTIFIERS
    if isinstance(node, ast.Attribute):
        return node.attr in REF_IDENTIFIERS
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in REF_IDENTIFIERS
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        return (
            node.func.attr == "get"
            and bool(node.args)
            and isinstance(node.args[0], ast.Constant)
            and node.args[0].value in REF_IDENTIFIERS
        )
    return False


def _log_safe(node: ast.AST) -> bool:
    if isinstance(node, ast.Constant):
        return True
    if isinstance(node, ast.Name):
        return node.id in LOG_SAFE_NAMES
    if isinstance(node, ast.Call):
        if not isinstance(node.func, ast.Name):
            return False
        if node.func.id == "_ref":
            return len(node.args) == 1 and _is_identifier(node.args[0])
        return node.func.id in LOG_SAFE_CALLS
    if isinstance(node, ast.Subscript):
        return isinstance(node.slice, ast.Constant) and node.slice.value in LOG_SAFE_KEYS
    if isinstance(node, ast.Attribute):
        return node.attr in LOG_SAFE_ATTRIBUTES
    if isinstance(node, ast.DictComp):
        # {_ref(r["Name"]): r["Action"] for r in results}: a reference and an outcome.
        return (
            isinstance(node.key, ast.Call)
            and _log_safe(node.key)
            and isinstance(node.value, ast.Subscript)
            and isinstance(node.value.slice, ast.Constant)
            and node.value.slice.value == "Action"
        )
    return False


def unreviewed_log_calls(source: str) -> list:
    """Each log call in ``source`` that passes a value outside the reviewed set."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in {"logger", "LOGGER", "logging"}
        ):
            continue
        method = node.func.attr
        if method == "exception":
            found.append((node.lineno, "exception() logs the message"))
            continue
        if method not in LOG_METHODS:
            continue
        if any(kw.arg in {"exc_info", "stack_info", "extra"} for kw in node.keywords):
            found.append((node.lineno, "exc_info, stack_info or extra"))
        for arg in node.args:
            if not _log_safe(arg):
                found.append((node.lineno, ast.unparse(arg)))
    return found


# --- end of log check ---


@pytest.mark.parametrize("module", ["index.py", "mcp_library.py"])
def test_every_log_call_passes_only_reviewed_values(module: str) -> None:
    source = (Path(__file__).parent / module).read_text(encoding="utf-8")
    assert unreviewed_log_calls(source) == []


@pytest.mark.parametrize(
    "line",
    [
        'logger.info("Install MCP server request: %s", input_data)',
        'logger.info("Install request: %s", {k: v for k, v in input_data.items()})',
        'logger.info(f"Stored MCP server config: {server_id}")',
        'logger.info("Server %s at %s", server_id, server_url)',
        'logger.info("Credentials %s", auth_config)',
        'logger.info("Imported %s", {r["Name"]: r["Action"] for r in results})',
        'logger.error("Import of %s failed: %s", step.name, exc)',
        'logger.exception("Error installing MCP server")',
        'logger.error("Error", exc_info=True)',
        'logger.info("Credentials %s", _ref(auth_config))',
        'logger.info("Endpoint %s", _ref(input_data.get("ServerUrl")))',
        'logger.info("Credentials %s", _ref(item["AuthConfig"]))',
    ],
)
def test_the_log_check_catches_a_log_call_that_passes_an_unreviewed_value(line: str) -> None:
    assert unreviewed_log_calls(line)


def test_a_request_summary_reports_presence_and_references() -> None:
    summary = index._request_summary(
        {**_remote_install(), "Version": "1.0.0", "Unlisted": "value-to-withhold-0304"}
    )
    digest = index.lma_admin_audit.reference(ENDPOINT)
    assert summary == {
        "HasUnlisted": True,
        "ServerId": digest,
        "Name": digest,
        "NpmPackage": digest,
        "PackageType": "streamable-http",
        "Transport": ["streamable-http"],
        "HasServerUrl": True,
        "RequiresAuth": True,
        "HasAuthConfig": True,
        "Version": "1.0.0",
    }


# ---------------------------------------------------------------------------
# Token URLs in a saved AuthConfig (lma_token_endpoint)
# ---------------------------------------------------------------------------

TOKEN_URL = "https://login.example.test/oauth/token"  # nosec B105 - a test endpoint URL


@pytest.fixture(autouse=True)
def resolved(monkeypatch: pytest.MonkeyPatch) -> dict:
    """No DNS: each host resolves to what ``resolved`` maps it to (a public address by default)."""
    import lma_token_endpoint  # pylint: disable=import-error,import-outside-toplevel

    answers: dict = {}
    monkeypatch.setattr(
        lma_token_endpoint,
        "_addresses_of",
        lambda host, _port: set(answers.get(host, {"1.1.1.1"})),
    )
    return answers


def _oauth_auth(auth_type: str, token_url: object) -> str:
    oauth = {"clientId": "c1", "scopes": []}
    if token_url is not None:
        oauth["tokenUrl"] = token_url
    return json.dumps({"authType": auth_type, "oauth": oauth})


REFUSED_STORED_TOKEN_URLS = [
    "http://login.example.test/oauth/token",
    "https://user:pw@login.example.test/oauth/token",  # pragma: allowlist secret
    "https://internal.example.test/oauth/token",  # resolves to a private address below
    "",
]


def _install_with(auth_config: str) -> tuple:
    table = mock.Mock()
    table.query.return_value = {"Items": []}
    item = {
        "ServerId": "remote",
        "Name": "Remote",
        "NpmPackage": "https://server.example.test/mcp",
        "PackageType": "streamable-http",
        "ServerUrl": "https://server.example.test/mcp",
        "RequiresAuth": True,
        "AuthConfig": auth_config,
    }
    return _call("installMCPServer", table, input=item), table


def _save_credentials_with(auth_config: str) -> tuple:
    table = mock.Mock()
    table.get_item.return_value = {"Item": {"ServerId": "remote"}}
    result = _call(
        "updateMCPServerCredentials", table, input={"ServerId": "remote", "AuthConfig": auth_config}
    )
    return result, table


@pytest.mark.parametrize("auth_type", ["oauth_client_credentials", "oauth2"])
@pytest.mark.parametrize("token_url", REFUSED_STORED_TOKEN_URLS)
def test_install_stores_no_auth_config_whose_token_url_is_not_public_https(
    resolved, auth_type, token_url
) -> None:
    resolved["internal.example.test"] = {"10.0.0.5"}
    result, table = _install_with(_oauth_auth(auth_type, token_url))
    assert result["Success"] is False
    assert result["Message"] == index.lma_token_endpoint.TOKEN_URL_HELP
    table.put_item.assert_not_called()


@pytest.mark.parametrize("auth_type", ["oauth_client_credentials", "oauth2"])
@pytest.mark.parametrize("token_url", REFUSED_STORED_TOKEN_URLS)
def test_saved_credentials_refuse_a_token_url_that_is_not_public_https(
    resolved, auth_type, token_url
) -> None:
    resolved["internal.example.test"] = {"10.0.0.5"}
    result, table = _save_credentials_with(_oauth_auth(auth_type, token_url))
    assert result["Success"] is False
    assert result["Message"] == index.lma_token_endpoint.TOKEN_URL_HELP
    table.update_item.assert_not_called()


@pytest.mark.parametrize("auth_type", ["oauth_client_credentials", "oauth2"])
def test_saved_credentials_ask_to_try_again_when_the_token_url_host_does_not_resolve(
    resolved, auth_type
) -> None:
    resolved["login.example.test"] = set()  # the host resolved to no address
    result, table = _save_credentials_with(
        _oauth_auth(auth_type, "https://login.example.test/token")
    )
    assert result["Success"] is False
    assert result["Message"] == index.lma_token_endpoint.TOKEN_URL_UNRESOLVED
    table.update_item.assert_not_called()


def test_client_credentials_without_a_token_url_are_refused(resolved) -> None:
    result, table = _save_credentials_with(_oauth_auth("oauth_client_credentials", None))
    assert result["Success"] is False
    table.update_item.assert_not_called()


@pytest.mark.parametrize(
    "auth_config",
    [
        _oauth_auth("oauth_client_credentials", TOKEN_URL),
        _oauth_auth("oauth2", TOKEN_URL),
        # An oauth2 AuthConfig names its token URL only once the sign-in has stored one.
        _oauth_auth("oauth2", None),
        json.dumps({"authType": "bearer", "token": "t"}),  # nosec B105 - a stub value
    ],
)
def test_an_auth_config_with_a_public_https_token_url_or_none_is_saved(
    resolved, auth_config
) -> None:
    installed, install_table = _install_with(auth_config)
    saved, save_table = _save_credentials_with(auth_config)
    assert installed["Success"] is True and saved["Success"] is True
    install_table.put_item.assert_called_once()
    save_table.update_item.assert_called_once()


# ---------------------------------------------------------------------------
# Remote server endpoints (lma_token_endpoint.validate_server_url_destination)
# ---------------------------------------------------------------------------


def _remote_server(endpoint: str, server_url: str | None = None) -> dict:
    return {
        "ServerId": "remote",
        "Name": "Remote",
        "NpmPackage": endpoint,
        "PackageType": "streamable-http",
        "Transport": ["streamable-http"],
        "ServerUrl": endpoint if server_url is None else server_url,
    }


@pytest.mark.parametrize(
    "endpoint",
    [
        "http://localhost:8080/mcp",
        "http://127.0.0.1/mcp",
        "https://[::1]/mcp",
        "http://169.254.169.254/latest",
        "http://[fd00:ec2::254]/latest",
    ],
)
def test_rejects_server_url_on_loopback_address(resolved, endpoint) -> None:
    # Numeric hosts and localhost name the address they are; no stand-in answer.
    resolved.update({"localhost": {"127.0.0.1"}})
    for host in ("127.0.0.1", "::1", "169.254.169.254", "fd00:ec2::254"):
        resolved[host] = {host}
    table = mock.Mock()
    table.query.return_value = {"Items": []}
    result = _call("installMCPServer", table, input=_remote_server(endpoint))
    assert result["Success"] is False
    assert result["Message"] == index.lma_token_endpoint.SERVER_URL_DESTINATION_HELP
    table.put_item.assert_not_called()


@pytest.mark.parametrize(
    "address", ["127.0.0.1", "169.254.169.254", "fe80::1", "224.0.0.1", "0.0.0.0"]
)
def test_rejects_server_url_resolving_to_link_local_or_other_refused_address(
    resolved, address
) -> None:
    resolved["mcp.internal.example.test"] = {address}
    table = mock.Mock()
    table.query.return_value = {"Items": []}
    result = _call(
        "installMCPServer", table, input=_remote_server("https://mcp.internal.example.test/mcp")
    )
    assert result["Success"] is False
    table.put_item.assert_not_called()


def test_rejects_server_url_field_on_refused_address_when_package_differs(resolved) -> None:
    resolved["mcp.internal.example.test"] = {"169.254.169.254"}
    table = mock.Mock()
    table.query.return_value = {"Items": []}
    result = _call(
        "installMCPServer",
        table,
        input=_remote_server(
            "https://server.example.test/mcp", server_url="https://mcp.internal.example.test/mcp"
        ),
    )
    assert result["Success"] is False
    assert result["Message"] == index.lma_token_endpoint.SERVER_URL_DESTINATION_HELP
    table.put_item.assert_not_called()


@pytest.mark.parametrize(
    "endpoint, answer",
    [
        ("http://mcp.internal.example.test:8080/mcp", {"10.0.0.5"}),
        ("https://mcp.internal.example.test/mcp", {"fd12:3456::1"}),
        ("https://mcp.internal.example.test/mcp", set()),  # resolved again before connecting
    ],
)
def test_accepts_server_url_on_private_or_unresolved_host(resolved, endpoint, answer) -> None:
    resolved["mcp.internal.example.test"] = answer
    table = mock.Mock()
    table.query.return_value = {"Items": []}
    result = _call("installMCPServer", table, input=_remote_server(endpoint))
    assert result["Success"] is True
    assert table.put_item.call_args.kwargs["Item"]["ServerUrl"] == endpoint
