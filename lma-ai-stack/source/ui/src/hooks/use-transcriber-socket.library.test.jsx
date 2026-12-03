/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The hook with the real react-use-websocket (use-transcriber-socket.test.jsx
 * mocks it): the library must read `protocols` from the hook's options when it
 * constructs each socket, so the socket is created with the endpoint alone and
 * the tokens as its subprotocols.
 */
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

vi.mock('aws-amplify/auth', () => ({
  fetchAuthSession: async () => ({
    tokens: { accessToken: { toString: () => 'a.b.c' }, idToken: { toString: () => 'd.e.f' } },
  }),
}));

// eslint-disable-next-line import/first
import useTranscriberSocket, { resetTranscriberTransport } from './use-transcriber-socket';

const ENDPOINT = 'wss://transcriber.example/api/v1/ws';

describe('useTranscriberSocket with react-use-websocket', () => {
  let constructed;

  beforeEach(() => {
    resetTranscriberTransport();
    constructed = [];
    function FakeWebSocket(url, protocols) {
      constructed.push({ url, protocols });
      this.url = url;
      this.readyState = 0;
      this.send = () => {};
      this.close = () => {};
      this.addEventListener = () => {};
      this.removeEventListener = () => {};
    }
    FakeWebSocket.CONNECTING = 0;
    FakeWebSocket.OPEN = 1;
    FakeWebSocket.CLOSING = 2;
    FakeWebSocket.CLOSED = 3;
    vi.stubGlobal('WebSocket', FakeWebSocket);
  });

  afterEach(() => {
    vi.unstubAllGlobals();
  });

  it('constructs the socket with the endpoint and the tokens as subprotocols', async () => {
    const { unmount } = renderHook(() => useTranscriberSocket({ endpoint: ENDPOINT }));
    await waitFor(() => expect(constructed).toHaveLength(1));
    expect(constructed[0]).toEqual({
      url: ENDPOINT,
      protocols: ['lma-transcriber', 'lma-transcriber.access-token.a.b.c', 'lma-transcriber.id-token.d.e.f'],
    });
    unmount();
  });
});
