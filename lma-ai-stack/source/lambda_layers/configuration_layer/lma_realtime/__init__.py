# Copyright (c) 2025 Amazon.com
# This file is licensed under the MIT-0 License.
# See the LICENSE file in the project root for full license information.
"""Realtime delivery of the LMA API's subscriptions, without AppSync.

A mutation's result is published to the WebSocket connections subscribed to
the subscription fields it feeds (``lma_api/specs/subscription_map.json``),
right after the write (``publisher``). Each message is filtered as AppSync's
subscription resolvers filtered it (``filters``): on the meeting's owner and
SharedWith entries, on the arguments the subscriber gave, and for chat on the
person who asked. A journal per meeting and per user records for 24 hours
which items each message was made from (``references``), so a client that
reconnects, or one that polls instead of holding a WebSocket, asks for what it
missed with ``changesSince`` (``journal``), which reads those items as they are
then: an item deleted since is not answered.

``subscribe`` holds the checks made when a subscription is opened,
``connections`` the WebSocket API's routes, ``store`` the table layout
(``RealtimeTable``: connections, subscriptions, journal, revocations, Virtual
Participant commands) and ``sender`` how a message reaches a connection (API
Gateway's management API, or a local socket).

Status: the WebSocket API (``lma-ai-realtime.yaml``: the ``realtime_handler``
function), the REST dispatcher, which publishes the mutations it serves and
answers ``changesSince``, and the call event processor, which publishes its
writes in process, use this package. The web UI subscribes here (or polls
``changesSince`` where WebSockets are not available); AppSync is still
deployed but no longer delivers anything. User management records a
revocation and closes a user's connections when their role changes or they
are deleted (``Publisher.revoke_user``).
"""
