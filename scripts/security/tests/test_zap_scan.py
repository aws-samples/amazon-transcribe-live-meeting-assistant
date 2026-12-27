# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Offline tests of zap_scan.py: the MCP seed, the rules file and the report parsing."""

from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import zap_scan  # noqa: E402

# ── the MCP seed and the options file ──────────────────────────────────────


def test_the_mcp_seed_is_one_post_on_the_endpoint_path() -> None:
    spec = zap_scan.mcp_openapi("https://abc.execute-api.us-west-2.amazonaws.com/prod/mcp")
    assert spec["servers"] == [{"url": "https://abc.execute-api.us-west-2.amazonaws.com"}]
    assert list(spec["paths"]) == ["/prod/mcp"]
    example = spec["paths"]["/prod/mcp"]["post"]["requestBody"]["content"]["application/json"][
        "example"
    ]
    assert example["method"] == "tools/list"


def test_the_options_file_sets_the_header_with_a_replacer_rule() -> None:
    text = zap_scan.options_file("x-api-key", "key-value", {"some.option": "BOTH"})
    lines = text.splitlines()
    assert "replacer.full_list(0).matchtype=REQ_HEADER" in lines
    assert "replacer.full_list(0).matchstr=x-api-key" in lines
    assert "replacer.full_list(0).replacement=key-value" in lines
    assert "some.option=BOTH" in lines


# ── the rules file ─────────────────────────────────────────────────────────


def test_every_rule_line_is_an_id_a_tab_an_action_and_a_tab() -> None:
    """ZAP reads the file as tab-separated: a line with spaces is ignored without a word."""
    rules = [
        line
        for line in zap_scan.RULES_PATH.read_text().splitlines()
        if line.strip() and not line.startswith("#")
    ]
    assert rules
    for line in rules:
        parts = line.split("\t")
        assert (
            len(parts) == 3
            and parts[0].isdigit()
            and parts[1] in ("IGNORE", "WARN", "FAIL", "INFO", "OUTOFSCOPE")
        ), line


def test_ignored_plugins_are_read_from_the_rules_file() -> None:
    ignored = zap_scan.ignored_plugins(zap_scan.RULES_PATH.read_text())
    assert {"10096", "10027"} <= ignored
    assert "10038" not in ignored
    assert zap_scan.ignored_plugins("# 1\tIGNORE\n2\tWARN\t(x)\n3\tignore\t(y)\n") == {"3"}


OTHER = "https://other.example.invalid"
WEB_UI = "https://d111111abcdef8.cloudfront.net"
MCP = "https://abc123.execute-api.us-east-1.amazonaws.com"


def _header_report(*sites: str, plugin: str = "10035") -> dict:
    return {
        "site": [
            {
                "@name": site,
                "alerts": [
                    {
                        "pluginid": plugin,
                        "alert": "Header",
                        "riskcode": "1",
                        "instances": [{"uri": f"{site}/path"}, {"uri": f"{site}/"}],
                    }
                ],
            }
            for site in sites
        ]
    }


def test_an_out_of_scope_rule_drops_the_alert_on_its_host_only() -> None:
    rules = zap_scan.out_of_scope_rules(f"10035\tOUTOFSCOPE\t{OTHER}/\n")
    counts, alerts = zap_scan.parse_report(_header_report(OTHER, WEB_UI, MCP), set(), rules)
    assert counts["Low"] == 2
    assert sorted(a["sampleUrls"][0] for a in alerts) == [
        f"{MCP}/path",
        f"{WEB_UI}/path",
    ]
    assert all(a["instances"] == 2 for a in alerts)
    # Another plugin on that host is still reported.
    counts, _ = zap_scan.parse_report(_header_report(OTHER, plugin="10021"), set(), rules)
    assert counts["Low"] == 1
    # Without the rules nothing is dropped.
    counts, _ = zap_scan.parse_report(_header_report(OTHER, WEB_UI))
    assert counts["Low"] == 2


def test_the_shipped_rules_put_no_host_out_of_scope() -> None:
    assert zap_scan.out_of_scope_rules(zap_scan.RULES_PATH.read_text()) == {}


def test_out_of_scope_lines_are_read_by_plugin_and_for_every_plugin() -> None:
    rules = zap_scan.out_of_scope_rules(
        "# 1\tOUTOFSCOPE\thttps://a/\n2,3\tOUTOFSCOPE\thttps://b/\n*\tOUTOFSCOPE\thttps://c/\n4\tWARN\t(x)\n"
    )
    assert set(rules) == {"2", "3", "*"}
    report = {
        "site": [
            {
                "@name": "https://b",
                "alerts": [{"pluginid": "2", "riskcode": "1", "instances": []}],
            },
            {
                "@name": "https://c",
                "alerts": [
                    {
                        "pluginid": "9",
                        "riskcode": "1",
                        "instances": [{"uri": "https://c/x"}, {"uri": "https://d/x"}],
                    }
                ],
            },
        ]
    }
    counts, alerts = zap_scan.parse_report(report, set(), rules)
    # "https://b" has no trailing slash, so the site URL is kept; one instance of 9 is left.
    assert counts["Low"] == 2
    assert [a["instances"] for a in alerts if a["pluginid"] == "9"] == [1]


# ── reading what ZAP wrote ─────────────────────────────────────────────────


def test_the_rule_tally_is_read_from_zaps_last_line() -> None:
    out = "...\nFAIL-NEW: 0\tFAIL-INPROG: 0\tWARN-NEW: 3\tWARN-INPROG: 0\tINFO: 1\tIGNORE: 2\tPASS: 114\n"
    assert zap_scan.rule_tally(out) == {
        "FAIL-NEW": 0,
        "FAIL-INPROG": 0,
        "WARN-NEW": 3,
        "WARN-INPROG": 0,
        "INFO": 1,
        "IGNORE": 2,
        "PASS": 114,
    }
    assert zap_scan.rule_tally("ZAP did not start") == {}


def _report() -> dict:
    def instances(*uris):
        return [{"uri": u} for u in uris]

    return {
        "site": [
            {
                "alerts": [
                    {
                        "pluginid": "10038",
                        "alert": "Header A",
                        "riskcode": "2",
                        "instances": instances("u1", "u1", "u2", "u3", "u4"),
                    },
                    {
                        "pluginid": "10096",
                        "alert": "Ignored",
                        "riskcode": "0",
                        "instances": instances("u1"),
                    },
                    {
                        "pluginid": "10021",
                        "alert": "Header B",
                        "riskcode": "1",
                        "count": "7",
                        "instances": [],
                    },
                ]
            },
            {
                "alerts": [
                    {
                        "pluginid": "40012",
                        "alert": "High one",
                        "riskcode": "3",
                        "instances": instances("u9"),
                    }
                ]
            },
        ]
    }


def test_alerts_are_counted_by_risk_with_the_ignored_plugins_left_out() -> None:
    counts, alerts = zap_scan.parse_report(_report(), {"10096"})
    assert counts == {"High": 1, "Medium": 1, "Low": 1, "Informational": 0}
    assert [a["name"] for a in alerts] == ["High one", "Header A", "Header B"]
    assert alerts[1]["sampleUrls"] == ["u1", "u2", "u3"]
    assert alerts[1]["instances"] == 5 and alerts[2]["instances"] == 7
    counts, _ = zap_scan.parse_report(_report())
    assert counts["Informational"] == 1


def test_the_summary_shows_counts_and_names_alerts_only_when_asked() -> None:
    ran = zap_scan.ScanResult(
        "web",
        "https://x",
        "passive",
        ran=True,
        counts={"High": 0, "Medium": 2},
        tally={"PASS": 90},
    )
    ran.alerts = [{"risk": "Medium", "name": "Header A", "pluginid": "10038", "instances": 2}]
    skipped = zap_scan.ScanResult("mcp", "", "passive", skipped="the stack has no MCP server")
    text = zap_scan.summary_markdown("LMA-x", [ran, skipped], "now")
    assert "| web | passive | 0 | 2 | 0 | 0 | 90 | web-report.html |" in text
    assert "not run: the stack has no MCP server" in text
    assert "Header A" in text
    assert "Header A" not in zap_scan.summary_markdown(
        "LMA-x", [ran, skipped], "now", show_alerts=False
    )


def test_a_passive_scan_passes_zaps_safe_mode_flag_and_an_active_one_does_not() -> None:
    assert "-S" in zap_scan.common_args("mcp", active=False)
    assert "-S" not in zap_scan.common_args("mcp", active=True)
    # -I: warnings do not fail ZAP's exit status.
    assert "-I" in zap_scan.common_args("web", active=False)
    # zap-baseline.py is passive and refuses -S.
    assert "-S" not in zap_scan.common_args("web", active=False, safe_flag=False)


def test_the_ci_job_and_the_script_use_the_same_pinned_zap_release() -> None:
    import yaml

    job = yaml.safe_load((zap_scan.REPO_ROOT / ".gitlab-ci.yml").read_text())["zap_dast"]
    if "ZAP_DOCKER_IMAGE" not in __import__("os").environ:
        assert job["image"] == zap_scan.ZAP_IMAGE
    assert "@sha256:" in job["image"] and ":stable" not in job["image"]


def test_the_ci_job_runs_by_hand_on_develop_only() -> None:
    import yaml

    job = yaml.safe_load((zap_scan.REPO_ROOT / ".gitlab-ci.yml").read_text())["zap_dast"]
    manual = [r for r in job["rules"] if r.get("when") == "manual"]
    assert manual and all('$CI_COMMIT_BRANCH == "develop"' in r["if"] for r in manual)


def test_the_ci_job_installs_pinned_packages() -> None:
    import yaml

    job = yaml.safe_load((zap_scan.REPO_ROOT / ".gitlab-ci.yml").read_text())["zap_dast"]
    assert "-r scripts/security/requirements-zap-job.txt" in " ".join(job["before_script"])
    path = zap_scan.REPO_ROOT / "scripts/security/requirements-zap-job.txt"
    lines = [line.strip() for line in path.read_text().splitlines()]
    packages = [line for line in lines if line and not line.startswith("#")]
    assert packages and all("==" in line for line in packages)


def test_unknown_targets_are_refused(capsys) -> None:
    with pytest.raises(SystemExit):
        zap_scan.main(["--stack-name", "x", "--targets", "graphql,web"])
    assert "unknown targets" in capsys.readouterr().err


def test_each_scan_in_the_image_gets_its_own_zap_home() -> None:
    docker = zap_scan.zap_options("docker", "mcp", "mcp-options.prop")
    assert docker == "-configfile /zap/wrk/mcp-options.prop"
    local = {t: zap_scan.zap_options("local", t) for t in zap_scan.TARGETS}
    assert all(v.startswith("-dir ") for v in local.values())
    assert len(set(local.values())) == len(zap_scan.TARGETS)


def test_the_targets_are_plain_strings_read_before_any_credential() -> None:
    outputs = {
        "ApplicationCloudfrontEndpoint": "https://d.example.invalid/",
        "MCPServerApiKeyEndpoint": None,
    }
    endpoints = zap_scan.endpoints_of(outputs)
    assert endpoints == zap_scan.Endpoints("https://d.example.invalid/", "")
    assert zap_scan.host_of(endpoints.web) == "d.example.invalid"


def test_the_seed_writers_take_only_the_endpoint(tmp_path) -> None:
    import inspect

    assert list(inspect.signature(zap_scan.write_mcp_seed).parameters) == [
        "workdir",
        "endpoint",
    ]
    assert list(inspect.signature(zap_scan.announce).parameters) == ["target", "mode"]
    zap_scan.write_mcp_seed(tmp_path, "https://abc.example.invalid/prod/mcp")
    assert json.loads((tmp_path / "mcp-openapi.json").read_text())["paths"].keys() == {"/prod/mcp"}


def test_a_counts_only_summary_names_no_alert_and_no_url() -> None:
    ran = zap_scan.ScanResult("web", "d.example.invalid", "passive", ran=True, counts={"Medium": 1})
    ran.alerts = [{"risk": "Medium", "name": "Header A", "pluginid": "1", "instances": 1}]
    ran.reports = ["/x/web-report.html"]
    data = zap_scan.summary_json("LMA-x", "now", "passive", [ran], counts_only=True)
    text = json.dumps(data)
    assert "Header A" not in text and "d.example.invalid" not in text and "web-report" not in text
    assert data["results"][0]["counts"] == {"Medium": 1}
    assert "Header A" in json.dumps(
        zap_scan.summary_json("LMA-x", "now", "passive", [ran], counts_only=False)
    )


def test_the_ci_job_uploads_the_counts_only_summaries_and_nothing_else() -> None:
    import yaml

    job = yaml.safe_load((zap_scan.REPO_ROOT / ".gitlab-ci.yml").read_text())["zap_dast"]
    assert sorted(job["artifacts"]["paths"]) == [
        "zap-reports/*/summary.json",
        "zap-reports/*/summary.md",
    ]
    assert "--counts-only" in " ".join(job["script"])


def test_a_failed_sign_in_deletes_the_scan_user() -> None:
    deleted = []

    class Rbac:
        @staticmethod
        def create_role_users(deployment, stamp, accounts):
            return ["zap-user"]

        @staticmethod
        def sign_in(deployment, user):
            raise RuntimeError("sign-in refused")

        @staticmethod
        def delete_role_users(deployment, users):
            deleted.extend(users)
            return []

    with pytest.raises(RuntimeError):
        zap_scan.ScanCredentials(Rbac, object(), "stamp")
    assert deleted == ["zap-user"]


# ── the REST API and realtime API targets ──────────────────────────────────


def test_the_api_target_has_one_row_per_caller() -> None:
    assert zap_scan.result_rows(["web", "api", "ws"]) == [
        "web",
        "api-admin",
        "api-user",
        "api-participant",
        "api-anonymous",
        "ws",
    ]


def test_the_other_roles_are_made_only_for_the_api_and_ws_targets() -> None:
    assert zap_scan.roles_needed(["web", "mcp"]) == ("Admin",)
    assert zap_scan.roles_needed(["ws"]) == ("Admin", "User", "Participant")
    assert zap_scan.roles_needed(["api"]) == ("Admin", "User", "Participant")


def test_the_api_and_realtime_urls_are_read_from_the_outputs() -> None:
    endpoints = zap_scan.endpoints_of(
        {
            "ApiBaseUrl": "https://r.example.invalid/prod/",
            "RealtimeUrl": "wss://w.example.invalid/live",
        }
    )
    assert endpoints.api == "https://r.example.invalid/prod"
    assert endpoints.realtime == "wss://w.example.invalid/live"
    assert zap_scan.endpoints_of({}).api == ""


def test_the_api_seed_of_a_caller_is_written_by_name(tmp_path) -> None:
    name = zap_scan.write_api_seed(tmp_path, "https://r.example.invalid/prod", "user", False)
    assert name == "api-user-openapi.json"
    document = json.loads((tmp_path / name).read_text())
    assert document["servers"] == [{"url": "https://r.example.invalid/prod"}]
    assert "/op/getCall" in document["paths"]


def test_an_active_api_scan_is_bounded_inside_the_token_lifetime() -> None:
    assert zap_scan.active_options(False) == {}
    minutes = int(zap_scan.active_options(True)["scanner.maxScanDurationInMins"])
    assert 0 < minutes < 60
    # ZAP stops the active scan before its process is stopped.
    assert minutes < zap_scan.api_scan_minutes(active=True)
    assert zap_scan.api_scan_minutes(active=False) == zap_scan.SCAN_MINUTES


def test_the_scan_passes_its_time_allowance_to_zap(monkeypatch, tmp_path) -> None:
    seen = []

    def fake_run(script, args, workdir, runner, minutes):
        seen.append(minutes)
        return 0, ""

    monkeypatch.setattr(zap_scan, "run_zap", fake_run)
    result = zap_scan.ScanResult("api-admin", "", "active")
    zap_scan.scan("api-admin", "zap-api-scan.py", [], tmp_path, "docker", result, set(), minutes=50)
    zap_scan.scan("web", "zap-baseline.py", [], tmp_path, "docker", result, set())
    assert seen == [50, zap_scan.SCAN_MINUTES]


def test_the_ws_checks_are_reported_as_a_target(tmp_path) -> None:
    import ws_probe

    result = zap_scan.ScanResult("ws", "w.example.invalid", "probe")
    checks = [
        ws_probe.Check("held", "High", True, "status 401"),
        ws_probe.Check("not held", "Medium", False, "ack"),
    ]
    zap_scan.ws_result(result, checks, tmp_path)
    assert result.ran and result.counts["Medium"] == 1 and result.counts["High"] == 0
    assert result.tally == {"FAIL-NEW": 0, "WARN-NEW": 1, "PASS": 1}
    assert sorted(Path(p).name for p in result.reports) == [
        "ws-report.json",
        "ws-report.md",
    ]
    data = zap_scan.summary_json("LMA-x", "now", "passive", [result], counts_only=True)
    assert "not held" not in json.dumps(data)


def test_the_scan_accounts_are_made_for_the_asked_roles_and_signed_in_again_on_demand() -> None:
    signed: list[str] = []

    class User:
        def __init__(self, role, name):
            self.role, self.username, self.tokens = role, name, {}

    class Rbac:
        @staticmethod
        def create_role_users(deployment, stamp, accounts):
            return [User(role, label) for label, role in accounts]

        @staticmethod
        def sign_in(deployment, user):
            signed.append(user.role)
            user.tokens = {"id": f"{user.role}-{len(signed)}"}

        @staticmethod
        def delete_role_users(deployment, users):
            return []

    creds = zap_scan.ScanCredentials(Rbac, object(), "s", ("Admin", "User", "Participant"))
    assert creds.roles == ("Admin", "User", "Participant")
    assert creds.id_token == "Admin-1"
    assert creds.fresh_tokens("User")["id"] == "User-4"
    assert creds.close() == []


def test_each_summary_row_names_the_report_its_target_writes() -> None:
    assert zap_scan.report_name("api-user") == "api-user-report.html"
    assert zap_scan.report_name("ws") == "ws-report.md"
    ran = zap_scan.ScanResult("ws", "", "probe", ran=True, counts={}, tally={"PASS": 3})
    assert "| ws-report.md |" in zap_scan.summary_markdown("LMA-x", [ran], "now")
