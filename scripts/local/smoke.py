# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""A round trip through a running local API server.

``round_trip(port, token)`` does what a backend and a browser do at the start
of a meeting:

1. ``createCall`` on the IAM route, signed with this process's AWS
   credentials (the emulator's), as the call event processor does;
2. ``getCall`` on the token route, as the meeting page does;
3. opens the realtime WebSocket with the token, subscribes to
   ``onUpdateCall`` for the meeting and waits for the ``ack``;
4. ``updateCallStatus`` on the IAM route, and waits for the ``data`` frame
   carrying the new status on the socket.

It also checks three refusals: the token route without a token (401), the IAM
route unsigned (403) and the WebSocket without a token (401).

    python3 scripts/local/smoke.py --port 8787 --token "$(python3 scripts/local/api_server.py token --username smoke@example.com --role Admin)"
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
import uuid
from typing import Any


def _signed(url: str, body: bytes, region: str) -> dict:
    import boto3  # noqa: PLC0415
    from botocore.auth import SigV4Auth  # noqa: PLC0415
    from botocore.awsrequest import AWSRequest  # noqa: PLC0415

    request = AWSRequest(
        method="POST", url=url, data=body, headers={"Content-Type": "application/json"}
    )
    SigV4Auth(boto3.Session().get_credentials(), "execute-api", region).add_auth(request)
    return dict(request.headers)


async def round_trip(port: int, token: str, owner: str, region: str = "us-east-1") -> dict:
    import aiohttp  # noqa: PLC0415

    base = f"http://127.0.0.1:{port}"
    call_id = f"smoke-{uuid.uuid4()}"
    results: dict = {"CallId": call_id}

    async with aiohttp.ClientSession() as http:

        async def iam(field: str, arguments: dict, sign: bool = True) -> Any:
            url = f"{base}/iam/op/{field}"
            body = json.dumps({"arguments": arguments}).encode()
            headers = _signed(url, body, region) if sign else {"Content-Type": "application/json"}
            async with http.post(url, data=body, headers=headers) as answer:
                return answer.status, await answer.json(content_type=None)

        async def op(field: str, arguments: dict, bearer: str | None) -> Any:
            headers = {"Content-Type": "application/json"}
            if bearer:
                headers["Authorization"] = bearer
            async with http.post(
                f"{base}/op/{field}", data=json.dumps({"arguments": arguments}), headers=headers
            ) as answer:
                return answer.status, await answer.json(content_type=None)

        status, created = await iam(
            "createCall",
            {
                "input": {
                    "CallId": call_id,
                    "AgentId": "smoke",
                    "Owner": owner,
                    "CreatedAt": "2026-12-24T12:00:00.000Z",
                }
            },
        )
        results["createCall"] = (status, created)
        assert status == 200 and created.get("CallId") == call_id, created

        status, read = await op("getCall", {"CallId": call_id}, token)
        results["getCall"] = (status, read)
        assert status == 200 and (read or {}).get("CallId") == call_id, read

        status, _ = await op("getCall", {"CallId": call_id}, None)
        results["getCall without a token"] = status
        assert status == 401, status
        status, _ = await iam("getCall", {"CallId": call_id}, sign=False)
        results["IAM route unsigned"] = status
        assert status == 403, status

        try:
            async with http.ws_connect(f"{base}/ws", protocols=("lma-realtime",)):
                results["WebSocket without a token"] = "connected"
        except aiohttp.WSServerHandshakeError as error:
            results["WebSocket without a token"] = error.status
        assert results["WebSocket without a token"] == 401, results

        async with http.ws_connect(
            f"{base}/ws?client=ui", protocols=("lma-realtime", f"lma-realtime.id-token.{token}")
        ) as socket:
            results["subprotocol"] = socket.protocol
            assert socket.protocol == "lma-realtime", socket.protocol
            await socket.send_str(
                json.dumps(
                    {
                        "action": "subscribe",
                        "id": "s1",
                        "field": "onUpdateCall",
                        "args": {"CallId": call_id},
                    }
                )
            )
            ack = json.loads((await socket.receive(timeout=10)).data)
            results["ack"] = ack
            assert ack.get("type") == "ack" and ack.get("id") == "s1", ack

            status, updated = await iam(
                "updateCallStatus",
                {
                    "input": {
                        "CallId": call_id,
                        "Status": "ENDED",
                        "UpdatedAt": "2026-12-24T12:05:00.000Z",
                    }
                },
            )
            results["updateCallStatus"] = (status, updated)
            assert status == 200, updated

            frame = json.loads((await socket.receive(timeout=10)).data)
            results["frame"] = frame
            items = frame.get("batch") or [frame]
            data = [item.get("data") or {} for item in items]
            assert frame.get("type") == "data" and frame.get("id") == "s1", frame
            assert any(
                (d.get("onUpdateCall") or d).get("Status") == "ENDED"
                and (d.get("onUpdateCall") or d).get("CallId") == call_id
                for d in data
            ), frame
    return results


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--port", type=int, default=8787)
    parser.add_argument("--token", required=True)
    parser.add_argument("--owner", default="smoke@example.com")
    args = parser.parse_args(argv)
    results = asyncio.run(round_trip(args.port, args.token, args.owner))
    print(json.dumps(results, indent=2, default=str))
    return 0


if __name__ == "__main__":
    sys.exit(main())
