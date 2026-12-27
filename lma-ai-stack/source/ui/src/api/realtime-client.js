/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The page's subscriptions, delivered by the LMA realtime WebSocket API, or by
 * polling where a WebSocket cannot be used.
 *
 * One WebSocket serves every subscription of the page. It is opened when the
 * first subscription is made, with the user's Cognito ID token offered as a
 * subprotocol (`lma-realtime`, `lma-realtime.id-token.<token>`), and closed a
 * few seconds after the last one ends. Protocol (v1):
 *
 * - client: `{action: "subscribe", id, field, args}`, `{action: "unsubscribe", id}`,
 *   `{action: "ping"}` (every 4 minutes; the API closes an idle connection after 10);
 * - server: `ack {id, cursor}`, `data {id, seq, data}` or `data {id, batch: [{seq, data}]}`,
 *   `stub {id, seq, ref}` (too large to send: the item is read again with a query),
 *   `error {id, errors}`, `complete {id, reason}`, `pong`, `reauth`.
 *
 * Gaps and duplicates. Each `ack` carries a cursor into the meeting's (or the
 * user's) journal, which the API keeps for 24 hours; it records which items
 * changed, and `changesSince` answers them as they are when it is asked
 * (docs/api-and-realtime.md, "What the journal holds"). When the
 * connection drops and is opened again, each subscription is made again and,
 * once acknowledged, asks `changesSince` for what was published after the last
 * message it received, so nothing is missed; messages are told apart by their
 * sequence number, and the last 2,000 of each subscription are remembered, so
 * none is delivered twice. A connection lives at most two hours: at 1 h 50 m,
 * or two minutes before the ID token expires, a new one is opened, the
 * subscriptions are made on it and caught up, and the old one is closed.
 * `reauth` (the token has expired) opens a new connection with a refreshed
 * token. `complete` with `revoked` or `deleted` (the meeting is no longer
 * shared with the user, or is gone) ends the subscription.
 *
 * Polling. With `realtimeMode` "poll" (the stack's configuration for a private
 * API endpoint, or `localStorage['lma.realtimeMode'] = 'poll'`), or after three
 * connection attempts in a row fail (a proxy that blocks WebSockets), the
 * subscriptions are served by `changesSince` instead: every 2 seconds for each
 * open meeting and every 10 seconds for the lists, paused while the tab is
 * hidden. After falling back, the WebSocket is tried again every 5 minutes.
 * Polling delivers only what the journal holds, so in that mode a transcript
 * shows final segments only (no partial lines) and an assistant's answer
 * appears when it is complete, not token by token.
 *
 * Subscription arguments other than CallId (Channel, MessageId) are also
 * checked here against each message, since the journal is read per meeting.
 *
 * `subscribe()` returns the function that ends the subscription; its
 * `catchUp()` reads the journal for what the subscription may have missed
 * while its connection stayed open (the chat bridge uses it for an answer
 * whose completion marker has not arrived).
 */

import { ConsoleLogger } from 'aws-amplify/utils';

const defaultLogger = new ConsoleLogger('realtime-client');

export const SUBPROTOCOL = 'lma-realtime';
export const TOKEN_SUBPROTOCOL_PREFIX = 'lma-realtime.id-token.';
export const MODE_STORAGE_KEY = 'lma.realtimeMode';

export const PING_MS = 4 * 60 * 1000;
export const MAX_CONNECTION_MS = 110 * 60 * 1000;
export const TOKEN_MARGIN_MS = 2 * 60 * 1000;
export const FAILURES_BEFORE_POLLING = 3;
export const WEBSOCKET_RETRY_MS = 5 * 60 * 1000;
export const MEETING_POLL_MS = 2000;
export const LIST_POLL_MS = 10000;
export const SEEN_LIMIT = 2000;
export const IDLE_CLOSE_MS = 10000;
export const ROTATION_OVERLAP_MS = 10000;
const MAX_BACKOFF_MS = 30000;
const MAX_PAGES = 10;
const WS_OPEN = 1;

/** The lowest sequence number at `millis` (lma_realtime.keys.seq_floor). */
export const seqFloor = (millis) => `${String(Math.max(Math.floor(millis), 0)).padStart(13, '0')}-`;

/** The JSON an AWSJSON value holds (the API sends it as text). */
const parseJson = (value) => {
  if (typeof value !== 'string') return value ?? null;
  try {
    return JSON.parse(value);
  } catch {
    return null;
  }
};

const cleanArgs = (args) =>
  Object.fromEntries(Object.entries(args || {}).filter(([, value]) => value !== undefined && value !== null));

/** Whether a message matches the subscription's arguments (each one it carries). */
export const argsMatch = (args, item) => {
  if (!item || typeof item !== 'object') return true;
  return Object.entries(args || {}).every(
    ([name, value]) => !(name in item) || item[name] === null || item[name] === undefined || item[name] === value,
  );
};

const storedMode = (storage) => {
  try {
    return storage?.getItem(MODE_STORAGE_KEY) || null;
  } catch {
    return null;
  }
};

export const createRealtimeClient = ({
  url,
  mode = 'websocket',
  getToken,
  fetchChanges,
  refetch = async (_field, ref) => ref,
  WebSocketImpl = globalThis.WebSocket,
  clock = () => Date.now(),
  doc = globalThis.document,
  storage = globalThis.localStorage,
  clientKind = 'ui',
  logger = defaultLogger,
  endSession = () => {},
} = {}) => {
  const subs = new Map();
  const scopes = new Map();
  let nextId = 0;
  let current = null; // the connection subscriptions are made on
  let failures = 0; // connection attempts in a row that never opened
  let reconnectTimer = null;
  let retryTimer = null;
  let idleTimer = null;
  let autoPoll = false;
  let closed = false;
  // Set when an open connection was closed by the other end or asked to
  // authenticate again: the next refused connection may be the token's fault.
  let suspect = false;
  const forcedPoll = mode === 'poll' || storedMode(storage) === 'poll';

  const polling = () => forcedPoll || autoPoll;

  const isSessionEnded = (error) =>
    Array.isArray(error?.errors) && error.errors.some((e) => e?.errorType === 'SessionEnded');

  let close;

  /** The API no longer accepts the user: stop, and let the page sign out. */
  const stopForSessionEnd = (reason) => {
    if (closed) return;
    logger.warn(`realtime stopped: ${reason}`);
    endSession(reason);
    close();
  };

  // ── delivery ────────────────────────────────────────────────────────────

  const remember = (sub, seq) => {
    sub.seen.add(seq);
    sub.order.push(seq);
    if (sub.order.length > SEEN_LIMIT) sub.seen.delete(sub.order.shift());
  };

  const deliver = (sub, seq, item) => {
    if (sub.ended) return;
    if (seq) {
      if (sub.seen.has(seq)) return;
      if (sub.floor && seq <= sub.floor) return;
      remember(sub, seq);
      if (!sub.cursor || seq > sub.cursor) sub.cursor = seq; // eslint-disable-line no-param-reassign
    }
    if (!argsMatch(sub.args, item)) return;
    try {
      sub.observer.next?.(item);
    } catch (error) {
      logger.error(`a ${sub.field} subscriber failed`, error);
    }
  };

  const deliverStub = async (sub, seq, ref) => {
    if (seq && sub.seen.has(seq)) return;
    try {
      deliver(sub, seq, await refetch(sub.field, ref));
    } catch (error) {
      logger.warn(`reading a ${sub.field} item again failed`, error);
    }
  };

  const end = (sub) => {
    sub.ended = true; // eslint-disable-line no-param-reassign
    subs.delete(sub.id);
  };

  // ── catch-up (changesSince) ─────────────────────────────────────────────

  const scopeArgs = (callId) => (callId ? { CallId: callId } : { Scope: 'list' });

  /** Reads the journal after `since` for `fields`; calls `each(item)`; returns the cursor. */
  const readChanges = async (callId, since, fields, each) => {
    let cursor = since;
    for (let page = 0; page < MAX_PAGES; page += 1) {
      // eslint-disable-next-line no-await-in-loop
      const answer = (await fetchChanges({ ...scopeArgs(callId), Since: cursor ?? null, Fields: fields })) || {};
      (answer.items || []).forEach((item) => item && each(item));
      cursor = answer.cursor || cursor;
      if (!answer.more) break;
    }
    return cursor;
  };

  const applyChange = (sub, item) => {
    if (item.field !== sub.field) return;
    if (item.stub !== null && item.stub !== undefined && (item.data === null || item.data === undefined)) {
      deliverStub(sub, item.seq, parseJson(item.stub));
    } else {
      deliver(sub, item.seq, parseJson(item.data));
    }
  };

  const catchUp = async (sub, since) => {
    try {
      await readChanges(sub.args.CallId, since, [sub.field], (item) => applyChange(sub, item));
    } catch (error) {
      if (isSessionEnded(error)) stopForSessionEnd('the session ended');
      else logger.warn(`catching up ${sub.field} failed`, error);
    }
  };

  // ── the WebSocket ───────────────────────────────────────────────────────

  const send = (conn, frame) => {
    if (conn?.ws && conn.ws.readyState === WS_OPEN) conn.ws.send(JSON.stringify(frame));
  };

  const subscribeFrame = (sub) => ({ action: 'subscribe', id: sub.id, field: sub.field, args: sub.args });

  const clearConnTimers = (conn) => {
    clearInterval(conn.pingTimer);
    clearTimeout(conn.rotateTimer);
    clearTimeout(conn.overlapTimer);
  };

  const shut = (conn) => {
    if (!conn) return;
    // eslint-disable-next-line no-param-reassign
    conn.intentional = true;
    clearConnTimers(conn);
    try {
      conn.ws?.close(1000);
    } catch {
      /* already closed */
    }
  };

  let openConnection;

  const scheduleReconnect = () => {
    if (closed || reconnectTimer || subs.size === 0 || polling()) return;
    const delay = Math.min(MAX_BACKOFF_MS, 1000 * 2 ** Math.max(failures - 1, 0)) + Math.floor(Math.random() * 250);
    reconnectTimer = setTimeout(() => {
      reconnectTimer = null;
      if (!current && subs.size && !polling()) openConnection();
    }, delay);
  };

  let startAutoPolling;
  let stopPolling;

  const finishRotation = (conn) => {
    const old = conn.replaces;
    if (!old) return;
    // eslint-disable-next-line no-param-reassign
    conn.replaces = null;
    clearTimeout(conn.overlapTimer);
    shut(old);
  };

  const rotate = () => {
    if (closed || !current || current.next) return;
    current.next = openConnection({ replaces: current });
  };

  const onOpen = (conn) => {
    /* eslint-disable no-param-reassign */
    conn.open = true;
    failures = 0;
    suspect = false;
    if (autoPoll) {
      // The WebSocket works again: leave polling.
      stopPolling();
      autoPoll = false;
    }
    if (conn.replaces) {
      conn.replaces.next = null;
      conn.overlapTimer = setTimeout(() => finishRotation(conn), ROTATION_OVERLAP_MS);
    }
    current = conn;
    conn.acked = new Set();
    subs.forEach((sub) => send(conn, subscribeFrame(sub)));
    conn.pingTimer = setInterval(() => send(conn, { action: 'ping' }), PING_MS);
    const untilExpiry = conn.exp ? conn.exp * 1000 - clock() - TOKEN_MARGIN_MS : MAX_CONNECTION_MS;
    conn.rotateTimer = setTimeout(rotate, Math.max(30000, Math.min(MAX_CONNECTION_MS, untilExpiry)));
    /* eslint-enable no-param-reassign */
  };

  const onFrame = (conn, frame) => {
    if (!frame || typeof frame !== 'object') return;
    const sub = frame.id ? subs.get(frame.id) : null;
    switch (frame.type) {
      case 'ack': {
        if (!sub) return;
        conn.acked?.add(sub.id);
        const previous = sub.cursor;
        if (previous) catchUp(sub, previous);
        else if (frame.cursor) sub.cursor = frame.cursor;
        if (conn.replaces && [...subs.keys()].every((id) => conn.acked.has(id))) finishRotation(conn);
        return;
      }
      case 'data': {
        if (!sub) return;
        const items = Array.isArray(frame.batch) ? frame.batch : [frame];
        items.forEach((item) => deliver(sub, item?.seq, item?.data));
        return;
      }
      case 'stub':
        if (sub) deliverStub(sub, frame.seq, frame.ref);
        return;
      case 'error':
        if (sub) {
          end(sub);
          sub.observer.error?.({ errors: frame.errors || [] });
        } else {
          logger.warn('realtime API error', frame.errors);
        }
        return;
      case 'complete':
        if (sub && frame.reason !== 'unsubscribed') {
          end(sub);
          sub.observer.complete?.();
        }
        return;
      case 'reauth':
        // The token expired: open a new connection with a refreshed token.
        if (conn === current) {
          current = null;
          shut(conn);
          suspect = false;
          openConnection({ forceRefresh: true });
        } else {
          shut(conn);
        }
        break;
      default:
        break;
    }
  };

  const afterFailedConnect = () => {
    if (closed) return;
    failures += 1;
    if (autoPoll) {
      retryTimer = setTimeout(() => {
        retryTimer = null;
        if (autoPoll && !current) openConnection();
      }, WEBSOCKET_RETRY_MS);
    } else if (failures >= FAILURES_BEFORE_POLLING) {
      logger.warn(`the realtime WebSocket did not open ${failures} times in a row; polling instead`);
      startAutoPolling();
    } else {
      scheduleReconnect();
    }
  };

  const onClose = (conn) => {
    clearConnTimers(conn);
    if (conn.replaces) {
      const old = conn.replaces;
      old.next = null;
      if (!conn.open) {
        // A rotation that never opened: keep the old connection, and try
        // again in a minute.
        if (!closed && old === current) old.rotateTimer = setTimeout(rotate, 60000);
        return;
      }
      // It opened, then closed before taking over completely.
      shut(old);
    }
    if (conn.intentional || conn !== current) {
      if (conn === current) current = null;
      return;
    }
    current = null;
    if (closed) return;
    if (conn.open) {
      // Closed by the other end (a revocation or role change closes the
      // user's connections): if the next attempt is refused, the token is
      // fetched again before it counts as a failure.
      suspect = true;
      scheduleReconnect();
      return;
    }
    if (conn.forced) {
      // Refused even with a refreshed token: ask the REST API whether it still
      // accepts the user. If it does not, the session is ended there; if it
      // does, the WebSocket itself is failing.
      Promise.resolve()
        .then(() => fetchChanges({ Scope: 'list', Since: null, Fields: [] }))
        .then(
          () => afterFailedConnect(),
          (error) => (isSessionEnded(error) ? stopForSessionEnd('the session ended') : afterFailedConnect()),
        );
      return;
    }
    if (suspect) {
      // Refused right after the server closed an open connection: once, with
      // a refreshed token, without counting it as a failure.
      suspect = false;
      openConnection({ forceRefresh: true });
      return;
    }
    afterFailedConnect();
  };

  openConnection = ({ replaces = null, forceRefresh = false } = {}) => {
    const conn = { ws: null, open: false, intentional: false, replaces, exp: null, forced: false };
    if (!replaces) current = conn;
    const refresh = forceRefresh || (replaces?.exp ? replaces.exp * 1000 - clock() < TOKEN_MARGIN_MS + 60000 : false);
    Promise.resolve()
      .then(() => {
        conn.forced = refresh;
        return getToken({ forceRefresh: refresh });
      })
      .then(({ token, exp }) => {
        if (closed || conn.intentional) return;
        conn.exp = exp || null;
        const separator = url.includes('?') ? '&' : '?';
        const ws = new WebSocketImpl(`${url}${separator}client=${encodeURIComponent(clientKind)}`, [
          SUBPROTOCOL,
          `${TOKEN_SUBPROTOCOL_PREFIX}${token}`,
        ]);
        conn.ws = ws;
        ws.onopen = () => onOpen(conn);
        ws.onmessage = (event) => {
          let frame;
          try {
            frame = JSON.parse(event.data);
          } catch {
            return;
          }
          onFrame(conn, frame);
        };
        ws.onclose = () => onClose(conn);
        ws.onerror = () => {};
      })
      .catch((error) => {
        if (error?.name === 'NoSignedInUser') {
          // No token can be had any more (the account was deleted or disabled).
          stopForSessionEnd('no signed-in user');
          return;
        }
        logger.warn('could not open the realtime WebSocket', error);
        onClose(conn);
      });
    return conn;
  };

  // ── polling ─────────────────────────────────────────────────────────────

  const scopeKey = (sub) => (sub.args.CallId ? `m#${sub.args.CallId}` : 'list');

  const subsOf = (scope) => [...subs.values()].filter((sub) => scopeKey(sub) === scope.key);

  const hidden = () => doc?.visibilityState === 'hidden';

  const tick = async (scope) => {
    if (hidden() || scope.busy || closed) return;
    const members = subsOf(scope);
    if (members.length === 0) {
      clearInterval(scope.timer);
      scopes.delete(scope.key);
      return;
    }
    /* eslint-disable no-param-reassign */
    scope.busy = true;
    try {
      if (!scope.cursor) {
        scope.cursor = await readChanges(scope.callId, null, [], () => {});
        members.forEach((sub) => {
          if (!sub.cursor && !sub.floor) sub.floor = scope.cursor;
        });
        return;
      }
      const fields = [...new Set(members.map((sub) => sub.field))];
      scope.cursor = await readChanges(scope.callId, scope.cursor, fields, (item) =>
        subsOf(scope).forEach((sub) => applyChange(sub, item)),
      );
    } catch (error) {
      if (isSessionEnded(error)) stopForSessionEnd('the session ended');
      else logger.warn(`polling ${scope.key} failed`, error);
    } finally {
      scope.busy = false;
    }
    /* eslint-enable no-param-reassign */
  };

  const ensureScope = (sub, fresh) => {
    const key = scopeKey(sub);
    let scope = scopes.get(key);
    if (!scope) {
      const cursors = subsOf({ key })
        .map((s) => s.cursor)
        .filter(Boolean)
        .sort();
      scope = { key, callId: sub.args.CallId || null, cursor: cursors[0] || null, busy: false, timer: null };
      scopes.set(key, scope);
      scope.timer = setInterval(() => tick(scope), scope.callId ? MEETING_POLL_MS : LIST_POLL_MS);
      tick(scope);
    } else if (fresh && scope.cursor) {
      // eslint-disable-next-line no-param-reassign
      sub.floor = scope.cursor;
    }
  };

  const onVisibility = () => {
    if (!hidden()) scopes.forEach((scope) => tick(scope));
  };
  doc?.addEventListener?.('visibilitychange', onVisibility);

  stopPolling = () => {
    scopes.forEach((scope) => {
      clearInterval(scope.timer);
      subsOf(scope).forEach((sub) => {
        /* eslint-disable no-param-reassign */
        if (scope.cursor && (!sub.cursor || scope.cursor > sub.cursor)) sub.cursor = scope.cursor;
        sub.floor = null;
        /* eslint-enable no-param-reassign */
      });
    });
    scopes.clear();
  };

  startAutoPolling = () => {
    autoPoll = true;
    subs.forEach((sub) => ensureScope(sub, false));
    clearTimeout(retryTimer);
    retryTimer = setTimeout(() => {
      retryTimer = null;
      if (autoPoll && !current) openConnection();
    }, WEBSOCKET_RETRY_MS);
  };

  // ── the client ──────────────────────────────────────────────────────────

  const subscribe = (field, args, observer = {}) => {
    if (closed) throw new Error('The realtime client is closed');
    nextId += 1;
    const sub = {
      id: `s${nextId}`,
      field,
      args: cleanArgs(args),
      observer,
      cursor: null,
      floor: null,
      seen: new Set(),
      order: [],
      ended: false,
      madeAt: clock(),
    };
    subs.set(sub.id, sub);
    clearTimeout(idleTimer);
    idleTimer = null;
    if (polling()) {
      ensureScope(sub, true);
    } else if (!url) {
      logger.error('The realtime API URL is not configured (VITE_LMA_REALTIME_URL)');
    } else if (!current) {
      openConnection();
    } else if (current.open) {
      send(current, subscribeFrame(sub));
    }
    const stop = () => {
      if (sub.ended) return;
      end(sub);
      if (current?.open) send(current, { action: 'unsubscribe', id: sub.id });
      if (subs.size === 0 && !idleTimer) {
        idleTimer = setTimeout(() => {
          idleTimer = null;
          if (subs.size === 0 && current) {
            const conn = current;
            current = null;
            shut(conn);
          }
        }, IDLE_CLOSE_MS);
      }
    };
    // Reads the journal for what this subscription may have missed: what was
    // published after the last message it received, or since it was made.
    // For a subscriber that knows something should have arrived by now (an
    // answer whose completion marker has not come); deduplicated as usual.
    stop.catchUp = async () => {
      if (sub.ended || !sub.args.CallId) return;
      await catchUp(sub, sub.cursor || sub.floor || seqFloor(sub.madeAt));
    };
    return stop;
  };

  close = () => {
    closed = true;
    clearTimeout(reconnectTimer);
    clearTimeout(retryTimer);
    clearTimeout(idleTimer);
    stopPolling();
    doc?.removeEventListener?.('visibilitychange', onVisibility);
    if (current?.next) shut(current.next);
    shut(current);
    current = null;
    subs.clear();
  };

  const state = () => ({
    mode: polling() ? 'poll' : 'websocket',
    connected: !!current?.open,
    subscriptions: subs.size,
    failures,
    scopes: [...scopes.keys()],
  });

  return { subscribe, close, state };
};

export default createRealtimeClient;
