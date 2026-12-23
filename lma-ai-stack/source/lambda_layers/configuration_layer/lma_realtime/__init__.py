# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Realtime delivery of the LMA API's subscriptions, without AppSync.

A mutation's result is published to the WebSocket connections subscribed to
the subscription fields it feeds (``lma_api/specs/subscription_map.json``),
right after the write (``publisher``). Each message is filtered as AppSync's
subscription resolvers filtered it (``filters``): on the meeting's owner and
SharedWith entries, on the arguments the subscriber gave, and for chat on the
person who asked. Messages are also kept for 24 hours in a journal per meeting
and per user (``journal``), so a client that reconnects, or one that polls
instead of holding a WebSocket, asks for what it missed with ``changesSince``.

``subscribe`` holds the checks made when a subscription is opened, ``store``
the table layout (``RealtimeTable``: connections, subscriptions, journal,
revocations, Virtual Participant commands) and ``sender`` how a message
reaches a connection (API Gateway's management API, or a local socket).

Status: no function imports this package yet. The WebSocket API, its
handler, ``RealtimeTable`` and the ``changesSince`` query are added in later
changes; until then AppSync delivers every subscription.
"""
