#!/bin/bash

echo "=== LMA Virtual Participant Startup ==="

# MicroVM dispatch.
#
# Under VPLaunchType=MICROVM the container must not run the VP app directly:
# the app needs per-meeting config, which does not exist yet at image-build
# time (it arrives later in the /run lifecycle hook). So hand off to the
# supervisor, which boots the pre-snapshot stack, serves the lifecycle hooks,
# and spawns the app once /run delivers the config.
#
# STACK_ONLY guards against recursion: the supervisor re-invokes THIS script
# with STACK_ONLY=true to bring the stack up, and that invocation must fall
# through to the boot sequence below rather than spawning another supervisor.
if [ "$VP_LAUNCH_TYPE" = "MICROVM" ] && [ "$STACK_ONLY" != "true" ]; then
    echo "=== MICROVM launch type: handing off to the lifecycle-hook supervisor ==="
    exec node /srv/dist/microvm-supervisor.js
fi

# Local deployment dispatch (docs/local-deployment.md#virtual-participant).
#
# Under VP_LAUNCH_TYPE=LOCAL the container waits for a launch job from the local
# server and runs one meeting: the launcher (src/local-launcher.ts) runs THIS
# script again with LOCAL_JOB=true and the meeting's environment, which falls
# through to the boot sequence below, then exits when the VP does.
if [ "$VP_LAUNCH_TYPE" = "LOCAL" ] && [ "$LOCAL_JOB" != "true" ]; then
    echo "=== LOCAL launch type: waiting for a launch job from the local server ==="
    exec node /srv/dist/local-launcher.js
fi

# Identify exactly which container image this task is running (build date +
# git commit), so logs make it obvious whether the expected code is deployed.
if [ -f /srv/build-info.json ]; then
    echo "=== VP build: $(cat /srv/build-info.json) ==="
else
    echo "=== VP build: (no build-info.json) ==="
fi

# Push BOOTING status before Node starts so the UI shows progress during cold-start.
# Conditional on the row not having reached a terminal status: a VP cancelled or
# ended while its task was still being placed has an outcome already, and this
# write would otherwise put it back to booting. Same guard the state machine and
# the task reaper use. A conditional-check failure is a normal outcome here, and
# is swallowed along with every other failure of this best-effort write.
push_booting_status() {
    if [ -z "$VIRTUAL_PARTICIPANT_ID" ] || [ -z "$VP_TABLE_NAME" ]; then
        return 0
    fi
    aws dynamodb update-item \
        --table-name "$VP_TABLE_NAME" \
        --key "{\"id\":{\"S\":\"$VIRTUAL_PARTICIPANT_ID\"}}" \
        --update-expression "SET #s = :s, updatedAt = :u" \
        --condition-expression "attribute_exists(id) AND NOT (#s IN (:failed, :completed, :ended, :cancelled))" \
        --expression-attribute-names '{"#s":"status"}' \
        --expression-attribute-values "{\":s\":{\"S\":\"BOOTING\"},\":u\":{\"S\":\"$(date -u +%Y-%m-%dT%H:%M:%S.000Z)\"},\":failed\":{\"S\":\"FAILED\"},\":completed\":{\"S\":\"COMPLETED\"},\":ended\":{\"S\":\"ENDED\"},\":cancelled\":{\"S\":\"CANCELLED\"}}" \
        --region "${AWS_REGION:-us-west-2}" \
        > /dev/null 2>&1 || true
}
push_booting_status &

echo "Starting D-Bus..."
dbus-daemon --system --fork 2>/dev/null || echo "D-Bus already running or not needed"

echo "Starting virtual display (Xvfb)..."
Xvfb :99 -screen 0 1920x1080x24 -ac +extension GLX +render -noreset > /dev/null 2>&1 &
export DISPLAY=:99

echo "Waiting for display to initialize..."
sleep 3

# Suppress fluxbox toolbar so Chromium fills the full Xvfb screen.
mkdir -p ~/.fluxbox
cat > ~/.fluxbox/init <<'FLUXINIT'
session.screen0.toolbar.visible:        false
session.screen0.slit.autoHide:          true
session.screen0.fullMaximization:       true
session.screen0.workspaces:             1
session.screen0.tabs.usePixmap:         false
session.screen0.iconbar.usePixmap:      false
session.screen0.toolbar.autoHide:       true
session.screen0.toolbar.maxOver:        true
session.screen0.workspaceNames:         one,
session.screen0.titlebar.left:
session.screen0.titlebar.right:         Close
FLUXINIT

echo "Starting window manager (Fluxbox)..."
fluxbox > /dev/null 2>&1 &

echo "Starting VNC server..."

# How 5900 is served depends on where this task is running.
#
# Deployed (ECS or MicroVM): -localhost confines the listener to the loopback
# interface, so the only route to the framebuffer is the websockify port that the
# ALB / MicroVM ingress targets.
#
# Deployed on ECS, additionally: x11vnc asks for a credential. It is generated
# fresh on each boot and published on this task's own VP record, from which the
# authenticated createVncEdgeToken resolver hands it to viewers already checked
# against that record -- so the credential belongs to exactly one task and one
# audience, and reaching the websockify port is not by itself enough to see the
# framebuffer.
#
# Under MICROVM this script runs as the pre-snapshot stack at image-build time,
# where no per-meeting identity exists yet and there is nowhere to publish a
# credential to. There the framebuffer stays loopback-only and the noVNC port is
# reached with a per-session, port-scoped MicroVM auth token (see
# MicrovmVncTokenFunction), minted per viewer rather than per task.
#
# Local development (local-test.sh sets LOCAL_TEST=true): 5900 stays open and
# credential-free so a desktop VNC client can attach to the published port, as
# docs/virtual-participant-local-dev.md describes. Nothing outside the developer's
# own machine can reach it.
VNC_BIND_ARGS=(-localhost)
VNC_AUTH_ARGS=(-nopw)
if [ "$LOCAL_TEST" = "true" ]; then
    VNC_BIND_ARGS=()
    echo "LOCAL_TEST: leaving port 5900 open for a desktop VNC client"
elif [ "$STACK_ONLY" != "true" ] && [ -n "$VIRTUAL_PARTICIPANT_ID" ] && [ -n "$VP_TABLE_NAME" ]; then
    # The classic RFB scheme truncates to 8 characters, so there is no point
    # generating more; this is a per-boot credential on an already-authorized
    # path, not a long-lived one.
    VNC_SECRET="$(LC_ALL=C tr -dc 'A-Za-z0-9' < /dev/urandom | head -c 8)"
    VNC_SECRET_FILE=/tmp/.x11vnc_auth
    if x11vnc -storepasswd "$VNC_SECRET" "$VNC_SECRET_FILE" > /dev/null 2>&1; then
        chmod 600 "$VNC_SECRET_FILE"
        VNC_AUTH_ARGS=(-rfbauth "$VNC_SECRET_FILE")
        # Publish before x11vnc starts serving, so a viewer never meets a server
        # asking for a credential the VP record does not carry yet.
        aws dynamodb update-item \
            --table-name "$VP_TABLE_NAME" \
            --key "{\"id\":{\"S\":\"$VIRTUAL_PARTICIPANT_ID\"}}" \
            --update-expression "SET vncPassword = :p" \
            --expression-attribute-values "{\":p\":{\"S\":\"$VNC_SECRET\"}}" \
            --region "${AWS_REGION:-us-west-2}" \
            > /dev/null 2>&1 \
            && echo "✓ VNC credential generated and published for this task" \
            || echo "⚠️  Could not publish the VNC credential; the live view will not connect" >&2
    else
        echo "⚠️  x11vnc -storepasswd failed; starting without a VNC credential" >&2
    fi
    unset VNC_SECRET
fi

# Start x11vnc on standard VNC port 5900
x11vnc \
    -display :99 \
    -forever \
    -shared \
    -rfbport 5900 \
    "${VNC_BIND_ARGS[@]}" \
    "${VNC_AUTH_ARGS[@]}" \
    -xkb \
    -cursor arrow \
    -speeds lan \
    -wait 10 \
    -defer 10 \
    -noxdamage \
    > /tmp/x11vnc.log 2>&1 &

VNC_PID=$!
echo "VNC server started with PID: $VNC_PID on port 5900"

# Wait for VNC server to be ready
echo "Waiting for VNC server to be ready..."
sleep 2

# Check if VNC is listening on port 5900
MAX_ATTEMPTS=10
ATTEMPT=0
VNC_READY=false

while [ $ATTEMPT -lt $MAX_ATTEMPTS ]; do
    if netstat -tuln | grep -q ":5900"; then
        echo "✓ VNC server is ready on port 5900"
        VNC_READY=true
        break
    fi
    echo "Waiting for VNC server... (attempt $((ATTEMPT + 1))/$MAX_ATTEMPTS)"
    sleep 1
    ATTEMPT=$((ATTEMPT + 1))
done

if [ "$VNC_READY" = false ]; then
    echo "ERROR: VNC server failed to start within timeout"
    echo "=== VNC Server Log ==="
    cat /tmp/x11vnc.log 2>/dev/null || echo "No log file found"
    echo "=== Process List ==="
    ps aux | grep -E "(x11vnc|websockify|Xvfb)" || echo "No VNC processes found"
    exit 1
fi

echo "Starting WebSocket proxy (websockify)..."
# The local deployment serves no live view, so its noVNC port stays on the
# container's loopback interface; everywhere else the ALB or MicroVM ingress
# reaches it on the task's own address.
WEBSOCKIFY_BIND=0.0.0.0
if [ "$VP_LAUNCH_TYPE" = "LOCAL" ]; then
    WEBSOCKIFY_BIND=127.0.0.1
fi
# Where nothing in front of the load balancer checks the viewer's token (AWS
# GovCloud (US): no CloudFront and Lambda@Edge), websockify checks it itself,
# with the token plugin in vnc/lma_vnc_token.py and the deployment's signing
# secret, written to a file only this user can read. A secret that cannot be
# fetched leaves the file empty, and every viewer is refused.
WEBSOCKIFY_ENV=()
WEBSOCKIFY_TOKEN_ARGS=()
WEBSOCKIFY_TARGET=(localhost:5900)
if [ -n "$VNC_TOKEN_SIGNING_SECRET_ARN" ] && [ "$LOCAL_TEST" != "true" ]; then
    VNC_TOKEN_SECRET_FILE=/tmp/.vnc_token_secret
    # The AWS SDK for JavaScript reads it (the image has no AWS CLI); the file is
    # written mode 0600, and empty when the secret cannot be read.
    ( umask 077 && node /srv/dist/read-secret.js "$VNC_TOKEN_SIGNING_SECRET_ARN" "$VNC_TOKEN_SECRET_FILE" ) \
        && echo "✓ Live view token check enabled in this task" \
        || { : > "$VNC_TOKEN_SECRET_FILE"; echo "⚠️  Could not read the live view token signing secret; the live view will refuse every viewer" >&2; }
    WEBSOCKIFY_ENV=(PYTHONPATH="/srv/vnc${PYTHONPATH:+:$PYTHONPATH}")
    # The plugin chooses the target (the local VNC server) for an admitted viewer.
    WEBSOCKIFY_TOKEN_ARGS=(--token-plugin lma_vnc_token.SignedViewerToken --token-source "$VNC_TOKEN_SECRET_FILE")
    WEBSOCKIFY_TARGET=()
fi
env "${WEBSOCKIFY_ENV[@]}" websockify \
    --web /usr/share/novnc \
    "${WEBSOCKIFY_TOKEN_ARGS[@]}" \
    "$WEBSOCKIFY_BIND:5901" \
    "${WEBSOCKIFY_TARGET[@]}" \
    > /tmp/websockify.log 2>&1 &

WEBSOCKIFY_PID=$!
echo "Websockify started with PID: $WEBSOCKIFY_PID"

# Wait for websockify to be ready
echo "Waiting for websockify to be ready..."
sleep 2

# Check if websockify is listening on port 5901
ATTEMPT=0
WEBSOCKIFY_READY=false

while [ $ATTEMPT -lt $MAX_ATTEMPTS ]; do
    if netstat -tuln | grep -q ":5901"; then
        echo "✓ WebSocket proxy is ready on port 5901"
        WEBSOCKIFY_READY=true
        break
    fi
    echo "Waiting for websockify... (attempt $((ATTEMPT + 1))/$MAX_ATTEMPTS)"
    sleep 1
    ATTEMPT=$((ATTEMPT + 1))
done

if [ "$WEBSOCKIFY_READY" = false ]; then
    echo "ERROR: Websockify failed to start within timeout"
    echo "=== Websockify Log ==="
    cat /tmp/websockify.log 2>/dev/null || echo "No log file found"
    echo "=== Process List ==="
    ps aux | grep -E "(websockify)" || echo "No websockify processes found"
    exit 1
fi

# Signal to Node.js app that VNC is ready
touch /tmp/vnc_ready
echo "✓ VNC ready signal created"

# Named pipe no longer needed - Chromium uses real PulseAudio device
echo "✓ Skipping named pipe creation (using real PulseAudio device)"

echo "Starting PulseAudio..."
pulseaudio --start --daemon --exit-idle-time=-1 --log-target=syslog

echo "Waiting for PulseAudio to be ready..."
sleep 2

echo "Creating PulseAudio audio routing for meeting and agent..."

# EVERY load-module below must be idempotent.
#
# Under MICROVM this script is run by bootStack() from the /ready hook, and
# Lambda RETRIES /ready whenever it returns 503 (observed ~3 retries on a cold
# ARM boot, and bootStack reports failure if the VNC ports take longer than its
# timeout). Each retry re-ran this section, and pactl silently renames a
# colliding sink rather than failing -- so a live MicroVM was observed with the
# entire graph duplicated:
#
#   sinks:   meeting_audio agent_output combined_audio
#            meeting_audio.2 agent_output.2 combined_audio.2
#   sources: ... agent_mic agent_mic.2
#
# The dangerous one is not the spare sinks, which nothing writes to. It is the
# module-loopback below: a second copy mixes the agent's voice into
# combined_audio TWICE at two independent latencies, which is precisely the
# double-writer this file warns about for meeting audio (#542) -- every agent
# utterance reaching Transcribe twice. And because /ready runs at IMAGE BUILD
# time, the duplicate graph is captured in the snapshot and every launch inherits
# it.
pa_sink_exists() { pactl list short sinks | cut -f2 | grep -qx "$1"; }
pa_source_exists() { pactl list short sources | cut -f2 | grep -qx "$1"; }
pa_loopback_exists() {
    pactl list short modules | grep -q "module-loopback.*source=$1.*sink=$2"
}

# Create a null sink for meeting audio (Chromium output)
# rate/channels are pinned on every sink: a null sink otherwise adopts the
# daemon default (48 kHz stereo), and each 16 kHz mono stream would then be
# resampled on the way in AND on the way out (GitHub #538).
if pa_sink_exists meeting_audio; then
    echo "meeting_audio sink already exists — not creating a duplicate"
else
    MEETING_SINK=$(pactl load-module module-null-sink sink_name=meeting_audio rate=16000 channels=1 format=s16le sink_properties=device.description="Meeting_Audio")
    echo "Created meeting_audio sink (module $MEETING_SINK)"
fi

# Create a null sink for agent audio output (Nova/ElevenLabs)
if pa_sink_exists agent_output; then
    echo "agent_output sink already exists — not creating a duplicate"
else
    AGENT_SINK=$(pactl load-module module-null-sink sink_name=agent_output rate=16000 channels=1 format=s16le sink_properties=device.description="Agent_Audio_Output")
    echo "Created agent_output sink (module $AGENT_SINK)"
fi

# Create a combined sink that mixes meeting + agent audio for transcription
if pa_sink_exists combined_audio; then
    echo "combined_audio sink already exists — not creating a duplicate"
else
    COMBINED_SINK=$(pactl load-module module-null-sink sink_name=combined_audio rate=16000 channels=1 format=s16le sink_properties=device.description="Combined_Audio_For_Transcription")
    echo "Created combined_audio sink (module $COMBINED_SINK)"
fi

# 80ms latency: 1ms caused underruns on smaller instances, and 20ms still
# underran on a 2-vCPU MicroVM once Chromium, the avatar rescale, video recording
# and Transcribe were all competing (GitHub #543). These loopbacks feed
# transcription and the recording, so extra buffering costs nothing perceptible.
#
# This loopback is the SOLE route for meeting audio into combined_audio. The app
# used to ALSO pipe it in from scribe.ts, which delivered every utterance to
# Transcribe twice at two different latencies -- Transcribe then transcribed both
# ("Jack and Jill, Jack and Jill went up ...", GitHub #542). Do not re-add a
# second writer here or in the app.
# NOTE: meeting_audio is NOT loopback-routed to combined_audio. A module-loopback
# into a null sink does not keep that sink out of PulseAudio's idle/suspend
# state, so this route went digitally silent -- a live Zoom session recorded 50s
# of combined_audio with peak amplitude 0 while meeting_audio itself had audio
# (GitHub #569). The app instead holds an ACTIVE pacat playback stream on
# combined_audio (scribe.ts), which both delivers the audio and keeps the sink
# running. Exactly ONE writer -- adding this loopback back would duplicate every
# utterance to Transcribe (#542).

# Route agent_output.monitor to combined_audio sink
if pa_loopback_exists agent_output.monitor combined_audio; then
    echo "agent_output→combined_audio loopback already exists — not adding a second writer"
else
    pactl load-module module-loopback source=agent_output.monitor sink=combined_audio latency_msec=80
    echo "Routed agent audio to combined sink"
fi

# Create a virtual microphone source from agent_output for Chromium
if pa_source_exists agent_mic; then
    echo "agent_mic source already exists — not creating a duplicate"
else
    pactl load-module module-remap-source source_name=agent_mic master=agent_output.monitor source_properties=device.description="Agent_Virtual_Microphone"
    echo "Created agent_mic source for Chromium"
fi

# Set meeting_audio as the default sink (Chromium will output here)
pactl set-default-sink meeting_audio
echo "Set meeting_audio as default sink"

# ...and agent_mic as the default SOURCE. This was previously unset, which left
# the choice of capture device entirely to PulseAudio: a live Teams call was
# observed capturing with deviceId "default" rather than an explicit device, so
# whatever PulseAudio happened to rank first became the meeting's microphone.
# Every other reader in the app names its device explicitly (the ffmpegs, the
# pacat streams, the speaking detector), so nothing depends on the previous
# default and making this deterministic can only remove a variable.
pactl set-default-source agent_mic
echo "Set agent_mic as default source"

echo "✓ Audio routing configured"

echo "PulseAudio Devices:"
echo "--- Sinks ---"
pactl list short sinks

# Assert the sinks really are 16 kHz mono. `pactl list short sinks` prints the
# sample spec, so a regression here (e.g. a sink created without rate=) shows up
# as a loud warning instead of only as degraded voice-assistant audio quality
# that takes a live meeting to notice (GitHub #538).
if pactl list short sinks | grep -qE 's16le[[:space:]]+1ch[[:space:]]+16000Hz'; then
    echo "✓ Audio sinks are 16 kHz mono — no resampling in the Nova/Transcribe path"
else
    echo "⚠️  WARNING: audio sinks are NOT 16 kHz mono. Nova audio will be resampled" >&2
    echo "    (warbly voice assistant). Expected 's16le 1ch 16000Hz'; got:" >&2
    pactl list short sinks >&2
fi
echo "--- Sources ---"
pactl list short sources

echo ""
echo "🎤 Audio Routing Configuration:"
echo "   Chromium audio output → meeting_audio sink"
echo "   Nova audio output → agent_output sink"
echo "   Combined (meeting + agent) → combined_audio sink → Transcribe"
echo "   Meeting only → meeting_audio.monitor → Nova (no feedback!)"
echo "   Agent mic → agent_output.monitor → Chromium microphone"
echo ""
echo "✓ Barge-in enabled: Nova hears meeting audio only, not her own voice"

# MicroVM mode: everything above this line is the "pre-snapshot stack" (Xvfb,
# fluxbox, x11vnc, websockify, PulseAudio routing) and is exactly what we want
# captured in the Firecracker snapshot. The VP application itself must NOT start
# here, because per-meeting config does not exist yet — it arrives later in the
# /run lifecycle hook, and the supervisor spawns the app at that point.
#
# Reusing this script (rather than reimplementing the boot in TypeScript) keeps
# ECS and MicroVM on one code path, so audio-routing changes can't silently
# drift between them.
if [ "$STACK_ONLY" = "true" ]; then
    echo "=== STACK_ONLY: pre-snapshot stack is up; not starting the VP app ==="
    exit 0
fi

echo "=== Starting Virtual Participant Application ==="

# Check if running in dev mode
if [ "$DEV_MODE" = "true" ]; then
    echo "🔧 DEV MODE: Running with nodemon for auto-reload on file changes"
    echo "   Watching: src/**/*.ts"
    echo "   To manually rebuild: docker exec -it lma-vp-local-test npm run build"
    npm run dev:watch
else
    # Under ECS this script is PID 1, and the kernel does not deliver a signal
    # to PID 1 that it has no handler for. Run as a plain foreground child,
    # the app never saw ECS's stop SIGTERM, so it could not leave the meeting
    # or run its shutdown before the SIGKILL that follows. So run it in the
    # background and pass SIGTERM/SIGINT on. `wait` returns as soon as a
    # trapped signal arrives, so keep waiting until the app has exited.
    node dist/index.js &
    APP_PID=$!
    trap 'kill -TERM "$APP_PID" 2>/dev/null' TERM
    trap 'kill -INT "$APP_PID" 2>/dev/null' INT
    wait "$APP_PID"
    APP_STATUS=$?
    while kill -0 "$APP_PID" 2>/dev/null; do
        wait "$APP_PID"
        APP_STATUS=$?
    done
    # A wait cut short by a trapped signal returns 128+n. If the app exited
    # just then, bash still holds its status, and one more wait reads it
    # (127 means it was already read).
    if [ "$APP_STATUS" -gt 128 ]; then
        wait "$APP_PID" 2>/dev/null
        LAST_STATUS=$?
        [ "$LAST_STATUS" -ne 127 ] && APP_STATUS=$LAST_STATUS
    fi
    exit "$APP_STATUS"
fi
