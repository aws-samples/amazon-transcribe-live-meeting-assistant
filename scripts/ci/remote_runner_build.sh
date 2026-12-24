#!/bin/bash
# Copyright (c) 2025 Amazon.com, Inc. or its affiliates. All Rights Reserved.
# SPDX-License-Identifier: MIT-0
#
# The build half of the LMA remote runner (scripts/remote_run.py is the client,
# scripts/ci/cfn/remote-runner.yml the CodeBuild projects, docs/remote-runner.md
# the description). It runs inside a CodeBuild build, as root, in the
# python:3.13-bookworm image the GitLab code_checks job uses.
#
# Usage: remote_runner_build.sh <source dir> <work dir>
#
#   <source dir>  the extracted upload: meta.json, worktree.tar.gz and, when the
#                 caller's HEAD has commits the upstream repository lacks,
#                 history.bundle.
#   <work dir>    scratch space; the checkout is rebuilt at <work dir>/repo.
#
# LMA_REMOTE_MODE, set by the project (never by the upload), is `gate` or `deploy`:
#
#   gate    the command runs with every AWS_* and CODEBUILD_* variable removed
#           from its environment: no credentials, no Region, as in GitHub CI.
#   deploy  the command keeps the build role's credentials and gets the Region
#           the client asked for, so `lma deploy --from-code .`, `lma publish` and
#           publish.sh can build, upload and create stacks in this account. The
#           uploaded tree is staged (`git add -A`) so that the files the caller
#           had not yet added are packaged: LMA's build-script stacks bundle
#           their source with `git ls-files`.
#
# What it does, in order, each phase timed:
#   1. toolchain: make, git, curl, jq, zip and xz from the distribution, a Docker
#      daemon from the static release and the buildx plugin, both pinned (with
#      their SHA-256) below.
#   2. checkout: a blobless clone of the upstream, the caller's commits from the
#      bundle, HEAD checked out on the caller's branch name, the uploaded tree laid
#      over it and the files the caller deleted removed.
#   3. node: the release .nvmrc pins, checked against the SHA-256 nodejs.org
#      publishes for it (SHASUMS256.txt, fetched over TLS from the same origin).
#   4. python-env: `make setup-python setup-cli-dev`, as both CIs run it, plus
#      the SAM CLI and AWS CLI at the versions pinned below in a separate venv.
#   5. run: the requested command (meta.json's argv).
#   6. results: test reports, coverage and JUnit XML copied to the artifact
#      directory, which CodeBuild uploads.
#
# The exit status is the command's, or 125 when the environment could not be
# built. Only the command's own status is written to results/exit_code; a setup
# failure writes results/failed_in instead, so the client can tell the two apart.
# -u but not -e: every step's status is checked explicitly (setup_failed), and the
# command must be allowed to fail so its exit code can be recorded.
set -u

SRC_DIR="$1"
WORK_DIR="$2"
REPO="$WORK_DIR/repo"
RESULTS=/lma-remote/results
TOOLS=/opt/lma-remote-tools
mkdir -p "$RESULTS" "$WORK_DIR"
PHASES="$RESULTS/phases.tsv"
: >"$PHASES"

# The Docker release IDP's remote gate runner and GitLab docker-in-docker use.
DOCKER_VERSION=27.5.1
DOCKER_SHA256_X64=4f798b3ee1e0140eab5bf30b0edc4e84f4cdb53255a429dc3bbae9524845d640
# The buildx plugin: the publish builds the transcriber and Virtual Participant
# images with `docker buildx` (a docker-container builder, linux/amd64).
BUILDX_VERSION=0.39.1
BUILDX_SHA256_X64=903090816da68f8bc1a2ff5346dd163a5adacfce4548d003c75df42cd47a9bf4
# The SAM CLI and AWS CLI the shared development host runs (the AWS CLI is v1 from
# PyPI here, which has every command the publish uses: s3, cloudformation package
# and validate-template).
SAM_CLI_VERSION=1.172.1
AWSCLI_VERSION=1.46.3
# The Docker message a lost SAM container-port race ends with (see the run phase).
SAM_PORT_RACE="port is already allocated"

MODE="${LMA_REMOTE_MODE:-}"

phase_started=0
phase_name=""
begin_phase() {
	phase_name="$1"
	phase_started=$(date +%s)
	echo ""
	echo "##### remote-runner: $phase_name ($(date -u +%H:%M:%SZ))"
}
end_phase() {
	echo "$phase_name	$(($(date +%s) - phase_started))" >>"$PHASES"
}
setup_failed() {
	echo "##### remote-runner: SETUP FAILED in phase '$phase_name': $1" >&2
	end_phase
	echo "setup" >"$RESULTS/failed_in"
	exit 125
}

meta() {
	python3 -c 'import json, sys; v = json.load(open(sys.argv[1])).get(sys.argv[2]); print(v if v is not None else "")' "$SRC_DIR/meta.json" "$1"
}

verify_sha256() {
	echo "$2  $1" | sha256sum -c - >/dev/null || setup_failed "checksum mismatch for $1"
}

# ---------------------------------------------------------------- mode
begin_phase mode
case "$MODE" in
gate | deploy) ;;
*) setup_failed "LMA_REMOTE_MODE is '$MODE', not gate or deploy" ;;
esac
# The client says which project it meant; a mismatch means a misconfigured client,
# and running a gate command with deploy credentials (or the reverse) is refused.
[ "$(meta mode)" = "$MODE" ] || setup_failed "the upload is for mode '$(meta mode)' but this project runs '$MODE'"
echo "mode $MODE"
end_phase

# ---------------------------------------------------------------- toolchain
begin_phase toolchain
export DEBIAN_FRONTEND=noninteractive
apt-get update -y -qq >/dev/null || setup_failed "apt-get update"
apt-get install -y -qq make curl git jq xz-utils zip unzip iptables >/dev/null || setup_failed "apt-get install"

curl -fsSL --retry 3 --retry-all-errors -o /tmp/docker.tgz \
	"https://download.docker.com/linux/static/stable/x86_64/docker-$DOCKER_VERSION.tgz" || setup_failed "download docker"
verify_sha256 /tmp/docker.tgz "$DOCKER_SHA256_X64"
tar -xzf /tmp/docker.tgz -C /usr/local/bin --strip-components=1 || setup_failed "unpack docker"
rm -f /tmp/docker.tgz
mkdir -p /usr/local/lib/docker/cli-plugins
curl -fsSL --retry 3 --retry-all-errors -o /usr/local/lib/docker/cli-plugins/docker-buildx \
	"https://github.com/docker/buildx/releases/download/v$BUILDX_VERSION/buildx-v$BUILDX_VERSION.linux-amd64" || setup_failed "download buildx"
verify_sha256 /usr/local/lib/docker/cli-plugins/docker-buildx "$BUILDX_SHA256_X64"
chmod 0755 /usr/local/lib/docker/cli-plugins/docker-buildx
# overlay2 cannot stack on the build container's own overlay root, so Docker's
# data root goes on the first candidate that is a different filesystem:
# CodeBuild's source volume is a bind mount of the host's disk.
docker_root=""
for candidate in "$SRC_DIR" /codebuild/output /tmp; do
	fstype=$(stat -f -c %T "$candidate" 2>/dev/null) || continue
	case "$fstype" in
	overlay* | tmpfs) ;;
	*)
		docker_root="$candidate/lma-remote-docker"
		break
		;;
	esac
done
if [ -z "$docker_root" ]; then
	df -T
	setup_failed "no filesystem other than overlay or tmpfs for Docker's data root"
fi
echo "Docker data root $docker_root ($fstype)"
mkdir -p "$docker_root"
nohup dockerd --host=unix:///var/run/docker.sock --data-root="$docker_root" --storage-driver=overlay2 >/var/log/dockerd.log 2>&1 &
waited=0
until docker info >/dev/null 2>&1; do
	if [ "$waited" -ge 60 ]; then
		tail -n 40 /var/log/dockerd.log
		setup_failed "dockerd did not start within 60s"
	fi
	sleep 2
	waited=$((waited + 2))
done
docker --version
docker buildx version || setup_failed "docker buildx does not run"
end_phase

# ---------------------------------------------------------------- checkout
begin_phase checkout
HEAD_SHA=$(meta head)
BRANCH=$(meta branch)
upstream="${LMA_REMOTE_UPSTREAM:-}"
[ -n "$upstream" ] || setup_failed "LMA_REMOTE_UPSTREAM is not set on the project"
git config --global --add safe.directory '*'
git config --global advice.detachedHead false
git config --global user.name "lma-remote-runner"
git config --global user.email "lma-remote-runner@localhost"
git clone --quiet --filter=blob:none --no-checkout "$upstream" "$REPO" || setup_failed "clone $upstream"
if [ -f "$SRC_DIR/history.bundle" ]; then
	git -C "$REPO" fetch --quiet "$SRC_DIR/history.bundle" HEAD || setup_failed "fetch the history bundle"
fi
git -C "$REPO" cat-file -e "$HEAD_SHA^{commit}" 2>/dev/null || setup_failed "HEAD $HEAD_SHA is in neither the upstream nor the bundle"
if [ -n "$BRANCH" ]; then
	git -C "$REPO" checkout --quiet -B "$BRANCH" "$HEAD_SHA" || setup_failed "check out $HEAD_SHA"
else
	git -C "$REPO" checkout --quiet --detach "$HEAD_SHA" || setup_failed "check out $HEAD_SHA"
fi
tar -xzf "$SRC_DIR/worktree.tar.gz" -C "$REPO" --touch || setup_failed "unpack the working tree"
python3 -c 'import json, os, sys
root = sys.argv[2]
for rel in json.load(open(sys.argv[1]))["deleted"]:
    path = os.path.join(root, rel)
    if os.path.lexists(path):
        os.remove(path)' "$SRC_DIR/meta.json" "$REPO" || setup_failed "remove the files deleted in the caller's tree"
if [ "$MODE" = deploy ]; then
	git -C "$REPO" add -A || setup_failed "stage the uploaded tree"
fi
echo "HEAD $(git -C "$REPO" rev-parse HEAD) on ${BRANCH:-<detached>}; caller dirty=$(meta dirty)"
git -C "$REPO" status --short | head -n 40
end_phase

# ---------------------------------------------------------------- node
begin_phase node
NODE_VERSION=$(tr -d ' \nv' <"$REPO/.nvmrc")
[ -n "$NODE_VERSION" ] || setup_failed "cannot read the Node.js version from .nvmrc"
node_tar="node-v$NODE_VERSION-linux-x64.tar.xz"
curl -fsSL --retry 3 --retry-all-errors -o "/tmp/$node_tar" \
	"https://nodejs.org/dist/v$NODE_VERSION/$node_tar" || setup_failed "download node $NODE_VERSION"
node_sha=$(curl -fsSL --retry 3 --retry-all-errors "https://nodejs.org/dist/v$NODE_VERSION/SHASUMS256.txt" | awk -v f="$node_tar" '$2 == f {print $1}')
[ -n "$node_sha" ] || setup_failed "no published SHA-256 for $node_tar"
verify_sha256 "/tmp/$node_tar" "$node_sha"
tar -xJf "/tmp/$node_tar" -C /usr/local --strip-components=1 || setup_failed "unpack node"
rm -f "/tmp/$node_tar"
node --version && npm --version
end_phase

# ---------------------------------------------------------------- python env
begin_phase python-env
cd "$REPO" || setup_failed "cd $REPO"
python3 -m venv "$TOOLS" || setup_failed "create the tools venv"
"$TOOLS/bin/pip" install --quiet --disable-pip-version-check \
	"aws-sam-cli==$SAM_CLI_VERSION" "awscli==$AWSCLI_VERSION" || setup_failed "install the SAM CLI and AWS CLI"
ln -sf "$TOOLS/bin/sam" /usr/local/bin/sam
ln -sf "$TOOLS/bin/aws" /usr/local/bin/aws
sam --version
make --no-print-directory setup-python >/dev/null || setup_failed "make setup-python"
make --no-print-directory setup-cli-dev >/dev/null || setup_failed "make setup-cli-dev"
export PATH="$REPO/.venv/bin:$PATH"
export VIRTUAL_ENV="$REPO/.venv"
end_phase

# ---------------------------------------------------------------- run
begin_phase run
mapfile -d '' -t argv < <(python3 -c 'import json, sys; sys.stdout.write("\0".join(json.load(open(sys.argv[1]))["argv"]))' "$SRC_DIR/meta.json")
# `exec` with no arguments exits 0, which would report a pass for a command that
# never ran, so an empty argv is a setup failure.
[ "${#argv[@]}" -gt 0 ] || setup_failed "meta.json holds no command to run"
REGION=$(meta region)
python3 -c 'import json, sys
for key, value in json.load(open(sys.argv[1])).get("env", {}).items():
    print(f"{key}={value}")' "$SRC_DIR/meta.json" >"$WORK_DIR/extra.env"
run_command() {
	(
		for name in $(compgen -e); do
			case "$name" in
			CODEBUILD_*) unset "$name" ;;
			AWS_*) [ "$MODE" = gate ] && unset "$name" ;;
			esac
		done
		if [ "$MODE" = deploy ]; then
			[ -n "$REGION" ] && export AWS_REGION="$REGION" AWS_DEFAULT_REGION="$REGION"
			# The ambient profile names on the caller's host mean nothing here.
			unset AWS_PROFILE
		fi
		while IFS='=' read -r key value; do
			[ -n "$key" ] && export "$key=$value"
		done <"$WORK_DIR/extra.env"
		exec "${argv[@]}"
	) 2>&1 | tee "$WORK_DIR/run.log"
	return "${PIPESTATUS[0]}"
}
echo "\$ ${argv[*]}"
run_command
rc=$?
# SAM CLI chooses each build container's host port by test-binding a random free
# port and releasing it before Docker binds it, so two containers of one parallel
# `sam build --use-container` can race for the same port and the build fails with
# Docker's "port is already allocated". The commands a deploy run is for (`lma
# deploy`, `lma publish`, publish.sh) start containers only in that build, which
# runs before any stack operation, so in deploy mode the command is run once more.
# A custom command that starts containers after changing a stack should not rely
# on this.
if [ "$rc" -ne 0 ] && [ "$MODE" = deploy ] && grep -q "$SAM_PORT_RACE" "$WORK_DIR/run.log"; then
	echo ""
	echo "##### remote-runner: the SAM build lost a container port race (\"$SAM_PORT_RACE\"); running the command once more"
	echo "retried-after-port-race" >"$RESULTS/retried"
	run_command
	rc=$?
fi
echo "$rc" >"$RESULTS/exit_code"
end_phase

# ---------------------------------------------------------------- results
begin_phase results
# Test reports, coverage and JUnit XML from a gate run. A deploy run has none,
# and its build trees hold vendored packages that only look like reports.
if [ "$MODE" = gate ]; then
	mkdir -p "$RESULTS/files"
	prune='( -path ./.venv -o -name node_modules -o -path ./.git -o -name .aws-sam -o -name site-packages -o -path ./lma-ai-stack/out )'
	# shellcheck disable=SC2086
	find . $prune -prune -o \( -type d -name test-reports -print \) >"$WORK_DIR/report-dirs.txt"
	while IFS= read -r dir; do
		mkdir -p "$RESULTS/files/$dir"
		cp -R "$dir/." "$RESULTS/files/$dir/"
	done <"$WORK_DIR/report-dirs.txt"
	# shellcheck disable=SC2086
	find . $prune -prune -o -name test-reports -prune -o \
		\( -type f \( -name 'coverage*.xml' -o -name 'junit*.xml' -o -name 'test-results*.xml' \) -print \) >"$WORK_DIR/report-files.txt"
	while IFS= read -r f; do
		mkdir -p "$RESULTS/files/$(dirname "$f")"
		cp "$f" "$RESULTS/files/$f"
	done <"$WORK_DIR/report-files.txt"
fi
end_phase

echo ""
echo "##### remote-runner: phase seconds"
cat "$PHASES"
echo "##### remote-runner: exit $rc"
exit "$rc"
