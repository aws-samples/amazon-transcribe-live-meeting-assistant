# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""The live view of a Virtual Participant on the EC2 or FARGATE launch type.

On those launch types the Virtual Participant's VNC server asks for a per-boot
credential, which the container's startup script publishes on the Virtual
Participant's own record (``backend/src/vp-record.ts``) and ``createVncEdgeToken``
returns to a viewer allowed to see that Virtual Participant. Only a deployed
stack shows that the credential is really written by the task, with the task's
own role, and that the viewer it is given gets through CloudFront, Lambda@Edge
and the load balancer to a VNC server that accepts it.

``test_owner_connects_to_the_live_view_with_the_published_credential``
    Launches a Virtual Participant for a throwaway User against a meeting ID that
    names no meeting, waits for its live view, mints a token as that User, and
    completes the RFB handshake over the same WebSocket URL the web UI uses:
    the server asks for VNC authentication, accepts the published credential,
    and refuses a different one.

The stack must use ``VPLaunchType`` ``EC2`` or ``FARGATE``; on ``MICROVM`` (the
default) the test skips, as the MicroVM live view uses no VNC credential. The
Virtual Participant is ended and the User deleted at the end.

    AWS_PROFILE=default python -m pytest integ-tests/test_vp_live_view_ecs.py --stack-name <stack>
"""

from __future__ import annotations

import asyncio
import time
from datetime import datetime, timezone
from urllib.parse import quote, urlparse

import pytest
import role_access_probe as probe

pytest.importorskip("pycognito")
websockets = pytest.importorskip("websockets")
pytest.importorskip("cryptography")

pytestmark = pytest.mark.optional_feature

MINT = """mutation Mint($id: ID!) {
  createVncEdgeToken(vpId: $id) { token expiresAt vncPassword }
}"""

#: How long the Virtual Participant may take to publish its live view (a Fargate
#: cold start pulls the image first).
LIVE_VIEW_TIMEOUT_S = 480

RFB_VERSION = b"RFB 003.008\n"
SECURITY_VNC_AUTH = 2


def _launch_type(deployment: probe.Deployment) -> str:
    cfn = deployment.session.client("cloudformation")
    stack = cfn.describe_stacks(StackName=deployment.stack_name)["Stacks"][0]
    return next(
        (p.get("ParameterValue", "") for p in stack.get("Parameters", []) if p["ParameterKey"] == "VPLaunchType"),
        "",
    )


def _vnc_auth_response(password: str, challenge: bytes) -> bytes:
    """The RFB VNC-authentication answer: DES of the challenge under the bit-reversed password."""
    try:
        from cryptography.hazmat.decrepit.ciphers.algorithms import TripleDES  # pylint: disable=import-outside-toplevel
    except ImportError:  # cryptography < 43
        from cryptography.hazmat.primitives.ciphers.algorithms import TripleDES  # pylint: disable=import-outside-toplevel
    from cryptography.hazmat.primitives.ciphers import Cipher, modes  # pylint: disable=import-outside-toplevel

    key = password.encode("latin-1")[:8].ljust(8, b"\0")
    key = bytes(int(f"{byte:08b}"[::-1], 2) for byte in key)
    # A three-key TripleDES whose keys are equal is single DES.
    encryptor = Cipher(TripleDES(key * 3), modes.ECB()).encryptor()
    return encryptor.update(challenge) + encryptor.finalize()


async def _rfb_security_result(url: str, password: str) -> tuple[list[int], int]:
    """Run the RFB 3.8 handshake to the security result; (offered types, result)."""
    buffer = bytearray()
    async with websockets.connect(url, subprotocols=["binary"], open_timeout=30, max_size=None) as ws:

        async def read(count: int) -> bytes:
            while len(buffer) < count:
                message = await asyncio.wait_for(ws.recv(), timeout=30)
                buffer.extend(message if isinstance(message, bytes) else message.encode())
            chunk = bytes(buffer[:count])
            del buffer[:count]
            return chunk

        version = await read(12)
        assert version.startswith(b"RFB 003."), version
        await ws.send(RFB_VERSION)
        count = (await read(1))[0]
        assert count, f"the server offered no security type: {await read(4)!r}"
        offered = list(await read(count))
        if SECURITY_VNC_AUTH not in offered:
            return offered, -1
        await ws.send(bytes([SECURITY_VNC_AUTH]))
        challenge = await read(16)
        await ws.send(_vnc_auth_response(password, challenge))
        result = int.from_bytes(await read(4), "big")
        return offered, result


@pytest.fixture(scope="module")
def deployment(client) -> probe.Deployment:
    found = probe.Deployment.find(client.stack_name, client.region)
    launch_type = _launch_type(found)
    if launch_type not in ("EC2", "FARGATE"):
        pytest.skip(f"VPLaunchType is {launch_type or 'unknown'}; this test needs EC2 or FARGATE")
    return found


@pytest.fixture(scope="module")
def owner(deployment: probe.Deployment):
    stamp = datetime.now(timezone.utc).strftime("%Y%m%dt%H%M%S")
    made = probe.create_role_users(deployment, stamp, (("vnc-ecs-owner", "User"),))
    try:
        probe.sign_in(deployment, made[0])
        yield made[0]
    finally:
        left = probe.delete_role_users(deployment, made)
        assert not left, f"could not delete the temporary users {left}"


def _row(deployment: probe.Deployment, vp_id: str) -> dict:
    table = deployment.session.resource("dynamodb").Table(deployment.ai_resources["VirtualParticipantTable"])
    return table.get_item(Key={"id": vp_id}, ConsistentRead=True).get("Item") or {}


def test_owner_connects_to_the_live_view_with_the_published_credential(client, deployment, owner) -> None:
    launched = client.vp.create(
        meeting_name="integ live view (no meeting)",
        platform="ZOOM",
        meeting_id="81234567890",
        as_user=owner.username,
        wait=False,
    )
    vp_id = launched.id
    try:
        statuses: list[str] = []
        deadline = time.time() + LIVE_VIEW_TIMEOUT_S
        row: dict = {}
        while time.time() < deadline:
            row = _row(deployment, vp_id)
            status = str(row.get("status", ""))
            if not statuses or statuses[-1] != status:
                statuses.append(status)
            if row.get("vncReady") and row.get("vncEndpoint"):
                break
            assert status not in ("FAILED", "ENDED", "COMPLETED", "CANCELLED"), (
                f"the Virtual Participant ended before its live view was ready: {statuses}"
            )
            time.sleep(1)
        assert row.get("vncReady") and row.get("vncEndpoint"), (
            f"no live view within {LIVE_VIEW_TIMEOUT_S}s; statuses seen {statuses}"
        )
        assert row.get("vncPassword"), "the task published no VNC credential on its record"

        minted = probe.call(deployment, owner, MINT, {"id": vp_id})
        token = ((minted.get("data") or {}).get("createVncEdgeToken")) or {}
        assert token.get("token"), minted.get("errors")
        assert token.get("vncPassword"), "createVncEdgeToken returned no VNC credential to the owner"

        host = urlparse(deployment.outputs["ApplicationCloudfrontEndpoint"]).netloc
        url = f"wss://{host}/vnc/{quote(vp_id, safe='')}?token={quote(token['token'], safe='')}"
        offered, result = asyncio.run(_rfb_security_result(url, token["vncPassword"]))
        assert SECURITY_VNC_AUTH in offered, f"the VNC server offered {offered}, not VNC authentication"
        assert result == 0, f"the VNC server refused the published credential (result {result})"

        wrong = "x" if token["vncPassword"] != "x" * 8 else "y"
        _, refused = asyncio.run(_rfb_security_result(url, wrong * 8))
        assert refused != 0, "the VNC server accepted a credential other than the published one"
        print(f"statuses seen: {statuses}")
    finally:
        client.vp.end(vp_id, reason="integ-test cleanup")
