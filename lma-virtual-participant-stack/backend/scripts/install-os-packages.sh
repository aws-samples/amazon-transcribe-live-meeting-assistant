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
    xvfb x11vnc fluxbox novnc websockify xdotool \
    fonts-noto-color-emoji fonts-freefont-ttf fonts-unifont \
    fonts-ipafont-gothic fonts-wqy-zenhei \
    pulseaudio pulseaudio-utils alsa-utils sox \
    dbus-x11 ffmpeg net-tools procps wget curl ca-certificates git tar gzip

curl -fsSL https://deb.nodesource.com/setup_22.x | bash -
apt-get install -y --no-install-recommends nodejs

if [ "$mode" = omit ]; then
    python3 "$here/deploy_time_debs.py" purge "$here/../deploy-time-debian-packages.json"
    install -m 0755 "$here/ffmpeg-at-deploy.sh" /usr/local/bin/ffmpeg
fi
if [ "$mode" != pin ]; then
    rm -rf /var/lib/apt/lists/*
fi
