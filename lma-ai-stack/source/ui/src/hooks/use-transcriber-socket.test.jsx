/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { act, renderHook } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const socket = vi.hoisted(() => ({ url: null, options: null }));
const auth = vi.hoisted(() => ({ fetchAuthSession: null }));

vi.mock('react-use-websocket', () => ({
  default: (url, options) => {
    socket.url = url;
    socket.options = options;
    return { sendMessage: vi.fn() };
  },
}));
vi.mock('aws-amplify/auth', () => ({ fetchAuthSession: (...args) => auth.fetchAuthSession(...args) }));

// eslint-disable-next-line import/first
import useTranscriberSocket, {
  openTranscriberSocket,
  reconnectInterval,
  transcriberProtocols,
} from './use-transcriber-socket';

const ENDPOINT = 'wss://transcriber.example/api/v1/ws';
const session = (access, id) => ({
  tokens: { accessToken: { toString: () => access }, idToken: { toString: () => id } },
});

describe('useTranscriberSocket', () => {
  beforeEach(() => {
    socket.url = null;
    socket.options = null;
    auth.fetchAuthSession = vi.fn();
  });

  it('fetches a session for every connection, so a reconnect presents current tokens', async () => {
    auth.fetchAuthSession
      .mockResolvedValueOnce(session('access-1', 'id-1'))
      .mockResolvedValueOnce(session('access-2', 'id-2'));
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('stale', 'stale') }));
    expect(await socket.url()).toBe(ENDPOINT);
    expect(socket.options.protocols).toEqual(transcriberProtocols('access-1', 'id-1'));
    expect(await socket.url()).toBe(ENDPOINT);
    expect(socket.options.protocols).toEqual(transcriberProtocols('access-2', 'id-2'));
  });

  it('offers the tokens as subprotocols, so the upgrade URL carries none', async () => {
    auth.fetchAuthSession.mockResolvedValue(session('a.b.c', 'd.e.f'));
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('x', 'y') }));
    const url = await socket.url();
    expect(url).toBe(ENDPOINT);
    expect(url).not.toContain('a.b.c');
    expect(socket.options.protocols).toEqual([
      'lma-transcriber',
      'lma-transcriber.access-token.a.b.c',
      'lma-transcriber.id-token.d.e.f',
    ]);
  });

  it('never puts the tokens in the URL after a connection that closed before opening', async () => {
    // A connection can fail before it opens for reasons a transcriber that
    // reads subprotocols also gives: an expired token, a rate limit, a dropped
    // network, a 502 from CloudFront. None of them moves the tokens to the URL.
    auth.fetchAuthSession.mockResolvedValue(session('access', 'id'));
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('x', 'y') }));
    const expectSubprotocols = async () => {
      const url = await socket.url();
      expect(url).toBe(ENDPOINT);
      expect(url).not.toContain('access');
      expect(socket.options.protocols).toEqual(transcriberProtocols('access', 'id'));
    };
    await expectSubprotocols();
    act(() => socket.options.onClose({ target: {}, code: 1006 }));
    await expectSubprotocols();
    act(() => socket.options.onClose({ target: {}, code: 1006 }));
    await expectSubprotocols();
    act(() => socket.options.onClose({ target: {}, code: 1011 }));
    await expectSubprotocols();
  });

  it('keeps using subprotocols after a connection offering them opened', async () => {
    auth.fetchAuthSession.mockResolvedValue(session('access', 'id'));
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('x', 'y') }));
    await socket.url();
    act(() => socket.options.onOpen({ target: { send: vi.fn() } }));
    act(() => socket.options.onClose({ target: {}, code: 1006 }));
    expect(await socket.url()).toBe(ENDPOINT);
    expect(socket.options.protocols).toEqual(transcriberProtocols('access', 'id'));
  });

  it('offers no token subprotocol for a token that is not a valid subprotocol value', () => {
    expect(transcriberProtocols('has space', 'id')).toBeNull();
    expect(transcriberProtocols('access', 'id,comma')).toBeNull();
    expect(transcriberProtocols('', 'id')).toBeNull();
    expect(transcriberProtocols('access', '')).toEqual(['lma-transcriber', 'lma-transcriber.access-token.access']);
  });

  it('connects to the bare endpoint, offering only lma-transcriber, when there is no usable token', async () => {
    auth.fetchAuthSession.mockResolvedValue(session('has space', 'id'));
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('x', 'y') }));
    expect(await socket.url()).toBe(ENDPOINT);
    expect(socket.options.protocols).toEqual(['lma-transcriber']);
  });

  it('opens a separate socket (the screen video) with the endpoint and the subprotocols only', () => {
    const constructed = [];
    function FakeWebSocket(url, protocols) {
      constructed.push({ url, protocols });
    }
    openTranscriberSocket(ENDPOINT, 'a.b.c', 'd.e.f', FakeWebSocket);
    openTranscriberSocket(ENDPOINT, '', '', FakeWebSocket);
    expect(constructed).toEqual([
      {
        url: ENDPOINT,
        protocols: ['lma-transcriber', 'lma-transcriber.access-token.a.b.c', 'lma-transcriber.id-token.d.e.f'],
      },
      { url: ENDPOINT, protocols: ['lma-transcriber'] },
    ]);
  });

  it("uses the app's session when one cannot be fetched", async () => {
    auth.fetchAuthSession.mockRejectedValue(new Error('offline'));
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('cached', 'cached-id') }));
    expect(await socket.url()).toBe(ENDPOINT);
    expect(socket.options.protocols).toEqual(transcriberProtocols('cached', 'cached-id'));
  });

  it('keeps tokens out of the query parameters, whose change would reopen the socket', () => {
    renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, session: session('a', 'b') }));
    expect(socket.options.queryParams).toBeUndefined();
    expect(socket.options.shouldReconnect()).toBe(true);
  });

  it('does not connect without an endpoint', () => {
    renderHook(() => useTranscriberSocket({ endpoint: undefined }));
    expect(socket.url).toBeNull();
  });

  it('retries after 1, 2 and 4 seconds, then every 5', () => {
    expect([0, 1, 2, 3, 10].map(reconnectInterval)).toEqual([1000, 2000, 4000, 5000, 5000]);
  });

  it("sends the meeting's START on a reconnect before the page's own open frames", () => {
    const pageOpen = vi.fn((event) => event.target.send(JSON.stringify({ callEvent: 'CONSENT_SETTINGS' })));
    const { result } = renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT, onOpen: pageOpen }));
    const first = {
      sent: [],
      send(data) {
        this.sent.push(data);
      },
    };
    act(() => socket.options.onOpen({ target: first }));
    result.current.begin({ callEvent: 'START', callId: 'm1', samplingRate: 16000 });
    act(() => socket.options.onClose({ target: first, code: 1006 }));

    const second = {
      sent: [],
      send(data) {
        this.sent.push(data);
      },
    };
    act(() => socket.options.onOpen({ target: second }));
    expect(second.sent.map((f) => JSON.parse(f).callEvent)).toEqual(['START', 'CONSENT_SETTINGS']);
    expect(JSON.parse(second.sent[0]).callId).toBe('m1');
    expect(pageOpen).toHaveBeenCalledTimes(2);
  });
});
