#!/bin/sh
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
#
# /usr/local/bin/ffmpeg in the EC2 and FARGATE image. The image is published
# without ffmpeg; the stack's ImageBootstrap unpacks Debian's ffmpeg packages, and
# the packages only they use, under /opt/lma-ffmpeg when the stack is deployed
# (lma-virtual-participant-stack/deploy-time-components.json). This runs that
# ffmpeg with its libraries, without putting them on any other program's path.
root=/opt/lma-ffmpeg
case "$(uname -m)" in
    x86_64) triplet=x86_64-linux-gnu ;;
    aarch64) triplet=aarch64-linux-gnu ;;
    *) triplet="$(uname -m)-linux-gnu" ;;
esac
if [ ! -x "$root/usr/bin/ffmpeg" ]; then
    echo "ffmpeg: $root/usr/bin/ffmpeg is not installed in this image. On the EC2 and FARGATE launch types the stack adds it when the stack is deployed; check the ImageBootstrap resource's log in the Virtual Participant stack, and update the stack to add it again." >&2
    exit 127
fi
LD_LIBRARY_PATH="$root/usr/lib/$triplet${LD_LIBRARY_PATH:+:$LD_LIBRARY_PATH}" exec "$root/usr/bin/ffmpeg" "$@"
