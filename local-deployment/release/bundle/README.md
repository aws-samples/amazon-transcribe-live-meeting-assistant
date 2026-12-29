# LMA on your computer: release @VERSION@

This is Live Meeting Assistant (LMA), packaged by your IT team to run on your own
computer, in Docker, for you alone. Nothing here is built: `./lma-local up` downloads
the release's images, starts them, and prints the address and the password. Speech is
transcribed on your computer (speech model bundle `@ASR_BUNDLE@`), and the AI features
use Amazon Bedrock with your own AWS credentials.

## What you need

- **Docker** with the Compose plugin, version 2.24 or later. On a Mac (Apple silicon or
  Intel): Docker Desktop, or Colima with the Docker CLI (ask your IT team which one
  your organisation uses; Docker Desktop needs a paid subscription in larger
  organisations). On Linux: Docker Engine with the compose plugin. Give Docker at least
  6 GB of memory and 20 GB of disk.
- **AWS credentials** that can use Amazon Bedrock in the Region your IT team set
  (`LMA_LOCAL_AWS_REGION` in `config.env`): a profile in `~/.aws` (for example one you
  sign in to with `aws sso login`), or keys in your shell.
- Access to the registry the images come from, if it needs a sign-in (see below).
- A terminal. Windows is not supported yet.

## Start it

```bash
cd lma-local-@VERSION@
./lma-local up
```

The first start downloads several gigabytes and takes a few minutes; later starts take
seconds. It checks your AWS credentials first and stops if Amazon Bedrock cannot be
used with them. When it is ready it prints:

- the address (by default `http://127.0.0.1:8787`; on this computer only),
- the user name, `admin`, and its password,
- the MCP server's address, for AI agents on this computer.

Open the address, sign in, and open **Stream Audio/Video** or **Virtual Participant**.

### If the registry needs a sign-in

If `up` says it could not pull the images, sign Docker in to the registry first. For
Amazon ECR, with AWS credentials that may pull from it:

```bash
aws ecr get-login-password --region <region> | docker login --username AWS --password-stdin <account-id>.dkr.ecr.<region>.amazonaws.com
```

Or set `LMA_LOCAL_REGISTRY_LOGIN=ecr` (your IT team may have set it in `config.env`),
and `./lma-local up` does this for you with the AWS CLI.

### The Virtual Participant's components

Four things the Virtual Participant needs are not in this release, because each is to
be downloaded by the people who use it, from its publisher: CloakBrowser, the patched
Chromium it joins meetings with (from CloakHQ, https://github.com/CloakHQ/CloakBrowser,
under the CloakBrowser Binary License), the Zoom Meeting SDK, and the Azure
Communication Services calling SDK with its effects package (both from the npm
registry, under Zoom's and Microsoft's terms), and ffmpeg with the Debian packages only
it uses (from https://snapshot.debian.org, under the GPL and the licences each
package's copyright file gives). The first `./lma-local up`, and the
first after an update that changes them, downloads them (about 350 MB on x86_64, 61 MB
of it ffmpeg's packages) over HTTPS from github.com, registry.npmjs.org and
snapshot.debian.org before it
starts anything, shows its progress, checks each against the SHA-256 the release pins,
and keeps them in Docker volumes. A Virtual Participant then downloads nothing when it
joins a meeting. If a download fails, `up` stops and says so. `LMA_LOCAL_VP=off` in
`.lma-local/config.env` leaves the Virtual Participant, and the downloads, out.

## Commands

| Command | What it does |
|---|---|
| `./lma-local up` | Pull this release's images (the first time), check your AWS credentials, start it, print the address and password |
| `./lma-local down` | Stop it; your meetings and settings are kept |
| `./lma-local reset` | Stop it and delete its data: meetings, settings, password |
| `./lma-local password` | Print the sign-in password |
| `./lma-local status` / `logs [service]` | The containers and their logs |
| `./lma-local version` | The release installed, and the images running |
| `./lma-local update` | Install the newest release from your IT team, keeping your data (below) |
| `./lma-local check-aws` | Check only that your AWS credentials can use Amazon Bedrock |
| `./lma-local smoke` / `vp-smoke` | Test it: stream a recording through it / send a Virtual Participant to a meeting's join page |
| `./lma-local settings` | The settings it starts with |

## Your settings

Put your own settings in `.lma-local/config.env` (one `NAME=value` per line), not in
`config.env`, which holds your IT team's presets and is replaced by an update. A
setting in your shell wins over both. For example, to use another port and AWS profile:

```bash
mkdir -p .lma-local
printf 'LMA_LOCAL_PORT=9000\nAWS_PROFILE=my-profile\n' >> .lma-local/config.env
```

Never write a password or an AWS key into either file.

## Updates

`./lma-local update` reads the newest release from the address your IT team set
(`LMA_LOCAL_UPDATE_URL`), downloads it, checks its SHA-256, installs it in this
directory, pulls its images and restarts. Or give it a release file your IT team sent
you, with the `SHA256SUMS` file next to it:

```bash
./lma-local update ~/Downloads/lma-local-<version>.tar.gz
```

Your meetings, settings and password are kept: they live in Docker volumes and in
`.lma-local`, which an update does not touch. The release you had is kept in
`.lma-local/previous`.

## Check this release

`SHA256SUMS` lists every file of the release with its SHA-256:

```bash
shasum -a 256 -c SHA256SUMS     # macOS
sha256sum -c SHA256SUMS         # Linux
```

## Licences

LMA is licensed under MIT-0 (`licenses/LICENSE`). The images also hold third-party
software under its own licences: `licenses/THIRD_PARTY_NOTICES.md` lists it and says
where the source code of the GPL and LGPL parts is, `licenses/sources/ffmpeg/` holds the
source package of the transcriber's FFmpeg, and `licenses/ASR_MODELS.md` attributes the
speech models. DynamoDB Local is pulled from Amazon's own registry and
used under its licence.

More: https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/docs/local-deployment-distribution.md
