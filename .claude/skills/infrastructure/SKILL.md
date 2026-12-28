---
name: infrastructure
description: "Use when changing CloudFormation or SAM templates: nested stacks, parameters, IAM, partition-safe ARNs, GovCloud rules and the AI stack's resource budget."
---

# Infrastructure — CloudFormation / SAM / IaC — LMA

Conventions for CloudFormation and SAM templates in the Live Meeting
Assistant project. Read alongside `../backend-lambda/SKILL.md` (function-side
conventions) and `../code-review/SKILL.md` (pre-commit checklist).

## Architecture Overview

LMA is a set of **nested CloudFormation stacks** orchestrated by
`lma-main.yaml` at the repo root (`Transform: AWS::Serverless-2016-10-31`).

| Nested stack template (`*/deployment/*.yaml`) | Purpose |
|---|---|
| `lma-ai-stack/deployment/lma-ai-stack.yaml` | Lambdas, Cognito, DynamoDB, UI (CloudFront); nests the LMA API stacks |
| `lma-ai-stack/deployment/lma-ai-lambda-resolvers.yaml` | Nested in the AI stack: the resolver Lambda functions of the LMA API's Lambda-served fields |
| `lma-websocket-transcriber-stack/` | ECS Fargate WebSocket → Transcribe → Kinesis |
| `lma-virtual-participant-stack/` | ECS Fargate headless Chrome (Puppeteer) |
| `lma-vpc-stack/` | VPC, security groups, NAT |
| `lma-meetingassist-setup-stack/` | Meeting assistant config + Strands agent |
| `lma-bedrockkb-stack/` | Bedrock Knowledge Base |
| `lma-cognito-stack/` | User / identity pools |
| `lma-llm-template-setup-stack/` | LLM prompt templates in DynamoDB |
| `lma-chat-button-config-stack/` | Chat UI button config |
| `lma-nova-sonic-config-stack/` | Nova Sonic voice assistant config |

## Key Parameters (in `lma-main.yaml`)

- `AdminEmail`, `AllowedSignUpEmailDomain`
- `PermissionsBoundaryArn` — applies to all IAM roles when non-empty
- `CustomerManagedEncryptionKeyArn` — KMS key for CloudWatch Logs / DynamoDB / SQS
- `EnableDataRetentionOnDelete` — toggles `Retain` vs `Delete` deletion policies
- Knowledge-base parameters, etc.

Runtime settings (Bedrock model choices, Amazon Transcribe options, voice
assistant settings, the meeting inactivity timeout and similar) are not stack
parameters: they are settings on the web UI's Configuration page.
`lma-ai-stack/source/lambda_layers/configuration_layer/lma_config/setting_defaults.json`
maps each former parameter to its section and setting. Do not add a stack
parameter for a value an Admin can change on that page. The exception is the
two retention periods (`lma_config/parameter_defaults.json`), which stay stack
parameters because they are upper limits as well as defaults.

## CRITICAL: GovCloud Compatibility Rules

Every template change MUST follow these rules:

1. **ARN partition**: Use
   `!Sub "arn:${AWS::Partition}:service:${AWS::Region}:${AWS::AccountId}:resource"`
   - Never hardcode `arn:aws:` — it breaks in GovCloud (`arn:aws-us-gov:`).
     That includes AWS managed policy ARNs
     (`!Sub "arn:${AWS::Partition}:iam::aws:policy/..."`), EventBridge
     Scheduler universal targets, and ARNs built in inline `ZipFile` code
     (take the partition from an ARN the function is given).
   - `AllowedPattern` regexes accept any partition: `arn:aws[a-zA-Z-]*:`
     (e.g. `"^(|arn:aws[a-zA-Z-]*:lambda:.*)$"`).
   - Example ARNs in `Description` / `ConstraintDescription` text are fine.
   - Console links in Outputs use the `ConsoleDomain` mapping:
     `https://${AWS::Region}.${Domain}/...` with
     `Domain: !FindInMap [ConsoleDomain, !Ref "AWS::Partition", Domain]`.
   - A Cognito identity pool role also trusts the GovCloud principals
     (`cognito-identity-us-gov.amazonaws.com`,
     `cognito-identity.us-gov-east-1.amazonaws.com`) behind
     `IsGovCloudPartition`, so the commercial trust policy is unchanged (see
     `lma-cognito-stack/deployment/lma-cognito-stack.yaml`).
   - `make check-arn-partitions` (`scripts/ci/check_arn_partitions.py`) enforces
     these in every template and in non-test Python, TypeScript and JavaScript; CI
     runs it. A
     legitimate exception goes in its `ALLOWLIST` with a reason.

2. **Service endpoints**: Use `!Sub "service.${AWS::URLSuffix}"`
   - Never hardcode `amazonaws.com` — China uses `amazonaws.com.cn`
   - Common LMA usage: `!Sub "states.${AWS::URLSuffix}"`,
     `!Sub "lambda.${AWS::URLSuffix}"`

3. **Permissions boundary**: Use `!If [HasPermissionsBoundary, ...]` on
   every IAM role:
   ```yaml
   Conditions:
     HasPermissionsBoundary: !Not [!Equals [!Ref PermissionsBoundaryArn, ""]]
   # ...
   PermissionsBoundary: !If
     - HasPermissionsBoundary
     - !Ref PermissionsBoundaryArn
     - !Ref AWS::NoValue
   ```

4. **GovCloud transform**: GovCloud lacks CloudFront, Lambda@Edge, S3 Vectors
   and Lambda MicroVMs, so `lma publish --govcloud` removes them from a transformed
   copy of every template (`lib/lma_sdk/lma_sdk/_core/govcloud/rules.py`, one
   function per template; see `docs/govcloud-deployment.md`). A rule names the
   logical ids it removes or rewrites and fails when one is gone, so renaming or
   removing one of those resources, adding a nested stack, or adding a resource of
   one of those types needs a matching change to the rules.
   `make check-govcloud-templates` (CI: `Check the AWS GovCloud (US) templates`)
   runs the transform over the source templates and cfn-lint for us-gov-west-1.

5. **Verify**: `make check-arn-partitions`, `make check-govcloud-templates`,
   `make lint-cfn-lint`, `make lint-yamllint`, `make lint-validate` (in `lma-ai-stack/`).

## Canonical Lambda Resource Pattern

Reference: `lma-ai-stack/deployment/lma-ai-stack.yaml:849-893`
(`BackfillWorkerFunctionLogGroup` at 849, `BackfillWorkerFunction` at 856).

```yaml
MyFunctionLogGroup:
  Type: AWS::Logs::LogGroup
  Properties:
    LogGroupName: !Sub "/${AWS::StackName}/lambda/MyFunction"
    RetentionInDays: !Ref CloudWatchLogsExpirationInDays
    KmsKeyId: !Ref CustomerManagedEncryptionKeyArn

MyFunction:
  Type: AWS::Serverless::Function
  Metadata:
    # Built by `lma publish` (lambda_build.py); Layers names the
    # source/lambda_layers/ directories the code imports.
    LmaImage:
      Source: ../source/lambda_functions/my_function
      Layers:
        - configuration_layer
    cfn_nag:
      rules_to_suppress:
        - id: W89
          reason: "Function does not require VPC access — only interacts with DynamoDB"
        - id: W92
          reason: "Function does not require reserved concurrency"
  # checkov:skip=CKV_AWS_116: "DLQ not required - Step Functions handles retries"
  # checkov:skip=CKV_AWS_117: "Function does not require VPC access"
  # checkov:skip=CKV_AWS_115: "Function does not require reserved concurrency"
  # checkov:skip=CKV_AWS_173: "Environment variables do not contain sensitive data"
  Properties:
    FunctionName: !Sub "${LMAStackName}-MyFunction-img"   # only if a fixed name is needed
    PackageType: Image
    ImageUri: !Sub "${LambdaImagesStack.Outputs.RepositoryUri}@<IMAGE_DIGEST:my_function.x86_64>"
    ImageConfig:
      Command:
        - lambda_function.handler
    Description: One-line description of what this function does
    Timeout: 60
    MemorySize: 256
    Tracing: Active                       # X-Ray tracing
    LoggingConfig:
      LogGroup: !Ref MyFunctionLogGroup
    Environment:
      Variables:
        LOG_LEVEL: !Ref LogLevel
        STACK_NAME: !Ref AWS::StackName
    Policies:
      - DynamoDBCrudPolicy:
          TableName: !Ref EventSourcingTable
      - Statement:
          - Effect: Allow
            Action:
              - kms:Encrypt
              - kms:Decrypt
              - kms:ReEncrypt*
              - kms:GenerateDataKey*
              - kms:DescribeKey
            Resource: !Ref CustomerManagedEncryptionKeyArn
  DependsOn:
    - MyFunctionLogGroup     # prevents Lambda from auto-creating a conflicting log group
```

If the function defines its own IAM role (instead of letting SAM generate
one), the role MUST include the `PermissionsBoundary` `!If` conditional —
see `lma-ai-stack/deployment/lma-ai-stack.yaml:894-907` for the
`BackfillStateMachineRole` example.

## cfn-nag / checkov Suppression Rules

- **Every** suppressed rule needs a `reason:` (cfn-nag) or rationale comment
  (checkov) — see canonical `reason:` strings in
  `lma-ai-stack/deployment/lma-ai-stack.yaml:858-868`
- Common LMA reasons:
  - `W89: Function does not require VPC access — only interacts with <service>`
  - `W92: Function does not require reserved concurrency`
  - `W76: Complexity necessary for this orchestration`
  - `CKV_AWS_116: DLQ not required - Step Functions handles retries`
  - `CKV_AWS_117: Function does not require VPC access`
  - `CKV_AWS_115: Function does not require reserved concurrency`
  - `CKV_AWS_173: Environment variables do not contain sensitive data`

## Encryption & Retention

- DynamoDB tables, CloudWatch Log Groups, S3 buckets, and SQS queues all use
  `CustomerManagedEncryptionKeyArn` (KMS) where supported
- Stateful resources alternate `DeletionPolicy` based on
  `EnableDataRetentionOnDelete`:
  ```yaml
  DeletionPolicy: !If [HasDataRetention, Retain, Delete]
  UpdateReplacePolicy: !If [HasDataRetention, Retain, Delete]
  ```

## Build & Deploy

**AWS profile:** Always export `AWS_PROFILE=default` before any build / deploy
/ test command. Other profiles (e.g. `bedrock`) point at unrelated accounts
and will fail with `AccessDenied` on S3/CloudFormation.

**Full publish (recommended for releases):**
```bash
AWS_PROFILE=default ./publish.sh <cfn_bucket_basename> <cfn_prefix> <region> [public]
```
Validates dependencies, builds all stacks (SAM + npm), uploads artifacts to
S3, prints CloudFormation deploy URLs. End-to-end deployment via the
emitted URL takes 35–40 minutes.

**The AI stack:** its Python functions are container images and zips that
`lma publish` builds (`lib/lma_sdk/lma_sdk/_core/lambda_build.py`; see
`docs/deployment-artifacts.md`), so `make build`, `make package` and `make
deploy` in `lma-ai-stack/` stop with a pointer to `lma deploy --from-code .`.
A new Python function there is `PackageType: Image` with `ImageConfig.Command`
and `Metadata.LmaImage` (`Source`, and `Layers` for the `source/lambda_layers/`
directories it uses); `lma-ai-stack/test/test_lambda_packaging.py` checks it.

**Deploying from local code with the LMA CLI:**
`lma deploy --from-code` exits 0 but **no-ops if there are untracked files
in the bundle** — make sure new files are committed (or at least tracked)
before running it. (See `[[feedback_lma_deploy_untracked_files]]`.)

## Lint Commands (in `lma-ai-stack/`)

```bash
make lint-cfn-lint              # cfn-lint
make lint-yamllint              # YAML lint
make lint-validate              # SAM template validation
make lint-cfn-policy-validator  # IAM policy validator
make lint-cfn                   # all of the above + cfn_nag
```

## AI Stack Resource Budget

CloudFormation refuses a template with more than 500 resources, counted after
the SAM transform (which adds a role per function without one, a permission per
event, and so on). `lma-ai-stack/test/test_resource_budget.py` runs the
transform and holds every AI stack template to 470. When it fails, make room
rather than raising the number:

- A new resolver Lambda for an LMA API field goes in
  `lma-ai-lambda-resolvers.yaml` with its role and log group; the API stack's
  dispatcher invokes it by the ARN that stack outputs (add the field's route to
  `lma-ai-stack/source/lambda_layers/configuration_layer/lma_api/specs/api_routes.json`
  and the function to the field function map). The template header says what
  qualifies.
- Anything else stateless and cohesive can move into a new nested stack declared
  the same way (`TemplateURL: ../deployment/<file>.yaml`, added to
  `CFN_TEMPLATES` in the root `Makefile`).
- Never move a table, bucket, key, user pool, stream or the REST or WebSocket API.
- CloudFormation creates a moved resource before it deletes the original, so a
  moved log group, data source or named function needs a new name;
  `test_ai_stack_nested_templates.py` checks the log group and data source rules.

Tests that read the AI stack's resources (those under `lma-ai-stack/test/`,
the VP stack's `test_ai_stack_vnc_alb.py`) read them through
`lma-ai-stack/test/ai_stack_templates.py`: `flattened()` for the stack with its
nested templates inlined, `all_template_paths()` for the files. A test that
loads `lma-ai-stack.yaml` directly sees only the parent's resources and stops
checking anything that moves, without failing, so a new test should use the
helper. The exceptions check each file on purpose: `test_resource_budget.py`,
`test_ai_stack_nested_templates.py` and `test_log_destinations.py`. The Lambda
suites' own tests under `source/lambda_functions/` read only resources that are
still in the parent.

## Common Red Flags

- New hardcoded `arn:aws:`, in a value or an `AllowedPattern` (rule 1)
- A console link without the `ConsoleDomain` mapping, or a Cognito identity
  pool role without the GovCloud principals (rule 1)
- New hardcoded `amazonaws.com`
- New IAM role missing the `PermissionsBoundary` `!If` block
- New Lambda without a dedicated `LogGroup` + `LoggingConfig.LogGroup`
- New `LogGroup` missing `KmsKeyId: !Ref CustomerManagedEncryptionKeyArn`
- cfn-nag suppression without `reason:`
- checkov skip without an inline rationale comment
- New `Resource: "*"` in an IAM policy without a justification suppression
- Missing `DependsOn: [<FunctionName>LogGroup]` (causes log-group conflicts
  on first deploy)

## Helpful File References

- Umbrella stack: `lma-main.yaml` (parameters at lines ~474–640;
  `HasPermissionsBoundary` condition at 999)
- Canonical Lambda example:
  `lma-ai-stack/deployment/lma-ai-stack.yaml:849-893`
- Canonical IAM role with PermissionsBoundary:
  `lma-ai-stack/deployment/lma-ai-stack.yaml:894-907`
- Build/deploy entry: `publish.sh` at repo root; per-stack `Makefile`
  targets in `lma-ai-stack/Makefile`
