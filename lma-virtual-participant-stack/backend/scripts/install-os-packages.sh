#!/bin/bash
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
#
# The Virtual Participant image's operating-system packages: the Debian packages
# and Node.js from NodeSource. Run by the Dockerfile, in one RUN step, and by
# ../../scripts/pin_deploy_time_debs.py, so that the pins are computed from the
# same install.
#
#   install-os-packages.sh install   everything, ffmpeg included (MICROVM, local runs)
#   install-os-packages.sh omit      the same, then the packages only ffmpeg needs
#                                    are purged again (deploy_time_debs.py), in the
#                                    same step, so no layer holds them
#   install-os-packages.sh pin       as install, keeping apt's package lists, for
#                                    the pin script to download the packages
set -euo pipefail
mode="${1:?install, omit or pin}"
here="$(cd "$(dirname "$0")" && pwd)"
case "$mode" in install|omit|pin) ;; *) echo "unknown mode $mode" >&2; exit 2 ;; esac
export DEBIAN_FRONTEND=noninteractive

# PulseAudio declares a dependency on libasound2-plugins, the ALSA plugins that
# let ALSA programs play through PulseAudio, JACK and others; two of them link
# ffmpeg's libraries. Nothing in this image plays or records through ALSA (the
# VP, Chromium and the pa* tools talk to PulseAudio directly), so a stand-in
# package that provides libasound2-plugins is installed first, and apt then
# installs PulseAudio without the plugins. dpkg's database stays consistent:
# every dependency of every installed package is installed.
standin="$(mktemp -d)"
mkdir -p "$standin/pkg/DEBIAN" "$standin/pkg/usr/share/doc/lma-vp-no-alsa-plugins"
cat > "$standin/pkg/DEBIAN/control" <<'CONTROL'
Package: lma-vp-no-alsa-plugins
Version: 1.0
Architecture: all
Maintainer: Live Meeting Assistant <https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant>
Priority: optional
Section: metapackages
Provides: libasound2-plugins
Conflicts: libasound2-plugins
Replaces: libasound2-plugins
Description: stands in for libasound2-plugins in the LMA Virtual Participant image
 PulseAudio depends on libasound2-plugins, the ALSA plugins that route ALSA
 programs to PulseAudio and other sound servers. The Virtual Participant's
 programs use PulseAudio directly, so the image is built without the plugins
 and this empty package satisfies the dependency. It contains no program.
CONTROL
cat > "$standin/pkg/usr/share/doc/lma-vp-no-alsa-plugins/copyright" <<'COPYRIGHT'
lma-vp-no-alsa-plugins is part of Live Meeting Assistant
(https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant).
It contains only this file and its package metadata.

Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
Licensed under the MIT No Attribution (MIT-0) License.
COPYRIGHT
dpkg-deb --root-owner-group --build "$standin/pkg" "$standin/lma-vp-no-alsa-plugins.deb" > /dev/null
dpkg -i "$standin/lma-vp-no-alsa-plugins.deb"
rm -rf "$standin"

# Do NOT install `chromium` from apt — we rely on the cloakbrowser binary
# (newer patched Chromium that handles Zoom's video encoder reliably on
# 2-vCPU hosts where stock Debian Chromium threw "Something went wrong").
apt-get update
apt-get install -y --no-install-recommends \
    libnss3 libnspr4 libatk1.0-0 libatk-bridge2.0-0 libcups2 \
    libdbus-1-3 libdrm2 libxkbcommon0 libatspi2.0-0 libxcomposite1 \
    libxdamage1 libxfixes3 libxrandr2 libgbm1 libpango-1.0-0 \
    libcairo2 libasound2 libx11-xcb1 libfontconfig1 libx11-6 \
    libxcb1 libxext6 libxshmfence1 \
    libglib2.0-0 libgtk-3-0 libpangocairo-1.0-0 libcairo-gobject2 \
    libgdk-pixbuf-2.0-0 libxss1 libxtst6 fonts-liberation \
    libgl1-mesa-dri libegl-mesa0 \
    xvfb x11vnc novnc websockify xdotool \
    fonts-noto-color-emoji fonts-freefont-ttf fonts-unifont \
    fonts-ipafont-gothic fonts-wqy-zenhei \
    pulseaudio pulseaudio-utils alsa-utils sox \
    dbus-x11 ffmpeg net-tools procps wget curl ca-certificates git tar gzip

# NodeSource's nodejs package also holds npm and corepack. The image runs Node.js
# only: the build uses a pinned npm that never reaches a layer (the Dockerfile's
# npm step), and nothing at run time calls npm, npx or corepack. dpkg's own
# path filter leaves their files out, so dpkg knows they are not installed.
cat > /etc/dpkg/dpkg.cfg.d/lma-no-npm <<'FILTER'
path-exclude=/usr/lib/node_modules/npm
path-exclude=/usr/lib/node_modules/npm/*
path-exclude=/usr/lib/node_modules/corepack
path-exclude=/usr/lib/node_modules/corepack/*
path-exclude=/usr/bin/npm
path-exclude=/usr/bin/npx
path-exclude=/usr/bin/corepack
path-exclude=/usr/share/man/man1/npm*
path-exclude=/usr/share/man/man1/npx*
FILTER
curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
apt-get install -y --no-install-recommends nodejs
for tool in npm npx corepack; do
    if command -v "$tool" > /dev/null; then echo "$tool is installed" >&2; exit 1; fi
done

if [ "$mode" = omit ]; then
    python3 "$here/deploy_time_debs.py" purge "$here/../deploy-time-debian-packages.json"
    install -m 0755 "$here/ffmpeg-at-deploy.sh" /usr/local/bin/ffmpeg
fi
# dpkg's own consistency checks: every installed package fully configured, and
# every dependency of every installed package installed.
test -z "$(dpkg --audit)" || { dpkg --audit >&2; exit 1; }
apt-get check
if [ "$mode" != pin ]; then
    rm -rf /var/lib/apt/lists/*
fi
