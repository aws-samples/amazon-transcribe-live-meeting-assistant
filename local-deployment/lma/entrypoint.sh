#!/bin/sh
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
#
# Runs the local deployment's server as LMA_LOCAL_UID:LMA_LOCAL_GID (the host
# user, so a mounted ~/.aws is readable; 1000:1000 by default), owning its state
# directory, and never as root.
set -eu
uid="${LMA_LOCAL_UID:-1000}"
gid="${LMA_LOCAL_GID:-1000}"
if [ "$(id -u)" = "0" ]; then
    case "$uid$gid" in
        *[!0-9]*) echo "LMA_LOCAL_UID and LMA_LOCAL_GID must be numbers" >&2; exit 1 ;;
    esac
    if [ "$uid" = "0" ]; then
        echo "refusing to run the local deployment's server as root (LMA_LOCAL_UID=0)" >&2
        exit 1
    fi
    chown -R "$uid:$gid" /data/state /data/public
    chmod 700 /data/state
    chmod 755 /data/public
    # Each backend container's key directory (a volume of its own), written by
    # the server and read by that container, whose user is not this one.
    for dir in /data/vp-api /data/transcriber-api; do
        mkdir -p "$dir"
        chown -R "$uid:$gid" "$dir"
        chmod 755 "$dir"
    done
    exec setpriv --reuid="$uid" --regid="$gid" --clear-groups "$@"
fi
exec "$@"
