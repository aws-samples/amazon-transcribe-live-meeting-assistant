---
name: test-upgrade
description: "Use to validate an in-place CloudFormation stack update of LMA from one release to another (or to local code), including recovery when the update or its rollback fails."
---

# Test a Stack Upgrade — LMA (version X to version Y)

Use this skill to answer "does updating an LMA stack from X to Y apply cleanly,
and does the stack still work afterwards?" It reproduces what a customer does
with **Update stack** in the CloudFormation console, or with `lma deploy`, on
a stack that already exists. Reach for it when a user reports that an update
failed or rolled back, before a release whose templates change a nested stack,
and when a release adds migration notes to
`docs/stack-updates-and-upgrades.md`.

It is about the update itself. For the test suites to run on the upgraded stack
see [integ-tests](../integ-tests/SKILL.md); for the security set see
[run-security-tests](../run-security-tests/SKILL.md).

Every command here creates, updates or deletes real resources in an AWS
account. Use `AWS_PROFILE=default` (see `CLAUDE.md`), confirm the account with
`AWS_PROFILE=default aws sts get-caller-identity` first, use a throwaway stack
name, and never point this at a stack someone else depends on.

## 0. Inputs

- **FROM** and **TO** versions, for example `0.4.0` and `0.4.1`, or TO = the
  current `develop`.
- A **throwaway stack name**, for example `lma-upg-040-041`.
- The **Region**: one where the account has a free VPC (check the VPC quota
  first; a create that fails in `VPCSTACK` costs a full build and a rollback),
  `us-east-1` unless you have a reason otherwise. `us-east-1` also supports
  Lambda MicroVMs, so the ASR MicroVM stack deploys there by default.
- An **admin email** you can read: stack creation emails the admin user a
  temporary password.

## 1. Get each version's template

Only the **current** release is published at a fixed public URL. Each Region's
`lma-main.yaml` is overwritten at every release (the table in
`docs/stack-updates-and-upgrades.md`, "Template URLs by Region"; the same URLs
are what `lma deploy` uses when given no template), and earlier releases'
main templates are not kept at a versioned public key. The CHANGELOG release
sections and the GitHub release notes do not carry template URLs either. So:

- **The current release** (the newest `## [x.y.z]` section of `CHANGELOG.md`,
  and `git tag --sort=-creatordate | head -1`): use its public template URL.
- **Any earlier release, or unreleased code**: build it from its git tag or
  branch into your own artifact bucket, and deploy the template that build
  prints.

```bash
git fetch github --tags -q
git worktree add ../lma-v0.4.0 v0.4.0          # FROM, on real disk, not /tmp
cd ../lma-v0.4.0 && make setup-cli-dev          # that tag's own CLI and SDK
```

Build each version with **its own** checkout's `.venv/bin/lma`, not the
current one: the build logic lives in the SDK, and a newer SDK building an
older tree is not what that release shipped.

## 2. How `lma deploy` behaves, and the four traps

`lma deploy` creates the stack when it does not exist and updates it when it
does. On an update it reuses every parameter's previous value unless you pass
`-p Key=Value`, and on a create it fills in the template's defaults, so
`--admin-email` is the only parameter a create needs (`AdminEmail` is the
only parameter of `lma-main.yaml` without a default). It passes
`CAPABILITY_NAMED_IAM` and `CAPABILITY_AUTO_EXPAND`. See `docs/lma-cli.md`.

- **Always pass `--from-code <dir>` when deploying code from a checkout.**
  Without it, `lma deploy` uses the public template, and a "parameters only"
  deploy silently moves the stack back to the published release's images and
  code.
- **Give every checkout its own `--prefix`.** `--from-code` uploads to
  `s3://<bucket>/<prefix>/<VERSION>/...` (default prefix `lma`) and skips a
  stack whose locally recorded checksum is unchanged. Two checkouts that share a
  prefix and a `VERSION` overwrite each other's nested templates, and a deploy
  can then skip the upload and run the other checkout's template. A nested stack
  error of the form "Parameters ... do not exist in the template" usually means
  this, not a code defect. Use, say, `--prefix lma-upg-from` and
  `--prefix lma-upg-to`, and `--clean-build` the first time.
- **Untracked files stop the build without failing it.** The build bundles
  files with `git ls-files`, so it refuses to publish a stack directory that
  holds untracked files and prints "Refusing to publish ... stage the new
  files". This has been seen to end with exit status 0 and no stack update.
  Read the output, and confirm the stack's `LastUpdatedTime` moved; `git add`
  the files (staging is enough) and run again.
- **Do not run two builds at once on one host.** The container image builds
  register QEMU binfmt handlers host-wide, so two simultaneous `lma deploy
  --from-code` builds collide (`can't create /proc/sys/fs/binfmt_misc/qemu-*`)
  even from separate checkouts and prefixes. Start the second only after the
  first has logged `lma-ai-stack — Done`; overlapping CloudFormation phases is
  fine. The same applies to two builds in one checkout, which delete each
  other's `.aws-sam` files.

On a shared host, run each `--from-code` deploy below on the remote runner instead
(`docs/remote-runner.md`). Use the client from a current `develop` checkout and
point it at the tree to deploy, which may be an older release that predates the
runner: `python3 scripts/remote_run.py deploy --repo ../lma-v0.4.0 --stack-name
<stack> --region <region> --prefix <prefix> [--admin-email <email>] [-- <more lma
deploy options>]`. The client uploads its own copy of the build script; the tree
needs `.nvmrc` and the `setup-python` and `setup-cli-dev` make targets, and the
remote command is that tree's own `lma deploy`; every release from v0.4.0 on has
all of these, and its `lma deploy` takes `--region`, `--prefix`, `--admin-email`
and `--parameter`. It builds in CodeBuild and waits for CloudFormation
from here, and remote builds cannot collide on QEMU registration. Deploys of a
published template (no `--from-code`) build nothing and stay local.

## 3. Deploy FROM

```bash
# The current release, from its public template:
AWS_PROFILE=default lma deploy --stack-name lma-upg-040-041 --region us-east-1 \
  --admin-email <you@example.com> --wait

# An earlier release or a branch, from its checkout:
cd ../lma-v0.4.0
AWS_PROFILE=default .venv/bin/lma deploy --stack-name lma-upg-040-041 --region us-east-1 \
  --from-code . --prefix lma-upg-from --clean-build --admin-email <you@example.com> --wait
```

A create takes 35 to 40 minutes; in-stack CodeBuild projects build the web UI
and the container images. Record the parameter set you deployed with, since a
customer's stack is usually not on defaults; at minimum also try the
parameters the TO release's migration notes mention.

## 4. Take a baseline on FROM

`CREATE_COMPLETE` proves the templates applied, not that the stack works.
Before upgrading, establish what works on FROM so that the comparison after the
upgrade means something:

- Run the integration suite against it, from a checkout whose tests match
  FROM (newer tests may exercise features FROM lacks, so note which fail on
  FROM):

  ```bash
  AWS_PROFILE=default AWS_DEFAULT_REGION=us-east-1 make integ-tests STACK=lma-upg-040-041
  ```
- Sign in to the web UI (the `ApplicationCloudfrontEndpoint` output, from
  `lma outputs --stack-name <stack>`), stream a short meeting with **Stream
  Audio**, and open it: transcript, summary, and an assistant answer.
- Note the configuration a user would have changed: a configuration profile
  edit, a chat button, an installed MCP server, a scheduled Virtual
  Participant. These are what an update is most likely to lose.

## 5. Update to TO

```bash
# TO = the current release:
AWS_PROFILE=default lma deploy --stack-name lma-upg-040-041 --region us-east-1 --wait

# TO = a tag or develop, from its own checkout and prefix:
cd ../lma-to
AWS_PROFILE=default .venv/bin/lma deploy --stack-name lma-upg-040-041 --region us-east-1 \
  --from-code . --prefix lma-upg-to --clean-build --wait
```

Pass `-p` only for a parameter that TO adds without a default, or one the
migration notes tell users to set. If TO removed a parameter, `lma deploy`
drops it; check the TO template rather than assuming.

## 6. Diagnose a failure

The parent stack's failed-resource list is mostly collateral. Find the first
failure in the nested stack that failed:

```bash
AWS_PROFILE=default aws cloudformation describe-stack-events --region us-east-1 \
  --stack-name <stack> \
  --query "StackEvents[?contains(ResourceStatus,'FAILED')].[Timestamp,LogicalResourceId,ResourceStatusReason]" \
  --output table | head -40

NESTED=$(AWS_PROFILE=default aws cloudformation describe-stack-resources --region us-east-1 \
  --stack-name <stack> --logical-resource-id AISTACK \
  --query 'StackResources[0].PhysicalResourceId' --output text)
AWS_PROFILE=default aws cloudformation describe-stack-events --region us-east-1 \
  --stack-name "$NESTED" \
  --query "StackEvents[?contains(ResourceStatus,'FAILED')].[LogicalResourceId,ResourceStatusReason]" \
  --output table | head -40
```

The nested stacks' logical ids are in `lma-main.yaml` (`AISTACK`, `VPCSTACK`,
`COGNITOSTACK`, `WEBSOCKETTRANSCRIBERSTACK`, `VIRTUALPARTICIPANTSTACK`,
`ASRMICROVMSTACK`, `MEETINGASSISTSETUP`, and the others). `lma logs` reads a
stack's CloudWatch logs. Failures with a known remedy are listed under "If an
Update Rolls Back" in `docs/stack-updates-and-upgrades.md` and in
`docs/troubleshooting.md`. Some recurring causes:

- On an update from a release that still deployed AppSync (0.4.2 and earlier):
  the AppSync resources are deleted in the cleanup phase, by the stack's role;
  a role without `appsync:` delete permissions fails there, after the new
  resources are in place.
- A build custom resource (a CodeBuild image build) that fails: look at the
  CodeBuild log for an upstream artifact that changed under an unpinned
  dependency before suspecting the change itself.
- A resource count over 500 in the AI stack after the SAM transform:
  `lma-ai-stack/test/test_resource_budget.py` is meant to catch it before a
  deploy does.

### Recovering from `UPDATE_ROLLBACK_FAILED`

When a resource fails on update **and again on rollback** (a build custom
resource is the usual one), the parent stays in `UPDATE_ROLLBACK_FAILED`.
Continue the rollback, skipping that resource. The skip names a nested
stack's resource by the **nested stack's physical name**, not by its logical
id in the parent:

```bash
AWS_PROFILE=default aws cloudformation continue-update-rollback --region us-east-1 \
  --stack-name <stack> \
  --resources-to-skip <nested-stack-physical-name>.<LogicalResourceId>
# e.g. <stack>-VIRTUALPARTICIPANTSTACK-<suffix>.BuildCustomResource
```

`VIRTUALPARTICIPANTSTACK.BuildCustomResource` fails with "Stack
[VIRTUALPARTICIPANTSTACK] does not exist". Take the physical name from
`describe-stack-resources` as above. Once the parent reaches
`UPDATE_ROLLBACK_COMPLETE`, fix the cause and update again. Skipping a resource
leaves it as CloudFormation last recorded it, so say in your report what was
skipped.

## 7. Confirm the update, then compare with the baseline

```bash
AWS_PROFILE=default aws cloudformation describe-stacks --region us-east-1 \
  --stack-name <stack> --query 'Stacks[0].StackStatus' --output text
# want UPDATE_COMPLETE, not UPDATE_ROLLBACK_COMPLETE
```

Then repeat section 4 on the upgraded stack: the integration suite from a
checkout matching TO, a short streamed meeting end to end, the meeting you
recorded on FROM (still listed, still readable), and the configuration you
noted (still in force). Reload the web UI first; the 0.4.1 notes in
`docs/stack-updates-and-upgrades.md` describe a tab opened before an update
reporting "Not Authorized" until it is reloaded. Check each item of TO's
migration notes in that page and in its `CHANGELOG.md` section.

`UPDATE_COMPLETE` with a broken feature is a failed upgrade. Report: FROM, TO,
how each was deployed (public URL or which commit with which prefix), the
parameters, the final status, what the baseline and the comparison showed, and
anything you skipped or could not check.

## 8. Tear down

```bash
AWS_PROFILE=default lma delete --stack-name <stack> --region us-east-1 --yes
```

Keep a failed stack for inspection only if the user wants it, and say so.
`EnableDataRetentionOnDelete` defaults to `true`, so deleting the stack leaves
its tables, buckets, user pool and KMS key behind; remove them as
`docs/cleanup.md` describes. Remove the extra worktrees and their `.venv`
directories too.
