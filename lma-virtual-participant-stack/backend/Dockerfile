# checkov:skip=CKV_DOCKER_2: "ECS target-group health check on 5901"

# CloakBrowser ships a glibc-only patched Chromium binary (see the pin below);
# ECR Public mirror avoids Docker Hub anonymous rate limits in CodeBuild. The
# Debian release is named in the tag: deploy-time-debian-packages.json pins
# packages of that release (scripts/pin_deploy_time_debs.py reads this line).
FROM public.ecr.aws/docker/library/python:3.12-slim-trixie

ENV DEBIAN_FRONTEND=noninteractive \
    DISPLAY=:99 \
    SCREEN_WIDTH=1920 \
    SCREEN_HEIGHT=1080 \
    SCREEN_DEPTH=24 \
    VNC_PORT=5900 \
    NOVNC_PORT=5901 \
    CLOAKBROWSER_CACHE_DIR=/opt/cloakbrowser \
    CLOAKBROWSER_AUTO_UPDATE=false

WORKDIR /srv

# Third-party components that are fetched by each deployment from their
# publishers, in the deploying account: the CloakBrowser Chromium build, the Zoom
# Meeting SDK, the Azure Communication Services calling SDK and effects package,
# and ffmpeg (Debian builds it with GPL-licensed codec libraries) with the Debian
# packages only it uses.
#   install (the default): this build installs them, as before. The MICROVM
#     launch type's image is built this way, by Lambda in the deploying account.
#   omit: `lma publish` builds the EC2 and FARGATE image this way. The files are
#     never written to a layer of the image; the stack's ImageBootstrap downloads
#     them in the deploying account and adds them at the same paths, owned by
#     appuser, and ffmpeg's packages under /opt/lma-ffmpeg, owned by root
#     (../deploy-time-components.json pins each one; keep its versions in step
#     with package-lock.json and the cloakbrowser wrapper's Chromium build, and
#     regenerate the Debian pins with ../scripts/pin_deploy_time_debs.py).
ARG LMA_DEPLOY_TIME_COMPONENTS=install
RUN case "${LMA_DEPLOY_TIME_COMPONENTS}" in install|omit) ;; \
      *) echo "LMA_DEPLOY_TIME_COMPONENTS must be install or omit" >&2; exit 1 ;; esac

# The Debian packages and Node.js (scripts/install-os-packages.sh, also run by the
# pin script). Under omit the packages only ffmpeg needs are purged in this same
# step, after scripts/deploy_time_debs.py has checked them against
# deploy-time-debian-packages.json, and /usr/local/bin/ffmpeg runs the ffmpeg
# added at deployment.
# LMA_STALE_DEBIAN_PINS=warn lets the omit build go on when Debian's security
# archive has a newer version of a pinned package (deploy_time_debs.py); the
# publish passes it from its own environment.
ARG LMA_STALE_DEBIAN_PINS=stop
COPY scripts/install-os-packages.sh scripts/deploy_time_debs.py scripts/ffmpeg-at-deploy.sh /tmp/lma-os/scripts/
COPY deploy-time-debian-packages.json /tmp/lma-os/
RUN bash /tmp/lma-os/scripts/install-os-packages.sh "${LMA_DEPLOY_TIME_COMPONENTS}" \
    && rm -rf /tmp/lma-os

# The user the VP runs as. Created before the steps that write its files, so that
# each step gives them to appuser itself: a later `chown -R` would copy every file
# it changes into a new layer, and the image would hold them twice.
RUN useradd -m -d /home/appuser -s /bin/bash appuser

# This pip package is BUILD-TIME ONLY: it downloads the patched Chromium into
# CLOAKBROWSER_CACHE_DIR. Nothing at runtime imports it — the VP drives the
# browser through the *npm* `cloakbrowser` client (src/index.ts), so this pin
# and package.json must stay on the same version line to keep the wrapper that
# lays the binary down in step with the client that launches it.
#
# History: it once drifted to 0.3.31 here vs npm 0.5.x, and was realigned at
# 0.5.10. At 0.6.5 (matching package.json) both wrappers still pin the same free
# binary as 0.5.10 did (chromium-146.0.7680.177.5 on linux-x64, confirmed in a
# 0.6.5 image build; 146.0.7680.177.3 on linux-arm64 as of 0.6.4, not re-checked
# at 0.6.5), so the patched browser — and therefore the
# fingerprint surface — is unchanged; only the wrapper moved. `cloakbrowser info`
# below prints the installed build, so a binary change shows up in the build log.
# The CLI keeps the `install`/`info` subcommands used below, and its free-tier
# note ("more than one concurrent session" needs a key) is satisfied by design:
# one container per meeting runs exactly one browser session.
#
# The ARG is deliberately NOT named CLOAKBROWSER_VERSION. Docker exposes ARGs as
# environment variables to RUN, and cloakbrowser (0.5.x onward) reads $CLOAKBROWSER_VERSION
# as a *Chromium binary* version pin — so the wrapper version leaked in as a
# browser pin and `install` died with "Invalid browser version pin. Use a full
# numeric Chromium version, e.g. '148.0.7778.215.2'." 0.3.31 ignored the
# variable, which is why the old pin never tripped over it. Verified by docker
# build; do not rename this back.
ARG CLOAKBROWSER_PIP_VERSION=0.6.5
# cloakbrowser declares playwright>=1.53 without an upper bound, and playwright
# 1.65.0 dropped a module cloakbrowser 0.6.5 imports, so pin playwright to the
# release of the npm `playwright-core` in package-lock.json. Move the two
# together: bumping playwright-core in package.json does not update this pin.
ARG PLAYWRIGHT_PIP_VERSION=1.64.1
RUN pip install --no-cache-dir "cloakbrowser[geoip]==${CLOAKBROWSER_PIP_VERSION}" "playwright==${PLAYWRIGHT_PIP_VERSION}" \
    && mkdir -p "${CLOAKBROWSER_CACHE_DIR}" \
    && if [ "${LMA_DEPLOY_TIME_COMPONENTS}" = install ]; then \
         python -m cloakbrowser install && python -m cloakbrowser info; \
       fi \
    && chown -R appuser:appuser "${CLOAKBROWSER_CACHE_DIR}"

COPY . /srv

# Chrome managed policies: suppress UI overlays that block automation clicks.
RUN mkdir -p /etc/chromium/policies/managed/ && \
    echo '{ "ExternalProtocolDialogShowAlwaysOpenCheckbox": false }' > /etc/chromium/policies/managed/dialog-policy.json && \
    echo '{ "URLAllowlist": ["https://*", "webex://*", "webexmeetings://*", "chime://*", "zoom://*", "zoommtg://*"] }' > /etc/chromium/policies/managed/allowlist.json && \
    echo '{ "AutoSelectCertificateForUrls": [], "DefaultBrowserSettingEnabled": false }' > /etc/chromium/policies/managed/browser-policy.json && \
    echo '{ "PasswordManagerEnabled": false, "AutofillCreditCardEnabled": false, "AutofillAddressEnabled": false, "BrowserSignin": 0, "SyncDisabled": true, "SafeBrowsingEnabled": false, "TranslateEnabled": false, "PromptForDownloadLocation": false, "DefaultNotificationsSetting": 2, "MetricsReportingEnabled": false }' > /etc/chromium/policies/managed/automation-policy.json

# Install, build, and keep only what the VP runs, in one step:
# - The image has no npm (install-os-packages.sh leaves NodeSource's copy out).
#   This step downloads the npm release pinned below, checks its SHA-512, runs it
#   from /tmp/lma-npm and deletes it, so no layer holds npm. With
#   LMA_VP_DEV_DEPENDENCIES=keep (local-test.sh --dev, whose DEV_MODE runs
#   `npm run dev:watch`) it is kept in /usr/local/lib/lma-npm instead.
# - npm (and npx) use a download cache in /tmp/npm-cache, which this step deletes
#   (with the compile cache Node.js writes for npm), so no layer holds npm's cache
#   or the package tarballs in it.
# - The devDependencies (the TypeScript compiler, esbuild, type packages) are only
#   needed to build dist/, so they are pruned here. LMA_VP_DEV_DEPENDENCIES=keep
#   keeps them, for local-test.sh --dev, which rebuilds dist/ in the container.
# - The Teams page bundle leaves the Azure Communication Services calling SDK and
#   its effects package out (scripts/build-teams-page.mjs); the page loads them
#   from node_modules at run time. Under LMA_DEPLOY_TIME_COMPONENTS=omit those two
#   packages and the Zoom Meeting SDK are removed here too, so no layer holds them.
# - The files are given to appuser here rather than in a later step.
ARG LMA_VP_DEV_DEPENDENCIES=omit
ARG LMA_BUILD_NPM_VERSION=10.9.9
ARG LMA_BUILD_NPM_INTEGRITY=sha512-1g+6jLQvaIuB4zwvHL7yrXuXcWZwDsCtBX8bbWDqbvJSSr9nPiDDWTHNgwXR27iIcTTW7v3A57hDW9RYv2W4Yg==
RUN set -eu; \
    case "${LMA_VP_DEV_DEPENDENCIES}" in omit|keep) ;; \
      *) echo "LMA_VP_DEV_DEPENDENCIES must be omit or keep" >&2; exit 1 ;; esac; \
    mkdir -p /tmp/lma-npm/bin; \
    curl -fsSL -o /tmp/lma-npm/npm.tgz "https://registry.npmjs.org/npm/-/npm-${LMA_BUILD_NPM_VERSION}.tgz"; \
    test "sha512-$(openssl dgst -sha512 -binary /tmp/lma-npm/npm.tgz | base64 -w0)" = "${LMA_BUILD_NPM_INTEGRITY}" \
      || { echo "npm ${LMA_BUILD_NPM_VERSION} does not match LMA_BUILD_NPM_INTEGRITY" >&2; exit 1; }; \
    tar -xzf /tmp/lma-npm/npm.tgz -C /tmp/lma-npm; \
    printf '#!/bin/sh\nexec node /tmp/lma-npm/package/bin/npm-cli.js "$@"\n' > /tmp/lma-npm/bin/npm; \
    printf '#!/bin/sh\nexec node /tmp/lma-npm/package/bin/npx-cli.js "$@"\n' > /tmp/lma-npm/bin/npx; \
    chmod +x /tmp/lma-npm/bin/npm /tmp/lma-npm/bin/npx; \
    export PATH="/tmp/lma-npm/bin:${PATH}"; \
    export npm_config_cache=/tmp/npm-cache npm_config_update_notifier=false npm_config_fund=false; \
    npm ci; \
    npm run build; \
    npx --no-install esbuild node_modules/simli-client/dist/index.js --bundle --format=esm --platform=browser --outfile=dist/simli-client.bundle.mjs; \
    if [ "${LMA_VP_DEV_DEPENDENCIES}" = omit ]; then npm prune --omit=dev; fi; \
    rm -rf /tmp/npm-cache /tmp/node-compile-cache /root/.npm; \
    if [ "${LMA_VP_DEV_DEPENDENCIES}" = keep ]; then \
      mv /tmp/lma-npm/package /usr/local/lib/lma-npm; \
      ln -s /usr/local/lib/lma-npm/bin/npm-cli.js /usr/local/bin/npm; \
      ln -s /usr/local/lib/lma-npm/bin/npx-cli.js /usr/local/bin/npx; \
    fi; \
    rm -rf /tmp/lma-npm; \
    if [ "${LMA_DEPLOY_TIME_COMPONENTS}" = omit ]; then \
      rm -rf node_modules/@zoom/meetingsdk \
             node_modules/@azure/communication-calling \
             node_modules/@azure/communication-calling-effects; \
    fi; \
    chmod +x /srv/entrypoint.sh; \
    mkdir -p /srv/cloakbrowser-profiles; \
    chown -R appuser:appuser /srv

# Build stamp — lets logs/UI identify exactly which image a task is running.
# BUILD_DATE defaults to the in-build `date` (the true image build time);
# GIT_COMMIT / BUILD_SOURCE are passed by the builder (dev-push-vp.sh or
# CodeBuild) when available. Read at startup by entrypoint.sh + index.ts.
ARG BUILD_DATE=""
ARG GIT_COMMIT="unknown"
ARG BUILD_SOURCE="unknown"
RUN BD="${BUILD_DATE:-$(date -u +%Y-%m-%dT%H:%M:%SZ)}" && \
    printf '{"buildDate":"%s","gitCommit":"%s","buildSource":"%s"}\n' \
      "$BD" "$GIT_COMMIT" "$BUILD_SOURCE" > /srv/build-info.json && \
    chown appuser:appuser /srv/build-info.json && \
    echo "Build stamp: $(cat /srv/build-info.json)"

# 5900 raw VNC, 5901 noVNC/websockify, 9000 Lambda MicroVMs lifecycle hooks.
# 9000 is unused (and unexposed to any listener) under the ECS launch types.
EXPOSE 5900 5901 9000

# Licence notices, in /usr/share/doc/lma: LMA's own (copies of the repository's
# THIRD-PARTY-LICENSES.txt, NOTICE and LICENSE, kept identical by
# test/test_image_notices.py), the components added at deployment, where the
# release publishes the source of each component no package manager installed
# (SOURCES.txt, rendered from third-party-sources.json), and the source
# package of every Debian package in the image, at its installed version,
# generated from what is installed (under omit, after ffmpeg's packages are purged).
RUN set -eu; \
    mkdir -p /usr/share/doc/lma; \
    cp /srv/notices/THIRD-PARTY-LICENSES.txt /srv/notices/NOTICE /srv/notices/LICENSE \
       /srv/notices/DEPLOY-TIME-COMPONENTS.txt /srv/notices/SOURCES.txt /usr/share/doc/lma/; \
    { cat /srv/notices/DEBIAN-SOURCES.txt.in; \
      dpkg-query -W -f='${source:Package} ${source:Version}\n' | sort -u | awk '\
        $2 ~ /nodesource/ { printf "  %s %s  https://github.com/nodejs/node (built by NodeSource, https://deb.nodesource.com/)\n", $1, $2; next } \
        $1 == "lma-vp-no-alsa-plugins" { printf "  %s %s  part of Live Meeting Assistant (an empty package, built by lma-virtual-participant-stack/backend/scripts/install-os-packages.sh)\n", $1, $2; next } \
        { printf "  %s %s  https://snapshot.debian.org/package/%s/%s/\n", $1, $2, $1, $2 }'; \
    } > /usr/share/doc/lma/DEBIAN-SOURCES.txt; \
    grep -q " glibc " /usr/share/doc/lma/DEBIAN-SOURCES.txt; \
    if [ "${LMA_DEPLOY_TIME_COMPONENTS}" = omit ] \
       && grep -E "^  (ffmpeg|x264|x265|xvidcore) " /usr/share/doc/lma/DEBIAN-SOURCES.txt; then \
      echo "ffmpeg's packages are still installed" >&2; exit 1; \
    fi

# Pin PulseAudio to the pipeline's native format: 16 kHz mono.
#
# PulseAudio's compiled default is 48 kHz stereo, and every stage of the VP audio
# path is 16 kHz mono PCM16 (Nova Sonic in and out, Transcribe, the pacat
# playback streams). With the default, Nova's voice was resampled 16k->48k into
# agent_output, again through the loopback into combined_audio, and again through
# module-remap-source into Chromium's virtual mic — three conversions before the
# meeting heard it, which made the assistant sound warbly (GitHub #538).
#
# resample-method: PulseAudio defaults to speex-float-1, tuned for speed. Any
# residual conversion should favour quality; speex-float-5 is still cheap.
# Written as the appuser's own config since the daemon runs as that user.
#
# NOTE: `avoid-resampling = yes` is deliberately NOT set. It makes PulseAudio
# RECONFIGURE a device to a client's rate instead of resampling for it, which
# does nothing here — every sink already carries an explicit
# `rate=16000 channels=1 format=s16le` (entrypoint.sh), and that pinning is what
# actually removed the triple resample. What it can do is harm: Teams opens the
# agent_mic remap source TWICE with conflicting formats (one mono capture with
# echoCancellation/AGC on, one stereo capture with them off — both observed live
# via the audio diagnostics), so two clients demand incompatible formats from one
# monitor source. Zoom opens it once, and Zoom is the platform that sounds fine.
# Device re-negotiation glitches audio without dropping an RTP packet, which
# matches every measurement taken for #543: the container-side recording is
# clean, packet counters are clean, and only the meeting listener hears garble.
RUN mkdir -p /home/appuser/.config/pulse && \
    printf '%s\n' \
      'default-sample-rate = 16000' \
      'alternate-sample-rate = 16000' \
      'default-sample-channels = 1' \
      'default-sample-format = s16le' \
      'resample-method = speex-float-5' \
      'flat-volumes = no' \
      > /home/appuser/.config/pulse/daemon.conf && \
    chown -R appuser:appuser /home/appuser/.config
USER appuser

# Default entrypoint stays entrypoint.sh so ECS (EC2/FARGATE) behaviour is
# byte-for-byte unchanged. The MicroVM image build overrides CMD to run the
# supervisor instead — it boots the same stack via entrypoint.sh STACK_ONLY,
# answers the lifecycle hooks, and spawns the app once /run delivers the
# per-meeting config. See src/microvm-supervisor.ts.
ENTRYPOINT ["/srv/entrypoint.sh"]
