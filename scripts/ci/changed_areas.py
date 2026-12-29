#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
"""Decide which steps of the "Lint and unit tests" job a change needs.

The job (``code-checks.yml`` on GitHub, ``code_checks`` in ``.gitlab-ci.yml``) used to
run every suite on every pull request, so a one-line CHANGELOG fix paid for the UI
build, three TypeScript builds, the ASR runtime venv and the browser extension. This
module maps the files a change touches to **areas**, and each step of the job to the
areas whose changes require it. Both CI configurations call it, so the two cannot
choose differently.

Three rules keep it safe to rely on:

* **Unknown means everything.** A path that matches no rule below puts the change in
  the ``unknown`` area, and that runs every step. So a new top-level directory costs a
  full run until somebody classifies it, never a silently skipped suite.
* **Shared code means everything, or every dependant.** The CI configuration itself
  (including this file), the Makefile, the Node pin, the root lockfiles and the AI
  stack's Python tool configuration run every step. Shared libraries (the Lambda
  layers, the SDK/CLI, ``test-fixtures/``) are areas whose steps include every suite
  that imports or reads them.
* **Only pull requests are selective.** A push to ``develop`` or ``main``, a manual
  run and a schedule run every step (the CI configurations pass ``--all``), so the
  branch everybody builds on is always fully covered. A cross-suite read that this
  table misses can therefore delay a failure until the merge, never hide it.

How a step's areas were chosen
------------------------------
A step's areas are the areas of the code it builds or tests **plus every area its
tests read files from**. This repository's suites read across stacks a great deal —
the AI stack static tests read nearly every stack and several docs pages, the VP unit
tests read UI components and ``docs/virtual-participant.md``, the transcriber tests
read the VP's key-frame detector — and those reads are what :data:`EXTRA_RULES` and
the wider trigger sets in :data:`STEPS` encode. A test that starts reading a file in
another area needs a line here; ``test_changed_areas.py`` pins the known reads.

Usage
-----
    # a pull request on GitHub: the checkout is the PR's merge commit
    python3 scripts/ci/changed_areas.py --base HEAD^1 --head HEAD \\
        --github-output "$GITHUB_OUTPUT" --summary "$GITHUB_STEP_SUMMARY"

    # a GitLab merge-request pipeline
    python3 scripts/ci/changed_areas.py --base "$CI_MERGE_REQUEST_DIFF_BASE_SHA" \\
        --head HEAD --fetch origin --shell ci-areas.env

    # everything (develop/main pushes, manual runs)
    python3 scripts/ci/changed_areas.py --all "a push to develop" --shell ci-areas.env

    # try it on a list of paths
    git diff --name-only origin/develop... | python3 scripts/ci/changed_areas.py --files-from -
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from collections.abc import Iterable
from dataclasses import dataclass, field
from pathlib import Path

#: Areas, with the one-line description the job summary shows.
AREAS: dict[str, str] = {
    "docs": "documentation, CHANGELOG, READMEs, images and the docs site's pages",
    "ui": "React UI (lma-ai-stack/source/ui)",
    "lambdas": "Python Lambda functions and the meeting-assist stack",
    "layers": "Lambda layers shared by the Lambda functions",
    "api_definition": "LMA API definition: schema and role matrix (lma-ai-stack/source/api)",
    "vp": "Virtual Participant backend",
    "vp_template": "Virtual Participant template, Lambdas and static tests",
    "asr": "ASR MicroVM stack",
    "load_simulator": "load simulator and ASR benchmark (utilities/load-simulator)",
    "transcriber": "WebSocket transcriber stack",
    "browser_extension": "browser extension",
    "extension_e2e_python": (
        "the browser extension's Python end-to-end tests (lma-browser-extension-stack/e2e), "
        "which ruff lints"
    ),
    "desktop_windows": "Desktop Capture App, Windows client",
    "desktop_macos": "Desktop Capture App, macOS client",
    "websocket_client": "utilities/websocket-client sample client",
    "sdk_cli": "LMA SDK and CLI (lib/)",
    "templates": "CloudFormation templates",
    "config_stacks": "LLM template, chat button and Nova Sonic configuration stacks",
    "test_fixtures": "test-fixtures/ shared by the UI and the Python suites",
    "integ_plumbing": "integration-test machinery (integ-tests/)",
    "security_tests": "live-stack security test tooling (scripts/security/: ZAP and the results set)",
    "pr_review": "advisory AI review harness (scripts/pr_review)",
    "agent_instructions": "CLAUDE.md, AGENTS.md and .claude/ at any depth (instructions)",
    "docs_site": "the docs site's build: its package files, scripts and Astro config",
    "demo_recorder": "product demo recorder, its helpers and the synthetic meeting kit",
    "local": "scripts/local: the local API server's parts and their tests",
    "release_tooling": "the release script (scripts/release.py, make release)",
    "solution_profile": (
        "the solution profile, its vendored contract and its check, and every file the "
        "profile names as evidence"
    ),
    "solution_profile_check": "the solution profile's check and build (scripts/solution_profile)",
    "remote_runner": (
        "the remote runner (scripts/remote_run.py, its build script and template, "
        "and its tests in scripts/ci, which the always-run CI tooling step runs)"
    ),
    "local_nightly": (
        "the local deployment's nightly run (scripts/ci/local_deployment_nightly.py), "
        "and its tests in scripts/ci, which the always-run CI tooling step runs"
    ),
    "partition_code": (
        "Python, TypeScript and JavaScript files and Step Functions definitions, "
        "which the ARN partition check reads wherever they are"
    ),
    "python_tooling": "Python generators the AI stack static tests run",
    "ai_stack_tests": "AI stack static tests (lma-ai-stack/test)",
    "ai_stack_inputs": "files elsewhere that the AI stack static tests scan wholesale",
    "no_ci_coverage": "files no step of this job builds or tests",
    "workflow": "the CI configuration itself",
    "shared": "build configuration every suite depends on",
    "unknown": "paths no rule classifies",
}

#: Any of these runs every step. ``docs_site`` is here because no step of the job builds
#: or tests the docs site, and its package files are dependencies like any other.
FULL_RUN_AREAS = frozenset({"workflow", "shared", "unknown", "docs_site"})

#: File names Claude Code loads as instructions wherever they sit, and the directory
#: it loads skills, agents and settings from. The same set as ``_is_instruction_path``
#: in ``scripts/pr_review/ai_pr_review.py``.
INSTRUCTION_NAMES = frozenset({"CLAUDE.md", "AGENTS.md"})

#: What counts as documentation inside ``docs-site/``: its pages and its media. The
#: rest of that directory (package files, setup scripts, Astro config and plugins) is
#: the site's build.
DOCS_SITE_PAGE_SUFFIXES = (
    ".md",
    ".mdx",
    ".png",
    ".jpg",
    ".jpeg",
    ".gif",
    ".svg",
    ".webp",
    ".ico",
    ".mp4",
    ".webm",
)


def is_instruction_path(path: str) -> bool:
    """Whether ``path`` is a file an agent loads as instructions.

    Any ``CLAUDE.md`` or ``AGENTS.md`` at any depth, and anything under a ``.claude/``
    directory at any depth. Never documentation, whatever directory it sits in.
    """
    parts = path.split("/")
    return parts[-1] in INSTRUCTION_NAMES or ".claude" in parts[:-1]


@dataclass(frozen=True)
class Rule:
    """A path pattern and the areas a match puts the change in.

    Patterns are globs over repository-relative POSIX paths: ``*`` matches within one
    path segment, ``**`` matches any number of segments (including none), and a
    pattern without wildcards matches that exact path.
    """

    pattern: str
    areas: tuple[str, ...]
    regex: re.Pattern[str] = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "regex", _glob_to_regex(self.pattern))

    def matches(self, path: str) -> bool:
        return self.regex.fullmatch(path) is not None


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    out = []
    i = 0
    while i < len(pattern):
        if pattern.startswith("**/", i):
            out.append("(?:.*/)?")
            i += 3
        elif pattern.startswith("**", i):
            out.append(".*")
            i += 2
        elif pattern[i] == "*":
            out.append("[^/]*")
            i += 1
        elif pattern[i] == "?":
            out.append("[^/]")
            i += 1
        else:
            out.append(re.escape(pattern[i]))
            i += 1
    return re.compile("".join(out))


def _rules(*entries: tuple[str, str | tuple[str, ...]]) -> tuple[Rule, ...]:
    return tuple(
        Rule(pattern, (areas,) if isinstance(areas, str) else tuple(areas))
        for pattern, areas in entries
    )


#: The code suffixes the ARN partition check reads (``SCRIPT_SUFFIXES`` and
#: ``PYTHON_SUFFIXES`` in check_arn_partitions.py; test_changed_areas.py holds the two
#: equal).
PARTITION_CODE_SUFFIXES = (".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs")

UI = "lma-ai-stack/source/ui"
FUNCTIONS = "lma-ai-stack/source/lambda_functions"
LAYERS = "lma-ai-stack/source/lambda_layers"
VP = "lma-virtual-participant-stack"
TRANSCRIBER = "lma-websocket-transcriber-stack"
ASR = "lma-asr-microvm-stack"

#: Ordered; the FIRST match is a path's primary area. Instruction files come first, so
#: a ``docs/CLAUDE.md`` or a ``.claude/skills/<name>/README.md`` is never documentation.
#: Documentation comes next, so a README inside a stack is documentation rather than
#: that stack's code.
PRIMARY_RULES: tuple[Rule, ...] = _rules(
    # --- agent instructions, at any depth ------------------------------------
    ("**/CLAUDE.md", "agent_instructions"),
    ("**/AGENTS.md", "agent_instructions"),
    ("**/.claude/**", "agent_instructions"),
    (".agents/**", "agent_instructions"),
    (".cline/**", "agent_instructions"),
    (".clinerules", "agent_instructions"),
    # The review harness, README included: it is what the AI review runs.
    ("scripts/pr_review/**", "pr_review"),
    # The solution profile, its vendored contract (READMEs included) and its check.
    # Before documentation, so a change to the profile is never a docs-only change.
    ("solution-profile/**", "solution_profile"),
    ("scripts/solution_profile/**", ("solution_profile", "solution_profile_check")),
    # The published security test snapshots, README included. Before documentation:
    # the security tooling's tests hold every snapshot to the curator's guard, and a
    # new snapshot is never a docs-only change.
    ("security/test-results/**", "security_tests"),
    # --- documentation -------------------------------------------------------
    ("CHANGELOG.md", "docs"),
    ("CONTRIBUTING.md", "docs"),
    ("CODE_OF_CONDUCT.md", "docs"),
    ("TROUBLESHOOTING.md", "docs"),
    ("LICENSE", "docs"),
    ("NOTICE", "docs"),
    ("THIRD-PARTY-LICENSES.txt", "docs"),
    ("**/README.md", "docs"),
    ("**/README_*.md", "docs"),
    ("docs/**", "docs"),
    ("images/**", "docs"),
    # Only the docs site's pages and media; the rest of it is the site's build.
    *((f"docs-site/**/*{suffix}", "docs") for suffix in DOCS_SITE_PAGE_SUFFIXES),
    ("docs-site/**", "docs_site"),
    ("threat-modeling/**", "docs"),
    # The AI stack's redirect stubs, its images and its PR template.
    ("lma-ai-stack/*.md", "docs"),
    ("lma-ai-stack/images/**", "docs"),
    ("lma-ai-stack/.github/**", "docs"),
    # --- the CI configuration and build configuration: everything ------------
    (".github/workflows/**", "workflow"),
    (".github/ISSUE_TEMPLATE/**", "docs"),
    (".gitlab-ci.yml", "workflow"),
    # The remote runner. Its tests sit in scripts/ci, so the always-run CI tooling
    # step runs them; ruff and cfn-lint cover the client and the template. The
    # GitLab nightly's publish runs on its deploy project, so a change to the build
    # script or the client is first exercised for real by the next nightly (an
    # existing runner stack is never updated by a run). Listed before the rule
    # below so that a change to it is not a change to the CI configuration.
    ("scripts/ci/remote_runner_build.sh", "remote_runner"),
    ("scripts/ci/test_remote_runner.py", "remote_runner"),
    ("scripts/ci/cfn/remote-runner.yml", "remote_runner"),
    # The local deployment's nightly run with Amazon Bedrock on, which the GitLab
    # job local_deployment_nightly hands to the remote runner. Its tests are in
    # scripts/ci too; ruff covers both. Like the remote runner, it is first run for
    # real by the next scheduled run (or a pipeline started by hand).
    ("scripts/ci/local_deployment_nightly.py", "local_nightly"),
    ("scripts/ci/test_local_deployment_nightly.py", "local_nightly"),
    ("scripts/ci/**", "workflow"),
    ("Makefile", "shared"),
    (".nvmrc", "shared"),
    ("VERSION", "shared"),
    ("package.json", "shared"),
    ("package-lock.json", "shared"),
    ("publish.sh", "shared"),
    ("aws-release.sh", "shared"),
    (".gitmodules", "shared"),
    # The no-AWS guard every Python suite loads, and the strands stand-in.
    ("scripts/testing/**", "shared"),
    # pyproject.toml (ruff + pytest rootdir), conftest.py, lint configs, the AI
    # stack's own Makefile and requirements.
    ("lma-ai-stack/*", "shared"),
    ("lma-ai-stack/requirements/**", "shared"),
    # --- AI stack ------------------------------------------------------------
    (f"{UI}/**", "ui"),
    (f"{FUNCTIONS}/**", "lambdas"),
    (f"{LAYERS}/**", "layers"),
    ("lma-ai-stack/source/api/**", "api_definition"),
    ("lma-ai-stack/deployment/**", "templates"),
    ("lma-ai-stack/test/**", "ai_stack_tests"),
    ("lma-meetingassist-setup-stack/template.yaml", ("lambdas", "templates")),
    ("lma-meetingassist-setup-stack/**", "lambdas"),
    # --- Virtual Participant -------------------------------------------------
    (f"{VP}/backend/**", "vp"),
    (f"{VP}/template.yaml", ("vp_template", "templates")),
    (f"{VP}/lambda_functions/**", "vp_template"),
    (f"{VP}/test/**", "vp_template"),
    # The Debian pin script (pin_deploy_time_debs.py), run by hand; its output is
    # read by the VP template tests.
    (f"{VP}/scripts/**", "vp_template"),
    # What the image bootstrap adds to the VP image at deployment; read by the VP
    # template tests, the SDK's publish and image scan tests, and the VP unit tests
    # (deploy-time-components.test.ts, which hold it to the installed wrapper).
    (f"{VP}/deploy-time-components.json", ("vp_template", "sdk_cli", "vp")),
    # --- transcriber, ASR, extension, clients --------------------------------
    (f"{TRANSCRIBER}/deployment/**", ("transcriber", "templates")),
    (f"{TRANSCRIBER}/**", "transcriber"),
    (f"{ASR}/template.yaml", ("asr", "templates")),
    (f"{ASR}/lambda_functions/**", "lambdas"),
    (f"{ASR}/**", "asr"),
    ("lma-browser-extension-stack/template.yaml", ("browser_extension", "templates")),
    (
        "lma-browser-extension-stack/e2e/**/*.py",
        ("browser_extension", "extension_e2e_python"),
    ),
    ("lma-browser-extension-stack/**", "browser_extension"),
    ("utilities/websocket-client/**", "websocket_client"),
    # --- templates and configuration stacks ----------------------------------
    ("lma-main.yaml", "templates"),
    ("lma-vpc-stack/**", "templates"),
    # The Cognito triggers' code, tested with the Lambda functions.
    ("lma-cognito-stack/source/**", ("lambdas", "templates")),
    ("lma-cognito-stack/**", "templates"),
    ("lma-bedrockagent-stack/**", "templates"),
    ("lma-bedrockkb-stack/**", "templates"),
    ("iam-roles/**", "templates"),
    ("lma-desktop-capture-app-stack/template.yaml", "templates"),
    ("lma-desktop-capture-app-stack/source/windows/**", "desktop_windows"),
    ("lma-desktop-capture-app-stack/source/macos/**", "desktop_macos"),
    ("lma-llm-template-setup-stack/**", "config_stacks"),
    ("lma-chat-button-config-stack/**", "config_stacks"),
    ("lma-nova-sonic-config-stack/**", "config_stacks"),
    # --- shared libraries and fixtures ---------------------------------------
    ("lib/**", "sdk_cli"),
    ("test-fixtures/**", "test_fixtures"),
    ("integ-tests/**", "integ_plumbing"),
    ("scripts/security/**", "security_tests"),
    # --- demo recorder and tooling -------------------------------------------
    ("scripts/local/**", "local"),
    # The local deployment (docs/local-deployment.md): its compose files and
    # images are read by scripts/local/test_local_deployment.py.
    ("local-deployment/**", "local"),
    ("lma-local", "local"),
    ("scripts/ux_recorder*.py", "demo_recorder"),
    ("scripts/ux_test_session.py", "demo_recorder"),
    ("scripts/demo_storyboards.yaml", "demo_recorder"),
    ("scripts/requirements-ux-recorder.txt", "demo_recorder"),
    ("scripts/meeting_guest/**", "demo_recorder"),
    # The synthetic meeting kit; its tests are in scripts/tests with the recorder's.
    ("scripts/synthetic_meetings/**", "demo_recorder"),
    ("scripts/tests/**", "demo_recorder"),
    # make release; its tests are scripts/tests/test_release.py.
    ("scripts/release.py", "release_tooling"),
    ("scripts/remote_run.py", "remote_runner"),
    ("scripts/cloudformation_parameters_doc.py", "python_tooling"),
    # The REST API's spec generators and the resolver inventory, run by the AI stack
    # static tests (test_api_specs.py, test_graphql_documents.py).
    ("scripts/api/**", "python_tooling"),
    ("scripts/bedrock_inference_catalog.py", "python_tooling"),
    # --- tracked, but built or tested by nothing in this job -----------------
    # Each of these is a deliberate "nothing to run" rather than an unknown. The
    # other utilities and the placeholder packages have no suite here; the SRT files
    # feed the separate security-review job; the rest are developer scripts.
    ("utilities/load-simulator/**", "load_simulator"),
    ("utilities/**", "no_ci_coverage"),
    ("pypi-placeholder-packages/**", "no_ci_coverage"),
    ("amazon-quick-desktop-skills-pack/**", "no_ci_coverage"),
    (".github/dependabot.yml", "no_ci_coverage"),
    (".srt/**", "no_ci_coverage"),
    ("scripts/srt/**", "no_ci_coverage"),
    (".semgrepignore", "no_ci_coverage"),
    (".ash.yaml", "no_ci_coverage"),
    (".gitignore", "no_ci_coverage"),
    ("**/.gitignore", "no_ci_coverage"),
    ("scripts/coverage_report.py", "no_ci_coverage"),
    ("scripts/coverage_floors.json", "no_ci_coverage"),
    ("scripts/mutate.sh", "no_ci_coverage"),
    ("scripts/_mutate_helper.py", "no_ci_coverage"),
    ("scripts/verify.sh", "no_ci_coverage"),
    ("scripts/generate_commit_message.sh", "no_ci_coverage"),
    ("scripts/dev-push-vp.sh", "no_ci_coverage"),
)

#: Every match ADDS its areas. These are the cross-suite reads: one suite's tests
#: reading a file that belongs to another area, so a change to that file must run the
#: reading suite too. Each line names the reader.
EXTRA_RULES: tuple[Rule, ...] = _rules(
    # The ARN partition check (scripts/ci/check_arn_partitions.py) reads every
    # Python, TypeScript and JavaScript file and every Step Functions definition,
    # whatever its primary area: test files cost it a skip, and a file in an area no
    # other step reads (no_ci_coverage) is still checked.
    *((f"**/*{suffix}", "partition_code") for suffix in PARTITION_CODE_SUFFIXES),
    ("**/*.asl.json", "partition_code"),
    # The VP template tests hold the images' copies of the licence notices to the
    # repository's (test_image_notices.py), and read the transcriber's Dockerfile.
    ("THIRD-PARTY-LICENSES.txt", "vp_template"),
    ("NOTICE", "vp_template"),
    ("LICENSE", "vp_template"),
    (f"{TRANSCRIBER}/source/app/notices/**", "vp_template"),
    (f"{TRANSCRIBER}/source/app/Dockerfile", "vp_template"),
    # ...the VP image's notices, Dockerfile and Debian package scripts and lock
    # (test_image_notices.py, test_deploy_time_debs.py)...
    (f"{VP}/backend/notices/**", "vp_template"),
    (f"{VP}/backend/Dockerfile", "vp_template"),
    (f"{VP}/backend/scripts/*.py", "vp_template"),
    (f"{VP}/backend/scripts/*.sh", "vp_template"),
    (f"{VP}/backend/deploy-time-debian-packages.json", "vp_template"),
    # The SDK's third-party sources tests (test_sources.py) hold the spec to the
    # lockfiles it names, the notices rendered from it and the transcriber's ffmpeg
    # build stage.
    ("third-party-sources.json", "sdk_cli"),
    (f"{UI}/package-lock.json", "sdk_cli"),
    ("lma-browser-extension-stack/package-lock.json", "sdk_cli"),
    (f"{VP}/backend/package-lock.json", "sdk_cli"),
    (f"{TRANSCRIBER}/source/app/package-lock.json", "sdk_cli"),
    (f"{TRANSCRIBER}/source/app/Dockerfile", "sdk_cli"),
    (f"{TRANSCRIBER}/source/app/notices/**", "sdk_cli"),
    (f"{VP}/backend/notices/**", "sdk_cli"),
    (f"{UI}/notices/**", "sdk_cli"),
    # ...and the web UI's notice tests read the file rendered from the spec.
    ("third-party-sources.json", "ui"),
    # ...and the VP's entrypoint, sources (window flags, X11 calls, no npm or npx),
    # package.json and the bootstrap's reading of the components spec
    # (test_image_packages.py)...
    (f"{VP}/backend/entrypoint.sh", "vp_template"),
    (f"{VP}/backend/src/*.ts", "vp_template"),
    (f"{VP}/backend/package.json", "vp_template"),
    ("lib/lma_sdk/lma_sdk/_core/image_bootstrap/components.py", "vp_template"),
    # ...and the SDK's Lambda build tests hold each image's notices to them.
    ("THIRD-PARTY-LICENSES.txt", "sdk_cli"),
    ("NOTICE", "sdk_cli"),
    ("LICENSE", "sdk_cli"),
    # The transcriber's tests compare its key-frame detector with the VP's copy and
    # read the consent defaults and schema it mirrors.
    (f"{VP}/backend/src/keyframe-detector.ts", "transcriber"),
    # The extension's tests hold its copy of the page's screen video module to the
    # original (panel-video.test.ts).
    (f"{UI}/src/components/stream-audio/screen-video.js", "browser_extension"),
    # The AI stack's callback test holds the web app client's local callback to the
    # extension's local redirect address (test_web_app_client_callbacks.py).
    ("lma-browser-extension-stack/src/lib/oauth.ts", "ai_stack_inputs"),
    # The call event processor's tests hold its list of chat attachment types to
    # the VP's.
    (f"{VP}/backend/src/chat-attachments.ts", "lambdas"),
    # The consent evidence verifier's tests hold its built-in reply phrases to
    # the VP's consent matcher.
    (f"{VP}/backend/src/consent-matcher.ts", "lambdas"),
    (f"{FUNCTIONS}/configuration_seeder/defaults/**", ("transcriber", "vp")),
    # The VP's video recording rule holds its default to the shipped one
    # (video-recording-rule.test.ts).
    (f"{LAYERS}/configuration_layer/lma_config/setting_defaults.json", "vp"),
    # The section schemas: read by the transcriber's tests, as above, and by the
    # UI's configuration editor tests, which render every section from its schema
    # and compile its patterns as JavaScript.
    (f"{LAYERS}/configuration_layer/lma_config/schemas/**", ("transcriber", "ui")),
    # The VP unit tests read these UI components, the AI stack template, the
    # troubleshooting prompt and the VP doc's list of exit triggers.
    (f"{UI}/src/components/virtual-participant-layout/**", "vp"),
    (f"{UI}/src/components/configuration/inference-geography-cases.json", "vp"),
    ("lma-ai-stack/deployment/lma-ai-stack.yaml", ("vp", "lambdas", "vp_template")),
    # The meeting whiteboards function's tests read the resolvers' template for the
    # response template of the meeting playbook options (test_awsjson_encoding.py).
    ("lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml", "lambdas"),
    ("lma-llm-template-setup-stack/**", "vp"),
    # The UI's whiteboard model tests hold its templates and diagram types to the
    # whiteboard rules (whiteboard-model.test.js).
    (f"{LAYERS}/configuration_layer/lma_whiteboards/rules.py", "ui"),
    # ...and its playbook model tests hold the playbook limits and names to the
    # playbook rules (playbook-rules-parity.test.js).
    (f"{LAYERS}/configuration_layer/lma_playbooks/rules.py", "ui"),
    # The UI's chat bridge tests hold the Participant chat buttons to the shipped
    # button prompts (use-strands-chat-bridge-participant.test.jsx).
    ("lma-chat-button-config-stack/source/lambda_functions/ChatButtonConfig.json", "ui"),
    # ...and its chat size limits to sendChatMessage's Lambda's
    # (use-strands-chat-bridge.limits.test.jsx).
    (f"{FUNCTIONS}/strands_chat_interface/lambda_function.py", "ui"),
    # The summary Lambda's tests check that no shipped summary prompt uses the
    # meeting context and checklist placeholders.
    (
        "lma-llm-template-setup-stack/source/lambda_functions/LLMPromptSummaryTemplate.json",
        "lambdas",
    ),
    ("docs/virtual-participant.md", "vp"),
    # The meeting archive's tests validate the meeting export against its
    # published schema.
    ("docs/schemas/**", "lambdas"),
    # The upload failure reasons' tests hold the sentences to the upload page
    # (lma_upload_failures/test_lma_upload_failures.py).
    ("docs/upload-audio.md", "layers"),
    # The whiteboard rules' tests hold check_mermaid to the diagrams the whiteboard
    # integration test stores (lma_whiteboards/test_rules.py).
    ("integ-tests/test_whiteboard_diagram_subset.py", "layers"),
    # ...and the VP stack's own template: the IntroMessage default
    # (chat-commands.test.ts) and the MicroVM terminate-hook timeout
    # (microvm-supervisor.test.ts). The configuration layer's schema tests hold
    # the IntroMessage default to the Introduction message setting's schema
    # (lma_config/test_schema.py).
    (f"{VP}/template.yaml", ("vp", "layers")),
    # The Lambda and layer tests read the UI's GraphQL subscriptions and its shared
    # helpers (speaker modes, channels, summary state) to keep the two sides equal.
    (f"{UI}/src/graphql/**", "lambdas"),
    (f"{UI}/src/components/common/**", "lambdas"),
    # The browser extension's Playwright smoke test checks that the extension id is
    # the one the Cognito app client names as its sign-in callback.
    ("lma-cognito-stack/deployment/lma-cognito-stack.yaml", "browser_extension"),
    # ...and stages the manifest version with the SDK's publish mapping.
    # ...and the VP template tests read the edge code hash substitution from it
    # (test_ai_stack_vnc_alb.py).
    ("lib/lma_sdk/lma_sdk/_core/publish.py", ("browser_extension", "vp_template")),
    ("lib/lma_sdk/lma_sdk/operations/publish.py", "browser_extension"),
    # The SDK's publish tests hold the build scripts the publisher runs to passing
    # the target Region to sam, aws and their child processes (test_publish_region.py).
    ("lma-ai-stack/Makefile", "sdk_cli"),
    # ...hold the Lambda@Edge code hash the AI stack's publish computes to the one
    # its Makefile computed, and build every function the AI stack's templates
    # declare from its source and layer directories (test_lambda_build.py).
    ("lma-ai-stack/source/lambda_functions/edge_auth_deployer/**", "sdk_cli"),
    ("lma-ai-stack/deployment/lma-ai-*.yaml", "sdk_cli"),
    ("lma-ai-stack/source/lambda_functions/**", "sdk_cli"),
    ("lma-ai-stack/source/lambda_layers/**", "sdk_cli"),
    ("lma-meetingassist-setup-stack/template.yaml", "sdk_cli"),
    ("lma-meetingassist-setup-stack/*_layer/requirements.txt", "sdk_cli"),
    ("lma-bedrockkb-stack/publish.sh", "sdk_cli"),
    ("lma-bedrockagent-stack/publish.sh", "sdk_cli"),
    # ...and publish the stacks whose deploy-time builds moved to the publish:
    # the desktop app's source zips, and the transcriber and VP templates the
    # image digests and bootstrap are stamped into (test_publish_prebuilt_artifacts.py).
    ("lma-desktop-capture-app-stack/template.yaml", "sdk_cli"),
    ("lma-desktop-capture-app-stack/source/macos/install-macos.sh", "sdk_cli"),
    ("lma-desktop-capture-app-stack/source/macos/README.md", "sdk_cli"),
    ("lma-desktop-capture-app-stack/source/windows/README.md", "sdk_cli"),
    ("lma-virtual-participant-stack/template.yaml", "sdk_cli"),
    ("lma-websocket-transcriber-stack/deployment/lma-websocket-transcriber.yaml", "sdk_cli"),
    # The AI stack's tests hold the runtime config it writes to every name the
    # web UI reads through runtime-env.js.
    (f"{UI}/src/**", "ai_stack_tests"),
    # ...and package a copy of the ASR MicroVM stack, holding the image source
    # paths to the Dockerfile's COPY sources (TestAsrMicrovmPackage).
    (f"{ASR}/**", "sdk_cli"),
    # The integration plumbing tests hold the Stream page probe's route to the UI's,
    # and its slides to the transcriber's key frame detector.
    (f"{UI}/src/routes/constants.js", "integ_plumbing"),
    ("lma-websocket-transcriber-stack/source/app/src/videokeyframes.ts", "integ_plumbing"),
    # ...and import the browser extension probe, which loads the extension's e2e helper.
    ("lma-browser-extension-stack/e2e/extension_browser.py", "integ_plumbing"),
    # The security tests' helper tests read the recording prefixes the access doc
    # names, the key-frame resolver's folder rule, and the ignore rule for scratch/.
    ("docs/user-based-access-control.md", "integ_plumbing"),
    # The security tooling's tests hold SRT's setup to writing its placeholder AWS
    # credentials only on CI runners (scripts/security/tests/test_srt_setup.py), and
    # the assessment to running with SRT's scanner venv first on PATH (test_srt_run.py).
    ("scripts/srt/setup.py", "security_tests"),
    # The suppressions file's order and its writer are checked by
    # scripts/security/tests/test_srt_suppressions.py.
    (".srt/suppressions.json", "security_tests"),
    ("scripts/srt/save_suppressions.py", "security_tests"),
    ("scripts/srt/run.py", "security_tests"),
    ("scripts/srt/clean.py", "security_tests"),
    # ...hold the snapshot's scope list to the testing doc's (test_curate_snapshot.py),
    # and hold the Continuum driver to the parameters and outputs lma-main.yaml
    # declares and to the context documents it uploads (test_continuum_pentest.py).
    ("docs/security-testing.md", "security_tests"),
    ("lma-main.yaml", "security_tests"),
    ("docs/user-based-access-control.md", "security_tests"),
    ("docs/meeting-consent.md", "security_tests"),
    ("lma-ai-stack/source/api/role-matrix.json", "security_tests"),
    ("threat-modeling/architecture/*.md", "security_tests"),
    ("threat-modeling/threat-analysis/stride-analysis.md", "security_tests"),
    ("threat-modeling/feature-threats/*.md", "security_tests"),
    # ...import the synthetic meeting kit through continuum_seed.py, whose interface
    # test_continuum_seed.py holds; and the proxy template is in the cfn-lint list.
    ("scripts/synthetic_meetings/kit.py", "security_tests"),
    ("scripts/security/continuum/*.yml", "templates"),
    # The AI stack's log-destination and log-level tests check every template the
    # Makefile's CFN_TEMPLATES lists, which includes the remote runner's.
    ("scripts/ci/cfn/remote-runner.yml", "ai_stack_inputs"),
    # The AI stack's static tests hold the recorded scan decisions for its templates
    # to resources those templates declare (test_srt_decisions_match_templates.py).
    (".srt/suppressions.json", "ai_stack_tests"),
    # ...and hold the MCP layer decision to the layer buildspec it mirrors
    # (test_mcp_layer_build_decision.py imports it).
    (f"{FUNCTIONS}/start_codebuild/mcp_layer.py", "ai_stack_tests"),
    # ...and the voice enrollment seeds function's measured first invocation to the
    # transcriber's wait for it (test_lambda_first_invoke.py).
    (f"{TRANSCRIBER}/source/app/src/calleventdata/voice-enrollment.ts", "ai_stack_tests"),
    (f"{FUNCTIONS}/video_keyframes_resolver/index.py", "integ_plumbing"),
    (".gitignore", "integ_plumbing"),
    # The skills manager's tests import every Amazon Quick skill in the skills pack.
    ("amazon-quick-desktop-skills-pack/skills/**", "lambdas"),
    # The ASR Lambdas' tests, and the voice-enrollment manager's, read the runtime's
    # catalogue.
    (f"{ASR}/source/catalog.json", "lambdas"),
    (f"{ASR}/template.yaml", "lambdas"),
    # The VP static tests read these Lambdas, the schema and the Launch Stack table.
    (f"{FUNCTIONS}/microvm_vnc_token/**", "vp_template"),
    (f"{FUNCTIONS}/vnc_edge_token/**", "vp_template"),
    (f"{FUNCTIONS}/edge_auth_deployer/**", "vp_template"),
    ("lma-ai-stack/source/api/schema.graphql", "vp_template"),
    # ...and hold the voice assistant's default model, wherever it is written out,
    # to the shipped Nova Sonic settings (test_nova_sonic_default_model.py).
    (f"{FUNCTIONS}/configuration_seeder/defaults/NovaSonicConfig.json", "vp_template"),
    ("lma-nova-sonic-config-stack/source/lambda_functions/**", "vp_template"),
    # The role matrix: the UI, transcriber and Lambda tests hold their copies of the
    # role rule and their admitted roles to it, and the integration plumbing tests
    # build the role access probe's calls from it and from the schema.
    (
        "lma-ai-stack/source/api/role-matrix.json",
        ("ui", "transcriber", "lambdas", "integ_plumbing"),
    ),
    ("lma-ai-stack/source/api/schema.graphql", "integ_plumbing"),
    # The Participant view resolver's tests hold its allowlist to the schema's
    # Participant types and to the list of what a Participant is shown.
    ("lma-ai-stack/source/api/schema.graphql", "lambdas"),
    ("docs/user-based-access-control.md", "lambdas"),
    ("README.md", "vp_template"),
    # The synthetic meeting kit's tests hold its START fields, channel names and
    # WebSocket START frame to the schema, the configuration layer and the
    # transcriber's CallMetaData (scripts/tests/test_synthetic_meetings.py).
    ("lma-ai-stack/source/api/schema.graphql", "demo_recorder"),
    # The local API server runs the API's own handlers in process and imports one
    # resolver (scripts/local/test_local_api.py).
    (f"{FUNCTIONS}/api_authorizer/**", "local"),
    (f"{FUNCTIONS}/api_dispatcher/**", "local"),
    (f"{FUNCTIONS}/realtime_handler/**", "local"),
    (f"{FUNCTIONS}/meeting_reopen_resolver/**", "local"),
    # The local deployment stands in for the launch calls the Virtual Participant
    # Manager makes (scripts/local/local_vp.py, scripts/local/test_local_vp.py).
    (f"{FUNCTIONS}/virtual_participant_manager/**", "local"),
    # The local deployment's tests read the functions it runs from the templates
    # (scripts/local/test_local_deployment.py), the meeting assistant's included.
    ("lma-meetingassist-setup-stack/template.yaml", "local"),
    ("lma-cognito-stack/deployment/lma-cognito-stack.yaml", "local"),
    # The release's tests read the ASR model catalog and the Virtual Participant's
    # Dockerfile, whose browser build argument a release sets
    # (scripts/local/test_local_release.py).
    ("lma-asr-microvm-stack/source/catalog.json", "local"),
    (f"{VP}/backend/Dockerfile", "local"),
    # ... and the Virtual Participant's component pins and the code that installs
    # them, which a release copies into its vp image.
    (f"{VP}/deploy-time-components.json", "local"),
    ("lib/lma_sdk/lma_sdk/_core/image_bootstrap/components.py", "local"),
    # ... and the transcriber's Dockerfile, whose ffmpeg-build stage a release
    # takes FFmpeg's source package from (local-deployment/release/
    # Dockerfile.ffmpeg-source).
    (f"{TRANSCRIBER}/source/app/Dockerfile", "local"),
    # The local deployment's MCP server builds the events the MCP authorizer and
    # server functions read, and its scripted meeting is checked against speaker
    # naming's rules (scripts/local/test_local_ai_mcp.py).
    (f"{FUNCTIONS}/mcp_api_key_authorizer/**", "local"),
    (f"{FUNCTIONS}/mcp_analytics/**", "local"),
    (f"{FUNCTIONS}/speaker_name_resolver/**", "local"),
    # The local deployment's server image must install every package the
    # functions require (scripts/local/test_local_deployment.py reads each one).
    (f"{FUNCTIONS}/*/requirements.txt", "local"),
    (f"{LAYERS}/configuration_layer/lma_channels/__init__.py", "demo_recorder"),
    (f"{TRANSCRIBER}/source/app/src/calleventdata/eventtypes.ts", "demo_recorder"),
    # ...and its cleanup to the partitions the meeting delete removes.
    (f"{FUNCTIONS}/meeting_controls_resolver/index.py", "demo_recorder"),
    # ...and read the AI stack through the AI stack tests' helper, which inlines its
    # nested templates.
    ("lma-ai-stack/test/ai_stack_templates.py", "vp_template"),
    # lma-main.yaml is read by the ASR bundle check, the configuration seeder's
    # tests and the SDK's publish tests. (The demo recorder's session helper reads it
    # too; that step takes the whole `templates` area.)
    ("lma-main.yaml", ("asr", "lambdas", "sdk_cli")),
    # The SDK's publish tests package the real browser extension stack and read the
    # version tokens in these files.
    ("lma-browser-extension-stack/public/manifest.json", "sdk_cli"),
    ("lma-browser-extension-stack/package.json", "sdk_cli"),
    ("lma-browser-extension-stack/template.yaml", "sdk_cli"),
    # The AI stack static tests scan every source file under utilities/ for
    # createVirtualParticipant selections (test_shared_with_access.py), and check the
    # anchors of every Markdown link into the parameters page in every *.md in the
    # repository (test_cloudformation_parameters_doc.py).
    ("utilities/**", "ai_stack_inputs"),
    # The AI stack static tests hold every GraphQL document the repository sends to
    # one root field (test_graphql_documents.py): the integration tests', and the
    # browser extension's and desktop app's one document each.
    ("integ-tests/**", "ai_stack_inputs"),
    ("lma-browser-extension-stack/src/lib/continue-meeting.ts", "ai_stack_inputs"),
    (
        "lma-desktop-capture-app-stack/source/macos/Sources/LMACaptureClient/MeetingReopen.swift",
        "ai_stack_inputs",
    ),
    ("lma-desktop-capture-app-stack/source/windows/Engine/MeetingReopen.cs", "ai_stack_inputs"),
    ("**/*.md", "ai_stack_inputs"),
    # The solution profile's cross-checks read the hosted MCP server's tool lists, the
    # Virtual Participant platform table, the shipped configuration presets, the
    # release Regions and the CHANGELOG (scripts/solution_profile/check.py,
    # CROSS_CHECK_SOURCES). Every file the profile cites as evidence is added by
    # evidence_paths() below.
    (f"{FUNCTIONS}/mcp_analytics/index.py", "solution_profile"),
    (f"{FUNCTIONS}/mcp_analytics/tool_definitions.py", "solution_profile"),
    (f"{FUNCTIONS}/mcp_analytics/tools/platform_helper.py", "solution_profile"),
    (f"{LAYERS}/configuration_layer/lma_config/presets/**", "solution_profile"),
    ("aws-release.sh", "solution_profile"),
    ("CHANGELOG.md", "solution_profile"),
    ("VERSION", "solution_profile"),
    # The release script's tests compare its Regions with the profile check's.
    ("scripts/solution_profile/check.py", "release_tooling"),
)

#: The solution profile's files, whose ``evidence`` entries name repository paths.
PROFILE_DIR = Path(__file__).resolve().parents[2] / "solution-profile"

_EVIDENCE_FLOW = re.compile(r"^\s*(?:- )?evidence:\s*\[(.*)\]\s*$")
_EVIDENCE_BLOCK = re.compile(r"^(\s*)(?:- )?evidence:\s*$")
_BLOCK_ITEM = re.compile(r"^(\s*)- (\S+)\s*$")


def read_evidence_paths(profile_dir: Path) -> frozenset[str] | None:
    """Every repository path the profile cites as evidence, without its ``#anchor``.

    A line reader for the two list forms the profile uses (``evidence: [a, b]`` and a
    block list under ``evidence:``), because this script runs before any Python
    package is installed and so cannot import PyYAML. ``test_changed_areas.py`` holds
    it to a YAML parse of the real profile. ``None`` when the profile cannot be read,
    which runs the profile's step for every change.
    """
    try:
        files = sorted(profile_dir.glob("*.yaml"))
        texts = [path.read_text(encoding="utf-8") for path in files]
    except OSError:
        return None
    if not files:
        return None
    found: set[str] = set()
    for text in texts:
        lines = text.splitlines()
        for i, line in enumerate(lines):
            flow = _EVIDENCE_FLOW.match(line)
            if flow:
                found.update(v.strip().strip("'\"") for v in flow.group(1).split(",") if v.strip())
                continue
            block = _EVIDENCE_BLOCK.match(line)
            if not block:
                continue
            for item_line in lines[i + 1 :]:
                item = _BLOCK_ITEM.match(item_line)
                if not item or len(item.group(1)) < len(block.group(1)):
                    break
                found.add(item.group(2).strip("'\""))
    return frozenset(
        entry.split("#", 1)[0].rstrip("/") for entry in found if not entry.startswith("https://")
    )


_EVIDENCE_CACHE: dict[Path, frozenset[str] | None] = {}


def evidence_paths() -> frozenset[str] | None:
    """:func:`read_evidence_paths` of this checkout's profile, read once."""
    if PROFILE_DIR not in _EVIDENCE_CACHE:
        _EVIDENCE_CACHE[PROFILE_DIR] = read_evidence_paths(PROFILE_DIR)
    return _EVIDENCE_CACHE[PROFILE_DIR]


def is_evidence(path: str, evidence: frozenset[str] | None) -> bool:
    """Whether ``path`` is, or is inside, a path the profile cites as evidence."""
    if evidence is None:
        return True
    return path in evidence or any(path.startswith(f"{entry}/") for entry in evidence)


@dataclass(frozen=True)
class Step:
    """One gated step (or group of steps) of the job, and the areas that need it."""

    title: str
    areas: frozenset[str]


def _step(title: str, *areas: str) -> Step:
    return Step(title, frozenset(areas))


#: Keyed by the name both CI configurations use: the GitHub step output
#: ``steps.areas.outputs.<key>`` and the GitLab variable ``CI_RUN_<KEY>``.
STEPS: dict[str, Step] = {
    "cfn_lint": _step(
        "Lint CloudFormation templates", "templates", "config_stacks", "remote_runner"
    ),
    # Seconds. Every template and every non-test Python, TypeScript and JavaScript
    # file (scripts/ci/check_arn_partitions.py), so it runs for a change to any of
    # them; the checker's own tests are in scripts/ci, which the always-run CI
    # tooling step runs.
    # Templates are in these areas (the continuum proxy's through EXTRA_RULES, the
    # review role's in pr_review); code is in partition_code wherever it sits.
    "arn_partitions": _step(
        "Check ARN partitions",
        "templates",
        "config_stacks",
        "remote_runner",
        "pr_review",
        "partition_code",
    ),
    # Seconds: the AWS GovCloud (US) transform of every deployed template
    # (lib/lma_sdk/lma_sdk/_core/govcloud), then cfn-lint for us-gov-west-1. The
    # transform is SDK code, so a change to it runs this as well.
    "govcloud_templates": _step(
        "Check the AWS GovCloud (US) templates",
        "templates",
        "config_stacks",
        "sdk_cli",
    ),
    "python_lint": _step(
        "Lint Python (ruff)",
        "lambdas",
        "layers",
        "pr_review",
        "demo_recorder",
        "local",
        "python_tooling",
        "solution_profile_check",
        "release_tooling",
        "extension_e2e_python",
        "security_tests",
        "remote_runner",
        "local_nightly",
    ),
    "sdk_cli": _step(
        "LMA SDK and CLI unit tests", "sdk_cli", "templates", "config_stacks", "test_fixtures"
    ),
    "lambdas": _step(
        "Lambda function unit tests",
        "lambdas",
        "layers",
        "api_definition",
        "config_stacks",
        "test_fixtures",
    ),
    "ui": _step("React UI lint and tests", "ui", "test_fixtures"),
    "typescript": _step("TypeScript build checks", "vp", "transcriber", "websocket_client"),
    "vp": _step("Virtual Participant unit tests", "vp"),
    "vp_template": _step(
        "Virtual Participant template tests", "vp", "vp_template", "sdk_cli", "templates"
    ),
    # Reads across nearly every stack, the Makefile and several docs pages, and takes
    # under a minute, so it runs for anything that is not wholly outside its reach.
    "ai_stack": _step(
        "AI stack static tests",
        "ai_stack_tests",
        "ai_stack_inputs",
        "ui",
        "lambdas",
        "layers",
        "api_definition",
        "vp",
        "vp_template",
        "transcriber",
        "asr",
        "templates",
        "config_stacks",
        "sdk_cli",
        "test_fixtures",
        "python_tooling",
        "docs",
    ),
    # Also runs the security tooling's tests (scripts/security/tests).
    "integ_plumbing": _step(
        "Integration-test plumbing tests", "integ_plumbing", "sdk_cli", "security_tests"
    ),
    "asr": _step("ASR MicroVM runtime tests", "asr"),
    # It installs lib/lma_sdk, so an SDK change runs it too.
    "load_simulator": _step("Load simulator tests", "load_simulator", "sdk_cli"),
    # Its false-positive test reads every docs page, so documentation runs it.
    # Both read CLAUDE.md and the skill files; the review harness's false-positive
    # test also reads every docs page, and the demo recorder checks its storyboard
    # against the demo page and the docs index.
    "pr_review": _step("Advisory AI review tests", "pr_review", "agent_instructions", "docs"),
    # Runs every suite in scripts/tests: the demo recorder's, the skill layout's and
    # the release script's. The release tests also read the docs site's sidebar, whose
    # area (docs_site) runs every step already.
    "demo_recorder": _step(
        "Demo recorder tests",
        "demo_recorder",
        "release_tooling",
        "agent_instructions",
        "docs",
        "templates",
    ),
    # The scripts/local unit tests import the API's authorizer, dispatcher and
    # realtime handler, the configuration layer, and read the templates' tables
    # and functions and the route map.
    "local": _step(
        "scripts/local tests", "local", "layers", "templates", "config_stacks", "api_definition"
    ),
    # Seconds. Runs for the profile and its check, for the files its cross-checks
    # read, and for any file the profile cites as evidence (a deleted or renamed
    # evidence file, or a changed heading an evidence anchor names, fails it).
    "solution_profile": _step("Solution profile check and tests", "solution_profile"),
    "transcriber": _step("WebSocket transcriber tests and smoke test", "transcriber"),
    "browser_extension": _step(
        "Browser extension tests, lint, build and browser smoke test", "browser_extension"
    ),
    # Separate jobs of the GitHub workflow, each gated as a whole; see
    # GITHUB_ONLY_STEPS.
    "desktop_windows": _step(
        "Desktop Capture App: Windows build and self-test (GitHub job)", "desktop_windows"
    ),
    "desktop_macos": _step(
        "Desktop Capture App: macOS build and self-test (GitHub job)", "desktop_macos"
    ),
    # `make images-smoke`: every image the publish builds (the transcriber and
    # Virtual Participant images, the AI stack's Lambda images and zips, the
    # meeting assistant setup stack's zips and layers), uploading nothing. Their
    # sources, the templates that name the Lambda builds, and lib/'s builders.
    "images_smoke": _step(
        "Publish-time image builds (GitHub job)",
        "vp",
        "transcriber",
        "lambdas",
        "layers",
        "templates",
        "sdk_cli",
    ),
}

#: Steps the GitLab pipeline does not run, and why. Each is a job of its own in the
#: GitHub workflow, on a hosted runner with something GitLab's runners lack (an
#: operating system, or a Docker daemon), and is gated as a whole by ``needs.select.outputs.<key>``. The GitLab job
#: still receives a ``CI_RUN_<KEY>`` for each, and ignores it.
GITHUB_ONLY_STEPS: dict[str, str] = {
    "desktop_windows": "needs a Windows runner (windows-latest); GitLab has none",
    "desktop_macos": "needs a macOS runner (macos-latest); GitLab has none",
    "images_smoke": (
        "needs a Docker daemon; GitLab has no runner here that can start one (its "
        "runners are unprivileged, so a docker-in-docker service never comes up)"
    ),
}


def primary_area(path: str) -> tuple[str, ...]:
    """The areas of the first rule that matches ``path``, or ``("unknown",)``."""
    for rule in PRIMARY_RULES:
        if rule.matches(path):
            return rule.areas
    return ("unknown",)


def areas_for(path: str) -> set[str]:
    """Every area a change to ``path`` puts the change in."""
    found = set(primary_area(path))
    for rule in EXTRA_RULES:
        if rule.matches(path):
            found.update(rule.areas)
    if is_evidence(path, evidence_paths()):
        found.add("solution_profile")
    return found


def classify(paths: Iterable[str]) -> dict[str, list[str]]:
    """Area -> the changed paths that put the change in it (sorted, de-duplicated)."""
    result: dict[str, list[str]] = {}
    for path in sorted({p.strip() for p in paths if p.strip()}):
        for area in areas_for(path):
            result.setdefault(area, []).append(path)
    return result


def docs_only(paths: Iterable[str]) -> bool:
    """True when every path is documentation by its PRIMARY area.

    Primary rather than all areas: ``docs/virtual-participant.md`` also runs the VP
    tests (they read it), but it is still a documentation change. This is the test the
    advisory AI review uses to decide that a new head needs no new model call, so an
    instruction file is never documentation here, even if a rule above were reordered:
    a change to what an agent or the reviewer is told counts as a code change.
    """
    listed = [p for p in (q.strip() for q in paths) if p]
    return all(primary_area(p) == ("docs",) and not is_instruction_path(p) for p in listed)


@dataclass
class Selection:
    """What to run, and why."""

    full: bool
    reason: str
    areas: dict[str, list[str]]
    steps: dict[str, bool]

    def triggers(self, key: str) -> list[str]:
        """The changed areas that made step ``key`` run."""
        return sorted(STEPS[key].areas & self.areas.keys())


def select(paths: Iterable[str] | None, full_reason: str = "") -> Selection:
    """Decide the steps for a change.

    ``paths=None`` (or a ``full_reason``) means a full run: a push to a long-lived
    branch, a manual run, or a change whose file list could not be computed.
    """
    if paths is None or full_reason:
        return Selection(True, full_reason or "no file list", {}, {key: True for key in STEPS})
    areas = classify(paths)
    if not areas:
        return Selection(
            True,
            "the change lists no files, which is unexpected, so every check runs",
            {},
            {key: True for key in STEPS},
        )
    forcing = sorted(FULL_RUN_AREAS & areas.keys())
    if forcing:
        return Selection(
            True,
            "files in " + ", ".join(f"`{a}`" for a in forcing) + " run every check",
            areas,
            {key: True for key in STEPS},
        )
    steps = {key: bool(step.areas & areas.keys()) for key, step in STEPS.items()}
    return Selection(False, "steps selected by the areas this change touches", areas, steps)


# --- rendering -----------------------------------------------------------------------

_MAX_LISTED = 5


def render_summary(selection: Selection) -> str:
    """Markdown for ``$GITHUB_STEP_SUMMARY`` and the job log."""
    lines = ["### Checks selected for this change", ""]
    if selection.full:
        lines += [f"**Every check runs:** {selection.reason}.", ""]
    else:
        ran = sum(selection.steps.values())
        lines += [
            f"**{ran} of {len(STEPS)} gated checks run**, chosen from the areas below "
            "by `scripts/ci/changed_areas.py`. Pushes to `develop` and `main` run "
            "everything.",
            "",
        ]
    if selection.areas:
        lines += ["| Area | Changed files |", "|---|---|"]
        for area in sorted(selection.areas):
            files = selection.areas[area]
            shown = ", ".join(f"`{f}`" for f in files[:_MAX_LISTED])
            if len(files) > _MAX_LISTED:
                shown += f" and {len(files) - _MAX_LISTED} more"
            lines.append(f"| `{area}` ({AREAS.get(area, area)}) | {shown} |")
        lines.append("")
    lines += ["| Check | Runs | Because |", "|---|---|---|"]
    for key, step in STEPS.items():
        if selection.full:
            because = "full run"
        elif selection.steps[key]:
            because = "changed: " + ", ".join(f"`{a}`" for a in selection.triggers(key))
        else:
            because = "nothing it covers changed"
        mark = "yes" if selection.steps[key] else "skipped"
        lines.append(f"| {step.title} | {mark} | {because} |")
    lines.append("")
    return "\n".join(lines)


def github_outputs(selection: Selection) -> str:
    """``key=value`` lines for ``$GITHUB_OUTPUT``."""
    out = [f"{key}={'true' if run else 'false'}" for key, run in selection.steps.items()]
    out.append(f"full={'true' if selection.full else 'false'}")
    out.append("areas=" + ",".join(sorted(selection.areas)))
    return "\n".join(out) + "\n"


def shell_assignments(selection: Selection) -> str:
    """``CI_RUN_<KEY>=true|false`` lines for a POSIX shell to source (GitLab)."""
    out = [
        f"CI_RUN_{key.upper()}={'true' if run else 'false'}" for key, run in selection.steps.items()
    ]
    return "\n".join(out) + "\n"


# --- git -----------------------------------------------------------------------------


class DiffUnavailable(Exception):
    """The changed-file list could not be computed; the caller runs everything."""


def _git(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(  # noqa: S603 - fixed argv, no shell
        ["git", *args], capture_output=True, text=True, check=False
    )


def changed_files(base: str, head: str, fetch_remote: str = "") -> list[str]:
    """``git diff --name-only base head``, fetching ``base`` first if it is absent.

    Both sides of a rename are listed (``--no-renames``), so a file moved out of an
    area counts against that area as well as the one it moved to.
    """
    for rev in (base, head):
        if _git("cat-file", "-e", f"{rev}^{{commit}}").returncode == 0:
            continue
        if fetch_remote:
            _git("fetch", "--quiet", "--depth=1", fetch_remote, rev)
        if _git("cat-file", "-e", f"{rev}^{{commit}}").returncode != 0:
            raise DiffUnavailable(f"{rev} is not available in this clone")
    result = _git("diff", "--name-only", "--no-renames", base, head)
    if result.returncode != 0:
        raise DiffUnavailable(f"git diff failed: {result.stderr.strip()[:200]}")
    return [line for line in result.stdout.splitlines() if line.strip()]


# --- command line --------------------------------------------------------------------


def parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    source = parser.add_mutually_exclusive_group(required=True)
    source.add_argument("--all", metavar="REASON", help="run every step, for this reason")
    source.add_argument("--base", help="diff from this revision (with --head)")
    source.add_argument(
        "--files-from", metavar="PATH", help="read changed paths from a file, or - for stdin"
    )
    parser.add_argument("--head", default="HEAD", help="diff to this revision (default HEAD)")
    parser.add_argument(
        "--fetch", metavar="REMOTE", default="", help="fetch a missing --base from REMOTE"
    )
    parser.add_argument("--github-output", type=Path, help="append step outputs to this file")
    parser.add_argument("--summary", type=Path, help="append the Markdown summary to this file")
    parser.add_argument("--shell", type=Path, help="write CI_RUN_<KEY> assignments to this file")
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> int:
    args = parse_args(argv)
    if args.all:
        selection = select(None, full_reason=args.all)
    elif args.files_from:
        text = sys.stdin.read() if args.files_from == "-" else Path(args.files_from).read_text()
        selection = select(text.splitlines())
    else:
        try:
            selection = select(changed_files(args.base, args.head, args.fetch))
        except DiffUnavailable as error:
            selection = select(None, full_reason=f"the changed files could not be listed ({error})")

    summary = render_summary(selection)
    print(summary)
    if args.github_output:
        with args.github_output.open("a", encoding="utf-8") as handle:
            handle.write(github_outputs(selection))
    if args.summary:
        with args.summary.open("a", encoding="utf-8") as handle:
            handle.write(summary + "\n")
    if args.shell:
        args.shell.write_text(shell_assignments(selection), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
