/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The audio connection's options with the real react-use-websocket
 * (ProviderIntegrationContext.test.tsx mocks it): the library must call the URL
 * function and then read `protocols` from the options when it constructs each
 * socket, so the socket is created with the endpoint alone and the tokens as
 * its subprotocols. ProviderIntegrationContext.tsx passes the options in this
 * shape.
 */
import { useCallback, useRef } from 'react';
import { renderHook, waitFor } from '@testing-library/react';
import useWebSocket from 'react-use-websocket';
import { TranscriberConnection, resetTranscriberTransport, transcriberConnection } from './transcriber-connection';

const ENDPOINT = 'wss://transcriber.example/api/v1/ws';
const TOKENS = { access_token: 'a.b.c', id_token: 'd.e.f', refresh_token: 'g.h.i' };

describe('the transcriber connection with react-use-websocket', () => {
  let constructed: Array<{ url: string, protocols?: string[] }>;
  const original = global.WebSocket;

  beforeEach(() => {
    resetTranscriberTransport();
    constructed = [];
    function FakeWebSocket(this: any, url: string, protocols?: string[]) {
      constructed.push({ url, protocols });
      this.url = url;
      this.readyState = 0;
      this.send = () => undefined;
      this.close = () => undefined;
      this.addEventListener = () => undefined;
      this.removeEventListener = () => undefined;
    }
    Object.assign(FakeWebSocket, { CONNECTING: 0, OPEN: 1, CLOSING: 2, CLOSED: 3 });
    (global as any).WebSocket = FakeWebSocket;
  });

  afterEach(() => {
    (global as any).WebSocket = original;
  });

  test('constructs the socket with the endpoint and the tokens as subprotocols', async () => {
    const { unmount } = renderHook(() => {
      const connectionRef = useRef<TranscriberConnection | null>(null);
      // Stable, as in the provider: a new URL function reopens the socket.
      const getSocketUrl = useCallback(async () => {
        connectionRef.current = transcriberConnection(ENDPOINT, TOKENS);
        return connectionRef.current.url;
      }, []);
      return useWebSocket(getSocketUrl, {
        get protocols() {
          return connectionRef.current?.protocols;
        },
      });
    });
    await waitFor(() => expect(constructed).toHaveLength(1));
    expect(constructed[0]).toEqual({
      url: ENDPOINT,
      protocols: [
        'lma-transcriber',
        'lma-transcriber.access-token.a.b.c',
        'lma-transcriber.id-token.d.e.f',
        'lma-transcriber.refresh-token.g.h.i',
      ],
    });
    unmount();
  });
});
