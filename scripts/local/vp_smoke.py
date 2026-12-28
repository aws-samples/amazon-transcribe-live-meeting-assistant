#!/usr/bin/env python3
# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Launch a Virtual Participant in a running local deployment and follow it to
the meeting platform's pre-join stage (docs/local-deployment.md#tests).

It makes the requests the web UI's Create button makes, as the local user:
``createVirtualParticipant`` and then ``startVirtualParticipant``, and reads the
row with ``getVirtualParticipant`` until the VP

* reaches the meeting platform: status ``JOINING`` (it has opened the meeting's
  join page), or ended from a ``pre-join:`` step, which is how a VP given a
  meeting ID that no meeting has ends; then
* stays there ``--hold`` seconds (45), working the join page; and then
* is ended with ``endVirtualParticipant`` (unless it ended by itself), which
  must leave the row ENDED (or how the VP recorded its own end) and the
  container free for the next launch.

A meeting ID that no meeting has is the point: it exercises the launch path,
the container, the browser, the API calls and the platform's join page without
a real meeting. ``--platform`` and ``--meeting-id`` choose them; the defaults
are a Teams meeting link that does not exist.

    python3 scripts/local/vp_smoke.py --base-url http://lma:8787 --host-header 127.0.0.1:8787
        [--platform TEAMS|ZOOM|GOOGLE_MEET] [--meeting-id ...] [--timeout 300]

The password is read from ``LMA_LOCAL_SMOKE_PASSWORD``. Prints a JSON summary,
and exits non-zero when a check fails.
"""

from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
import uuid

#: Meetings that do not exist, one per platform.
STALE_MEETINGS = {
    "TEAMS": "https://teams.microsoft.com/l/meetup-join/19%3ameeting_"
    "MDAwMDAwMDAtMDAwMC0wMDAwLTAwMDAtMDAwMDAwMDAwMDAw%40thread.v2/0"
    "?context=%7b%22Tid%22%3a%2200000000-0000-0000-0000-000000000000%22%7d",
    "ZOOM": "91234567890",
    "GOOGLE_MEET": "https://meet.google.com/aaa-bbbb-ccc",
}
PRE_JOIN_STATUSES = {"JOINING", "JOINED", "ACTIVE", "MANUAL_ACTION_REQUIRED"}
TERMINAL = {"COMPLETED", "FAILED", "ENDED", "CANCELLED"}
FIELDS = "id status errorMessage endTrigger CallId updatedAt"


class SmokeFailed(AssertionError):
    pass


def check(condition: bool, message: str) -> None:
    if not condition:
        raise SmokeFailed(message)


def reached_pre_join(row: dict) -> bool:
    """The VP opened the platform's join page, or ended at a step of it."""
    if row.get("status") in PRE_JOIN_STATUSES:
        return True
    trigger = str(row.get("endTrigger") or "")
    return row.get("status") in TERMINAL and trigger.startswith(("pre-join", "join", "admission"))


async def run(args: argparse.Namespace) -> dict:
    import aiohttp  # noqa: PLC0415

    summary: dict = {"platform": args.platform, "statuses": []}
    headers = {"Host": args.host_header} if args.host_header else {}
    origin = f"http://{args.host_header}" if args.host_header else args.base_url
    password = os.environ.get("LMA_LOCAL_SMOKE_PASSWORD", "")
    check(bool(password), "LMA_LOCAL_SMOKE_PASSWORD is not set")

    async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=60)) as http:

        async def post(path: str, body: dict, token: str | None = None) -> tuple:
            request_headers = {**headers, "Origin": origin, "Content-Type": "application/json"}
            if token:
                request_headers["Authorization"] = token
            async with http.post(
                f"{args.base_url}{path}", json=body, headers=request_headers
            ) as response:
                return response.status, await response.json(content_type=None)

        status, tokens = await post("/local/sign-in", {"username": "admin", "password": password})
        check(status == 200 and tokens.get("idToken"), f"sign-in: HTTP {status}")
        token = tokens["idToken"]

        async def op(field: str, arguments: dict) -> dict:
            status, answer = await post(f"/op/{field}", {"arguments": arguments}, token)
            check(status == 200, f"{field}: HTTP {status} {answer}")
            return answer

        meeting_id = args.meeting_id or STALE_MEETINGS[args.platform]
        created = await op(
            "createVirtualParticipant",
            {
                "input": {
                    "meetingName": f"local-vp-smoke-{uuid.uuid4().hex[:6]}",
                    "meetingPlatform": args.platform,
                    "meetingId": meeting_id,
                    "status": "INITIALIZING",
                    "enableVideoRecording": False,
                }
            },
        )
        vp_id = created["id"]
        summary["vpId"] = vp_id
        started = await op("startVirtualParticipant", {"input": {"id": vp_id}})
        check(started.get("status") == "INITIALIZING", f"startVirtualParticipant: {started}")
        launched = time.monotonic()

        async def read() -> dict:
            row = await op("getVirtualParticipant", {"id": vp_id})
            status = row.get("status")
            detail = (row.get("errorMessage") or "")[:160]
            last = summary["statuses"][-1] if summary["statuses"] else {}
            if last.get("status") != status or last.get("detail") != detail:
                summary["statuses"].append(
                    {
                        "status": status,
                        "seconds": round(time.monotonic() - launched, 1),
                        "detail": detail,
                    }
                )
            return row

        row: dict = {}
        deadline = launched + args.timeout
        while time.monotonic() < deadline:
            row = await read()
            if reached_pre_join(row) or row.get("status") in TERMINAL:
                break
            await asyncio.sleep(2)
        summary["preJoinSeconds"] = round(time.monotonic() - launched, 1)
        check(
            reached_pre_join(row),
            f"the VP did not reach the platform's pre-join stage: {row.get('status')} "
            f"{row.get('endTrigger')} {row.get('errorMessage')}",
        )

        # On the join page for a while, as a real join would be, unless it ends
        # by itself there: the meeting does not exist.
        held = time.monotonic()
        while row.get("status") not in TERMINAL and time.monotonic() < held + args.hold:
            await asyncio.sleep(2)
            row = await read()
        summary["details"] = sorted(
            {entry["detail"] for entry in summary["statuses"] if entry["detail"]}
        )

        if row.get("status") not in TERMINAL:
            # Ended from LMA, as the Leave button does.
            await op(
                "endVirtualParticipant",
                {"input": {"id": vp_id, "endReason": "Ended by the local VP smoke test"}},
            )
            ended_at = time.monotonic()
            while time.monotonic() < ended_at + 120:
                row = await read()
                if row.get("status") in TERMINAL:
                    break
                await asyncio.sleep(2)
            summary["endSeconds"] = round(time.monotonic() - ended_at, 1)
        check(row.get("status") in TERMINAL, f"the VP did not end: {row.get('status')}")
        summary["final"] = {k: row.get(k) for k in ("status", "endTrigger", "errorMessage")}
    return summary


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n", 1)[0])
    parser.add_argument("--base-url", default="http://127.0.0.1:8787")
    parser.add_argument("--host-header", default="")
    parser.add_argument("--platform", default="TEAMS", choices=sorted(STALE_MEETINGS))
    parser.add_argument("--meeting-id", default="")
    parser.add_argument("--timeout", type=int, default=300)
    parser.add_argument(
        "--hold", type=int, default=45, help="seconds on the join page before it is ended"
    )
    args = parser.parse_args(argv)
    try:
        summary = asyncio.run(run(args))
    except SmokeFailed as failed:
        print(json.dumps({"ok": False, "error": str(failed)}, indent=2))
        return 1
    print(json.dumps({"ok": True, **summary}, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
