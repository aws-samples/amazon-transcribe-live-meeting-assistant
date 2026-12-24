/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';
import {
  createRealtimeClient,
  FAILURES_BEFORE_POLLING,
  LIST_POLL_MS,
  MAX_CONNECTION_MS,
  MEETING_POLL_MS,
  MODE_STORAGE_KEY,
  PING_MS,
  WEBSOCKET_RETRY_MS,
} from './realtime-client';

class FakeSocket {
  static instances = [];

  constructor(url, protocols) {
    this.url = url;
    this.protocols = protocols;
    this.readyState = 0;
    this.sent = [];
    this.closedWith = null;
    FakeSocket.instances.push(this);
  }

  send(text) {
    this.sent.push(JSON.parse(text));
  }

  close(code) {
    if (this.readyState === 3) return;
    this.closedWith = code;
    this.readyState = 3;
    this.onclose?.({ code });
  }

  // test controls
  open() {
    this.readyState = 1;
    this.onopen?.();
  }

  frame(frame) {
    this.onmessage?.({ data: JSON.stringify(frame) });
  }

  drop() {
    this.readyState = 3;
    this.onclose?.({ code: 1006 });
  }

  fail() {
    this.readyState = 3;
    this.onclose?.({ code: 1006 });
  }

  subscribes() {
    return this.sent.filter((f) => f.action === 'subscribe');
  }
}

const flush = async () => {
  for (let i = 0; i < 10; i += 1) {
    // eslint-disable-next-line no-await-in-loop
    await Promise.resolve();
  }
};

const fakeDoc = () => {
  const listeners = [];
  return {
    visibilityState: 'visible',
    addEventListener: (name, fn) => listeners.push(fn),
    removeEventListener: () => {},
    setHidden(hidden) {
      this.visibilityState = hidden ? 'hidden' : 'visible';
      listeners.forEach((fn) => fn());
    },
  };
};

const NOW = Date.UTC(2026, 11, 24, 12, 0, 0);

describe('realtime-client', () => {
  let fetchChanges;
  let getToken;
  let refetch;
  let doc;
  let clients;

  const make = (options = {}) => {
    const client = createRealtimeClient({
      url: 'wss://ws.example.com/live',
      getToken,
      fetchChanges,
      refetch,
      WebSocketImpl: FakeSocket,
      clock: () => Date.now(),
      doc,
      storage: { getItem: () => null },
      logger: { warn: vi.fn(), error: vi.fn(), info: vi.fn() },
      ...options,
    });
    clients.push(client);
    return client;
  };

  const socket = (index = FakeSocket.instances.length - 1) => FakeSocket.instances[index];

  beforeEach(() => {
    vi.useFakeTimers();
    vi.setSystemTime(NOW);
    FakeSocket.instances = [];
    clients = [];
    doc = fakeDoc();
    getToken = vi.fn(async () => ({ token: 'tok', exp: Math.floor(NOW / 1000) + 3 * 3600 }));
    fetchChanges = vi.fn(async () => ({ items: [], cursor: 'c0', more: false }));
    refetch = vi.fn(async (field, ref) => ({ ...ref, Full: true }));
  });

  afterEach(() => {
    clients.forEach((c) => c.close());
    vi.useRealTimers();
  });

  it('opens one connection with the token as a subprotocol, lazily, for every subscription', async () => {
    const client = make();
    expect(FakeSocket.instances).toHaveLength(0);
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, {});
    client.subscribe('onCreateCall', {}, {});
    await flush();
    expect(FakeSocket.instances).toHaveLength(1);
    expect(socket().url).toBe('wss://ws.example.com/live?client=ui');
    expect(socket().protocols).toEqual(['lma-realtime', 'lma-realtime.id-token.tok']);
    socket().open();
    expect(socket().subscribes()).toEqual([
      { action: 'subscribe', id: 's1', field: 'onUpdateCall', args: { CallId: 'c-1' } },
      { action: 'subscribe', id: 's2', field: 'onCreateCall', args: {} },
    ]);
  });

  it('delivers data and batch frames, each once, and filters on the arguments', async () => {
    const client = make();
    const next = vi.fn();
    client.subscribe('onAddTranscriptSegment', { CallId: 'c-1', Channel: 'AGENT', Unused: undefined }, { next });
    await flush();
    socket().open();
    expect(socket().subscribes()[0].args).toEqual({ CallId: 'c-1', Channel: 'AGENT' });
    socket().frame({ type: 'ack', id: 's1', cursor: 'a0' });
    socket().frame({ type: 'data', id: 's1', seq: 'a1', data: { SegmentId: '1', Channel: 'AGENT' } });
    socket().frame({
      type: 'data',
      id: 's1',
      batch: [
        { seq: 'a1', data: { SegmentId: '1', Channel: 'AGENT' } },
        { seq: 'a2', data: { SegmentId: '2', Channel: 'CALLER' } },
        { seq: 'a3', data: { SegmentId: '3', Channel: 'AGENT' } },
      ],
    });
    expect(next.mock.calls.map(([item]) => item.SegmentId)).toEqual(['1', '3']);
  });

  it('sends a ping every four minutes', async () => {
    const client = make();
    client.subscribe('onCreateCall', {}, {});
    await flush();
    socket().open();
    vi.advanceTimersByTime(PING_MS);
    expect(socket().sent.filter((f) => f.action === 'ping')).toHaveLength(1);
  });

  it('subscribes again after a drop and catches up from the last message, without duplicates', async () => {
    const client = make();
    const next = vi.fn();
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, { next });
    await flush();
    socket().open();
    socket().frame({ type: 'ack', id: 's1', cursor: 'a0' });
    socket().frame({ type: 'data', id: 's1', seq: 'a1', data: { CallId: 'c-1', n: 1 } });
    socket().drop();
    fetchChanges.mockResolvedValueOnce({
      items: [
        { field: 'onUpdateCall', seq: 'a1', data: JSON.stringify({ CallId: 'c-1', n: 1 }) },
        { field: 'onUpdateCall', seq: 'a2', data: JSON.stringify({ CallId: 'c-1', n: 2 }) },
      ],
      cursor: 'a2',
      more: false,
    });
    await vi.advanceTimersByTimeAsync(2000);
    expect(FakeSocket.instances).toHaveLength(2);
    socket().open();
    expect(socket().subscribes()).toHaveLength(1);
    socket().frame({ type: 'ack', id: 's1', cursor: 'a9' });
    await flush();
    expect(fetchChanges).toHaveBeenCalledWith({ CallId: 'c-1', Since: 'a1', Fields: ['onUpdateCall'] });
    socket().frame({ type: 'data', id: 's1', seq: 'a2', data: { CallId: 'c-1', n: 2 } });
    expect(next.mock.calls.map(([item]) => item.n)).toEqual([1, 2]);
  });

  it('reads every page of a catch-up', async () => {
    const client = make();
    const next = vi.fn();
    client.subscribe('onCreateCall', {}, { next });
    await flush();
    socket().open();
    socket().frame({ type: 'ack', id: 's1', cursor: 'a0' });
    socket().drop();
    fetchChanges
      .mockResolvedValueOnce({
        items: [{ field: 'onCreateCall', seq: 'a1', data: '{"CallId":"x"}' }],
        cursor: 'after:a1',
        more: true,
      })
      .mockResolvedValueOnce({
        items: [{ field: 'onCreateCall', seq: 'a2', data: '{"CallId":"y"}' }],
        cursor: 'a2',
        more: false,
      });
    await vi.advanceTimersByTimeAsync(2000);
    socket().open();
    socket().frame({ type: 'ack', id: 's1', cursor: 'a5' });
    await flush();
    expect(fetchChanges.mock.calls.map(([args]) => args)).toEqual([
      { Scope: 'list', Since: 'a0', Fields: ['onCreateCall'] },
      { Scope: 'list', Since: 'after:a1', Fields: ['onCreateCall'] },
    ]);
    expect(next.mock.calls.map(([item]) => item.CallId)).toEqual(['x', 'y']);
  });

  it('opens a new connection before the old one reaches its two-hour limit, then closes the old one', async () => {
    const client = make();
    const next = vi.fn();
    client.subscribe('onCreateCall', {}, { next });
    await flush();
    const first = socket();
    first.open();
    first.frame({ type: 'ack', id: 's1', cursor: 'a0' });
    await vi.advanceTimersByTimeAsync(MAX_CONNECTION_MS);
    expect(FakeSocket.instances).toHaveLength(2);
    const second = socket();
    second.open();
    expect(second.subscribes()).toHaveLength(1);
    expect(first.closedWith).toBeNull();
    first.frame({ type: 'data', id: 's1', seq: 'a1', data: { CallId: 'x' } });
    second.frame({ type: 'ack', id: 's1', cursor: 'a1' });
    expect(first.closedWith).toBe(1000);
    second.frame({ type: 'data', id: 's1', seq: 'a1', data: { CallId: 'x' } });
    expect(next).toHaveBeenCalledTimes(1);
  });

  it('rotates two minutes before the ID token expires, with a refreshed token', async () => {
    getToken.mockResolvedValue({ token: 'tok', exp: Math.floor(NOW / 1000) + 3600 });
    const client = make();
    client.subscribe('onCreateCall', {}, {});
    await flush();
    socket().open();
    await vi.advanceTimersByTimeAsync(3600 * 1000 - 2 * 60 * 1000);
    expect(FakeSocket.instances).toHaveLength(2);
    expect(getToken).toHaveBeenLastCalledWith({ forceRefresh: true });
  });

  it('opens a new connection with a refreshed token on reauth', async () => {
    const client = make();
    client.subscribe('onCreateCall', {}, {});
    await flush();
    const first = socket();
    first.open();
    first.frame({ type: 'reauth' });
    await flush();
    expect(first.closedWith).toBe(1000);
    expect(FakeSocket.instances).toHaveLength(2);
    expect(getToken).toHaveBeenLastCalledWith({ forceRefresh: true });
  });

  it('completes a subscription the API revoked or whose meeting was deleted', async () => {
    const client = make();
    const complete = vi.fn();
    const next = vi.fn();
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, { next, complete });
    await flush();
    socket().open();
    socket().frame({ type: 'complete', id: 's1', reason: 'revoked' });
    expect(complete).toHaveBeenCalledTimes(1);
    socket().frame({ type: 'data', id: 's1', seq: 'z', data: { CallId: 'c-1' } });
    expect(next).not.toHaveBeenCalled();
    expect(client.state().subscriptions).toBe(0);
  });

  it("passes a subscription's error to its observer", async () => {
    const client = make();
    const error = vi.fn();
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, { error });
    await flush();
    socket().open();
    socket().frame({ type: 'error', id: 's1', errors: [{ message: 'no', errorType: 'Unauthorized' }] });
    expect(error).toHaveBeenCalledWith({ errors: [{ message: 'no', errorType: 'Unauthorized' }] });
  });

  it('reads a stub again and delivers the whole item', async () => {
    const client = make();
    const next = vi.fn();
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, { next });
    await flush();
    socket().open();
    socket().frame({ type: 'stub', id: 's1', seq: 'a1', ref: { CallId: 'c-1' } });
    await flush();
    expect(refetch).toHaveBeenCalledWith('onUpdateCall', { CallId: 'c-1' });
    expect(next).toHaveBeenCalledWith({ CallId: 'c-1', Full: true });
  });

  it('reads the journal on request for what an open subscription stopped receiving', async () => {
    // The connection stays open but its subscription stops receiving (the
    // server no longer holds it, or the frames never arrive): an answer's
    // completion marker is journaled, and catchUp() reads it from there.
    const client = make();
    const next = vi.fn();
    const stop = client.subscribe('onAddChatToken', { CallId: 'c-1', MessageId: 'm-1' }, { next });
    await flush();
    socket().open();
    socket().frame({ type: 'ack', id: 's1', cursor: 'a0' });
    socket().frame({ type: 'data', id: 's1', seq: 'a1', data: { MessageId: 'm-1', Token: 'The ', Sequence: 0 } });
    fetchChanges.mockResolvedValueOnce({
      items: [
        { field: 'onAddChatToken', seq: 'a1', data: JSON.stringify({ MessageId: 'm-1', Token: 'The ', Sequence: 0 }) },
        {
          field: 'onAddChatToken',
          seq: 'a3',
          data: JSON.stringify({ MessageId: 'm-2', Token: 'x', IsComplete: true }),
        },
        {
          field: 'onAddChatToken',
          seq: 'a9',
          data: JSON.stringify({ MessageId: 'm-1', Token: 'The whole answer.', IsComplete: true }),
        },
      ],
      cursor: 'a9',
      more: false,
    });
    await stop.catchUp();
    expect(fetchChanges).toHaveBeenLastCalledWith({ CallId: 'c-1', Since: 'a1', Fields: ['onAddChatToken'] });
    // Once each, and only this answer's.
    expect(next.mock.calls.map(([item]) => item.Token)).toEqual(['The ', 'The whole answer.']);
    expect(socket().closedWith).toBeNull();
  });

  it('catches up from when it was made a subscription that received nothing', async () => {
    const client = make();
    const stop = client.subscribe('onAddChatToken', { CallId: 'c-1', MessageId: 'm-1' }, { next: vi.fn() });
    await flush();
    socket().open();
    await stop.catchUp();
    expect(fetchChanges).toHaveBeenLastCalledWith({
      CallId: 'c-1',
      Since: `${String(NOW).padStart(13, '0')}-`,
      Fields: ['onAddChatToken'],
    });
    stop();
    await stop.catchUp();
    expect(fetchChanges).toHaveBeenCalledTimes(1);
  });

  it('unsubscribes, and closes the connection once nothing is subscribed', async () => {
    const client = make();
    const stop = client.subscribe('onCreateCall', {}, {});
    await flush();
    socket().open();
    stop();
    expect(socket().sent).toContainEqual({ action: 'unsubscribe', id: 's1' });
    vi.advanceTimersByTime(10000);
    expect(socket().closedWith).toBe(1000);
  });

  it('polls instead after three connection attempts in a row fail, and tries the WebSocket again later', async () => {
    const client = make();
    const next = vi.fn();
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, { next });
    await flush();
    for (let attempt = 1; attempt <= FAILURES_BEFORE_POLLING; attempt += 1) {
      socket().fail();
      // eslint-disable-next-line no-await-in-loop
      await vi.advanceTimersByTimeAsync(5000);
    }
    expect(client.state().mode).toBe('poll');
    expect(FakeSocket.instances).toHaveLength(FAILURES_BEFORE_POLLING);
    // The first poll reads the head; the next ones what came after it.
    expect(fetchChanges).toHaveBeenCalledWith({ CallId: 'c-1', Since: null, Fields: [] });
    fetchChanges.mockResolvedValueOnce({
      items: [{ field: 'onUpdateCall', seq: 'c1', data: JSON.stringify({ CallId: 'c-1', n: 1 }) }],
      cursor: 'c1',
      more: false,
    });
    await vi.advanceTimersByTimeAsync(MEETING_POLL_MS);
    expect(fetchChanges).toHaveBeenCalledWith({ CallId: 'c-1', Since: 'c0', Fields: ['onUpdateCall'] });
    expect(next).toHaveBeenCalledWith({ CallId: 'c-1', n: 1 });
    // Five minutes on, the WebSocket is tried again; once open, polling stops.
    await vi.advanceTimersByTimeAsync(WEBSOCKET_RETRY_MS);
    expect(FakeSocket.instances).toHaveLength(FAILURES_BEFORE_POLLING + 1);
    socket().open();
    expect(client.state().mode).toBe('websocket');
    socket().frame({ type: 'ack', id: 's1', cursor: 'c5' });
    await flush();
    expect(fetchChanges).toHaveBeenLastCalledWith({ CallId: 'c-1', Since: 'c1', Fields: ['onUpdateCall'] });
  });

  it('polls from the start in poll mode, every 10 s for the lists, paused while the tab is hidden', async () => {
    const client = make({ mode: 'poll' });
    const next = vi.fn();
    client.subscribe('onCreateCall', {}, { next });
    await flush();
    expect(FakeSocket.instances).toHaveLength(0);
    expect(fetchChanges).toHaveBeenCalledTimes(1);
    await vi.advanceTimersByTimeAsync(LIST_POLL_MS);
    expect(fetchChanges).toHaveBeenCalledTimes(2);
    expect(fetchChanges).toHaveBeenLastCalledWith({ Scope: 'list', Since: 'c0', Fields: ['onCreateCall'] });
    doc.setHidden(true);
    await vi.advanceTimersByTimeAsync(LIST_POLL_MS * 3);
    expect(fetchChanges).toHaveBeenCalledTimes(2);
    doc.setHidden(false);
    await flush();
    expect(fetchChanges).toHaveBeenCalledTimes(3);
  });

  it('takes poll mode from localStorage, and applies stubs and argument filters while polling', async () => {
    const client = make({ storage: { getItem: (key) => (key === MODE_STORAGE_KEY ? 'poll' : null) } });
    const next = vi.fn();
    client.subscribe('onAddTranscriptSegment', { CallId: 'c-1', Channel: 'AGENT' }, { next });
    client.subscribe('onUpdateCall', { CallId: 'c-1' }, { next });
    await flush();
    expect(client.state().mode).toBe('poll');
    fetchChanges.mockResolvedValueOnce({
      items: [
        { field: 'onAddTranscriptSegment', seq: 'c1', data: JSON.stringify({ SegmentId: '1', Channel: 'AGENT' }) },
        { field: 'onAddTranscriptSegment', seq: 'c2', data: JSON.stringify({ SegmentId: '2', Channel: 'CALLER' }) },
        { field: 'onUpdateCall', seq: 'c3', data: null, stub: JSON.stringify({ CallId: 'c-1' }) },
      ],
      cursor: 'c3',
      more: false,
    });
    await vi.advanceTimersByTimeAsync(MEETING_POLL_MS);
    await flush();
    expect(fetchChanges).toHaveBeenLastCalledWith({
      CallId: 'c-1',
      Since: 'c0',
      Fields: ['onAddTranscriptSegment', 'onUpdateCall'],
    });
    expect(next.mock.calls.map(([item]) => item.SegmentId || item.Full)).toEqual(['1', true]);
  });

  it('does not deliver what was journaled before a poll-mode subscription was made', async () => {
    const client = make({ mode: 'poll' });
    const first = vi.fn();
    client.subscribe('onCreateCall', {}, { next: first });
    await flush(); // the head: c0
    fetchChanges.mockResolvedValueOnce({
      items: [{ field: 'onCreateCall', seq: 'c1', data: '{"CallId":"a"}' }],
      cursor: 'c1',
      more: false,
    });
    await vi.advanceTimersByTimeAsync(LIST_POLL_MS);
    const later = vi.fn();
    client.subscribe('onCreateCall', {}, { next: later });
    // The 5-second overlap reads c1 again; the later subscriber has not seen it but it predates it.
    fetchChanges.mockResolvedValueOnce({
      items: [
        { field: 'onCreateCall', seq: 'c1', data: '{"CallId":"a"}' },
        { field: 'onCreateCall', seq: 'c2', data: '{"CallId":"b"}' },
      ],
      cursor: 'c2',
      more: false,
    });
    await vi.advanceTimersByTimeAsync(LIST_POLL_MS);
    expect(first.mock.calls.map(([i]) => i.CallId)).toEqual(['a', 'b']);
    expect(later.mock.calls.map(([i]) => i.CallId)).toEqual(['b']);
  });

  describe('after the server closes an open connection', () => {
    const closeByServer = async (client, next = vi.fn()) => {
      client.subscribe('onUpdateCall', { CallId: 'c-1' }, { next });
      await flush();
      socket().open();
      socket().frame({ type: 'ack', id: 's1', cursor: 'a0' });
      socket().drop(); // a role change closed the user's connections
      await vi.advanceTimersByTimeAsync(2000);
      expect(getToken).toHaveBeenLastCalledWith({ forceRefresh: false });
      socket().fail(); // $connect refused: the cached token is no longer accepted
      await flush();
    };

    it('reconnects once with a refreshed token, without counting the refusal, and subscribes again', async () => {
      const endSession = vi.fn();
      const client = make({ endSession });
      await closeByServer(client);
      expect(getToken).toHaveBeenLastCalledWith({ forceRefresh: true });
      expect(client.state().failures).toBe(0);
      socket().open();
      expect(socket().subscribes()).toEqual([
        { action: 'subscribe', id: 's1', field: 'onUpdateCall', args: { CallId: 'c-1' } },
      ]);
      socket().frame({ type: 'ack', id: 's1', cursor: 'a5' });
      await flush();
      expect(fetchChanges).toHaveBeenLastCalledWith({ CallId: 'c-1', Since: 'a0', Fields: ['onUpdateCall'] });
      expect(client.state().mode).toBe('websocket');
      expect(endSession).not.toHaveBeenCalled();
    });

    it('ends the session, without polling, when no refreshed token can be had', async () => {
      const endSession = vi.fn();
      const client = make({ endSession });
      client.subscribe('onUpdateCall', { CallId: 'c-1' }, {});
      await flush();
      socket().open();
      socket().drop();
      await vi.advanceTimersByTimeAsync(2000);
      const noUser = Object.assign(new Error('No signed-in user'), { name: 'NoSignedInUser' });
      getToken.mockRejectedValueOnce(noUser);
      socket().fail();
      await flush();
      expect(endSession).toHaveBeenCalledTimes(1);
      expect(client.state().subscriptions).toBe(0);
      await vi.advanceTimersByTimeAsync(WEBSOCKET_RETRY_MS * 2);
      expect(fetchChanges).not.toHaveBeenCalled();
      // No third connection: the refresh failed before one was opened.
      expect(FakeSocket.instances).toHaveLength(2);
    });

    it('ends the session, without polling, when the API refuses the refreshed token too', async () => {
      const endSession = vi.fn();
      fetchChanges.mockRejectedValue({ errors: [{ message: 'Signed out', errorType: 'SessionEnded' }] });
      const client = make({ endSession });
      await closeByServer(client);
      socket().fail(); // refused with the refreshed token as well
      await flush();
      expect(fetchChanges).toHaveBeenCalledWith({ Scope: 'list', Since: null, Fields: [] });
      expect(endSession).toHaveBeenCalledTimes(1);
      await vi.advanceTimersByTimeAsync(WEBSOCKET_RETRY_MS * 2);
      expect(client.state().mode).toBe('websocket');
      expect(FakeSocket.instances).toHaveLength(3);
    });

    it('counts a refused refreshed connection as a failure when the REST API still accepts the user', async () => {
      const endSession = vi.fn();
      const client = make({ endSession });
      await closeByServer(client);
      socket().fail();
      await flush();
      expect(endSession).not.toHaveBeenCalled();
      expect(client.state().failures).toBe(1);
    });
  });

  it('stops polling, and ends the session, when a poll finds the session ended', async () => {
    const endSession = vi.fn();
    const client = make({ mode: 'poll', endSession });
    fetchChanges.mockRejectedValue({ errors: [{ message: 'Signed out', errorType: 'SessionEnded' }] });
    client.subscribe('onCreateCall', {}, {});
    await flush();
    expect(endSession).toHaveBeenCalledTimes(1);
    const calls = fetchChanges.mock.calls.length;
    await vi.advanceTimersByTimeAsync(LIST_POLL_MS * 3);
    expect(fetchChanges.mock.calls.length).toBe(calls);
  });
});
