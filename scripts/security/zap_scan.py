#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""OWASP ZAP scans of a deployed LMA stack: the web UI, the MCP API key endpoint, the REST API and the realtime API.

Four targets; each of the first three is its own ZAP run (official
``ghcr.io/zaproxy/zaproxy`` image):

``web``
    ``zap-baseline.py`` against the CloudFront web UI: spider plus the passive
    rules (security headers, Content-Security-Policy, cookies, caching).
``mcp``
    ``zap-api-scan.py -f openapi`` against the MCP server's API key endpoint,
    seeded with a one-operation OpenAPI document (a JSON-RPC ``tools/list``),
    with a read key a throwaway Admin generates and revokes afterwards.
    Skipped when the stack has no MCP server.
``api``
    ``zap-api-scan.py -f openapi`` against the REST API (``ApiBaseUrl``), once
    per caller: a throwaway Admin, User and Participant, each with its ID token,
    and no credential (rows ``api-admin``, ``api-user``, ``api-participant``,
    ``api-anonymous``). Seeded with an OpenAPI document made from the API's
    specifications (``zap_api.py``): every ``/op/<field>`` the caller may call,
    and for the caller with no credential every field of both routes.
``ws``
    The realtime WebSocket API (``RealtimeUrl``). ZAP's scans send HTTP only,
    so ``ws_probe.py`` runs scripted handshake and frame checks and reports them
    in the same shape: a check that does not hold is an alert at its risk.

**Passive by default.** ZAP's ``-S`` (safe mode) skips the active scan, and the
``api`` seeds of the signed-in callers hold the queries only. ``--active`` sends
attack payloads, and the mutations too, so it is for a throwaway stack only: it
can change and delete that stack's data. ``zap_api.NEVER_SCANNED`` fields (paid
work, accounts, stack-wide settings) are never sent.

**WARN-only.** A finding does not fail the run: the exit status is 0 when every
scan wrote its report, 2 when a scan produced none (the image could not be
pulled, ZAP did not start), 1 when the stack could not be read. Triage rules
are in ``zap-rules.conf`` beside this file.

Reports go to ``scratch/zap-reports/`` (ignored by git): ``<target>-report.html``,
``.json`` and ``.md`` from ZAP, and ``summary.json`` / ``summary.md`` with the
counts per target. The token file is deleted when the scans end.

Usage::

    AWS_PROFILE=default python3 scripts/security/zap_scan.py --stack-name LMA-dev --region us-west-2
    make stacktest-zap STACK=LMA-dev REGION=us-west-2 [ZAP_ACTIVE=1]

See docs/security-testing.md.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlsplit

sys.path.insert(0, str(Path(__file__).resolve().parent))
import ws_probe  # noqa: E402  pylint: disable=wrong-import-position
import zap_api  # noqa: E402  pylint: disable=wrong-import-position

REPO_ROOT = Path(__file__).resolve().parents[2]
INTEG_TESTS = REPO_ROOT / "integ-tests"
RULES_PATH = Path(__file__).resolve().parent / "zap-rules.conf"
DEFAULT_REPORT_DIR = REPO_ROOT / "scratch" / "zap-reports"
# A release, by tag and digest; the zap_dast job in .gitlab-ci.yml uses the same.
ZAP_IMAGE = os.environ.get(
    "ZAP_DOCKER_IMAGE",
    "ghcr.io/zaproxy/zaproxy:2.17.0@sha256:9624669db72f54d86c4b46a7064518bd9bf79d8c61a4c31befa9923489f328af",
)
TARGETS = ("web", "mcp", "api", "ws")
SCAN_MINUTES = 30
# An active scan of one API caller stops after this long, inside the ID token's
# hour, so its requests stay signed in to the end; ZAP's process is given
# api_scan_minutes() in all, which adds the import and passive scan before it.
ACTIVE_SCAN_MINUTES = 40


def api_scan_minutes(active: bool) -> int:
    """The time one api caller's ZAP run is allowed (run_zap adds five minutes to stop)."""
    return ACTIVE_SCAN_MINUTES + 10 if active else SCAN_MINUTES


RISKS = {"3": "High", "2": "Medium", "1": "Low", "0": "Informational"}
TALLY_LABELS = (
    "FAIL-NEW",
    "FAIL-INPROG",
    "WARN-NEW",
    "WARN-INPROG",
    "INFO",
    "IGNORE",
    "PASS",
)


# ── the MCP seed ───────────────────────────────────────────────────────────


def mcp_openapi(endpoint: str) -> dict:
    """A one-operation OpenAPI document for the MCP API key endpoint: a JSON-RPC tools/list."""
    parts = urlsplit(endpoint)
    return {
        "openapi": "3.0.0",
        "info": {
            "title": "LMA MCP server, API key endpoint (ZAP seed)",
            "version": "1.0",
        },
        "servers": [{"url": f"{parts.scheme}://{parts.netloc}"}],
        "paths": {
            parts.path or "/": {
                "post": {
                    "operationId": "mcpJsonRpc",
                    "requestBody": {
                        "required": True,
                        "content": {
                            "application/json": {
                                "schema": {"type": "object"},
                                "example": {
                                    "jsonrpc": "2.0",
                                    "id": 1,
                                    "method": "tools/list",
                                },
                            }
                        },
                    },
                    "responses": {"200": {"description": "JSON-RPC response"}},
                }
            }
        },
    }


def options_file(header: str, value: str, extra: dict[str, str] | None = None) -> str:
    """ZAP -configfile content: a replacer rule that sets ``header`` on every request, and any extra options."""
    lines = [
        "replacer.full_list(0).description=lma-auth",
        "replacer.full_list(0).enabled=true",
        "replacer.full_list(0).matchtype=REQ_HEADER",
        f"replacer.full_list(0).matchstr={header}",
        "replacer.full_list(0).regex=false",
        f"replacer.full_list(0).replacement={value}",
    ]
    lines += [f"{key}={val}" for key, val in (extra or {}).items()]
    return "\n".join(lines) + "\n"


# ── reading what ZAP wrote ─────────────────────────────────────────────────


def rule_tally(stdout: str) -> dict[str, int]:
    """The rule outcome counts ZAP prints last, e.g. ``FAIL-NEW: 0 ... PASS: 114``."""
    tally = {}
    for label in TALLY_LABELS:
        match = re.search(rf"{re.escape(label)}:\s*(\d+)", stdout or "")
        if match:
            tally[label] = int(match.group(1))
    return tally


def ignored_plugins(rules_text: str) -> set[str]:
    """Plugin ids marked IGNORE in a zap-rules.conf (``<id>\\t<action>\\t<comment>``)."""
    ids = set()
    for line in rules_text.splitlines():
        parts = line.strip().split()
        if len(parts) >= 2 and not parts[0].startswith("#") and parts[1].upper() == "IGNORE":
            ids.add(parts[0])
    return ids


def out_of_scope_rules(rules_text: str) -> dict[str, list[re.Pattern]]:
    """URL patterns per plugin id from a zap-rules.conf's OUTOFSCOPE lines (``<id>\\tOUTOFSCOPE\\t<regex>``).

    ZAP reads the same lines: it leaves an alert out of its own pass/warn tally
    when the alert's URL matches the pattern (``re.match``, so from the start of
    the URL), and ``*`` stands for every plugin. Its JSON report keeps the alert,
    so ``parse_report`` applies the patterns too.
    """
    rules: dict[str, list[re.Pattern]] = {}
    for line in rules_text.splitlines():
        if line.startswith("#") or line.count("\t") < 2:
            continue
        key, action, pattern = line.rstrip().split("\t", 2)
        if action == "OUTOFSCOPE":
            for plugin in key.split(","):
                rules.setdefault(plugin.strip(), []).append(re.compile(pattern))
    return rules


def _out_of_scope(plugin: str, url: str, rules: dict[str, list[re.Pattern]]) -> bool:
    return any(p.match(url) for p in rules.get(plugin, []) + rules.get("*", []))


def parse_report(
    report: dict,
    ignore: set[str] | None = None,
    out_of_scope: dict[str, list[re.Pattern]] | None = None,
) -> tuple[dict[str, int], list[dict]]:
    """Alert counts by risk and one entry per alert from a ZAP JSON report.

    The ignored plugins are left out, and so is each instance whose URL an
    OUTOFSCOPE pattern for its plugin matches; an alert with no instance left is
    dropped. An alert listed without instances is judged by its site's URL.
    """
    ignore = ignore or set()
    out_of_scope = out_of_scope or {}
    counts = {"High": 0, "Medium": 0, "Low": 0, "Informational": 0}
    alerts = []
    for site in report.get("site") or []:
        site_url = str(site.get("@name") or "")
        for alert in site.get("alerts") or []:
            plugin = str(alert.get("pluginid", ""))
            if plugin in ignore:
                continue
            instances = alert.get("instances") or []
            if out_of_scope:
                if instances:
                    instances = [
                        i
                        for i in instances
                        if not _out_of_scope(plugin, str(i.get("uri") or site_url), out_of_scope)
                    ]
                    if not instances:
                        continue
                elif _out_of_scope(plugin, site_url, out_of_scope):
                    continue
            risk = RISKS.get(str(alert.get("riskcode", "0")), "Informational")
            counts[risk] += 1
            urls: list[str] = []
            for instance in instances:
                uri = instance.get("uri")
                if uri and uri not in urls:
                    urls.append(uri)
                if len(urls) == 3:
                    break
            alerts.append(
                {
                    "risk": risk,
                    "name": alert.get("alert") or alert.get("name") or "",
                    "pluginid": plugin,
                    "instances": len(instances) or int(alert.get("count") or 0),
                    "sampleUrls": urls,
                }
            )
    order = {"High": 0, "Medium": 1, "Low": 2, "Informational": 3}
    alerts.sort(key=lambda a: (order[a["risk"]], -a["instances"], a["name"]))
    return counts, alerts


@dataclass
class ScanResult:
    target: str
    url: str
    mode: str
    ran: bool = False
    skipped: str = ""
    counts: dict[str, int] = field(default_factory=dict)
    tally: dict[str, int] = field(default_factory=dict)
    alerts: list[dict] = field(default_factory=list)
    reports: list[str] = field(default_factory=list)
    error: str = ""


def report_name(target: str) -> str:
    """The report a summary row points to: ZAP's HTML report, or the ws checks' Markdown."""
    return "ws-report.md" if target == "ws" else f"{target}-report.html"


def summary_markdown(
    stack: str, results: list[ScanResult], when: str, show_alerts: bool = True
) -> str:
    lines = [
        "# LMA ZAP scan",
        "",
        f"Stack `{stack}`, {when}. WARN-only: findings are reported, they do not fail the run.",
        "",
        "| Target | Mode | High | Medium | Low | Info | Rules passed | Report |",
        "|---|---|---|---|---|---|---|---|",
    ]
    for r in results:
        if not r.ran:
            lines.append(
                f"| {r.target} | {r.mode} | - | - | - | - | - | not run: {r.skipped or r.error} |"
            )
            continue
        c = r.counts
        lines.append(
            f"| {r.target} | {r.mode} | {c.get('High', 0)} | {c.get('Medium', 0)} | {c.get('Low', 0)} "
            f"| {c.get('Informational', 0)} | {r.tally.get('PASS', '-')} | {report_name(r.target)} |"
        )
    if show_alerts:
        for r in results:
            if r.alerts:
                lines += ["", f"## {r.target}", ""]
                lines += [
                    f"- [{a['risk']}] {a['name']} (plugin {a['pluginid']}, {a['instances']} instances)"
                    for a in r.alerts
                ]
    return "\n".join(lines) + "\n"


# ── running ZAP ────────────────────────────────────────────────────────────


def zap_on_path() -> bool:
    return shutil.which("zap-api-scan.py") is not None


def run_zap(
    script: str, args: list[str], workdir: Path, runner: str, timeout_minutes: int
) -> tuple[int, str]:
    """Run a ZAP packaged scan with ``workdir`` as its /zap/wrk; (exit status, output)."""
    if runner == "local":
        # Inside the ZAP image (the CI job): the scripts read and write /zap/wrk.
        wrk = Path("/zap/wrk")
        wrk.mkdir(parents=True, exist_ok=True)
        for item in workdir.iterdir():
            shutil.copy(item, wrk / item.name)
        command = [script, *args]
    else:
        command = [
            "docker",
            "run",
            "--rm",
            "-v",
            f"{workdir}:/zap/wrk:rw",
            ZAP_IMAGE,
            script,
            *args,
        ]
    try:
        # ZAP's scripts write their own log to the working directory, so inside the
        # image they run from /zap/wrk, which they can write.
        done = subprocess.run(  # noqa: S603 - fixed program, arguments built here
            command,
            capture_output=True,
            text=True,
            timeout=timeout_minutes * 60 + 300,
            check=False,
            cwd="/zap/wrk" if runner == "local" else None,
        )
        output = (done.stdout or "") + (done.stderr or "")
        status = done.returncode
    except subprocess.TimeoutExpired as expired:
        output, status = f"timed out: {expired}", 124
    if runner == "local":
        for item in Path("/zap/wrk").iterdir():
            if item.name.endswith(("-report.json", "-report.html", "-report.md")):
                shutil.copy(item, workdir / item.name)
    return status, output


def scan(
    target: str,
    script: str,
    args: list[str],
    workdir: Path,
    runner: str,
    result: ScanResult,
    ignore: set[str],
    out_of_scope: dict[str, list[re.Pattern]] | None = None,
    minutes: int = SCAN_MINUTES,
) -> None:
    status, output = run_zap(script, args, workdir, runner, minutes)
    (workdir / f"{target}-zap.log").write_text(output, encoding="utf-8")
    report = workdir / f"{target}-report.json"
    if not report.exists():
        result.error = f"ZAP wrote no report (exit {status}); see {target}-zap.log"
        return
    result.ran = True
    result.tally = rule_tally(output)
    result.counts, result.alerts = parse_report(
        json.loads(report.read_text(encoding="utf-8")), ignore, out_of_scope
    )
    result.reports = sorted(str(p) for p in workdir.glob(f"{target}-report.*"))


def zap_options(runner: str, target: str, config_file: str | None = None) -> str:
    """ZAP's own command-line options (``-z``): the scan's config file, and in the image its own home.

    Run inside the ZAP image, the scans share one user's home, and a second ZAP
    does not start while the first one's home is in use; each Docker run has a
    fresh one.
    """
    parts = [f"-configfile /zap/wrk/{config_file}"] if config_file else []
    if runner == "local":
        parts.append(f"-dir {Path.home() / f'.ZAP-{target}'}")
    return " ".join(parts)


def common_args(target: str, active: bool, safe_flag: bool = True) -> list[str]:
    """Report, rules and time flags; ``-S`` (skip the active scan) unless ``active``.

    zap-baseline.py is passive by definition and has no ``-S``, so the web target
    passes ``safe_flag=False``.
    """
    args = [
        "-J",
        f"{target}-report.json",
        "-r",
        f"{target}-report.html",
        "-w",
        f"{target}-report.md",
        "-I",
    ]
    args += ["-c", "zap-rules.conf", "-T", str(SCAN_MINUTES)]
    if safe_flag and not active:
        args.append("-S")
    return args


# ── the stack ──────────────────────────────────────────────────────────────


def _deployment(stack: str, region: str | None):
    sys.path.insert(0, str(INTEG_TESTS))
    import role_access_probe as rbac  # pylint: disable=import-outside-toplevel

    return rbac, rbac.Deployment.find(stack, region)


@dataclass(frozen=True)
class Endpoints:
    """The URLs the scans target, read from the stack before any credential exists."""

    web: str
    mcp: str  # "" when the stack has no MCP server
    api: str = ""  # the REST API's base URL, with its stage
    realtime: str = ""  # the realtime WebSocket API's URL


def endpoints_of(outputs: dict) -> Endpoints:
    return Endpoints(
        web=str(outputs.get("ApplicationCloudfrontEndpoint") or ""),
        mcp=str(outputs.get("MCPServerApiKeyEndpoint") or ""),
        api=str(outputs.get("ApiBaseUrl") or "").rstrip("/"),
        realtime=str(outputs.get("RealtimeUrl") or "").rstrip("/"),
    )


def result_rows(targets: list[str]) -> list[str]:
    """The summary's rows: the ``api`` target has one per caller."""
    rows: list[str] = []
    for target in targets:
        rows += [f"api-{p}" for p in zap_api.PERSONAS] if target == "api" else [target]
    return rows


def roles_needed(targets: list[str]) -> tuple[str, ...]:
    """The throwaway accounts a run makes: an Admin always (the MCP key), the other roles for api and ws."""
    if "api" in targets or "ws" in targets:
        return ("Admin", "User", "Participant")
    return ("Admin",)


def write_api_seed(workdir: Path, base_url: str, persona: str, active: bool) -> str:
    name = f"api-{persona}-openapi.json"
    document = zap_api.openapi(base_url, persona, include_mutations=active)
    (workdir / name).write_text(json.dumps(document), encoding="utf-8")
    return name


def active_options(active: bool) -> dict[str, str]:
    return {"scanner.maxScanDurationInMins": str(ACTIVE_SCAN_MINUTES)} if active else {}


def ws_result(result: "ScanResult", checks: list, workdir: Path) -> None:
    """The ws probe's checks as a target's result, and its reports beside ZAP's."""
    (workdir / "ws-report.json").write_text(
        json.dumps(ws_probe.report_json(checks), indent=2) + "\n", encoding="utf-8"
    )
    (workdir / "ws-report.md").write_text(ws_probe.report_markdown(checks), encoding="utf-8")
    result.ran = True
    result.counts = ws_probe.counts_of(checks)
    result.tally = ws_probe.tally_of(checks)
    result.alerts = ws_probe.alerts_of(checks)
    result.reports = sorted(str(p) for p in workdir.glob("ws-report.*"))


def host_of(url: str) -> str:
    return urlsplit(url).netloc


class ScanCredentials:
    """The throwaway accounts (an Admin, and the other roles when asked), their tokens and the Admin's MCP key.

    Kept apart from everything the run writes or prints: only
    ``write_secret_options`` and the ws probe receive a value from it, and
    ``close`` revokes the key and deletes the users.
    """

    def __init__(self, rbac, deployment, stamp: str, roles: tuple[str, ...] = ("Admin",)):
        self._rbac = rbac
        self._deployment = deployment
        accounts = tuple(
            (f"zap{role.lower()}" if role != "Admin" else "zap", role) for role in roles
        )
        self._users = rbac.create_role_users(deployment, stamp, accounts)
        self._key_prefix = ""
        try:
            for user in self._users:
                rbac.sign_in(deployment, user)
        except Exception:
            # The caller holds no object to close yet, so the users are deleted here.
            rbac.delete_role_users(deployment, self._users)
            raise

    def _user(self, role: str):
        return next(u for u in self._users if u.role == role)

    @property
    def id_token(self) -> str:
        return self._user("Admin").tokens["id"]

    def fresh_tokens(self, role: str) -> dict:
        """The role's tokens from a new sign-in, so a long run's later scans are signed in for their hour."""
        user = self._user(role)
        self._rbac.sign_in(self._deployment, user)
        return user.tokens

    @property
    def roles(self) -> tuple[str, ...]:
        return tuple(u.role for u in self._users)

    def mcp_key(self) -> str:
        """A read-scope MCP API key of the Admin's (revoked by ``close``); "" when none was issued."""
        sys.path.insert(0, str(INTEG_TESTS))
        import security_access_probe as sap  # pylint: disable=import-outside-toplevel

        _, body = sap.as_user(
            self._deployment, self._user("Admin"), sap.GENERATE_KEY, {"s": "read"}
        )
        generated = (body.get("data") or {}).get("generateMCPApiKey") or {}
        self._key_prefix = generated.get("keyPrefix") or ""
        return generated.get("keyValue") or ""

    def close(self) -> list[str]:
        """Revoke the key and delete the user; the usernames that could not be deleted."""
        if self._key_prefix:
            sys.path.insert(0, str(INTEG_TESTS))
            import security_access_probe as sap  # pylint: disable=import-outside-toplevel

            sap.as_user(
                self._deployment,
                self._user("Admin"),
                sap.REVOKE_KEY,
                {"p": self._key_prefix},
            )
        return self._rbac.delete_role_users(self._deployment, self._users)


def write_mcp_seed(workdir: Path, endpoint: str) -> None:
    (workdir / "mcp-openapi.json").write_text(json.dumps(mcp_openapi(endpoint)), encoding="utf-8")


def write_secret_options(path: Path, header: str, value: str, extra: dict | None = None) -> Path:
    """The ZAP config file that carries a credential; the caller deletes it when the scans end."""
    path.write_text(options_file(header, value, extra), encoding="utf-8")
    return path


def announce(target: str, mode: str) -> None:
    print(f"ZAP {target} ({mode})", flush=True)


def summary_json(
    stack: str, when: str, mode: str, results: list[ScanResult], counts_only: bool
) -> dict:
    """The run's summary; with ``counts_only`` no alert names and no URLs."""
    rows = []
    for r in results:
        row = dict(r.__dict__)
        if counts_only:
            row.pop("alerts", None)
            row.pop("url", None)
            row.pop("reports", None)
        rows.append(row)
    return {
        "stack": stack,
        "generatedAt": when,
        "mode": mode,
        "countsOnly": counts_only,
        "results": rows,
    }


def main(argv: list[str] | None = None) -> int:  # noqa: C901 - one linear procedure
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--stack-name", required=True)
    parser.add_argument(
        "--region",
        default=os.environ.get("AWS_REGION") or os.environ.get("AWS_DEFAULT_REGION"),
    )
    parser.add_argument(
        "--targets",
        default=",".join(TARGETS),
        help="comma-separated: web, mcp, api, ws",
    )
    parser.add_argument(
        "--active",
        action="store_true",
        help="run ZAP's active scan: for a throwaway stack only, it sends attack payloads",
    )
    parser.add_argument(
        "--report-dir",
        default=os.environ.get("LMA_ZAP_REPORT_DIR") or str(DEFAULT_REPORT_DIR),
    )
    parser.add_argument("--runner", choices=("auto", "docker", "local"), default="auto")
    parser.add_argument(
        "--counts-only",
        action="store_true",
        help="counts only, in the output and in summary.md and summary.json (for a CI job)",
    )
    args = parser.parse_args(argv)
    targets = [t.strip() for t in args.targets.split(",") if t.strip()]
    unknown = set(targets) - set(TARGETS)
    if unknown:
        parser.error(f"unknown targets {sorted(unknown)}")
    runner = args.runner if args.runner != "auto" else ("local" if zap_on_path() else "docker")
    if runner == "docker" and shutil.which("docker") is None:
        print(
            "docker is not on PATH, and ZAP's scripts are not either; nothing to scan with.",
            file=sys.stderr,
        )
        return 2
    mode = "active" if args.active else "passive"
    if args.active:
        print(
            "ACTIVE scan: ZAP sends attack payloads to this stack's endpoints. "
            "Use it on a throwaway stack only.",
            file=sys.stderr,
        )

    try:
        rbac, deployment = _deployment(args.stack_name, args.region)
        endpoints = endpoints_of(deployment.outputs)
    except Exception as error:  # noqa: BLE001 - reported, exit 1
        print(
            f"could not read stack {args.stack_name}: {type(error).__name__}",
            file=sys.stderr,
        )
        return 1

    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    report_dir = Path(args.report_dir)
    workdir = report_dir / stamp
    workdir.mkdir(parents=True, exist_ok=True)
    # The ZAP image runs as its own non-root user, which must write the reports here.
    os.chmod(workdir, 0o777)  # nosec B103 - a per-run report folder in an ignored scratch directory
    shutil.copy(RULES_PATH, workdir / "zap-rules.conf")
    rules_text = RULES_PATH.read_text(encoding="utf-8")
    ignore = ignored_plugins(rules_text)
    out_of_scope = out_of_scope_rules(rules_text)

    results = {t: ScanResult(t, "", mode) for t in result_rows(targets)}
    secrets_written: list[Path] = []
    credentials: ScanCredentials | None = None
    try:
        credentials = ScanCredentials(rbac, deployment, stamp, roles_needed(targets))

        if "web" in results:
            result = results["web"]
            result.mode = "passive"
            result.url = host_of(endpoints.web)
            announce("web", "passive baseline")
            scan(
                "web",
                "zap-baseline.py",
                [
                    "-t",
                    endpoints.web,
                    "-m",
                    "2",
                    *(["-z", zap_options(runner, "web")] if runner == "local" else []),
                    *common_args("web", False, safe_flag=False),
                ],
                workdir,
                runner,
                result,
                ignore,
                out_of_scope,
            )

        if "mcp" in results:
            result = results["mcp"]
            if not endpoints.mcp:
                result.skipped = "the stack has no MCP server (EnableMCP=false)"
            else:
                result.url = host_of(endpoints.mcp)
                key = credentials.mcp_key()
                if not key:
                    result.error = "could not generate an MCP API key"
                else:
                    write_mcp_seed(workdir, endpoints.mcp)
                    secrets_written.append(
                        write_secret_options(workdir / "mcp-options.prop", "x-api-key", key)
                    )
                    announce("mcp", mode)
                    scan(
                        "mcp",
                        "zap-api-scan.py",
                        [
                            "-t",
                            "/zap/wrk/mcp-openapi.json",
                            "-f",
                            "openapi",
                            "-z",
                            zap_options(runner, "mcp", "mcp-options.prop"),
                            *common_args("mcp", args.active),
                        ],
                        workdir,
                        runner,
                        result,
                        ignore,
                        out_of_scope,
                    )

        if "api" in targets:
            for persona, role in zap_api.PERSONAS.items():
                row = f"api-{persona}"
                result = results[row]
                if not endpoints.api:
                    result.skipped = "the stack has no REST API (no ApiBaseUrl output)"
                    continue
                result.url = host_of(endpoints.api)
                seed = write_api_seed(workdir, endpoints.api, persona, args.active)
                config = None
                if role:
                    token = credentials.fresh_tokens(role)["id"]
                    config = f"{row}-options.prop"
                    secrets_written.append(
                        write_secret_options(
                            workdir / config,
                            "Authorization",
                            token,
                            active_options(args.active),
                        )
                    )
                elif args.active:
                    config = f"{row}-options.prop"
                    (workdir / config).write_text(
                        "\n".join(f"{k}={v}" for k, v in active_options(True).items()) + "\n",
                        encoding="utf-8",
                    )
                announce(row, mode)
                options = zap_options(runner, row, config)
                scan(
                    row,
                    "zap-api-scan.py",
                    [
                        "-t",
                        f"/zap/wrk/{seed}",
                        "-f",
                        "openapi",
                        *(["-z", options] if options else []),
                        *common_args(row, args.active),
                    ],
                    workdir,
                    runner,
                    result,
                    ignore,
                    out_of_scope,
                    minutes=api_scan_minutes(args.active),
                )

        if "ws" in results:
            result = results["ws"]
            if not endpoints.realtime:
                result.skipped = "the stack has no realtime API (no RealtimeUrl output)"
            else:
                result.url = host_of(endpoints.realtime)
                result.mode = "probe"
                announce("ws", "scripted checks")
                tokens = {role: credentials.fresh_tokens(role) for role in credentials.roles}
                try:
                    ws_result(result, ws_probe.run(endpoints.realtime, tokens), workdir)
                except Exception as error:  # noqa: BLE001 - reported as no report, exit 2
                    result.error = f"the realtime checks did not run ({type(error).__name__})"
    finally:
        for path in secrets_written:
            path.unlink(missing_ok=True)
            if runner == "local":
                Path("/zap/wrk", path.name).unlink(missing_ok=True)
        left = credentials.close() if credentials is not None else []
        if left:
            print(f"could not delete {len(left)} temporary user(s)", file=sys.stderr)

    when = datetime.now(timezone.utc).isoformat(timespec="seconds")
    ordered = list(results.values())
    summary = summary_json(args.stack_name, when, mode, ordered, args.counts_only)
    (workdir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    markdown = summary_markdown(args.stack_name, ordered, when, show_alerts=not args.counts_only)
    (workdir / "summary.md").write_text(markdown, encoding="utf-8")
    latest = report_dir / "latest"
    if latest.is_symlink() or latest.exists():
        latest.unlink()
    latest.symlink_to(workdir.name)

    print(markdown)
    print(f"Reports: {workdir}")
    missing = [r.target for r in ordered if not r.ran and not r.skipped]
    if missing:
        print(f"no report from: {', '.join(missing)}", file=sys.stderr)
        return 2
    return 0


if __name__ == "__main__":
    sys.exit(main())
