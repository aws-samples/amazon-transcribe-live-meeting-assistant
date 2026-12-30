# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Tests for the CI step selection in ``changed_areas.py``.

Three groups:

* the selection itself — the cases the rules exist for, and the fail-safe ones
  (unknown paths, shared configuration, an empty list, a diff that cannot be computed);
* the cross-suite reads — a file one suite's tests read from another area must run
  that suite, and both sides of every copy held in sync by a contract test must run
  the test that compares them;
* the two CI configurations — every gated step names a real selection key, every key
  is used, a missing selection runs the step, and both platforms call this script.
"""

from __future__ import annotations

import importlib.util
import re
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

HERE = Path(__file__).resolve().parent
REPO_ROOT = HERE.parents[1]
CODE_CHECKS = REPO_ROOT / ".github" / "workflows" / "code-checks.yml"
GITLAB_CI = REPO_ROOT / ".gitlab-ci.yml"


def _load():
    spec = importlib.util.spec_from_file_location("changed_areas", HERE / "changed_areas.py")
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules["changed_areas"] = module
    spec.loader.exec_module(module)
    return module


ca = _load()

#: The steps a documentation-only change runs: the three cheap Python suites that read
#: documentation pages.
DOC_READERS = {"ai_stack", "pr_review", "demo_recorder"}

#: The solution profile's step, which also runs for a page the profile cites as
#: evidence. Seconds.
PROFILE = "solution_profile"


def ran(paths: list[str]) -> set[str]:
    selection = ca.select(paths)
    assert not selection.full, selection.reason
    return {key for key, run in selection.steps.items() if run}


def header_check(path: str) -> set[str]:
    """The step a source file runs for the licence header check in scripts/tests."""
    return {"demo_recorder"} if Path(path).suffix in ca.LICENCE_HEADER_SUFFIXES else set()


def areas_beyond_header_check(path: str) -> set[str]:
    return set(ca.areas_for(path)) - {"licence_headers"}


# --- the selection ------------------------------------------------------------------


@pytest.mark.parametrize(
    "paths",
    [
        ["CHANGELOG.md"],
        ["docs/configuration-guide.md", "CHANGELOG.md"],
        ["images/diagram.png", "README.md", "lma-ai-stack/README.md"],
        ["docs-site/src/content/docs/index.mdx", "threat-modeling/README.md"],
        ["docs-site/src/assets/logo-dark.svg", "docs-site/public/videos/demo.mp4"],
    ],
)
def test_a_documentation_change_runs_only_the_suites_that_read_documentation(paths) -> None:
    assert ca.docs_only(paths)
    steps = ran(paths)
    assert steps <= DOC_READERS | {"vp_template", PROFILE}, steps
    assert {"pr_review", "ai_stack"} <= steps


def test_a_changelog_only_change_runs_nothing_heavy() -> None:
    # The profile's changes.yaml is checked against the CHANGELOG's latest releases.
    assert ran(["CHANGELOG.md"]) == DOC_READERS | {PROFILE}


@pytest.mark.parametrize(
    "path",
    [
        ".github/workflows/code-checks.yml",
        ".github/workflows/ai-pr-review.yml",
        ".gitlab-ci.yml",
        "scripts/ci/changed_areas.py",
        "Makefile",
        ".nvmrc",
        "VERSION",
        "package-lock.json",
        "lma-ai-stack/pyproject.toml",
        "lma-ai-stack/conftest.py",
        "scripts/testing/no_real_aws.py",
    ],
)
def test_shared_configuration_runs_every_check(path: str) -> None:
    selection = ca.select(["CHANGELOG.md", path])
    assert selection.full, f"{path} must run every check"
    assert all(selection.steps.values())


def test_an_unclassified_path_runs_every_check() -> None:
    selection = ca.select(["docs/INDEX.md", "a-new-top-level-dir/thing.py"])
    assert selection.full
    assert "unknown" in selection.reason
    assert selection.areas["unknown"] == ["a-new-top-level-dir/thing.py"]


def test_an_empty_file_list_runs_every_check() -> None:
    assert ca.select([]).full
    assert ca.select(["", "  "]).full


def test_a_full_run_by_request_runs_every_check() -> None:
    selection = ca.select(None, full_reason="a push to develop")
    assert selection.full and all(selection.steps.values())
    assert selection.reason == "a push to develop"


def test_a_ui_change_does_not_run_the_other_stacks() -> None:
    steps = ran(["lma-ai-stack/source/ui/src/components/call-panel/CallPanel.jsx"])
    assert "ui" in steps and "ai_stack" in steps
    assert not steps & {"vp", "transcriber", "browser_extension", "asr", "typescript", "cfn_lint"}


def test_a_vp_backend_change_runs_the_vp_suites_and_not_the_ui() -> None:
    steps = ran(["lma-virtual-participant-stack/backend/src/teams.ts"])
    assert {"vp", "typescript", "vp_template", "ai_stack"} <= steps
    assert not steps & {"ui", "browser_extension", "asr", "lambdas"}


def test_a_layer_change_runs_every_lambda_suite_and_the_static_tests() -> None:
    steps = ran(["lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/codec.py"])
    assert {"lambdas", "python_lint", "ai_stack"} <= steps
    assert not steps & {"ui", "vp", "transcriber", "browser_extension"}


def test_the_sdk_and_cli_run_their_dependants() -> None:
    steps = ran(["lib/lma_sdk/lma_sdk/client.py"])
    assert {"sdk_cli", "ai_stack", "vp_template", "integ_plumbing"} <= steps


def test_a_template_change_runs_cfn_lint_and_the_template_readers() -> None:
    steps = ran(["lma-main.yaml"])
    assert {"cfn_lint", "ai_stack", "vp_template", "sdk_cli", "asr", "lambdas"} <= steps
    assert "ui" not in steps


@pytest.mark.parametrize(
    "path",
    [
        "lma-ai-stack/deployment/lma-ai-stack.yaml",
        "lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml",
    ],
)
def test_an_ai_stack_template_change_runs_the_resource_budget_and_cfn_lint(path: str) -> None:
    """The AI stack static tests include test_resource_budget.py, which counts each
    AI stack template's resources after the SAM transform, and the VP template
    tests read both templates through the AI stack tests' helper."""
    assert {"cfn_lint", "ai_stack", "vp_template"} <= ran([path])


@pytest.mark.parametrize(
    "path",
    [
        "lma-browser-extension-stack/src/App.tsx",
        "lma-browser-extension-stack/e2e/fixtures/meeting.html",
    ],
)
def test_the_browser_extension_runs_alone(path: str) -> None:
    # With the ARN partition check, which reads its TypeScript (and costs seconds).
    assert ran([path]) - {"arn_partitions"} == {"browser_extension"} | header_check(path)


@pytest.mark.parametrize(
    "path",
    [
        "lma-browser-extension-stack/e2e/test_extension_smoke.py",
        "lma-browser-extension-stack/e2e/extension_browser.py",
    ],
)
def test_the_extension_e2e_python_is_linted(path: str) -> None:
    # PYTHON_LINT_PATHS in the Makefile includes lma-browser-extension-stack/e2e.
    assert {"browser_extension", "python_lint"} <= ran([path])


@pytest.mark.parametrize(
    "path",
    [
        "lma-main.yaml",
        "lma-cognito-stack/deployment/lma-cognito-stack.yaml",
        "lma-chat-button-config-stack/deployment/chat-button-config.yaml",
        "lma-ai-stack/source/lambda_functions/mcp_api_key_authorizer/index.py",
        "lma-virtual-participant-stack/lambda_functions/microvm_launcher/index.py",
        "lma-asr-microvm-stack/lambda_functions/asr_launcher/index.py",
        "lma-virtual-participant-stack/backend/src/lma-api.ts",
        "lib/lma_sdk/lma_sdk/operations/virtual_participant.py",
        "scripts/local/api_server.py",
        # Code in an area no other step reads is still checked.
        "scripts/coverage_report.py",
        "scripts/srt/run.py",
        "utilities/some-new-tool/main.py",
        "lma-ai-stack/source/lambda_functions/backfill_gsi_attributes/statemachine.asl.json",
        "lma-asr-microvm-stack/template.yaml",
        "lma-desktop-capture-app-stack/template.yaml",
        "iam-roles/cloudformation-management/LMA-Cloudformation-Service-Role.yaml",
        "scripts/security/continuum/continuum-proxy.yml",
        "scripts/pr_review/cfn/github-oidc-review-role.yaml",
        "scripts/ci/cfn/remote-runner.yml",
    ],
)
def test_a_template_or_code_change_runs_the_arn_partition_check(path: str) -> None:
    assert "arn_partitions" in ran([path])


def test_the_selection_reads_the_code_suffixes_the_partition_check_reads() -> None:
    import check_arn_partitions as cap

    assert set(ca.PARTITION_CODE_SUFFIXES) == set(cap.PYTHON_SUFFIXES + cap.SCRIPT_SUFFIXES)


def test_a_readme_change_does_not_run_the_arn_partition_check() -> None:
    # README.md is read by the VP template tests, but not by the partition check.
    assert "arn_partitions" not in ran(["README.md", "docs/configuration-guide.md"])


def test_the_extension_manifest_also_runs_the_sdk_publish_tests() -> None:
    # The SDK's publish tests read the manifest's version tokens.
    assert {"browser_extension", "sdk_cli"} <= ran(
        ["lma-browser-extension-stack/public/manifest.json"]
    )


def test_the_sdk_publish_mapping_runs_the_extension_smoke_test() -> None:
    # The smoke test stages the manifest version with chrome_extension_version.
    assert "browser_extension" in ran(["lib/lma_sdk/lma_sdk/_core/publish.py"])


def test_the_ui_routes_run_the_integration_plumbing_tests() -> None:
    # test_ci_plumbing.py holds the Stream page probe's route to STREAM_AUDIO_PATH.
    assert "integ_plumbing" in ran(["lma-ai-stack/source/ui/src/routes/constants.js"])


def test_the_key_frame_sampler_runs_the_integration_plumbing_tests() -> None:
    # test_ci_plumbing.py holds the Stream page probe's slides to the key frame detector.
    areas = ran(["lma-websocket-transcriber-stack/source/app/src/videokeyframes.ts"])
    assert {"integ_plumbing", "transcriber"} <= areas


def test_the_extension_e2e_helper_runs_the_integration_plumbing_tests() -> None:
    # test_ci_plumbing.py imports browser_extension_probe, which imports extension_browser.
    assert "integ_plumbing" in ran(["lma-browser-extension-stack/e2e/extension_browser.py"])


def test_the_public_publish_module_runs_the_extension_smoke_test() -> None:
    # extension_browser.py imports chrome_extension_version from it.
    assert "browser_extension" in ran(["lib/lma_sdk/lma_sdk/operations/publish.py"])


def test_the_cognito_template_runs_the_extension_smoke_test() -> None:
    # The smoke test holds the extension id to the template's sign-in callback.
    assert {"browser_extension", "cfn_lint"} <= ran(
        ["lma-cognito-stack/deployment/lma-cognito-stack.yaml"]
    )


@pytest.mark.parametrize(
    ("path", "job"),
    [
        ("lma-desktop-capture-app-stack/source/windows/Engine/SelfTest.cs", "desktop_windows"),
        ("lma-desktop-capture-app-stack/source/windows/build-windows.ps1", "desktop_windows"),
        (
            "lma-desktop-capture-app-stack/source/windows/LMACaptureClient.Windows.csproj",
            "desktop_windows",
        ),
        ("lma-desktop-capture-app-stack/source/windows/lma-config.json", "desktop_windows"),
        (
            "lma-desktop-capture-app-stack/source/macos/Sources/LMACaptureClient/SRP.swift",
            "desktop_macos",
        ),
        ("lma-desktop-capture-app-stack/source/macos/make-app.sh", "desktop_macos"),
        ("lma-desktop-capture-app-stack/source/macos/Package.swift", "desktop_macos"),
        ("lma-desktop-capture-app-stack/source/macos/Info.plist", "desktop_macos"),
    ],
)
def test_a_desktop_client_change_runs_only_that_clients_job(path: str, job: str) -> None:
    assert ran([path]) == {job} | header_check(path)


def test_a_desktop_client_readme_is_documentation() -> None:
    path = "lma-desktop-capture-app-stack/source/macos/README.md"
    assert ca.docs_only([path])
    assert not ran([path]) & {"desktop_windows", "desktop_macos"}


def test_the_desktop_app_template_runs_the_template_checks_not_the_clients() -> None:
    steps = ran(["lma-desktop-capture-app-stack/template.yaml"])
    assert "cfn_lint" in steps
    assert not steps & {"desktop_windows", "desktop_macos"}


def test_an_unclassified_desktop_app_path_runs_every_check() -> None:
    assert ca.select(["lma-desktop-capture-app-stack/source/linux/main.c"]).full


def test_files_no_step_covers_run_nothing() -> None:
    assert ran(["pypi-placeholder-packages/lma-sdk/README.txt"]) == set()


def test_utilities_run_only_the_static_tests_that_scan_them() -> None:
    # ...and the ARN partition check, which reads every Python file.
    path = "utilities/websocket-server-mock/x.py"
    assert ran([path]) == {"ai_stack", "arn_partitions"} | header_check(path)


@pytest.mark.parametrize(
    "path",
    [
        "docs-site/package.json",
        "docs-site/package-lock.json",
        "docs-site/setup.sh",
        "docs-site/add-frontmatter.sh",
        "docs-site/sync-sidebar.mjs",
        "docs-site/astro.config.mjs",
        "docs-site/plugins/remark-github-video.mjs",
        "docs-site/src/content.config.ts",
    ],
)
def test_the_docs_site_build_is_not_documentation(path: str) -> None:
    # No step builds or tests the docs site, so its build files run every check.
    assert ca.primary_area(path) == ("docs_site",)
    assert not ca.docs_only([path])
    selection = ca.select(["CHANGELOG.md", path])
    assert selection.full and "docs_site" in selection.reason


def test_a_load_simulator_change_runs_its_tests_and_the_static_scan_of_utilities() -> None:
    path = "utilities/load-simulator/lma_load/cli.py"
    assert ran([path]) == {
        "load_simulator",
        "ai_stack",
        "arn_partitions",
    } | header_check(path)


def test_a_rename_out_of_an_area_counts_against_both_areas() -> None:
    # changed_files passes --no-renames, so a move lists both paths.
    areas = ca.classify(["docs/x.md", "lma-ai-stack/source/ui/src/x.md"])
    assert {"docs", "ui"} <= areas.keys()


def test_docs_only_is_decided_by_the_primary_area() -> None:
    # It also runs the VP tests, which read it, but it is still documentation.
    assert ca.docs_only(["docs/virtual-participant.md"])
    assert not ca.docs_only(["docs/x.md", "lma-ai-stack/source/ui/src/App.jsx"])
    assert not ca.docs_only(["CLAUDE.md"]), "instruction files are not documentation"
    assert not ca.docs_only(
        ["lma-llm-template-setup-stack/source/lambda_functions/TroubleshootingAgentSystemPrompt.md"]
    ), "a prompt shipped by a stack is code, whatever its extension"


@pytest.mark.parametrize(
    "path",
    [
        "CLAUDE.md",
        "AGENTS.md",
        "docs/CLAUDE.md",
        "docs-site/AGENTS.md",
        "lma-ai-stack/source/ui/CLAUDE.md",
        ".claude/skills/pr-review/SKILL.md",
        ".claude/skills/pr-review-ci/SKILL.md",
        ".claude/skills/x/README.md",
        ".claude/skills/x/SKILL.md",
        ".claude/settings.json",
        ".claude/agents/reviewer.md",
        "docs/.claude/skills/x.md",
    ],
)
def test_an_instruction_file_is_never_documentation(path: str) -> None:
    assert ca.is_instruction_path(path)
    assert ca.primary_area(path) == ("agent_instructions",)
    assert not ca.docs_only([path])
    assert not ca.docs_only(["CHANGELOG.md", path])
    # The suites that read the instruction files run.
    assert {"pr_review", "demo_recorder"} <= ran([path])


def test_the_review_harness_is_never_documentation() -> None:
    assert ca.primary_area("scripts/pr_review/README.md") == ("pr_review",)
    assert not ca.docs_only(["scripts/pr_review/README.md"])
    assert "pr_review" in ran(["scripts/pr_review/README.md"])


def test_docs_only_refuses_an_instruction_path_whatever_its_rule() -> None:
    # Even if a documentation rule were reordered above the instruction rules.
    rules = ca.PRIMARY_RULES
    try:
        ca.PRIMARY_RULES = ca._rules(("**", "docs"))
        assert ca.docs_only(["docs/x.md"])
        assert not ca.docs_only(["docs/CLAUDE.md"])
        assert not ca.docs_only([".claude/skills/x/README.md"])
    finally:
        ca.PRIMARY_RULES = rules


# --- cross-suite reads and copies held in sync ----------------------------------------


@pytest.mark.parametrize(
    ("path", "reader"),
    [
        # The transcriber compares its detector with the VP's copy.
        ("lma-virtual-participant-stack/backend/src/keyframe-detector.ts", "transcriber"),
        # The skills manager's tests import the Amazon Quick skills pack's skills.
        ("amazon-quick-desktop-skills-pack/skills/lma-live-coach.md", "lambdas"),
        ("lma-websocket-transcriber-stack/source/app/src/videokeyframes.ts", "transcriber"),
        # The extension holds its copy of the page's screen video module to the original.
        ("lma-ai-stack/source/ui/src/components/stream-audio/screen-video.js", "browser_extension"),
        # The integration plumbing tests hold the Stream page probe's route to the UI's.
        ("lma-ai-stack/source/ui/src/routes/constants.js", "integ_plumbing"),
        # The call event processor holds its chat attachment types to the VP's.
        ("lma-virtual-participant-stack/backend/src/chat-attachments.ts", "lambdas"),
        # The consent evidence verifier holds its built-in replies to the VP's matcher.
        ("lma-virtual-participant-stack/backend/src/consent-matcher.ts", "lambdas"),
        # configuration-store.ts: both TypeScript copies and the Python half are held
        # together by lma-ai-stack/test/test_configuration_store_contract.py.
        (
            "lma-websocket-transcriber-stack/source/app/src/config/configuration-store.ts",
            "ai_stack",
        ),
        ("lma-virtual-participant-stack/backend/src/config/configuration-store.ts", "ai_stack"),
        ("lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/store.py", "ai_stack"),
        # key_in_folder copies (test_key_in_folder_copies_agree.py) and bedrock_compat
        # copies (test_bedrock_compat.py), including the meeting-assist one.
        ("lma-ai-stack/source/lambda_functions/video_keyframes_resolver/index.py", "ai_stack"),
        ("lma-ai-stack/source/lambda_functions/consent_evidence_verifier/index.py", "ai_stack"),
        ("lma-meetingassist-setup-stack/src/bedrock_compat.py", "ai_stack"),
        # The layer's speaker-mode rules and their UI copy.
        ("lma-ai-stack/source/ui/src/components/common/speaker-mode-rules.json", "lambdas"),
        ("lma-ai-stack/source/ui/src/graphql/queries/onUpdateCall.js", "lambdas"),
        # The summary Lambda's tests check that no shipped summary prompt uses the
        # meeting context and checklist placeholders, in both copies.
        (
            "lma-llm-template-setup-stack/source/lambda_functions/LLMPromptSummaryTemplate.json",
            "lambdas",
        ),
        # The Participant chat buttons, held to the shipped prompts.
        ("lma-chat-button-config-stack/source/lambda_functions/ChatButtonConfig.json", "ui"),
        # The page's chat size limits, held to sendChatMessage's Lambda's.
        ("lma-ai-stack/source/lambda_functions/strands_chat_interface/lambda_function.py", "ui"),
        # The UI's whiteboard templates and diagram types, held to the rules.
        ("lma-ai-stack/source/lambda_layers/configuration_layer/lma_whiteboards/rules.py", "ui"),
        # The VP's inference catalogue copy, compared with the layer's.
        ("lma-virtual-participant-stack/backend/src/bedrock-inference-catalog.json", "ai_stack"),
        # The VP static tests hold every written-out default voice assistant model to
        # the shipped one.
        (
            "lma-ai-stack/source/lambda_functions/configuration_seeder/defaults/NovaSonicConfig.json",
            "vp_template",
        ),
        (
            "lma-nova-sonic-config-stack/source/lambda_functions/nova_sonic_config_upload.py",
            "vp_template",
        ),
        # The VP unit tests read these.
        ("docs/virtual-participant.md", "vp"),
        (
            "lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/setting_defaults.json",
            "vp",
        ),
        # The meeting archive's tests validate the export against its schema.
        ("docs/schemas/meeting-export-v1.schema.json", "lambdas"),
        # The upload failure reasons are held to the upload page.
        ("docs/upload-audio.md", "lambdas"),
        # The whiteboard rules are held to the diagrams the integration test stores.
        ("integ-tests/test_whiteboard_diagram_subset.py", "lambdas"),
        (
            "lma-ai-stack/source/ui/src/components/virtual-participant-layout/ManualActionAlerts.jsx",
            "vp",
        ),
        ("lma-ai-stack/deployment/lma-ai-stack.yaml", "vp"),
        (
            "lma-ai-stack/source/lambda_functions/configuration_seeder/defaults/MeetingConsent.json",
            "vp",
        ),
        (
            "lma-ai-stack/source/lambda_functions/configuration_seeder/defaults/MeetingConsent.json",
            "transcriber",
        ),
        (
            "lma-llm-template-setup-stack/source/lambda_functions/TroubleshootingAgentSystemPrompt.md",
            "vp",
        ),
        (
            "lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/schemas/meeting_consent.json",
            "transcriber",
        ),
        # The UI's configuration editor tests render every section schema and
        # compile its patterns as JavaScript.
        (
            "lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/schemas/meeting_assist.json",
            "ui",
        ),
        # The VP static tests read the README's Launch Stack table and these Lambdas.
        ("README.md", "vp_template"),
        ("lma-ai-stack/source/lambda_functions/vnc_edge_token/index.py", "vp_template"),
        ("lma-ai-stack/source/api/schema.graphql", "vp_template"),
        # The role matrix and the suites that hold their copies of the role rule to it.
        ("lma-ai-stack/source/api/role-matrix.json", "ui"),
        ("lma-ai-stack/source/api/role-matrix.json", "transcriber"),
        ("lma-ai-stack/source/api/role-matrix.json", "lambdas"),
        ("lma-ai-stack/source/api/role-matrix.json", "integ_plumbing"),
        ("lma-ai-stack/source/api/schema.graphql", "integ_plumbing"),
        # The security tests' helper tests read these.
        ("docs/user-based-access-control.md", "integ_plumbing"),
        (
            "lma-ai-stack/source/lambda_functions/video_keyframes_resolver/index.py",
            "integ_plumbing",
        ),
        (".gitignore", "integ_plumbing"),
        # The Cognito pre token generation trigger is tested with the Lambdas.
        ("lma-cognito-stack/source/pre_token_generation/index.py", "lambdas"),
        # ...and read the AI stack through the AI stack tests' template helper.
        ("lma-ai-stack/test/ai_stack_templates.py", "vp_template"),
        # The ASR Lambdas read the runtime catalogue; the bundle check reads lma-main.
        ("lma-asr-microvm-stack/source/catalog.json", "lambdas"),
        ("lma-main.yaml", "asr"),
        # Shared fixtures: the UI and the Python suites both read them.
        ("test-fixtures/speaker-modes.json", "ui"),
        ("test-fixtures/speaker-modes.json", "lambdas"),
        ("test-fixtures/google-meet-inputs.json", "sdk_cli"),
        # The SDK's publish tests package the browser extension and read its tokens.
        ("lma-browser-extension-stack/public/manifest.json", "sdk_cli"),
        ("lma-browser-extension-stack/template.yaml", "sdk_cli"),
        # ...and package the ASR MicroVM stack, reading its Dockerfile.
        ("lma-asr-microvm-stack/source/Dockerfile", "sdk_cli"),
        # The review harness's false-positive test reads every docs page, and the demo
        # recorder's tests read the agent instructions and the demo page.
        ("docs/monitoring.md", "pr_review"),
        ("CLAUDE.md", "pr_review"),
        ("CLAUDE.md", "demo_recorder"),
        (".claude/skills/product-demo/SKILL.md", "demo_recorder"),
        ("docs/demo-videos.md", "demo_recorder"),
        # The synthetic meeting kit's tests read the schema, the channel names and
        # the transcriber's START fields, and the meeting delete's partitions.
        (
            "lma-ai-stack/source/lambda_functions/meeting_controls_resolver/index.py",
            "demo_recorder",
        ),
        ("lma-ai-stack/source/api/schema.graphql", "demo_recorder"),
        (
            "lma-ai-stack/source/lambda_layers/configuration_layer/lma_channels/__init__.py",
            "demo_recorder",
        ),
        (
            "lma-websocket-transcriber-stack/source/app/src/calleventdata/eventtypes.ts",
            "demo_recorder",
        ),
        # The AI stack static tests scan utilities/ for createVirtualParticipant
        # selections and check parameters-page anchors in every *.md.
        ("utilities/websocket-client/src/index.ts", "ai_stack"),
        ("utilities/load-simulator/README_x.py", "ai_stack"),
        ("CLAUDE.md", "ai_stack"),
        (".claude/skills/integ-tests/SKILL.md", "ai_stack"),
        ("integ-tests/README_cases.md", "ai_stack"),
        ("integ-tests/notes.md", "ai_stack"),
        ("scripts/pr_review/README.md", "ai_stack"),
        (".srt/suppressions.json", "ai_stack"),
    ],
)
def test_a_file_another_suite_reads_runs_that_suite(path: str, reader: str) -> None:
    assert reader in ran([path]), f"{path} must run {reader}"


def test_every_rule_and_step_names_a_known_area() -> None:
    for rule in ca.PRIMARY_RULES + ca.EXTRA_RULES:
        assert set(rule.areas) <= ca.AREAS.keys(), rule
    for key, step in ca.STEPS.items():
        assert step.areas <= ca.AREAS.keys(), key
        assert not step.areas & ca.FULL_RUN_AREAS, f"{key}: a full-run area is implicit"


def test_every_area_runs_something_or_is_declared_to_run_nothing() -> None:
    covered = set().union(*(step.areas for step in ca.STEPS.values()))
    idle = ca.AREAS.keys() - covered - ca.FULL_RUN_AREAS
    assert idle == {"no_ci_coverage"}, idle


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("docs/**", "docs/a/b.md", True),
        ("docs/**", "docsx/a.md", False),
        ("**/README.md", "README.md", True),
        ("**/README.md", "a/b/README.md", True),
        ("lma-ai-stack/*", "lma-ai-stack/pyproject.toml", True),
        ("lma-ai-stack/*", "lma-ai-stack/test/x.py", False),
        ("scripts/ux_recorder*.py", "scripts/ux_recorder_cdp.py", True),
        ("Makefile", "lma-ai-stack/ml-stacks/Makefile", False),
    ],
)
def test_glob_semantics(pattern: str, path: str, expected: bool) -> None:
    assert ca.Rule(pattern, ("docs",)).matches(path) is expected


# --- output formats and the command line ----------------------------------------------


def test_github_outputs_and_shell_assignments_name_every_step() -> None:
    selection = ca.select(["CHANGELOG.md"])
    outputs = dict(line.split("=", 1) for line in ca.github_outputs(selection).splitlines())
    assert outputs["ui"] == "false" and outputs["pr_review"] == "true"
    assert (
        outputs["full"] == "false" and outputs["areas"] == "ai_stack_inputs,docs,solution_profile"
    )
    assert ca.STEPS.keys() <= outputs.keys()
    shell = ca.shell_assignments(selection)
    assert "CI_RUN_UI=false" in shell and "CI_RUN_PR_REVIEW=true" in shell
    assert all(re.fullmatch(r"CI_RUN_[A-Z_]+=(true|false)", line) for line in shell.splitlines())


def test_the_summary_says_what_ran_and_why() -> None:
    text = ca.render_summary(ca.select(["CHANGELOG.md"]))
    assert "| Advisory AI review tests | yes | changed: `docs` |" in text
    assert "| React UI lint and tests | skipped | nothing it covers changed |" in text
    assert "`CHANGELOG.md`" in text
    full = ca.render_summary(ca.select(None, full_reason="a push to develop"))
    assert "Every check runs:** a push to develop" in full


def _git(cwd: Path, *args: str) -> str:
    # Identity and signing are set here so a developer's global configuration (a
    # signing key, a required identity) cannot fail the fixture.
    result = subprocess.run(
        [
            "git",
            "-c",
            "user.name=t",
            "-c",
            "user.email=t@example.invalid",
            "-c",
            "commit.gpgsign=false",
            "-c",
            "core.hooksPath=/dev/null",
            *args,
        ],
        cwd=cwd,
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, f"git {args}: {result.stderr}"
    return result.stdout.strip()


def test_the_command_line_lists_a_real_diff(tmp_path, monkeypatch) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "CHANGELOG.md").write_text("a\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "base")
    base = _git(tmp_path, "rev-parse", "HEAD")
    (tmp_path / "CHANGELOG.md").write_text("b\n")
    (tmp_path / "docs").mkdir()
    (tmp_path / "docs" / "x.md").write_text("x\n")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "head")
    monkeypatch.chdir(tmp_path)

    out, summary, shell = tmp_path / "out", tmp_path / "summary.md", tmp_path / "ci.env"
    assert (
        ca.main(
            [
                "--base",
                base,
                "--head",
                "HEAD",
                "--github-output",
                str(out),
                "--summary",
                str(summary),
                "--shell",
                str(shell),
            ]
        )
        == 0
    )
    assert "ui=false" in out.read_text() and "full=false" in out.read_text()
    assert "`docs/x.md`" in summary.read_text()
    assert "CI_RUN_UI=false" in shell.read_text()


def test_a_diff_that_cannot_be_computed_runs_everything(tmp_path, monkeypatch) -> None:
    _git(tmp_path, "init", "-q")
    (tmp_path / "f").write_text("x")
    _git(tmp_path, "add", ".")
    _git(tmp_path, "commit", "-qm", "only")
    monkeypatch.chdir(tmp_path)
    out = tmp_path / "out"
    # HEAD^1 does not exist: the shape of a checkout that is not a merge commit.
    ca.main(["--base", "HEAD^1", "--head", "HEAD", "--github-output", str(out)])
    assert "full=true" in out.read_text()
    assert "ui=true" in out.read_text()


# --- the two CI configurations --------------------------------------------------------


@pytest.fixture(scope="module")
def github_jobs() -> dict[str, dict]:
    return yaml.safe_load(CODE_CHECKS.read_text())["jobs"]


@pytest.fixture(scope="module")
def github_steps(github_jobs) -> list[dict]:
    job = github_jobs["code-checks"]
    assert job["name"] == "Lint and unit tests", (
        "the job name is the required status check; renaming it leaves branch "
        "protection waiting for a check that never reports"
    )
    assert "if" not in job, "the required check must report on every run"
    assert "needs" not in job, "the required check must not wait for, or depend on, another job"
    return job["steps"]


#: The jobs gated as a whole, by the `select` job's outputs: the GitHub-only steps.
GATED_JOBS = {
    "desktop-windows": "desktop_windows",
    "desktop-macos": "desktop_macos",
    "images-smoke": "images_smoke",
}


#: Steps that run unconditionally: setup, the selection itself, and this suite.
UNGATED = {
    "Check out the repository",
    "Set up Python",
    "Set up Node.js",
    "Cache pip downloads",
    "Select the checks this change needs",
    "Install Python tooling",
    "Install LMA SDK and CLI (dev extras)",
    "CI step-selection tests",
}


def test_every_github_step_is_gated_on_a_real_key_and_runs_when_unset(github_steps) -> None:
    used: set[str] = set()
    for step in github_steps:
        name = step["name"]
        condition = step.get("if", "")
        if name in UNGATED:
            assert not condition, f"{name} must always run"
            continue
        match = re.fullmatch(r"steps\.areas\.outputs\.(\w+) != 'false'", str(condition))
        assert match, (
            f"{name!r} needs `if: steps.areas.outputs.<key> != 'false'`. The `!= "
            f"'false'` form is deliberate: a missing or misspelt output runs the step."
        )
        assert match.group(1) in ca.STEPS, f"{name}: unknown key {match.group(1)}"
        assert match.group(1) not in ca.GITHUB_ONLY_STEPS, (
            f"{name}: {match.group(1)} is gated as a whole job, not as a step"
        )
        used.add(match.group(1))
    expected = ca.STEPS.keys() - ca.GITHUB_ONLY_STEPS.keys()
    assert used == expected, f"keys no step uses: {expected - used}"


def _assert_selective_only_for_pull_requests(steps: list[dict]) -> None:
    step = next(s for s in steps if s["name"] == "Select the checks this change needs")
    assert step["id"] == "areas"
    body = step["run"]
    assert "scripts/ci/changed_areas.py" in body
    assert "pull_request" in body and "--base HEAD^1" in body and "--all" in body
    checkout = next(s for s in steps if s["name"] == "Check out the repository")
    assert checkout["with"]["fetch-depth"] >= 2, "HEAD^1 of the merge commit must be fetched"


def test_the_github_selection_is_selective_only_for_pull_requests(github_steps) -> None:
    _assert_selective_only_for_pull_requests(github_steps)


def test_the_select_job_runs_the_same_selection(github_jobs) -> None:
    select = github_jobs["select"]
    assert "if" not in select and "needs" not in select
    _assert_selective_only_for_pull_requests(select["steps"])


def test_every_github_only_step_is_a_whole_job_that_runs_when_unset(github_jobs) -> None:
    """Gated as ``!cancelled() && needs.select.outputs.<key> != 'false'``.

    ``!cancelled()`` matters: without it a failed ``select`` job would skip the job
    instead of running it, the opposite of "doubt runs the step".
    """
    assert set(GATED_JOBS.values()) == ca.GITHUB_ONLY_STEPS.keys()
    outputs = github_jobs["select"]["outputs"]
    for job_id, key in GATED_JOBS.items():
        job = github_jobs[job_id]
        assert job["needs"] == "select", job_id
        condition = str(job["if"]).strip()
        match = re.fullmatch(
            r"\$\{\{ !cancelled\(\) && needs\.select\.outputs\.(\w+) != 'false' \}\}", condition
        )
        assert match and match.group(1) == key, f"{job_id}: {condition!r}"
        assert outputs[key] == f"${{{{ steps.areas.outputs.{key} }}}}", outputs
        # No step inside is gated: the job is.
        assert not [s["name"] for s in job["steps"] if "if" in s], job_id
    # The other jobs are the required check and the selection itself.
    assert github_jobs.keys() == {"code-checks", "select", *GATED_JOBS}


def test_the_desktop_jobs_run_the_self_test_and_keep_the_build_for_a_week(github_jobs) -> None:
    for job_id, runner in (
        ("desktop-windows", "windows-latest"),
        ("desktop-macos", "macos-latest"),
    ):
        job = github_jobs[job_id]
        assert job["runs-on"] == runner
        runs = "\n".join(s.get("run", "") for s in job["steps"])
        assert "--selftest" in runs and "All self-tests PASSED" in runs, job_id
        uploads = [s for s in job["steps"] if "upload-artifact" in s.get("uses", "")]
        assert len(uploads) == 1, job_id
        assert uploads[0]["with"]["retention-days"] <= 7
        assert uploads[0]["with"]["if-no-files-found"] == "error"


def test_every_gitlab_step_is_gated_on_a_real_key() -> None:
    job = yaml.safe_load(GITLAB_CI.read_text())["code_checks"]
    script = "\n".join(job["script"])
    assert "scripts/ci/changed_areas.py" in script
    assert "CI_MERGE_REQUEST_DIFF_BASE_SHA" in script and "--all" in script
    used = set(re.findall(r"ci_run ([A-Z_]+)", script))
    # GitLab has no Windows, macOS or Docker-capable runners, so the GitHub-only steps are absent.
    assert {key.upper() for key in ca.STEPS.keys() - ca.GITHUB_ONLY_STEPS.keys()} == used, used
    # Every make target and npm command is inside a ci_run block, apart from the
    # always-run CI tooling tests.
    for line in job["script"]:
        if "make " in line or "npm " in line:
            assert "ci_run " in line or "test-ci-tooling" in line, line


def test_github_only_steps_say_why() -> None:
    assert ca.GITHUB_ONLY_STEPS.keys() <= ca.STEPS.keys()
    for key, reason in ca.GITHUB_ONLY_STEPS.items():
        assert "GitLab has no" in reason, key


def test_both_platforms_run_the_extension_smoke_test_with_the_extension_build(
    github_steps,
) -> None:
    names = [s["name"] for s in github_steps]
    assert names.index("Browser extension build") < names.index(
        "Browser extension browser smoke test"
    )
    smoke = github_steps[names.index("Browser extension browser smoke test")]
    assert smoke["if"] == "steps.areas.outputs.browser_extension != 'false'"
    assert "make test-browser-extension-e2e" in smoke["run"]
    gitlab = yaml.safe_load(GITLAB_CI.read_text())["code_checks"]["script"]
    block = next(entry for entry in gitlab if "ci_run BROWSER_EXTENSION" in entry)
    assert block.index("npm run build") < block.index("make test-browser-extension-e2e")


# --- the solution profile ------------------------------------------------------------


@pytest.mark.parametrize(
    "path",
    [
        "solution-profile/capabilities.yaml",
        "solution-profile/schema/README.md",
        "solution-profile/skills/lma-solution-fit/SKILL.md",
        "scripts/solution_profile/check.py",
    ],
)
def test_a_profile_change_runs_the_profile_step_and_is_not_documentation(path: str) -> None:
    assert PROFILE in ran([path])
    assert not ca.docs_only([path])


def test_the_profile_check_is_linted() -> None:
    assert "python_lint" in ran(["scripts/solution_profile/build.py"])


@pytest.mark.parametrize(
    "path",
    [
        # The cross-checks' sources (scripts/solution_profile/check.py CROSS_CHECK_SOURCES).
        "lma-ai-stack/source/lambda_functions/mcp_analytics/index.py",
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tool_definitions.py",
        "lma-ai-stack/source/lambda_functions/mcp_analytics/tools/platform_helper.py",
        "lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/presets/new-one.json",
        # Files the profile cites as evidence, and a file inside a cited directory.
        "docs/meeting-export.md",
        "docs/schemas/meeting-export-v1.schema.json",
        "lma-virtual-participant-stack/backend/src/zoom.ts",
        "lma-ai-stack/source/lambda_functions/live_guidance_analyzer/index.py",
    ],
)
def test_a_file_the_profile_reads_runs_the_profile_step(path: str) -> None:
    assert PROFILE in ran([path]), f"{path} must run {PROFILE}"


def test_a_file_the_profile_does_not_read_does_not_run_it() -> None:
    assert PROFILE not in ran(["lma-virtual-participant-stack/backend/src/logger.ts"])
    assert PROFILE not in ran(["lma-websocket-transcriber-stack/source/app/src/index.ts"])


def test_every_cross_check_source_runs_the_profile_step() -> None:
    spec = importlib.util.spec_from_file_location(
        "_profile_check", REPO_ROOT / "scripts" / "solution_profile" / "check.py"
    )
    assert spec and spec.loader
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module  # its dataclasses resolve their module through it
    spec.loader.exec_module(module)
    for source in module.CROSS_CHECK_SOURCES:
        is_file = source.endswith((".py", ".md", ".sh")) or source == "VERSION"
        path = source if is_file else f"{source}/x.json"
        assert PROFILE in ca.areas_for(path), f"{path} must run {PROFILE}"


def _yaml_evidence(profile_dir: Path) -> set[str]:
    found: set[str] = set()

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "evidence":
                    found.update(v for v in value if not v.startswith("https://"))
                else:
                    walk(value)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    for path in profile_dir.glob("*.yaml"):
        walk(yaml.safe_load(path.read_text(encoding="utf-8")))
    return {entry.split("#", 1)[0].rstrip("/") for entry in found}


def test_the_evidence_reader_agrees_with_a_yaml_parse_of_the_profile() -> None:
    read = ca.read_evidence_paths(REPO_ROOT / "solution-profile")
    assert read
    assert set(read) == _yaml_evidence(REPO_ROOT / "solution-profile")


def test_the_evidence_reader_reads_both_list_forms(tmp_path) -> None:
    (tmp_path / "a.yaml").write_text(
        "items:\n"
        "  - id: x\n"
        "    evidence: [docs/a.md#one, 'docs/b.md', https://example.com/c]\n"
        "    tags: [t]\n"
        "  - id: y\n"
        "    evidence:\n"
        "      - docs/d.md\n"
        "      - lma-x/dir/\n"
        "    related:\n"
        "      - capability:z\n",
        encoding="utf-8",
    )
    read = ca.read_evidence_paths(tmp_path)
    assert read == {"docs/a.md", "docs/b.md", "docs/d.md", "lma-x/dir"}
    assert ca.is_evidence("lma-x/dir/file.py", read)
    assert not ca.is_evidence("lma-x/dirt.py", read)


def test_an_unreadable_profile_runs_the_profile_step_for_everything(tmp_path) -> None:
    assert ca.read_evidence_paths(tmp_path / "missing") is None
    assert ca.is_evidence("anything/at/all.txt", None)


def test_the_release_script_is_linted_and_its_tests_run() -> None:
    """scripts/release.py is ruff-clean and scripts/tests/test_release.py runs for it."""
    assert areas_beyond_header_check("scripts/release.py") - {"partition_code"} == {
        "release_tooling"
    }
    assert {"python_lint", "demo_recorder"} <= ran(["scripts/release.py"])
    assert "demo_recorder" in ran(["scripts/solution_profile/check.py"])
    # The release tests read the sidebar, whose area runs every step.
    assert "docs_site" in ca.areas_for("docs-site/astro.config.mjs") & ca.FULL_RUN_AREAS
    assert "$(CURDIR)/scripts/release.py \\" in (REPO_ROOT / "Makefile").read_text()


def test_the_security_tooling_is_linted_and_tested_by_the_plumbing_step() -> None:
    """scripts/security/ is ruff-clean (PYTHON_LINT_PATHS) and its tests run with the plumbing tests."""
    paths = (
        "scripts/security/zap_scan.py",
        "scripts/security/zap-rules.conf",
        "scripts/security/tests/test_zap_scan.py",
    )
    for path in paths:
        assert areas_beyond_header_check(path) - {"partition_code"} == {"security_tests"}, path
        assert {"python_lint", "integ_plumbing"} <= ran([path]), path
    makefile = (REPO_ROOT / "Makefile").read_text()
    assert "$(CURDIR)/scripts/security \\" in makefile
    assert "pytest scripts/security/tests" in makefile


@pytest.mark.parametrize(
    "path", ["scripts/srt/setup.py", "scripts/srt/run.py", "scripts/srt/clean.py"]
)
def test_a_change_to_srt_tooling_runs_its_tests_in_the_security_tooling_suite(path: str) -> None:
    assert "security_tests" in ca.areas_for(path)
    assert "integ_plumbing" in ran([path])


@pytest.mark.parametrize(
    "path",
    ["security/test-results/0.4.1/summary.md", "security/test-results/README.md"],
)
def test_a_security_snapshot_runs_the_security_tooling_tests_and_is_not_documentation(
    path: str,
) -> None:
    # The tooling's tests hold every committed snapshot to the curator's guard.
    assert ca.primary_area(path) == ("security_tests",)
    assert "integ_plumbing" in ran([path])
    assert not ca.docs_only([path])


@pytest.mark.parametrize(
    "path",
    [
        "scripts/synthetic_meetings/run_meeting.py",
        "scripts/synthetic_meetings/meetings/sprint_planning.yaml",
    ],
)
def test_the_synthetic_meeting_kit_runs_its_tests_and_the_python_lint(path: str) -> None:
    steps = ran([path])
    assert {"demo_recorder", "python_lint"} <= steps
    assert not steps & {"ui", "vp", "transcriber", "lambdas"}


@pytest.mark.parametrize(
    "path",
    [
        "scripts/remote_run.py",
        "scripts/ci/remote_runner_build.sh",
        "scripts/ci/test_remote_runner.py",
        "scripts/ci/cfn/remote-runner.yml",
    ],
)
def test_the_remote_runner_is_linted_and_does_not_run_everything(path: str) -> None:
    selection = ca.select([path])
    assert not selection.full, selection.reason
    assert ca.primary_area(path) == ("remote_runner",)
    assert {"python_lint", "cfn_lint"} <= ran([path])


def test_the_remote_runner_template_runs_the_ai_stack_template_checks() -> None:
    assert "ai_stack" in ran(["scripts/ci/cfn/remote-runner.yml"])


def test_govcloud_templates_run_for_templates_and_the_transform_but_not_for_docs() -> None:
    assert "govcloud_templates" in ran(["lma-main.yaml"])
    assert "govcloud_templates" in ran(["lma-ai-stack/deployment/lma-ai-api.yaml"])
    assert "govcloud_templates" in ran(
        ["lma-llm-template-setup-stack/deployment/llm-template-setup.yaml"]
    )
    assert "govcloud_templates" in ran(["lib/lma_sdk/lma_sdk/_core/govcloud/rules.py"])
    assert "govcloud_templates" not in ran(["docs/govcloud-deployment.md"])


@pytest.mark.parametrize(
    "path",
    [
        "lma-ai-stack/source/lambda_functions/user_management/index.py",
        "lma-ai-stack/source/ui/src/components/stream-audio/upload-language.js",
        "lma-virtual-participant-stack/backend/src/nova-sonic-config-loader.ts",
        "lma-desktop-capture-app-stack/source/macos/Package.swift",
    ],
)
def test_a_source_file_runs_the_licence_header_check(path: str) -> None:
    """scripts/tests/test_licence_headers.py reads every source file's header."""
    assert "licence_headers" in ca.areas_for(path)
    assert "demo_recorder" in ran([path])


def test_a_documentation_page_does_not_count_as_a_source_header() -> None:
    assert "licence_headers" not in ca.areas_for("docs/user-based-access-control.md")
