# syntax=docker/dockerfile:1
#
# The local deployment's speech engine (docs/local-deployment.md): LMA's own
# streaming ASR and diarization server (lma-asr-microvm-stack/source), run as a
# plain container for linux/amd64 and linux/arm64 instead of on Lambda
# MicroVMs. Build context: the repository root.
#
# The bundle (ASR_BUNDLE, an id in catalog.json) is downloaded and checked
# against its SHA-256 at build time, by the stack's own fetch_model.py, from the
# model.env the stack's AsrImageSource renderer writes for it.

FROM public.ecr.aws/docker/library/python:3.11-slim-bookworm

ARG ASR_BUNDLE=fastconformer-titanet-small

WORKDIR /app

COPY lma-asr-microvm-stack/source/catalog.json /build/catalog.json
COPY lma-asr-microvm-stack/lambda_functions/asr_image_source/ /build/asr_image_source/
COPY local-deployment/asr/render_model_env.py /build/render_model_env.py
RUN python3 /build/render_model_env.py "${ASR_BUNDLE}" /build/catalog.json /build/asr_image_source > /build/model.env

# The same packages and versions as the stack's image (lma-asr-microvm-stack/source/Dockerfile).
RUN SHERPA="$(sed -n 's/^SHERPA_ONNX_VERSION=//p' /build/model.env | tr -d '"' | head -n1)" \
    && ORT="$(sed -n 's/^ONNXRUNTIME_VERSION=//p' /build/model.env | tr -d '"' | head -n1)" \
    && test -n "${SHERPA}" -a -n "${ORT}" \
    && pip install --no-cache-dir \
        "sherpa-onnx==${SHERPA}" \
        "onnxruntime==${ORT}" \
        websockets==13.1 \
        pydantic==2.9.2 \
        numpy==1.26.4 \
    && pip install --no-cache-dir --no-deps py3langid==0.4.0

# Where a sherpa-onnx wheel does not bundle onnxruntime (aarch64), its native
# library loads an unversioned libonnxruntime.so that the onnxruntime wheel does
# not ship; the stack's image makes the same link.
RUN ORT_CAPI="$(python3 -c 'import onnxruntime, os; print(os.path.join(os.path.dirname(onnxruntime.__file__), "capi"))')" \
    && for lib in "${ORT_CAPI}"/libonnxruntime.so.*; do [ -e "$lib" ] && ln -sf "$lib" "${ORT_CAPI}/libonnxruntime.so"; done; \
    printf '%s\n' "${ORT_CAPI}" > /etc/ld.so.conf.d/onnxruntime.conf && ldconfig

COPY lma-asr-microvm-stack/source/scripts/fetch_model.py /build/fetch_model.py
RUN python3 /build/fetch_model.py --env-file /build/model.env --dest /opt/models \
    && cp /build/model.env /opt/models/model.env

COPY lma-asr-microvm-stack/source/asr_protocol/ ./asr_protocol/
COPY lma-asr-microvm-stack/source/asr_server/ ./asr_server/

ENV ASR_MODEL_DIR=/opt/models \
    ASR_HOST=0.0.0.0 \
    ASR_PORT=8080 \
    ASR_NUM_THREADS=4 \
    ASR_LOG_LEVEL=INFO \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1

# Fails the build if the model cannot load or the decode path errors.
RUN python3 -m asr_server.warmup --model /opt/models

RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin asr
USER asr

# The container listens on 8080 for the transcriber on the deployment's own
# network; the compose file publishes nothing for it.
EXPOSE 8080
HEALTHCHECK --interval=10s --timeout=3s --start-period=120s --retries=12 \
    CMD python3 -c "import socket; socket.create_connection(('127.0.0.1', 8080), 2).close()"
CMD ["python3", "-m", "asr_server.ws_server"]
