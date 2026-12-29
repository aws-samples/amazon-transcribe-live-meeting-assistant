---
title: "Distributing the Local Deployment"
deployment: [local]
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->
<!-- See the LICENSE file in the project root for full license information. -->

# Distributing the local deployment (for IT teams)

The [local deployment](local-deployment.md) normally builds its images on the computer
that runs it, from a clone of this repository. An IT team can instead build it once,
push the images to a private registry, and hand end users a small **release bundle**:
a directory with the `lma-local` launcher, a compose file that names every image by
digest, the team's preset settings, a README and the licence files. End users need
Docker and AWS credentials for Amazon Bedrock; they do not clone the repository or
build anything. The same bundle runs on macOS (Apple silicon and Intel) and Linux,
because every image is built for both `linux/amd64` and `linux/arm64`.

```bash
# IT team, in a clone of this repository, signed in to the registry:
make local-release REGISTRY=<account-id>.dkr.ecr.us-west-2.amazonaws.com/lma-local
# writes build/local-release/<version>/lma-local-<version>.tar.gz (and .zip), SHA256SUMS
# and lma-local-latest.env

# End user, anywhere:
tar -xzf lma-local-<version>.tar.gz && cd lma-local-<version>
./lma-local up
```

Push the images only to a private registry that your own users can read: the images
hold third-party software whose terms are set out in [Licences](#licences).
`public.ecr.aws` is refused for that reason.

## Building a release

`make local-release` (or `./lma-local release`, which takes the same options as
`scripts/local/local_release.py release`) needs a clone of the repository, Python 3.9
or later, git, and Docker with the buildx plugin. On an x86_64 or arm64 Linux machine
the other architecture is emulated with QEMU (`docker run --privileged --rm
tonistiigi/binfmt --install arm64`, or `amd64` on an arm64 host); Docker Desktop has
both already. A release builds each image for both platforms, so the first one takes
from half an hour to an hour; later ones reuse the build cache.

| Make variable | Option | Default | Meaning |
|---|---|---|---|
| `REGISTRY` | `--registry` | (required) | The registry and path the images are pushed to |
| `VERSION` | `--version` | the `VERSION` file | The release's version, in its image tags and labels and the bundle's name |
| `ASR_BUNDLE` | `--asr-bundle` | `fastconformer-titanet-small` | The speech model bundle built into the ASR image (an id in `lma-asr-microvm-stack/source/catalog.json`) |
| `PLATFORMS` | `--platforms` | `linux/amd64,linux/arm64` | The platforms built |
| `RELEASE_ARGS` | | | Any other options, for example `--single-repo`, `--archive`, `--config <file>`, `--update-url-base <url>` |

What it does:

1. Reads each image's build (context, Dockerfile and arguments) from
   `local-deployment/docker-compose.yml` with `docker compose config`, so a release
   builds the same images `./lma-local up` builds: `asr`, `server`, `transcriber` and
   `vp`. Images the compose file does not build, DynamoDB Local, are not rebuilt or
   pushed: the bundle names them where AWS publishes them, pinned to the digest they
   have at release time.
2. Builds the four images with `docker buildx bake` (in a `docker-container` builder
   named `lma-local-release`, created if missing) for both platforms. Each image gets
   LMA's licence files, the third-party notices and a list of its own Debian source
   packages in `/usr/share/doc/lma-local/`, and OCI labels:
   `org.opencontainers.image.version`, `.revision` (the git commit; `-dirty` when you
   pass `--allow-dirty`), `.created`, `.source`, `.licenses` and `.title`.
3. Pushes them, with provenance and SBOM attestations (`--no-attest` leaves those out),
   and records each image's digest.
4. Writes the bundle as `lma-local-<version>.tar.gz` and `.zip`, the release's
   `SHA256SUMS`, `images.json` (what was built; `local_release.py bundle --images
   images.json` writes the bundle again from it, for example with other presets), and
   `lma-local-latest.env`, the update pointer.

The working tree must be committed (the revision label names a commit), and an ASR
bundle the catalog does not mark `redistributable` is refused unless you pass
`--allow-restricted-asr-bundle` (its model weights are copied into the image you hand
out).

### Registries

Every image goes into its own repository, `<REGISTRY>/lma-local-<image>`, tagged with
the version. `--single-repo` puts all four into the one repository `REGISTRY` names,
tagged `<image>-<version>`; with Amazon ECR that is a single repository to create:

```bash
aws ecr create-repository --repository-name lma-local --region us-west-2
aws ecr get-login-password --region us-west-2 | docker login --username AWS --password-stdin <account-id>.dkr.ecr.us-west-2.amazonaws.com
make local-release REGISTRY=<account-id>.dkr.ecr.us-west-2.amazonaws.com/lma-local RELEASE_ARGS=--single-repo
```

Grant your users pull access (`ecr:BatchGetImage`, `ecr:GetDownloadUrlForLayer` and
`ecr:GetAuthorizationToken`) through IAM, or a repository policy that names your
organisation. Any OCI registry works the same way, for example GitHub Container
Registry (`ghcr.io/<org>`, with packages kept private) or an internal Harbor or
Artifactory; sign Docker in to it before the release.

A mirror holds the same images under the same digests, so a bundle can be pulled from
one with `LMA_LOCAL_REGISTRY=<mirror>` (for example an ECR repository in another Region
with replication); the digests are not changed, so the images are still the ones built.

### Signing

The bundle's integrity rests on SHA-256: `SHA256SUMS` next to the archives covers the
archives, and `SHA256SUMS` inside the bundle covers every file in it. Publish the
archives and their `SHA256SUMS` over HTTPS from a place your users trust.
`./lma-local update` refuses a bundle whose SHA-256 does not match.

Signing the images is optional. With [cosign](https://docs.sigstore.dev/), sign each
digest from `images.json` after the release, and let users (or an admission policy)
verify it:

```bash
cosign sign --key cosign.key <registry>/lma-local-server@sha256:<digest>
cosign verify --key cosign.pub <registry>/lma-local-server@sha256:<digest>
```

`./lma-local` itself does not check signatures; it pulls by digest, which already
pins the exact image content.

## What is in a bundle

```text
lma-local-<version>/
  lma-local                       the launcher, in bundle mode (it never builds)
  compose/docker-compose.yml      the services, every image named by digest, no build sections
  compose/docker-compose.aws.yml  your AWS credentials for the AI features (as in the repository)
  compose/docker-compose.transcribe.yml   Amazon Transcribe instead of the local speech engine
  compose/docker-compose.bundle.yml       the Virtual Participant's components, installed by up
  images.env                      the release: version, commit, registry, each image's digest
  config.env                      your presets (below)
  manifest.json                   the same facts as JSON, with the upstream images' digests
  README.md                       for end users
  licenses/                       LICENSE, NOTICE, THIRD-PARTY-LICENSES.txt, THIRD_PARTY_NOTICES.md,
                                  GPL-2.0.txt, LGPL-2.1.txt, ASR_MODELS.md, sources/<image>/<platform>/,
                                  sources/ffmpeg/ (the transcriber's FFmpeg source package, about 10 MB)
  SHA256SUMS                      every file above with its SHA-256
  image-archives.sha256           (air-gapped releases only) the archives' SHA-256
```

It holds no LMA source code (the only source code in it is the transcriber's FFmpeg
source package, see [Licences](#licences)), and no credential: the release refuses a
`config.env` that sets an AWS key, a session token, a Bedrock API key or a password, and
checks every file of the bundle for what looks like an AWS access key id. Users' credentials stay in
their own `~/.aws` or shell.

There is no Windows launcher yet: `lma-local` is a POSIX shell script. The bundle
keeps everything a launcher needs in plain files (`images.env` and `config.env` are
`NAME=value` lines, `SHA256SUMS` is the usual format), so a PowerShell launcher,
`lma-local.ps1`, can be added next to it reading the same files.

### Presets

`config.env` in the bundle holds your organisation's defaults: the AWS Region and
profile, the ports, the speech engine and threads, whether the Virtual Participant
runs and how many at once, the update address and the registry settings. Edit
`local-deployment/release/bundle/config.env` before the release, or pass your own
file with `--config`. Users override any of them in `.lma-local/config.env` or in their
shell; an update replaces the bundle's `config.env` and leaves theirs alone.

| Setting | Meaning |
|---|---|
| `LMA_LOCAL_AWS_REGION`, `AWS_PROFILE` | Where and with which profile the AI features call Amazon Bedrock |
| `LMA_LOCAL_PORT`, `LMA_LOCAL_TRANSCRIBER_PORT` | The two ports on `127.0.0.1` |
| `LMA_LOCAL_SPEECH`, `LMA_LOCAL_ASR_THREADS` | The speech engine (the ASR model bundle is fixed by the release) |
| `LMA_LOCAL_VP`, `LMA_LOCAL_VP_SLOTS` | The Virtual Participant |
| `LMA_LOCAL_UPDATE_URL` | The HTTPS address of `lma-local-latest.env`, for `./lma-local update` |
| `LMA_LOCAL_REGISTRY` | A mirror to pull the same digests from |
| `LMA_LOCAL_REGISTRY_LOGIN`, `LMA_LOCAL_REGISTRY_PROFILE` | `ecr`: sign Docker in to Amazon ECR with the AWS CLI before pulling, with that profile |

## End users

The bundle's README is written for them. In short:

1. Install Docker (see [Docker runtimes](#docker-runtimes)) and sign in to AWS as for
   any AWS tool.
2. Unpack the bundle and run `./lma-local up`. It pulls the images by digest (signing
   Docker in to Amazon ECR first with `LMA_LOCAL_REGISTRY_LOGIN=ecr`; otherwise Docker
   uses the sign-in it already has, from `docker login` or a credential helper),
   checks that their AWS credentials can use Amazon Bedrock, starts everything and
   prints the address and password.
3. `./lma-local version` shows the release and the images running; every other command
   of the local deployment (`down`, `reset`, `password`, `status`, `logs`, `smoke`,
   `check-aws`, `vp-smoke`, `vp-consent-check`, the MCP server) works as in the
   repository.

## Updates

Publish each new release's `lma-local-<version>.tar.gz` and its `lma-local-latest.env`
together at the address `LMA_LOCAL_UPDATE_URL` names. `lma-local-latest.env` holds
three lines, the version, the bundle's address (relative to the pointer's own address,
or an absolute `https://` one; set it with `--update-url-base`) and its SHA-256:

```text
LMA_LOCAL_BUNDLE_VERSION=0.4.4
LMA_LOCAL_BUNDLE_URL=lma-local-0.4.4.tar.gz
LMA_LOCAL_BUNDLE_SHA256=<sha256>
```

`./lma-local update` downloads the pointer (over HTTPS only; it reads the three values
and checks their form, and runs nothing from it), stops if that version is installed,
downloads the bundle, checks its SHA-256 and then every file against the bundle's own
`SHA256SUMS`, replaces the release's files in place (keeping the previous release in
`.lma-local/previous`), and, if the deployment was running, runs `./lma-local up`, which
pulls the new digests and recreates the containers. A user can also update from a file:
`./lma-local update lma-local-<version>.tar.gz`, with `SHA256SUMS` or
`lma-local-<version>.tar.gz.sha256` next to it, or the SHA-256 as the second argument.

The data is not touched: the meetings, transcripts and settings are in DynamoDB Local's
volume, the password and signing key in the server's, and the user's own settings in
`.lma-local/`. The Compose project name stays `lma-local`, so the new containers mount
the same volumes. The directory keeps the name it was unpacked with; `./lma-local
version` names the release installed. To go back, update from the previous release's
bundle with `--force`. `update` does not order versions: it installs whatever bundle or
pointer it is given, older ones included, so publish only the release you mean users to
run.

## Air-gapped use

`--archive` also writes each image for each platform as an archive
(`images-amd64/<image>.tar` and `images-arm64/<image>.tar`; `--no-push` writes only
those). They are OCI image layouts with Docker's `manifest.json`, the form buildx's
`docker` exporter writes, which `docker load` reads (tested with Docker Engine 25 and
its default image store; a multi-platform OCI archive, which that store cannot load,
is therefore not used). The bundle then also holds `image-archives.sha256`.

Hand users the bundle and the `images-<arch>/` directory for their machines. They run:

```bash
./lma-local load ../          # the directory that holds images-amd64/ or images-arm64/
./lma-local up
```

`load` checks each archive's SHA-256 against the bundle, loads it, and records that the
release's images are loaded, so `up` pulls nothing and runs them by their tags.
DynamoDB Local is not part of the archives (it is AWS's image, pulled from
`public.ecr.aws`), and `up` downloads the Virtual Participant's components from
github.com, registry.npmjs.org and snapshot.debian.org (see [Licences](#licences)), so a machine with no
internet access at all needs both through your own approved route, or runs with
`LMA_LOCAL_VP=off`. Amazon Bedrock needs network access to
AWS in any case.

## Docker runtimes

The local deployment needs a Docker-compatible engine with the Compose plugin 2.24 or
later and the `docker` CLI.

- **Docker Desktop** (macOS, Windows, Linux). Its licence is free for personal use,
  education, non-commercial open source and small businesses (fewer than 250 employees
  **and** less than USD 10 million in annual revenue); larger organisations need a paid
  subscription for every user. Check [Docker's terms](https://www.docker.com/pricing/faq/)
  for your organisation.
- **Colima** (macOS, MIT licence) runs Docker Engine in a Lima virtual machine and is a
  common free replacement on macOS: `brew install colima docker docker-compose`, then
  `colima start --cpu 4 --memory 8 --disk 40` (add `--arch aarch64 --vm-type vz` on Apple
  silicon). Docker Compose from Homebrew needs `"cliPluginsExtraDirs":
  ["/opt/homebrew/lib/docker/cli-plugins"]` in `~/.docker/config.json`.
- **Docker Engine** on Linux (Apache-2.0), with the compose plugin from Docker's
  packages.
- **Podman**, through its Docker-compatible API socket (`podman system service`, or
  Podman Desktop's Docker compatibility), with the `docker` CLI and its Compose plugin.
  Only partly tested (below).

What has been tested is in [Runtimes tested](#runtimes-tested).

### Runtimes tested

| Runtime | Where | What was run | Result |
|---|---|---|---|
| Docker Engine 25.0 with Compose 2.39 | Amazon Linux 2023, x86_64 | A release built for both platforms (arm64 under QEMU) and pushed to a private Amazon ECR repository; then, in a directory with no repository: `./lma-local up` with `LMA_LOCAL_REGISTRY_LOGIN=ecr`, `smoke` with Amazon Bedrock, `vp-smoke`, `vp-consent-check`, `update` to a second release through an update pointer, `smoke` and `vp-smoke` again; and, in another empty directory, `load` of the amd64 archives, `up` and `smoke`; then a fresh install of a release whose `vp` image holds none of the Virtual Participant's deploy-time components | Passed. The update kept every table item and the password. The fresh install's `up` took 103 seconds, including pulling every image and installing the four components (292 MB) before anything started; the first Virtual Participant reached Teams' join screen 34 seconds after its launch, as with the components built into the image, and its log shows no download |
| Docker Engine 25.0 with Compose 2.39 | Amazon Linux 2023, x86_64 | A release built for `linux/amd64` whose `vp` image holds none of the Virtual Participant's deploy-time components, ffmpeg included, pushed to a private Amazon ECR repository; then, in a directory with no repository: `./lma-local up` with `LMA_LOCAL_REGISTRY_LOGIN=ecr`, `smoke` with Amazon Bedrock, `vp-smoke` and `vp-consent-check` | Passed. `up` installed the five components (348 MB, 56 MB of it ffmpeg's 83 Debian packages from `snapshot.debian.org`; 1,124 files) before anything started, and took 66 seconds after the images had been pulled; the first Virtual Participant reached Teams' join screen 34 seconds after its launch, and its log shows no download. In the `vp` container, ffmpeg from `/opt/lma-ffmpeg` (read-only) encoded H.264 with AAC and wrote a 16 kHz WAV |
| Docker Engine on GitHub's `ubuntu-24.04` runner | Linux x86_64 | The **Local deployment bundle** job: a release for the runner's platform pushed to a registry on the runner's 127.0.0.1, the bundle in an empty directory, `up`, `smoke`, `vp-smoke` and `update` | Runs on pull requests that change the local deployment's files, on pushes to `staging_local_dep`, and on the workflow's nightly schedule |
| Podman 6.2.1 (rootless, from Homebrew), with the `docker` CLI and Compose 2.39 on its API socket | Amazon Linux 2023, x86_64 | `./lma-local up` from a bundle | Partly: every image was pulled by digest from Amazon ECR through Podman's Docker API, but the containers' network could not be created, because that Homebrew build of Podman's network backend (netavark) needs `nft` with JSON support, which the host lacked. Not a finding about Podman on macOS, whose Podman machine is a Fedora VM with its own networking |
| Docker Desktop, Colima, Podman Desktop | macOS (Apple silicon and Intel) | | Not tested yet. The images are built for `linux/arm64` and `linux/amd64`, and the launcher is the repository's POSIX `sh` script; the repository's local deployment is tested in CI on Linux arm64, the architecture Docker Desktop and Colima run on Apple silicon, but not on a Mac |
| Windows | | | No launcher yet (see [What is in a bundle](#what-is-in-a-bundle)) |

## Licences

Each image carries, in `/usr/share/doc/lma-local/`, and the bundle carries, in
`licenses/`: LMA's `LICENSE` (MIT-0), `NOTICE` and `THIRD-PARTY-LICENSES.txt`;
`THIRD_PARTY_NOTICES.md`, which lists the third-party software by image with its
licence and says where the source code of its GPL and LGPL parts is; the GPL 2.0 and
LGPL 2.1 texts; the list of Debian source packages and FFmpeg builds in each image
(`sources/`); and, for the ASR image, `ASR_MODELS.md`, the attribution of its speech and
speaker models.

The source code of those GPL and LGPL parts is either in the bundle or named at Debian:

- **The transcriber's FFmpeg**, which LMA builds from Debian's `ffmpeg` source package,
  has that source package in the bundle, in `licenses/sources/ffmpeg/`: the upstream
  release (`ffmpeg_<upstream version>.orig.tar.xz`, the same file as
  `https://ffmpeg.org/releases/ffmpeg-<upstream version>.tar.xz`, and its signature,
  `.orig.tar.xz.asc`), Debian's patches (`ffmpeg_<version>.debian.tar.xz`) and the
  source package's description (`ffmpeg_<version>.dsc`), with the `SOURCE.txt` the
  image carries, which gives the SHA-256s and the build configuration;
  `dpkg-source -x ffmpeg_<version>.dsc` unpacks them into the tree that was built. The
  release takes the files from the transcriber's own build (its `ffmpeg-build` stage,
  through `local-deployment/release/Dockerfile.ffmpeg-source`) and stops if their
  SHA-256s are not the ones the `.dsc` and each platform's `transcriber` image name.
  They are the same for both platforms and are shipped once. For FFmpeg 5.1.9
  (Debian `7:5.1.9-0+deb12u1`) they came to 10,096,008 bytes, almost all of it the
  upstream tarball, which is already compressed, so the `.tar.gz` and the `.zip` each
  grew by about 10.1 MB (measured 2026-12-29).
- **Every other GPL or LGPL component** is a Debian binary package, unchanged; its source
  is the Debian source package and version `sources/debian-packages.tsv` names, which
  Debian keeps at `https://snapshot.debian.org/package/<source package>/<version>/`.

Some components are not in the images at all.

- **The Virtual Participant's deploy-time components**: CloakBrowser's Chromium build,
  the Zoom Meeting SDK, the Azure Communication Services calling SDK and its effects
  package, and ffmpeg with the Debian packages only it uses (89 on x86_64 and 88 on arm64, among them
  the GPL codec libraries libx264 and libx265), which are unpacked under
  `/opt/lma-ffmpeg` from the exact `.deb` files pinned at `snapshot.debian.org`. The release builds the `vp` image with `LMA_DEPLOY_TIME_COMPONENTS=omit`, as
  `lma publish` does for a stack's image, so no layer holds them. On each user's machine,
  `./lma-local up` runs the image's `vp-components` service before it starts anything:
  it downloads each component from its publisher at the URL pinned in
  `lma-virtual-participant-stack/deploy-time-components.json`, checks its SHA-256 and
  size (and an npm package's lockfile integrity), and installs it into a Docker volume
  mounted at the path the image expects, with the same code a stack's ImageBootstrap
  uses (`lib/lma_sdk/lma_sdk/_core/image_bootstrap/components.py`), so the files are
  the same. It shows each download's progress; a failure stops `up` with a message
  naming the hosts it needs. Later starts find them installed and download nothing, and
  the `vp` containers mount the volumes read-only and refuse to start a meeting if one
  is missing, so a Virtual Participant never downloads anything when it joins. About
  350 MB on x86_64 (about 61 MB of it ffmpeg's 89 packages, measured 2026-12-29), once per machine and again
  only when an update changes the pins. Installing therefore needs HTTPS access to
  `github.com` (and GitHub's download hosts), `registry.npmjs.org` and
  `snapshot.debian.org`.
- **DynamoDB Local** is AWS's own image, which each machine pulls from Amazon ECR Public
  by the digest the bundle names.

By distributing the images inside your organisation you take on the obligations their
licences set for a distributor. Give `licenses/sources/ffmpeg/` to whoever you give the
images to, with the rest of the bundle, so the transcriber's FFmpeg goes with its
source, and keep `THIRD_PARTY_NOTICES.md` and `sources/` with the images, so the Debian
source packages stay named.
