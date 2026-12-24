# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A minimal Amazon Transcribe streaming client over its WebSocket API, for tests.

boto3 has no streaming Transcribe client, so this signs the WebSocket URL with
botocore's SigV4 query signer and frames audio in the AWS event-stream encoding
(https://docs.aws.amazon.com/transcribe/latest/dg/websocket.html). It returns the
text of the final results of one request. Used by test_addressee_vocabulary.py.
"""

from __future__ import annotations

import asyncio
import binascii
import json
import struct
from urllib.parse import urlencode

import boto3
from botocore.auth import SigV4QueryAuth
from botocore.awsrequest import AWSRequest
from botocore.eventstream import EventStreamBuffer

CHUNK = 3200  # 100 ms of 16 kHz PCM16


def _header(name: str, value: str) -> bytes:
    raw_name = name.encode()
    raw_value = value.encode()
    # Header value type 7 is a string.
    return struct.pack("B", len(raw_name)) + raw_name + b"\x07" + struct.pack(">H", len(raw_value)) + raw_value


def audio_event(chunk: bytes) -> bytes:
    """One AudioEvent message in the event-stream encoding."""
    headers = (
        _header(":content-type", "application/octet-stream")
        + _header(":event-type", "AudioEvent")
        + _header(":message-type", "event")
    )
    total = 16 + len(headers) + len(chunk)
    prelude = struct.pack(">II", total, len(headers))
    prelude_crc = struct.pack(">I", binascii.crc32(prelude) & 0xFFFFFFFF)
    message = prelude + prelude_crc + headers + chunk
    return message + struct.pack(">I", binascii.crc32(message) & 0xFFFFFFFF)


def signed_url(region: str, params: dict[str, str], session: boto3.Session | None = None) -> str:
    """A presigned wss URL for a StartStreamTranscription request with these parameters."""
    credentials = (session or boto3.Session()).get_credentials().get_frozen_credentials()
    suffix = "amazonaws.com.cn" if region.startswith("cn-") else "amazonaws.com"
    host = f"transcribestreaming.{region}.{suffix}:8443"
    query = urlencode({"media-encoding": "pcm", "sample-rate": "16000", **params})
    request = AWSRequest(method="GET", url=f"https://{host}/stream-transcription-websocket?{query}")
    SigV4QueryAuth(credentials, "transcribe", region, expires=300).add_auth(request)
    return request.url.replace("https://", "wss://", 1)


async def transcribe_pcm(url: str, pcm: bytes, realtime: bool = True) -> list[str]:
    """Streams ``pcm`` (16 kHz mono PCM16) and answers the final results' text, in order."""
    import websockets  # pylint: disable=import-outside-toplevel

    finals: list[str] = []
    async with websockets.connect(url, max_size=None) as socket:

        async def send() -> None:
            for offset in range(0, len(pcm), CHUNK):
                await socket.send(audio_event(pcm[offset : offset + CHUNK]))
                if realtime:
                    await asyncio.sleep(CHUNK / 32000)
            # A second of silence, then an empty event ends the stream.
            await socket.send(audio_event(b"\x00" * 32000))
            await socket.send(audio_event(b""))

        sender = asyncio.ensure_future(send())
        buffer = EventStreamBuffer()
        try:
            async for frame in socket:
                buffer.add_data(frame if isinstance(frame, bytes) else frame.encode())
                for message in buffer:
                    headers = message.headers
                    body = json.loads(message.payload or b"{}")
                    if headers.get(":message-type") == "exception":
                        raise RuntimeError(f"{headers.get(':exception-type')}: {body.get('Message')}")
                    for result in body.get("Transcript", {}).get("Results", []):
                        if not result.get("IsPartial") and result.get("Alternatives"):
                            finals.append(result["Alternatives"][0].get("Transcript", ""))
        except websockets.ConnectionClosedOK:
            pass
        finally:
            sender.cancel()
    return finals
