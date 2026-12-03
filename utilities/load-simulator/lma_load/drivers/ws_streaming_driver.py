# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
"""WebSocket streaming driver.

Reproduces exactly what the LMA browser client does when a user clicks
"Start Streaming": opens a WSS connection to LMA's transcriber endpoint with
the user's Cognito JWT, sends a ``START`` JSON frame, streams binary audio
frames in real-time pacing, then sends ``END``.

This is the **high-fidelity** concurrent-meetings driver: every meeting
spawns a real Amazon Transcribe *streaming* session on the server side, so
this is the only driver that will genuinely surface the Transcribe
concurrent-streaming quota ceiling.

The audio source is a stereo WAV fixture (shipped; operator-overridable).
It is decoded once on startup, then each concurrent meeting re-streams the
same PCM chunks at real-time pacing, looping if ``duration_s`` exceeds the
clip length.

Run cost scales with meetings × duration (stereo) at current streaming list
prices — ``quota_probe`` prints an estimate before the run starts.

Reference:

* TypeScript reference client: ``utilities/websocket-client/src/index.ts``
* LMA browser-side implementation: ``lma-ai-stack/source/ui/src/components/embed/EmbedStreamAudio.jsx``
"""

from __future__ import annotations

import asyncio
import json
import logging
import random
import re
import time
import urllib.parse
import wave
from dataclasses import dataclass
from datetime import datetime, timezone
from importlib import resources
from pathlib import Path
from typing import Any


from lma_load.auth.cognito import SyntheticUserPool
from lma_load.run_context import RunContext
from lma_load.stack_info import LMAStackInfo

logger = logging.getLogger(__name__)

# Pacing constants that mirror the browser client.
CHUNK_SIZE_MS = 200   # frames every 200 ms (matches ui client)
DEFAULT_SAMPLE_RATE = 16000
BYTES_PER_SAMPLE = 2


# ---------------------------------------------------------------------------
# WAV fixture loader
# ---------------------------------------------------------------------------
@dataclass
class _LoadedWav:
    sample_rate: int
    channels: int
    frames: bytes           # interleaved PCM16 bytes
    chunk_bytes: int        # frames-per-chunk × channels × 2


def _load_wav(path: Path) -> _LoadedWav:
    with wave.open(str(path), "rb") as wf:
        sr = wf.getframerate()
        ch = wf.getnchannels()
        sw = wf.getsampwidth()
        if sw != BYTES_PER_SAMPLE:
            raise ValueError(
                f"{path}: sample-width {sw} not supported; please supply a 16-bit WAV"
            )
        data = wf.readframes(wf.getnframes())
    frames_per_chunk = int(sr * CHUNK_SIZE_MS / 1000)
    chunk_bytes = frames_per_chunk * ch * sw
    logger.info(
        "Loaded WAV %s: %d Hz, %d channels, %d bytes, chunk=%d bytes",
        path, sr, ch, len(data), chunk_bytes,
    )
    return _LoadedWav(sample_rate=sr, channels=ch, frames=data, chunk_bytes=chunk_bytes)


# Default fixture preference order:
#   1. ``stereo-demo-call.wav``  — real two-speaker call recording (ch_0 = caller,
#      ch_1 = agent). Produces meaningful transcripts when LMA enables Transcribe
#      ``ChannelIdentification`` on the stereo stream.
#   2. ``stereo-16k-30s.wav``    — synthetic 220 Hz / 330 Hz tone bursts. Useful
#      only as a connectivity / quota-ceiling smoke test; will *not* produce a
#      meaningful transcript or summary because there's no speech in the audio.
_DEFAULT_FIXTURE_CANDIDATES = (
    "stereo-demo-call.wav",
    "stereo-16k-30s.wav",
)


def _resolve_wav(override: str | None) -> _LoadedWav:
    """Prefer the operator's ``--wav``; otherwise fall back to the shipped fixture.

    Tries ``stereo-demo-call.wav`` first (real two-speaker speech, transcribes
    cleanly when the WSS stack enables ``ChannelIdentification``), then the
    legacy synthetic tone fixture, then errors if neither is available.
    """
    if override:
        return _load_wav(Path(override).expanduser().resolve())
    last_err: Exception | None = None
    for fixture in _DEFAULT_FIXTURE_CANDIDATES:
        try:
            with resources.as_file(
                resources.files("lma_load").joinpath("fixtures", fixture)
            ) as path:
                if not path.exists():
                    continue
                return _load_wav(path)
        except (FileNotFoundError, ModuleNotFoundError) as err:
            last_err = err
            continue
    raise RuntimeError(
        "No --wav provided and no shipped fixture could be loaded "
        f"(tried: {', '.join(_DEFAULT_FIXTURE_CANDIDATES)}). Pass --wav <path> "
        f"to a stereo 16-bit PCM WAV file. Underlying error: {last_err}"
    )



async def _send_paced(
    ws, frames: bytes, chunk_size: int, duration_s: float, play_once: bool, progress: dict
) -> None:
    period = CHUNK_SIZE_MS / 1000.0
    start = time.monotonic()
    deadline = None if play_once else start + duration_s
    n = 0
    while True:
        for offset in range(0, len(frames), chunk_size):
            if deadline is not None and time.monotonic() >= deadline:
                return
            chunk = frames[offset : offset + chunk_size]
            await ws.send(chunk)
            progress["sent"] += len(chunk)
            n += 1
            delay = start + n * period - time.monotonic()
            if delay > 0:
                await asyncio.sleep(delay)
        if play_once or not frames:
            return


# ---------------------------------------------------------------------------
# How the tokens reach the transcriber
# ---------------------------------------------------------------------------
TOKEN_PROTOCOL = "lma-transcriber"
"""The subprotocol a transcriber that reads tokens from subprotocols answers with."""

# A subprotocol value must be an HTTP token. Cognito's tokens are base64url
# segments joined by dots, which are.
_PROTOCOL_SAFE = re.compile(r"[A-Za-z0-9._~-]+")


def token_subprotocols(jwt_access: str, jwt_id: str | None) -> list[str] | None:
    """The tokens as WebSocket subprotocols (docs/websocket-streaming-api.md, section 4).

    None when there is no access token or a token is not a valid subprotocol
    value; the query string carries it instead.
    """
    if not jwt_access or any(t and not _PROTOCOL_SAFE.fullmatch(t) for t in (jwt_access, jwt_id)):
        return None
    protocols = [TOKEN_PROTOCOL, f"{TOKEN_PROTOCOL}.access-token.{jwt_access}"]
    if jwt_id:
        protocols.append(f"{TOKEN_PROTOCOL}.id-token.{jwt_id}")
    return protocols


def query_url(ws_url: str, jwt_access: str, jwt_id: str | None) -> str:
    """The upgrade URL with the tokens in the query string, which every transcriber reads."""
    qs = urllib.parse.urlencode(
        {
            "authorization": f"Bearer {jwt_access}",
            "id_token": jwt_id or "",
            "refresh_token": "",
        }
    )
    sep = "&" if "?" in ws_url else "?"
    return f"{ws_url}{sep}{qs}"


def connection_attempts(
    ws_url: str, jwt_access: str, jwt_id: str | None
) -> list[tuple[str, list[str] | None]]:
    """The ``(url, subprotocols)`` to connect with, in order: the tokens as
    subprotocols on a URL that carries none, then the query string, for a
    transcriber that does not read subprotocols."""
    query = (query_url(ws_url, jwt_access, jwt_id), None)
    protocols = token_subprotocols(jwt_access, jwt_id)
    return [(ws_url, protocols), query] if protocols else [query]


def upgrade_refused_401(error: BaseException) -> bool:
    """Whether a connect error is the upgrade answered 401, as by a transcriber
    that does not read subprotocols (``websockets.exceptions.InvalidStatus``)."""
    return getattr(getattr(error, "response", None), "status_code", None) == 401


def redact_tokens(text: str, *tokens: str | None) -> str:
    """``text`` with each token, raw or URL-encoded, replaced by ``[REDACTED]``."""
    for token in tokens:
        if token:
            for form in {token, urllib.parse.quote(token, safe=""), urllib.parse.quote_plus(token)}:
                text = text.replace(form, "[REDACTED]")
    return text


async def open_transcriber(connect, ws_url: str, jwt_access: str, jwt_id: str | None, **kwargs: Any):
    """``await connect(url, subprotocols=..., **kwargs)`` for each of
    ``connection_attempts`` until one opens. The next attempt is made only when
    one is refused with 401; any other error is raised."""
    attempts = connection_attempts(ws_url, jwt_access, jwt_id)
    for index, (url, protocols) in enumerate(attempts):
        try:
            return await connect(url, subprotocols=protocols, **kwargs)
        except Exception as err:  # noqa: BLE001
            if index + 1 < len(attempts) and upgrade_refused_401(err):
                continue
            raise
    raise AssertionError("unreachable: connection_attempts is never empty")


# ---------------------------------------------------------------------------
# One-meeting coroutine
# ---------------------------------------------------------------------------
async def _stream_one(
    idx: int,
    ws_url: str,
    wav: _LoadedWav,
    jwt_access: str,
    jwt_id: str,
    duration_s: float,
    call_prefix: str,
    agent_label: str,
    *,
    call_id: str | None = None,
    extra_metadata: dict[str, Any] | None = None,
    play_once: bool = False,
) -> dict[str, Any]:
    """Open a WSS connection, stream audio for ``duration_s``, then END."""
    import websockets  # optional-dep; imported lazily

    # Guard against an older ``websockets`` (<12) satisfying the install — the
    # ``additional_headers=`` kwarg used below is only honoured on >=12, and
    # older releases silently forward it into ``asyncio.create_connection``
    # which then raises a cryptic TypeError about an unexpected keyword.
    _ws_ver = tuple(int(p) for p in websockets.__version__.split(".")[:2] if p.isdigit())
    if _ws_ver and _ws_ver < (12, 0):
        raise RuntimeError(
            f"websockets=={websockets.__version__} is too old for the LMA WS driver "
            "(need >=12.0 for additional_headers=). Upgrade with:\n"
            "    pip install -U 'websockets>=12.0'\n"
            "Tip: make sure you're upgrading the same Python env that ships the "
            "'lma' entry point (check `which lma` and its shebang)."
        )


    call_id = call_id or (
        f"{call_prefix}-{idx:05d} - {datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')}"
    )
    metadata = {
        "callId": call_id,
        "remoteSpeakerName": "LoadSim-Participant",
        "localSpeakerName": agent_label,
        "samplingRate": wav.sample_rate,
        "callEvent": "START",
        **(extra_metadata or {}),
    }
    # The transcriber reads the tokens from the query string, headers or
    # WebSocket subprotocols (docs/websocket-streaming-api.md, section 4). The
    # WSS endpoint is fronted by CloudFront, which does not forward these
    # headers, so the tokens are offered as subprotocols, as the web UI does,
    # with the query string as the fallback for a transcriber that does not
    # read subprotocols (see open_transcriber).
    # Also send the tokens as headers — harmless (CloudFront strips them)
    # and useful for non-CloudFront-fronted deployments.
    headers = {
        "authorization": f"Bearer {jwt_access}",
        "id_token": jwt_id or "",
        "refresh_token": "",
    }
    t0 = time.monotonic()
    progress = {"sent": 0}

    try:
        ws = await open_transcriber(
            websockets.connect,
            ws_url,
            jwt_access,
            jwt_id,
            additional_headers=headers,   # websockets >= 12
            max_size=None,
            ping_interval=30,
            ping_timeout=30,
            close_timeout=5,
        )
        async with ws:

            # 1) START
            await ws.send(json.dumps(metadata))
            t_first_send = time.monotonic()
            # 2) real-time audio
            chunk_size = wav.chunk_bytes
            if chunk_size <= 0:
                chunk_size = wav.sample_rate * BYTES_PER_SAMPLE * wav.channels // 5
            await _send_paced(ws, wav.frames, chunk_size, duration_s, play_once, progress)
            # 3) END
            await ws.send(json.dumps({**metadata, "callEvent": "END"}))
    except Exception as err:  # noqa: BLE001
        return {
            "callId": call_id,
            "status": "error",
            # A connect error can quote the URL, which may carry the tokens.
            "error": redact_tokens(str(err), jwt_access, jwt_id),
            "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
            "bytes_sent": progress["sent"],
        }

    return {
        "callId": call_id,
        "status": "ok",
        "elapsed_ms": round((time.monotonic() - t0) * 1000, 1),
        "first_send_latency_ms": round((t_first_send - t0) * 1000, 1),
        "bytes_sent": progress["sent"],
    }


# ---------------------------------------------------------------------------
# Driver entry point (called by scenarios.concurrent)
# ---------------------------------------------------------------------------
async def drive_websocket(ctx: RunContext, stack: LMAStackInfo, params) -> list[dict]:
    """Public driver entry — called with (ctx, stack, ConcurrentParams)."""
    if not params.email_prefix or not params.email_domain:
        raise RuntimeError(
            "--email-prefix and --email-domain are required for the websocket driver "
            "(synthetic Cognito users are minted so each meeting has a real JWT)."
        )

    # 1) Mint synthetic users — one per worker if user_pool_size == 0.
    user_count = max(1, params.user_pool_size or min(params.concurrency, params.meetings))
    pool = SyntheticUserPool(
        user_pool_id=stack.user_pool_id,
        user_pool_client_id=stack.user_pool_client_id,
        region=ctx.region,
        run_id=ctx.run_id,
        profile=ctx.profile,
    )
    pool.provision(
        count=user_count,
        email_prefix=params.email_prefix,
        email_domain=params.email_domain,
    )
    pool.authenticate_all()
    users_with_tokens = [u for u in pool.users if u.access_token]
    if not users_with_tokens:
        raise RuntimeError(
            "No synthetic users could be authenticated. Check Cognito USER_PASSWORD_AUTH "
            "is enabled on the app client."
        )
    logger.info("Authenticated %d synthetic users for the WS driver", len(users_with_tokens))

    wav = _resolve_wav(params.wav_path)
    semaphore = asyncio.Semaphore(params.concurrency)
    rng = random.Random(ctx.run_id)

    async def _bounded(idx: int) -> dict:
        # Ramp-in + jitter
        await asyncio.sleep(
            (idx / max(params.meetings, 1)) * params.ramp_s
            + rng.random() * params.jitter_s
        )
        async with semaphore:
            user = users_with_tokens[(idx - 1) % len(users_with_tokens)]
            return await _stream_one(
                idx=idx,
                ws_url=stack.ws_endpoint,
                wav=wav,
                jwt_access=user.access_token,
                jwt_id=user.id_token,
                duration_s=params.duration_s,
                call_prefix=f"loadtest-{ctx.run_id}-ws",
                agent_label=user.email,
            )

    tasks = [asyncio.create_task(_bounded(i)) for i in range(1, params.meetings + 1)]
    out: list[dict] = []
    for t in asyncio.as_completed(tasks):
        try:
            out.append(await t)
        except Exception as err:  # noqa: BLE001
            logger.exception("ws driver meeting failed: %s", err)
            out.append({"status": "error", "error": str(err)})
    return out
