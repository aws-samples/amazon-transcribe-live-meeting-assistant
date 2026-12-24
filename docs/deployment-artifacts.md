---
title: "Deployment Artifacts"
---

<!-- Copyright (c) 2025 Amazon.com. This file is licensed under the MIT-0 License. -->

# Deployment Artifacts

This page describes what `lma publish` (and `lma deploy --from-code`, which publishes first) builds and uploads, and what a stack does with those artifacts when it is created or updated. Deploying or updating a stack builds nothing: every build happens once, at publish, and the stack only copies what was built and adds its own configuration. The one exception is the Lambda layer for MCP servers, which the AI stack's `MCPLayerBuildProject` CodeBuild project builds when an admin installs an MCP server (and once per stack update, to rebuild the layer for the servers already installed), because what it contains depends on that deployment's choices.

## What the publish builds

| Artifact | Built with | Uploaded as | Used by |
|---|---|---|---|
| Web UI | `npm ci` and `npm run build` in `lma-ai-stack/source/ui` | `lma-ai-stack/<version>/ui-<hash>.zip` | `WebUIDeployment` (AI stack) |
| Browser extension | `npm install` and `npm run build` in `lma-browser-extension-stack` | `lma-browser-extension-stack/ext-<hash>.zip` | `ExtensionPackage` (browser extension stack) |
| Desktop capture app | the `macos/` and `windows/` source trees, zipped | `lma-desktop-capture-app-stack/macos-<hash>.zip`, `windows-<hash>.zip` | `DesktopAppPackages` (desktop app stack) |
| WebSocket transcriber image | `docker buildx`, `linux/amd64` | OCI image layout under `images/` | `ImageBootstrap` (transcriber stack) |
| Virtual Participant image | `docker buildx`, `linux/amd64` | OCI image layout under `images/` | `ImageBootstrap` (VP stack, `EC2` and `FARGATE` launch types) |

Every key above is under the release's prefix, `<prefix>/<version>/`, in the artifacts bucket. Each zip is named by a hash of its sources, so a stack update changes the custom resource that uses it, and deploys it again, only when its sources (or, for the web UI, the version) changed.

None of the zips holds anything specific to one deployment. The web UI holds no user pool, endpoint or Region, the browser extension has no `lma_config.json` and the desktop app zips have no `lma-config.json`; each stack adds its own at deployment, as described below.

The publish therefore needs Node.js and npm (for the web UI and the extension) and Docker with the buildx plugin (for the images), in addition to the tools SAM needs. See [Developer Guide](developer-guide.md#prerequisites).

### The container images

The publish builds each image with `docker buildx build --platform linux/amd64 --provenance=false --sbom=false --output type=oci,rewrite-timestamp=true`, on a docker-container builder it creates if missing (`lma-publish`), and adds it to a local OCI image layout in `.lma-publish/images/` in the checkout (ignored by git). It then uploads the layout's blobs that the stack's images need:

```
<prefix>/<version>/images/blobs/sha256/<hex>                    every image manifest, config and layer
<prefix>/<version>/images/manifests/sha256-<hex>.json           one image list per stack, named by the SHA-256 of its bytes
```

A blob that is already in the bucket with the same size is not uploaded again, and the image list goes up last, so a stack never reads a list whose blobs are missing. The publish then writes the image's manifest digest into the stack's template (its task definition names `<repository>@sha256:<digest>`), with the image list's key and SHA-256, and refuses to upload a template that still holds a publish token.

An image is rebuilt only when a file in its build context, its Dockerfile, its platform or a build argument changed; otherwise the publish reuses the image it built before from `.lma-publish/images/`. `lma publish --force` (and `lma deploy --from-code . --clean-build`) rebuilds every image with `--pull --no-cache`, so it starts from the current base images and the current security patches of their packages. Because the cache is keyed by sources alone, the Regions a release is published to in turn reuse the images the first Region's publish built, so every Region's templates pin the same digests. To give a release images built from the current base images, delete `.lma-publish/images/` before the first Region's publish, or publish that Region with `--force`.

Both images are built for `linux/amd64`, the platform the transcriber's Fargate tasks and the Virtual Participant's ECS hosts and Fargate tasks run. The publish builds the Virtual Participant image even for a stack that will use the default `MICROVM` launch type, because the published template serves every launch type; under `MICROVM` the stack copies nothing and Lambda builds the MicroVM image from the backend source zip as before.

## What a stack does at deployment

**Web UI.** The AI stack's `WebUIDeployment` custom resource (function `WebUIDeployerFunction`) copies every file of the web UI zip into the web bucket, with `index.html` last; writes `runtime-config.json` beside it, holding the stack's values (user pool and client, identity pool, GraphQL endpoint, Region, sign-up setting, embed origins, MCP endpoints and so on), with `Cache-Control: no-cache`; and invalidates the CloudFront distribution. The web UI reads `runtime-config.json` when it starts, before it renders anything. The names in the file are the `VITE_*` names of the stack's `LocalUITestingEnv` output, which a local development server still reads from `.env.local`. Files from a previous version are not deleted, so a browser that still has the previous page open keeps finding its scripts.

**Browser extension and desktop app.** Each stack's `PackageStamperFunction` reads the prebuilt zip, adds the stack's configuration as a JSON file at the zip's root (`lma_config.json` for the extension, `lma-config.json` for each desktop app platform), writes the result to the web bucket under the download name the web UI links to (`lma-chrome-extension-v<version>.zip`, `lma-desktop-capture-app-macos-v<version>.zip`, `lma-desktop-capture-app-windows-v<version>.zip`), and invalidates those paths. Every other entry of the zip, its permissions and its timestamp is copied unchanged, so the install scripts stay executable.

**Container images.** The transcriber stack and, for the `EC2` and `FARGATE` launch types, the Virtual Participant stack each have an `ImageBootstrap` custom resource. It reads the stack's image list from the artifacts bucket, checks its SHA-256, and copies the image into the stack's own ECR repository byte for byte through ECR's layer-upload API, skipping layers the repository already has. The task definition then pulls the image by digest, so a task can only run the image the publish built. On an update the custom resource also deletes images that belong to neither the new release nor the previous one, so that a rollback still finds its image. A copy that cannot finish in one Lambda invocation continues in another, within the custom resource's one-hour limit. Its role may read only `<prefix>/*/images/*` of the artifacts bucket and write only the stack's own repository.

To see the image a stack runs:

```bash
aws ecs describe-task-definition --task-definition <family> \
  --query 'taskDefinition.containerDefinitions[0].image'
aws ecr describe-images --repository-name <repository> \
  --query 'imageDetails[].[imageDigest,imageTags[0],imagePushedAt]' --output table
```

## Updating a stack deployed from an earlier release

An update from a release that built these artifacts during deployment (0.4.2 and earlier) is an ordinary stack update. The update creates the new custom resources and removes the CodeBuild projects, their roles and log groups, and the custom resources that started them; removing those custom resources deletes nothing else. The transcriber's and Virtual Participant's task definitions get a new revision that names the image by digest, and their services roll to it. The image the earlier release built stays in each repository under its tag until the stack is deleted.

The Fargate Virtual Participant image no longer has a SOCI index, which the earlier in-stack build added, so a Fargate task pulls the whole image before it starts rather than lazily. The `EC2` launch type, which pre-pulls the image on each host, and the default `MICROVM` launch type are unaffected.
