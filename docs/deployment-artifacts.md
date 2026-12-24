---
title: "Deployment Artifacts"
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->

# Deployment Artifacts

This page describes what `lma publish` (and `lma deploy --from-code`, which publishes first) builds and uploads, and what a stack does with those artifacts when it is created or updated. Deploying or updating a stack builds nothing: every build happens once, at publish, and the stack only copies what was built and adds its own configuration. The one exception is the Lambda layer for MCP servers, which the AI stack's `MCPLayerBuildProject` CodeBuild project builds when an admin installs an MCP server (and on an update to a new release, only when an installed server has a package; see [MCP Servers](mcp-servers.md#mcp-layer-rebuild)), because what it contains depends on that deployment's choices.

## What the publish builds

| Artifact | Built with | Uploaded as | Used by |
|---|---|---|---|
| Web UI | `npm ci` and `npm run build` in `lma-ai-stack/source/ui` | `lma-ai-stack/<version>/ui-<hash>.zip` | `WebUIDeployment` (AI stack) |
| Browser extension | `npm install` and `npm run build` in `lma-browser-extension-stack` | `lma-browser-extension-stack/ext-<hash>.zip` | `ExtensionPackage` (browser extension stack) |
| Desktop capture app | the `macos/` and `windows/` source trees, zipped | `lma-desktop-capture-app-stack/macos-<hash>.zip`, `windows-<hash>.zip` | `DesktopAppPackages` (desktop app stack) |
| WebSocket transcriber image | `docker buildx`, `linux/amd64` | OCI image layout under `images/` | `ImageBootstrap` (transcriber stack) |
| Virtual Participant image | `docker buildx`, `linux/amd64`, then `soci convert` (a SOCI index) | OCI image layout under `images/` | `ImageBootstrap` (VP stack, `EC2` and `FARGATE` launch types) |
| AI stack Lambda images (52 images for 54 functions) | `docker buildx`, `linux/arm64` or `linux/amd64` per function | OCI image layout under `images/` | `ImageBootstrap` (the AI stack's `LambdaImagesStack`) |
| AI stack Lambda zips (6 functions) | `docker buildx` (an image of the files, `FROM scratch`), then unpacked and zipped | `lma-ai-stack/<version>/functions/<name>-<hash>.zip` | each function's `CodeUri` |

Every key above is under the release's prefix, `<prefix>/<version>/`, in the artifacts bucket. Each zip is named by a hash of its sources, so a stack update changes the custom resource that uses it, and deploys it again, only when its sources (or, for the web UI, the version) changed.

None of the zips holds anything specific to one deployment. The web UI holds no user pool, endpoint or Region, the browser extension has no `lma_config.json` and the desktop app zips have no `lma-config.json`; each stack adds its own at deployment, as described below.

The AI stack's templates are then stamped into `lma-ai-stack/out/` (image digests, zip locations, the image bootstrap's code and the release's bootstrap parameter defaults) and packaged from there with `sam package`, which uploads their other local artifacts (the AppSync code and mapping templates, the GraphQL schema, state machine definitions) and the nested templates. No `sam build` runs.

The publish therefore needs Node.js and npm (for the web UI and the extension) and, for the images, Docker with the buildx plugin or permission to build them in AWS CodeBuild (see [Building the images without Docker](#building-the-images-without-docker)), in addition to the tools SAM needs. See [Developer Guide](developer-guide.md#prerequisites).

### The container images

The publish builds each image with `docker buildx build --platform linux/amd64 --provenance=false --sbom=false --output type=oci,rewrite-timestamp=true`, on a docker-container builder it creates if missing (`lma-publish`), and adds it to a local OCI image layout in `.lma-publish/images/` in the checkout (ignored by git). It then uploads the layout's blobs that the stack's images need:

```
<prefix>/<version>/images/blobs/sha256/<hex>                    every image manifest, config and layer
<prefix>/<version>/images/manifests/sha256-<hex>.json           one image list per stack, named by the SHA-256 of its bytes
```

A blob that is already in the bucket with the same size is not uploaded again, and the image list goes up last, so a stack never reads a list whose blobs are missing. The publish then writes the image's manifest digest into the stack's template (its task definition names `<repository>@sha256:<digest>`), with the image list's key and SHA-256, and refuses to upload a template that still holds a publish token.

An image is rebuilt only when a file in its build context, its Dockerfile, its platform, a build argument or one of its base images changed; otherwise the publish reuses the image it built before from `.lma-publish/images/`. For the base images, the publish reads each `FROM` line of the Dockerfile (with the `ARG` defaults before the first `FROM` substituted, and skipping `scratch` and earlier stages), asks the image's registry which digest its tag names now (anonymously, as a pull would), logs `base image <reference> is <digest>`, and puts the digests in the cache key and in the image's record in the image list (`baseImages`). A base image republished under the same tag, as Debian, Node.js and Python images are when their packages are patched, therefore changes the key, and the image is rebuilt from it with no `--force`. Every build passes `--pull`, so BuildKit uses the base image the key names rather than a copy it cached earlier. A registry that cannot be reached stops the publish with the image named; pin the `FROM` line with `@sha256:<digest>` to build without asking it. What the key does not see is what a Dockerfile's `RUN` steps download (Debian packages, npm and PyPI packages): those stay at what the cached build installed until something in the key changes. `lma publish --force` (and `lma deploy --from-code . --clean-build`) rebuilds every image with `--no-cache` as well, so its `RUN` steps run again and install the current versions. The Regions a release is published to in turn reuse the images the first Region's publish built, and so pin the same digests, as long as no base image tag moves between the Regions' publishes; one that does is rebuilt for the later Regions, which then pin a different digest, so publish all of a release's Regions in one run (as `make release` does). To refresh what the `RUN` steps install for a release, delete `.lma-publish/images/` before the first Region's publish, or publish that Region with `--force`.

### Building the images without Docker

On a host with no Docker installed, such as a CI runner with no Docker daemon (or on any host, when asked to), the publish can build each image that is not already in `.lma-publish/images/` in AWS CodeBuild, in the account and Region it publishes to, and then carries on exactly as after a local build. `lma publish --image-builder` (or the environment variable `LMA_IMAGE_BUILDER`, which `lma deploy --from-code` and `publish.sh` also read) chooses:

| Value | Where an image is built |
|---|---|
| `auto` (default) | With the local Docker. On a host where the `docker` command is not installed at all, in CodeBuild, with a line in the log saying why. A Docker that is installed but not running, or has no buildx plugin, stops the publish with the reason, so that a stopped Docker Desktop does not create AWS resources |
| `local` | Always with the local Docker; a host that cannot build stops the publish with the reason |
| `remote` | Always in CodeBuild, even where Docker works |

This covers every container image, including the AI stack's Lambda images and zips, so a host with no Docker at all needs nothing else: no publish runs `sam build`, and `SAM_BUILD_IN_CONTAINER` is no longer read.

The build in CodeBuild runs the same `docker buildx build` command a local build runs, on `linux/amd64`, and exports the same OCI tarball, which the publish downloads, checks against the SHA-256 and size the build reported, and imports into `.lma-publish/images/`. The image list, the template digests and the stacks are the same as after a local build. The build context it uploads is the files the cache key hashes, so `node_modules`, `dist`, `build` and the other directories the key leaves out are not sent.

The first remote build creates, and later ones reuse, three resources in that account and Region, each tagged `lma:remote-image-builder=lma-publish-images`; the publish refuses to use or change a resource of the same name without that tag:

- a CodeBuild project `lma-publish-images` (Linux x86_64 standard image, `BUILD_GENERAL1_LARGE`, privileged so that Docker can run BuildKit, 60-minute timeout, no source or artifacts of its own);
- an IAM role `lma-publish-images-<region>` that only CodeBuild can assume, and only for that project in that account. It may write the project's log group, read `lma-remote-image-builds/*/input/*` and write `lma-remote-image-builds/*/output/*` of each artifacts bucket it was used with, and nothing else;
- a CloudWatch Logs group `/aws/codebuild/lma-publish-images`, kept 14 days, which holds the log of every build.

A remote build of the Virtual Participant image took 8 minutes 34 seconds, and of the transcriber image 1 minute 16 seconds, on the default compute type with `--force` (December 2026). Each build uploads its input under `lma-remote-image-builds/<image>-<random>/input/` of the artifacts bucket, prints the build's log as it runs, prefixed `[codebuild <image>]`, and deletes what it staged whether or not the build succeeded; a build still running when the publish stops, including by SIGTERM as a CI job's script timeout sends, is stopped. A failed build stops the publish with the build id, the failed phase, the last lines of its log and the log stream that holds the rest. Before it creates its builder, the build installs firewall rules that reject traffic from the Dockerfile's `RUN` steps to the CodeBuild credentials endpoint and the instance metadata service, and it refuses to build if it cannot. It needs outbound internet access to what the Dockerfiles download, to the base images' registry (`public.ecr.aws`), to Docker Hub for the BuildKit image and, for the Virtual Participant image, to `github.com` for the soci release.

The identity that publishes needs, in that account: `codebuild:BatchGetProjects`, `CreateProject`, `UpdateProject`, `StartBuild`, `BatchGetBuilds` and `StopBuild` on the project; `logs:CreateLogGroup`, `TagResource`, `ListTagsForResource`, `PutRetentionPolicy` and `FilterLogEvents` on the log group; `iam:GetRole`, `CreateRole`, `TagRole`, `UpdateAssumeRolePolicy`, `PutRolePolicy` and `PassRole` on the role; and `s3:PutObject`, `GetObject` and `DeleteObject` under `lma-remote-image-builds/` of the artifacts bucket. To publish without IAM write permission, create the role in advance with the trust and policies above and set `LMA_REMOTE_IMAGE_BUILDER_ROLE_ARN` to its ARN; the publish then uses it as it is and needs only `iam:PassRole` of it. `LMA_REMOTE_IMAGE_BUILDER_PERMISSIONS_BOUNDARY_ARN` sets an IAM managed policy as the permissions boundary of the role the publish creates (it then needs `iam:PutRolePermissionsBoundary` too), for accounts that require one. `LMA_REMOTE_IMAGE_BUILDER_NAME` names the three resources differently and `LMA_REMOTE_IMAGE_BUILDER_COMPUTE_TYPE` sets another compute type. CodeBuild charges per build minute; see [AWS CodeBuild pricing](https://aws.amazon.com/codebuild/pricing/). The resources cost nothing while idle; to remove them, delete the project, the role and the log group.

### The Virtual Participant image's SOCI index

A Fargate task normally pulls its whole image before it starts; with a [SOCI index](https://docs.aws.amazon.com/AmazonECS/latest/developerguide/fargate-tasks-services.html#fargate-tasks-soci-images) beside the image it starts after a few seconds and loads the rest of the image as it reads it. The publish adds one to the Virtual Participant image after building it, with `soci convert --standalone` from [soci-snapshotter](https://github.com/awslabs/soci-snapshotter) 0.16.1, which it downloads once into `.lma-publish/images/tools/` and checks against the release's SHA-256. That writes a SOCI index manifest v2, the form Fargate accepts for accounts new to SOCI, and returns an image index listing two manifests: the image, with an annotation naming its SOCI index, and the SOCI index itself, whose layers are one table of contents per image layer of 10 MB or more. The image index is what the layout stores, what the template pins and what the stack's ECR repository holds; the image's layers are unchanged. Docker, which runs the image on the `EC2` launch type, picks the image from the index as it would from any multi-platform image and ignores the SOCI index. The soci CLI runs on Linux only. A Linux publishing host (amd64 or arm64) runs it directly; a macOS host runs the same static binary in a `busybox` container (from `public.ecr.aws`) on its Docker; and when the image is built in CodeBuild, the build adds the index itself, so a host with no Docker needs nothing more. On Windows, publish from WSL or with `--image-builder remote`. The soci release is downloaded from `github.com`, by the publishing host or by the CodeBuild build, so that must be reachable too.

`ImageBootstrap` copies an image index by copying each manifest it lists first, then the index, each tagged with its content tag; its garbage collection keeps the manifests a kept index lists, which it reads with `ecr:BatchGetImage`, and deletes an older generation's index before the manifests it lists. To see the SOCI index of a stack's image:

```bash
aws ecr batch-get-image --repository-name <repository> --image-ids imageDigest=<digest> \
  --query 'images[0].imageManifest' --output text \
  | jq '.manifests[] | select(.artifactType=="application/vnd.amazon.soci.index.v2+json")'
```

The transcriber and Virtual Participant images are built for `linux/amd64`, the platform the transcriber's Fargate tasks and the Virtual Participant's ECS hosts and Fargate tasks run. The publish builds the Virtual Participant image even for a stack that will use the default `MICROVM` launch type, because the published template serves every launch type; under `MICROVM` the stack copies nothing and Lambda builds the MicroVM image from the backend source zip as before.

### The AI stack's Lambda functions

Every Python function that the AI stack and its nested stacks (`lma-ai-stack.yaml`, `lma-ai-lambda-resolvers.yaml`, `lma-ai-meeting-events.yaml`) package from a local directory is built by the publish (`lib/lma_sdk/lma_sdk/_core/lambda_build.py`). Its resource says how:

- A **container image** function has `PackageType: Image`, its handler in `ImageConfig.Command`, and `Metadata.LmaImage` naming its source directory (`Source`) and the layer directories under `source/lambda_layers/` it uses (`Layers`). Its `ImageUri` is `<repository>@<IMAGE_DIGEST:<source directory>.<architecture>>`, which the publish replaces with the image's digest. Functions with the same source directory and architecture share one image and differ only in their handler.
- A **zip** function keeps `Runtime`, `Handler` and a local `CodeUri`, and names the layer directories it bundles in `Metadata.LmaZip.Layers`. The publish writes the zip's S3 location into `CodeUri`.

An image is the AWS Lambda Python 3.12 base image (`public.ecr.aws/lambda/python:3.12`) for the function's architecture, then each layer's tree in `/opt/python`, in the order listed, then the function's own tree in `/var/task`. That is where Lambda mounts a layer's `python/` directory and the function's code, so a module resolves as it did when the function had layers: the function's own packages first, then the layers', then the runtime's. A zip holds the same trees merged into one directory, a layer's file giving way to the function's.

A tree is the source directory without its tests (`test_*.py`, `*_test.py`, `conftest.py`, `tests/`) or requirements files, with the packages of its `requirements.txt` installed for the target architecture (`pip install --platform manylinux_2_34_<arch> --platform manylinux_2_28_<arch> --platform manylinux2014_<arch> --only-binary=:all: --python-version 3.12`), and an unchecked-hash `.pyc` for every `.py` (`py_compile` with `PycInvalidationMode.UNCHECKED_HASH`, one file after another in sorted order, so the same files always give the same bytes). The bytecode is not optional: without it each cold start compiles every module it imports, which made the call event processor's initialization about twice as long (1.7 s against 0.85 s at the median, measured before this release on arm64). Every step that runs code runs in the base image on the build host's own platform, and the image's final stage only copies trees into it, so building the arm64 images on an x86_64 host needs no emulation.

Each image, and each zip, is one `docker buildx build` of a build context of its own (`.lma-publish/lambda/contexts/<key>/`: the function's source, the sources of the layers it uses and the tree script), so it builds the same way with the local Docker and in AWS CodeBuild (see [Building the images without Docker](#building-the-images-without-docker)); a zip is built as an image `FROM scratch` holding its files, whose layers the publish unpacks and zips. A layer's build stage is the same instructions on the same files in every image of an architecture that uses it, so it gives the same tree, and the image layer copied from it is the same blob in all of them (measured: the transcript enrichment layer's 37 MB layer is one blob across the arm64 images, and the configuration layer's is one blob across both architectures, and the same images built in AWS CodeBuild had the same digests as those built locally); the base image's layers are shared too, so the layout holds about 52 small function layers above a few shared ones. An image or zip is rebuilt only when its sources, its requirements, a layer it uses, its Dockerfile, the tree script or its base image's digest change; `lma publish --force` rebuilds them all with `--no-cache`. The contexts, generated Dockerfiles and zips are kept in `.lma-publish/lambda/` in the checkout. The publish builds four at a time with the local Docker, and eight at a time in CodeBuild.

Six functions stay zip packages, for reasons an update depends on:

| Function | Why it is a zip |
|---|---|
| `WebUIDeployerFunction`, `LambdaCodeBuildStartBuild`, `ConfigurationSeederFunction`, `BackfillTriggerFunction`, `EdgeAuthDeployerFunction` | Each is the `ServiceToken` of a custom resource. A function whose package type changes is replaced with a new ARN, and CloudFormation cannot change an existing custom resource's `ServiceToken`, so converting one would need a new custom resource, whose predecessor's Delete would run the previous release's code. |
| `TranscriptDeletionFunction` | Each finished meeting's retention deletions are EventBridge Scheduler schedules that name the function's ARN and fall due days or years later. |

The functions of the meeting assistant setup stack (the meeting assistant and the troubleshooting agent) are zip functions in that stack, because the meeting assistant is given the MCP servers' layer when an admin installs a server, and a container image function can have no layers. That stack has its own copy of the configuration accessor as a layer (`ConfigurationLayer`), which its `publish.sh` fills from `lma-ai-stack/source/lambda_layers/configuration_layer`.

## What a stack does at deployment

**Web UI.** The AI stack's `WebUIDeployment` custom resource (function `WebUIDeployerFunction`) copies every file of the web UI zip into the web bucket, with `index.html` last; writes `runtime-config.json` beside it, holding the stack's values (user pool and client, identity pool, GraphQL endpoint, Region, sign-up setting, embed origins, MCP endpoints and so on), with `Cache-Control: no-cache`; and invalidates the CloudFront distribution. The web UI reads `runtime-config.json` when it starts, before it renders anything. The names in the file are the `VITE_*` names of the stack's `LocalUITestingEnv` output, which a local development server still reads from `.env.local`. Files from a previous version are not deleted, so a browser that still has the previous page open keeps finding its scripts.

**Browser extension and desktop app.** Each stack's `PackageStamperFunction` reads the prebuilt zip, adds the stack's configuration as a JSON file at the zip's root (`lma_config.json` for the extension, `lma-config.json` for each desktop app platform), writes the result to the web bucket under the download name the web UI links to (`lma-chrome-extension-v<version>.zip`, `lma-desktop-capture-app-macos-v<version>.zip`, `lma-desktop-capture-app-windows-v<version>.zip`), and invalidates those paths. Every other entry of the zip, its permissions and its timestamp is copied unchanged, so the install scripts stay executable.

**Container images.** The transcriber stack, the AI stack's `LambdaImagesStack` and, for the `EC2` and `FARGATE` launch types, the Virtual Participant stack each have an `ImageBootstrap` custom resource. It reads the stack's image list from the artifacts bucket, checks its SHA-256, and copies the image into the stack's own ECR repository byte for byte through ECR's layer-upload API, skipping layers the repository already has. The task definition then pulls the image by digest, so a task can only run the image the publish built. On an update the custom resource also deletes images that belong to neither the new release nor the previous one, so that a rollback still finds its image. A copy that cannot finish in one Lambda invocation continues in another, within the custom resource's one-hour limit. Its role may read only `<prefix>/*/images/*` of the artifacts bucket and write only the stack's own repository.

The AI stack's Lambda functions name `${LambdaImagesStack.Outputs.RepositoryUri}@sha256:<digest>`, an output that `LambdaImagesStack` reads from its `ImageBootstrap`, so no function is created or updated before every image of the release is in the repository (`ImageRepository`, whose images are immutable and kept by the bootstrap for the current and previous release). The repository's policy lets Lambda pull for the account's functions only.

To see the image a stack runs:

```bash
aws ecs describe-task-definition --task-definition <family> \
  --query 'taskDefinition.containerDefinitions[0].image'
aws ecr describe-images --repository-name <repository> \
  --query 'imageDetails[].[imageDigest,imageTags[0],imagePushedAt]' --output table

# A Lambda function's image, as pinned and as resolved
aws lambda get-function --function-name <function> \
  --query '[Code.ImageUri,Code.ResolvedImageUri]'
```

## Updating a stack deployed from an earlier release

An update from a release that built these artifacts during deployment (0.4.2 and earlier) is an ordinary stack update. The update creates the new custom resources and removes the CodeBuild projects, their roles and log groups, and the custom resources that started them; removing those custom resources deletes nothing else. The transcriber's and Virtual Participant's task definitions get a new revision that names the image by digest, and their services roll to it. The image the earlier release built stays in each repository under its tag until the stack is deleted.

The Virtual Participant image's SOCI index, which the earlier in-stack build added as a SOCI index manifest v1 beside the `latest` tag, is now part of the published image as a manifest v2 (see [The Virtual Participant image's SOCI index](#the-virtual-participant-images-soci-index)), so a `FARGATE` Virtual Participant still starts lazily after the update.

### The AI stack's functions after an update from 0.4.2 or earlier

The update replaces each function that becomes a container image: CloudFormation creates the new function, moves everything that refers to it (event source mappings, which keep their place in their streams, EventBridge rules and schedules, AppSync data sources, permissions, environment variables of other functions and the stack's outputs) and deletes the old one when the update completes. Each therefore has a new ARN, and the 18 with an explicit name have a new name, `<stack>-<name>-img`, made from the name of the stack you deployed (for example `<stack>-MeetingControlsLambda-img` and `<stack>-UploadMeetingProcessor-img`). Their log groups are separate resources and are kept with their history. No custom resource changes function, so the update sends no earlier release's custom resource a Delete. A meeting in progress during the update can miss one live guidance, whiteboard or call event processor follow-up pass: those are one-time EventBridge Scheduler schedules, due seconds to minutes later, that name the function that made them; the next transcript segment schedules another. The first invocation of each function after the update is slower once, while Lambda caches its image: measured once on a new stack, the call event processor's first invocation took 11.6 s (its initialization ran past Lambda's 10-second limit and was run again within the invocation), and a small resolver's 1.4 s. After that, measured over 25 cold starts each against the zip packages of 0.4.2, the call event processor's initialization took 911 ms at the median (1,234 ms at the 90th percentile) on a new stack and 894 ms (1,226 ms) on the same stack after the update, instead of 1,760 ms (2,346 ms), and the chat button resolver's, an x86_64 function with little code of its own, 623 ms (693 ms) instead of 570 ms (624 ms).

The AI stack's two layer versions (`TranscriptEnrichmentPythonLayer`, `ConfigurationPythonLayer`) are deleted at the end of the update, and the `ConfigurationPythonLayerArn` output is replaced by `LambdaImageRepositoryUri`. A function of your own that uses one of those layers keeps it, but no new function can be given it.

Update anything outside the stack that names one of these functions by name or ARN: automation, alarms and dashboards of your own, and IAM policies. `lma meetings delete` invokes `<stack>-MeetingControlsLambda-img` and, on a stack of an earlier release, `<stack>-MeetingControlsLambda`.
