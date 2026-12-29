# syntax=docker/dockerfile:1
#
# The local deployment's server (docs/local-deployment.md): the web UI, the
# local sign-in, the LMA API and realtime WebSocket, and the stack's functions,
# run by scripts/local/local_deployment.py. Build context: the repository root.
# linux/amd64 and linux/arm64.

# The web UI is static files, the same for every architecture: built on the
# build machine's own platform, so a multi-platform release does not emulate it.
FROM --platform=$BUILDPLATFORM public.ecr.aws/docker/library/node:22-bookworm-slim AS ui
WORKDIR /ui
COPY lma-ai-stack/source/ui/package.json lma-ai-stack/source/ui/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY lma-ai-stack/source/ui/ ./
RUN npm run build

FROM public.ecr.aws/docker/library/python:3.12-slim-bookworm

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1

COPY local-deployment/lma/requirements.txt /tmp/requirements.txt
RUN pip install --no-cache-dir -r /tmp/requirements.txt && rm /tmp/requirements.txt

RUN useradd --uid 1000 --create-home --home-dir /home/lma --shell /usr/sbin/nologin lma \
    && mkdir -p /data/state /data/public /data/vp-api /data/transcriber-api \
    && chown lma:lma /data/state /data/public /data/vp-api /data/transcriber-api \
    && chmod 700 /data/state && chmod 755 /data/public /data/vp-api /data/transcriber-api

WORKDIR /opt/lma
# The code a deployed stack runs, and the templates its tables and functions are read from.
COPY VERSION ./
COPY scripts/local/ scripts/local/
COPY lma-ai-stack/source/lambda_functions/ lma-ai-stack/source/lambda_functions/
COPY lma-ai-stack/source/lambda_layers/ lma-ai-stack/source/lambda_layers/
COPY lma-ai-stack/deployment/ lma-ai-stack/deployment/
COPY lma-cognito-stack/deployment/lma-cognito-stack.yaml lma-cognito-stack/deployment/
COPY lma-chat-button-config-stack/deployment/chat-button-config.yaml lma-chat-button-config-stack/deployment/
COPY lma-llm-template-setup-stack/deployment/llm-template-setup.yaml lma-llm-template-setup-stack/deployment/
COPY lma-nova-sonic-config-stack/deployment/nova-sonic-config.yaml lma-nova-sonic-config-stack/deployment/
COPY lma-meetingassist-setup-stack/template.yaml lma-meetingassist-setup-stack/
COPY lma-meetingassist-setup-stack/src/ lma-meetingassist-setup-stack/src/
COPY --from=ui /ui/build/ /opt/lma/ui/
# The recording ./lma-local smoke streams, so a release bundle (which holds no
# repository) can run it too.
COPY utilities/load-simulator/lma_load/fixtures/stereo-demo-call.wav /opt/lma/fixtures/stereo-demo-call.wav
COPY local-deployment/lma/entrypoint.sh /usr/local/bin/lma-local-entrypoint

ENV LMA_LOCAL_STATE=/data/state \
    LMA_LOCAL_PUBLIC_DIR=/data/public \
    LMA_LOCAL_UI_DIR=/opt/lma/ui \
    LMA_LOCAL_CONTAINER=1 \
    HOME=/home/lma

# 8787: the browser's port (published on the host's 127.0.0.1 only).
# 8788: the backend containers' endpoint: Kinesis, their API functions, the
#       Virtual Participant's launch jobs (never published).
EXPOSE 8787 8788
HEALTHCHECK --interval=5s --timeout=3s --start-period=60s --retries=24 \
    CMD python3 -c "import urllib.request as u; u.urlopen(u.Request('http://127.0.0.1:8787/local/health', headers={'Host': '127.0.0.1:8787'}), timeout=2)"
ENTRYPOINT ["/usr/local/bin/lma-local-entrypoint"]
CMD ["python3", "/opt/lma/scripts/local/local_deployment.py", "serve"]
