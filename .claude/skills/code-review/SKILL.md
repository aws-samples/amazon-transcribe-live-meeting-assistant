---
name: code-review
description: "Use before committing or returning your own change: the pre-submit self-review checklist (which tests to run, Python, UI, infrastructure, security and public commit text)."
---

# Code Review Checklist — LMA (pre-commit self-review)

Use this skill before returning a change to the user. It is the pre-commit
companion to `../pr-review/SKILL.md` (which reviews someone else's PR/MR).

## Pre-Submit Commands

On a shared host, run anything heavy in this list (a whole suite, `make
docker-build-check*`, a from-code deploy) on the remote runner: `make remote
TARGET="<targets>"` or `make remote-deploy STACK=<name> PREFIX=<prefix>`
(`docs/remote-runner.md`). Single test files stay local.

If the change is going to a PR, the `Lint and unit tests` CI check runs every
suite below on each push (see "Testing: let CI run the full suites" in
`CLAUDE.md`). Before pushing, run only the tests for the code you changed, plus
anything CI does not cover; do not run the full suites locally as well. The
commands below are the reference for what each stack runs, and for work that
will not go through a PR.

LMA does not have a single root `make lint` / `make test`. Run the targets in
the stack(s) you touched.

**AI stack (Python Lambdas + UI + main CFN templates) — `lma-ai-stack/`:**

```bash
cd lma-ai-stack
make lint-pylint        # Pylint (line-length 100, fail-under 5.0)
make lint-mypy          # mypy type checking
make lint-bandit        # Python security scanning
make lint-cfn-lint      # cfn-lint
make lint-yamllint      # YAML lint
make lint-validate      # SAM template validation
make lint-eslint        # JS/TS lint (UI + Lambda JS)
make lint-prettier      # JS/TS format check
make lint-state-machines# Step Functions linting
make lint               # All of the above (cfn + python + js + state machines)
make test               # SAM unit + local-invoke tests
```

**WebSocket transcriber — `lma-websocket-transcriber-stack/source/app/`:**

```bash
cd lma-websocket-transcriber-stack/source/app
npm install && npm run build   # TypeScript build
npm test                       # node:test unit tests
```

**Virtual Participant — `lma-virtual-participant-stack/backend/`:**

```bash
cd lma-virtual-participant-stack/backend
npm install && npm run build   # TypeScript build
```

**UI dev/build — `lma-ai-stack/source/ui/`:**

```bash
cd lma-ai-stack/source/ui
npm install && npm start    # Vite dev server
npm run build               # Production build
npm test                    # vitest
```

**AWS profile:** Always export `AWS_PROFILE=default` for any build / deploy /
test command that touches AWS APIs. Other profiles (e.g. `bedrock`) point at
unrelated accounts and will fail with `AccessDenied`.

## Python Lambda Review (`lma-ai-stack/source/lambda_functions/`)

### Style & Formatting
- [ ] Pylint passes (`make lint-pylint`) — line length **100**, `fail-under=5.0`,
      `max-args=5`, `max-locals=15` (see `lma-ai-stack/.pylintrc`)
- [ ] Flake8 passes (`make lint-flake8`) — same 100-char limit, ignores
      `E203,E501,W293,F401,F811,F841,F541,E711,E712,E722` (see `.flake8`)
- [ ] Ruff format applied (double quotes, py312, line-length 100) — see
      `lma-ai-stack/pyproject.toml`
- [ ] mypy passes (`make lint-mypy`)
- [ ] Bandit passes (`make lint-bandit`)
- [ ] Copyright header present at top of every Python file:
  ```python
  #!/usr/bin/env python3.12
  # Copyright (c) 2025 Amazon.com
  # This file is licensed under the MIT-0 License.
  # See the LICENSE file in the project root for full license information.
  ```

### Lambda Conventions
- [ ] Handler signature `handler(event, context: LambdaContext)` (or
      `lambda_handler(...)` when matched by the SAM `Handler:` property) in
      `lambda_function.py` (preferred) or `index.py`
- [ ] Logging via `aws_lambda_powertools.Logger`:
  ```python
  from aws_lambda_powertools import Logger
  from aws_lambda_powertools.utilities.typing import LambdaContext
  LOGGER = Logger(location="%(filename)s:%(lineno)d - %(funcName)s()")
  ```
- [ ] Handler decorated with `@LOGGER.inject_lambda_context` where useful
- [ ] AWS clients initialized at **module level** with retry config:
  ```python
  from botocore.config import Config as BotoCoreConfig
  CLIENT_CONFIG = BotoCoreConfig(retries={"mode": "adaptive", "max_attempts": 3})
  ```
- [ ] Bedrock clients use the more aggressive retry profile
      (`max_attempts=50, mode="adaptive"`) — required for cross-region
      inference profile reliability
- [ ] X-Ray tracing enabled via SAM template (`Tracing: Active` /
      `TracingConfig: Mode: Active`); manual `patch_all()` in code is **not**
      the LMA convention
- [ ] Type hints on function signatures; `TYPE_CHECKING` guard for
      `mypy_boto3_*` stubs that aren't available at runtime
- [ ] Explicit `botocore.exceptions.ClientError` catches; use
      `LOGGER.exception(...)` or `LOGGER.error(..., exc_info=True)` when
      re-raising
- [ ] No hardcoded AWS account IDs or regions
- [ ] Shared utilities reused from the Lambda layer at
      `lma-ai-stack/source/lambda_layers/transcript_enrichment_layer/` —
      `appsync_utils`, `eventprocessor_utils`, `graphql_helpers`. Don't
      duplicate code that already lives there.

## Frontend UI Review (`lma-ai-stack/source/ui/`)

### Style & Formatting
- [ ] ESLint passes (`make lint-eslint` or
      `cd lma-ai-stack/source/ui && npx eslint .`) — config:
      airbnb + plugin:react/recommended + plugin:prettier/recommended
- [ ] Prettier applied (printWidth **120**, single quotes, trailing
      commas) — see `lma-ai-stack/source/ui/.prettierrc`
- [ ] Max line length 120; unix linebreaks

### Component Standards
- [ ] **Arrow function components** (enforced by ESLint
      `react/function-component-definition: namedComponents = arrow-function`)
- [ ] Cloudscape Design System components (`@cloudscape-design/components`)
- [ ] `ConsoleLogger` from `aws-amplify/utils` for logging in production code
      (`no-console` is currently `off` in eslintrc, but new code should still
      prefer `ConsoleLogger`)
- [ ] React Context for state (`AppContext`, `CallsContext`, `SettingsContext`
      under `src/contexts/`); no Redux
- [ ] **New** custom hooks in kebab-case (`use-aws-config.js`,
      `use-current-session-creds.js`); existing hooks keep their current name

### GraphQL / LMA API
- [ ] If the API schema
      (`lma-ai-stack/source/api/schema.graphql`) changed, the
      field's route in `lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json` and the
      UI client operations in `lma-ai-stack/source/ui/src/graphql/` are
      updated together
- [ ] `mutations.js` is auto-generated and starts with `/* eslint-disable */`
      — don't reformat it; if you need a new mutation, regenerate
- [ ] Operation files under `src/graphql/queries/*.js` keep the copyright
      header

## Infrastructure Review (CloudFormation / SAM)

### GovCloud & Partition Compatibility
- [ ] No hardcoded `arn:aws:` literals — use
      `!Sub "arn:${AWS::Partition}:..."`; an `AllowedPattern` accepts any
      partition (`^(|arn:aws[a-zA-Z-]*:lambda:.*)$`); run
      `make check-arn-partitions`
- [ ] No new hardcoded `amazonaws.com` — use `${AWS::URLSuffix}` (e.g.
      `!Sub "states.${AWS::URLSuffix}"`)
- [ ] `make lint-cfn-lint` and `make lint-yamllint` pass
- [ ] `make lint-validate` (SAM validate) passes

### Lambda Resource Pattern (canonical example:
`lma-ai-stack/deployment/lma-ai-stack.yaml:849-893`)
- [ ] Dedicated `AWS::Logs::LogGroup` named
      `!Sub "/${AWS::StackName}/lambda/<FunctionName>"` with KMS encryption
      (`KmsKeyId: !Ref CustomerManagedEncryptionKeyArn`)
- [ ] Function references that LogGroup via
      `LoggingConfig.LogGroup: !Ref <FunctionName>LogGroup`
- [ ] `Runtime: python3.12`
- [ ] cfn-nag suppressions in `Metadata` include a `reason:` field for every
      rule (e.g. `W89`, `W92`, `W76`)
- [ ] checkov skip comments include rationale (e.g.
      `# checkov:skip=CKV_AWS_116: "DLQ not required - Step Functions retries"`)
- [ ] If the function defines its own IAM role, the role has the
      `PermissionsBoundary` conditional:
      `!If [HasPermissionsBoundary, !Ref PermissionsBoundaryArn, !Ref AWS::NoValue]`
- [ ] `DependsOn: [ <FunctionName>LogGroup ]` so Lambda doesn't auto-create a
      conflicting log group

### Security
- [ ] No credentials, API keys, or secrets in code or templates
- [ ] No full JWT tokens or session tokens logged in plaintext
- [ ] S3 access scoped — flag new wildcard `Resource: "*"` on S3 actions
      without a written justification in a `reason:` suppression
- [ ] Input validation on new API surfaces; `DOMPurify` for HTML rendering in
      the UI

## Documentation
- [ ] User-facing changes update `CHANGELOG.md` (Keep-a-Changelog format)
- [ ] New feature docs added under `docs/` with YAML frontmatter:
  ```markdown
  ---
  title: "Feature Title"
  deployment: [cloud]   # or [local], or [cloud, local]
  ---
  ```
  A page for both deployments says where a local deployment differs in a
  `:::local` ... `:::` note (see `docs/deployment-options.md`); a cloud-only
  page may use one to say that its feature is not available locally.
- [ ] License/copyright line below the frontmatter
- [ ] New doc linked from `docs/INDEX.md` where appropriate
- [ ] Public Python functions/classes have docstrings
- [ ] Complex logic has inline `# why` comments (not `# what`)

### Write comments against the merge base, not against your branch

- [ ] No comment, docstring or doc describes an **earlier commit of your own
      branch** as though it were released behaviour
- [ ] No comment refers to **the changeset itself** — "this change", "this PR",
      "this round", "the review that prompted this". True when written, meaningless
      once merged, because there is then nothing for "this" to point at

This is the defect the automated reviewer reports most often in this repository's
own tooling, and it is close to invisible to the author: the "before" state being
described is vivid in your memory and absent from the repository. A reader at the
merge base cannot see it, so the comment sends them looking for something that
never existed.

The test: **would this sentence still be true and findable for someone reading
only `develop`?**

- ✅ *"`_request` wraps only connect-time failures; errors while reading the body
  escape unwrapped, so they are listed here."* — states the distinction that
  makes the code right.
- ❌ *"…and an earlier version of this tuple did not cover them."* — the earlier
  version exists only in your branch's history.
- ❌ *"`check_status` **now** logs a warning."* — there is no "now" if the
  function is new; nothing ever failed silently in a released version.
- ❌ *"`X` **used to** sit here."* — if `X` never merged, this describes a state
  no deployed system had.
- ❌ *"…which is precisely the mistake **this change** exists to correct."* —
  the second class: not false about history, just unresolvable. After merge there
  is no "this change". Say the durable form — *"untested code on a path that never
  runs is not added"* — which is the rule, not the occasion for it.

Development history **is** worth recording when it explains why code has the
shape it does — keep it, and label it as history so it cannot be mistaken for a
changelog: *"an earlier version of this guard tripped on 15 of 49 documentation
pages — measured"* teaches, where *"the guard no longer over-matches"* misleads.

⚠️ **The watch-list is a trigger, not the test.** Grepping `now`, `no longer`,
`used to`, `previously`, `was renamed`, `an earlier version` and `the first
version` finds most of it. The phrasings that survive a grep contain none of those
words — *"which an earlier version of this test asserted"*, *"the mistake this
change exists to correct"* — so apply the question to every comment you touched.
The list only tells you where to start looking.

Those words are all fine in a **test assertion message**, which fires on a future
regression (`"the job no longer excludes drafts"` is correct — it describes the
state that caused the failure), and in a runtime diagnostic.

When checking your own diff for this, diff against the **merge base**, not
against `develop`: `git diff $(git merge-base develop HEAD)..HEAD`. Using
`develop` lists every file that changed on it since you branched, which both
buries your own changes and is the same confusion that produced the defect.

## Testing
- [ ] Unit tests live alongside the Lambda
      (`lma-ai-stack/source/lambda_functions/<name>/test_*.py`); reuse the
      pattern in existing tests (e.g. `mcp_analytics/test_jsonrpc.py`)
- [ ] AWS calls mocked with `unittest.mock` / `MagicMock` (or `moto` if AWS
      service-level mocking is needed)
- [ ] The tests for the code you changed pass locally (run that file or
      directory, not the whole suite)
- [ ] The full suites are left to the `Lint and unit tests` CI check; read its
      result on the PR rather than re-running them locally
- [ ] Anything CI does not cover was run locally where the change needs it:
      `make docker-build-check*`, integration tests on a live stack, mypy,
      bandit, `pip install -r` for a changed requirements file

## Git Workflow
- [ ] Branch from `develop` using prefix: `feature/`, `fix/`, `docs/`,
      `chore/`, or `release/`
- [ ] Focused, single-issue change — no unrelated reformatting
- [ ] PR targets `develop` (NOT `main`)
- [ ] `VERSION` bumped if change scope requires it
- [ ] Commit message style consistent with recent history
      (`feat(scope):`, `fix(scope):`, `chore:`, etc.)

## Memory Notes
See `[[feedback_lma_deploy_untracked_files]]` — `lma deploy --from-code`
exits 0 but no-ops if there are untracked files in the bundle. Make sure
new files are tracked before relying on a `--from-code` deploy.
