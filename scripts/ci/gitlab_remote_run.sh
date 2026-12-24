#!/bin/bash
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# Runs scripts/remote_run.py from a GitLab CI job, with the job's vended AWS
# credentials, so a job on a runner with no Docker daemon can hand its build to
# the remote runner's CodeBuild projects (scripts/ci/cfn/remote-runner.yml) in the
# account those credentials are for. The job only uploads the source, starts the
# build, streams its log and exits with the command's status; the build itself,
# Docker included, runs in CodeBuild. Used by nightly_publish (.gitlab-ci.yml).
#
# Usage: scripts/ci/gitlab_remote_run.sh <run|deploy> [remote_run.py options] -- <command...>
#
#   LMA_CI_RUNNER_STACK   the runner stack (default lma-remote-runner). Created from
#                         the template when it does not exist; an existing one is
#                         used as it is and never updated.
#   LMA_CI_RUNNER_REGION  its Region (default AWS_DEFAULT_REGION).
#
# The client's configuration goes in a temporary directory outside the checkout,
# so the upload does not include it. --upstream-ref HEAD sends no history bundle:
# the build clones the public repository and checks out this job's commit, which
# must therefore be on a branch of the public repository (develop and staging
# are); a commit only on GitLab, or only on a fork, fails at checkout.
set -euo pipefail

mode="${1:?usage: gitlab_remote_run.sh <run|deploy> [options] -- <command...>}"
shift
PY="${LMA_CI_PYTHON:-.venv/bin/python}"
stack="${LMA_CI_RUNNER_STACK:-lma-remote-runner}"
region="${LMA_CI_RUNNER_REGION:-${AWS_DEFAULT_REGION:?AWS_DEFAULT_REGION is not set}}"
config_dir=$(mktemp -d)
export LMA_REMOTE_RUNNER_CONFIG="$config_dir/remote-runner.json"

"$PY" scripts/remote_run.py configure --account auto --region "$region" \
	--stack-name "$stack" --upstream-ref HEAD --create-if-missing
exec "$PY" scripts/remote_run.py "$mode" --upstream-ref HEAD "$@"
