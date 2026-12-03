/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import {
  TOKEN_PROTOCOL,
  openTranscriberSocket,
  resetTranscriberTransport,
  transcriberConnection,
  transcriberConnectionClosed,
  transcriberConnectionOpened,
  transcriberConnectionWouldRetry,
  transcriberProtocols,
  transcriberUrl,
} from './transcriber-connection';

const ACCESS = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig-_1';
const ID = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.sig-_2';
const REFRESH = 'eyJjdHkiOiJKV1QifQ.part.two.three.four';
const TOKENS = { access_token: ACCESS, id_token: ID, refresh_token: REFRESH };
const ENDPOINT = 'wss://example.cloudfront.net/api/v1/ws';

beforeEach(() => resetTranscriberTransport());

describe('the tokens as subprotocols', () => {
  test('offers lma-transcriber first, then one value per token', () => {
    expect(transcriberProtocols(TOKENS)).toEqual([
      'lma-transcriber',
      `lma-transcriber.access-token.${ACCESS}`,
      `lma-transcriber.id-token.${ID}`,
      `lma-transcriber.refresh-token.${REFRESH}`,
    ]);
    expect(TOKEN_PROTOCOL).toBe('lma-transcriber');
  });

  test('leaves out the tokens the user does not have', () => {
    expect(transcriberProtocols({ access_token: ACCESS })).toEqual(['lma-transcriber', `lma-transcriber.access-token.${ACCESS}`]);
  });

  test('gives none without an access token, or for a token that is not an HTTP token', () => {
    expect(transcriberProtocols({ id_token: ID })).toBeNull();
    expect(transcriberProtocols({ access_token: 'a b' })).toBeNull();
    expect(transcriberProtocols({ ...TOKENS, id_token: 'x,y' })).toBeNull();
    expect(transcriberProtocols({ ...TOKENS, refresh_token: 'x=' })).toBeNull();
  });

  test('builds the query string form with the tokens encoded', () => {
    expect(transcriberUrl('wss://x/api/v1/ws', { access_token: 'a b', id_token: 'i', refresh_token: 'r' }))
      .toBe('wss://x/api/v1/ws?authorization=Bearer%20a%20b&id_token=i&refresh_token=r');
  });
});

describe('choosing how to pass the tokens', () => {
  test('a connection carries no token in its URL', () => {
    const connection = transcriberConnection(ENDPOINT, TOKENS);
    expect(connection.url).toBe(ENDPOINT);
    expect(connection.viaProtocol).toBe(true);
    expect(connection.protocols?.[0]).toBe('lma-transcriber');
  });

  test('tokens that cannot be subprotocols go in the query string', () => {
    const connection = transcriberConnection(ENDPOINT, { access_token: 'a b' });
    expect(connection.protocols).toBeUndefined();
    expect(connection.url).toBe(`${ENDPOINT}?authorization=Bearer%20a%20b&id_token=&refresh_token=`);
  });

  test('after a subprotocol connection is refused before opening, the next uses the query string, and the one after the subprotocols', () => {
    const first = transcriberConnection(ENDPOINT, TOKENS);
    expect(transcriberConnectionWouldRetry(first)).toBe(true);
    expect(transcriberConnectionClosed(first)).toBe(true);

    const second = transcriberConnection(ENDPOINT, TOKENS);
    expect(second.viaProtocol).toBe(false);
    expect(second.url).toContain('authorization=Bearer%20');
    expect(transcriberConnectionWouldRetry(second)).toBe(false);
    transcriberConnectionOpened(second);
    expect(transcriberConnectionClosed(second)).toBe(false);

    expect(transcriberConnection(ENDPOINT, TOKENS).viaProtocol).toBe(true);
  });

  test('a connection that opened and later closed is not retried', () => {
    const connection = transcriberConnection(ENDPOINT, TOKENS);
    transcriberConnectionOpened(connection);
    expect(transcriberConnectionWouldRetry(connection)).toBe(false);
    expect(transcriberConnectionClosed(connection)).toBe(false);
    expect(transcriberConnection(ENDPOINT, TOKENS).viaProtocol).toBe(true);
  });

  test('a refused query string connection is not retried, and the next tries the subprotocols again', () => {
    transcriberConnectionClosed(transcriberConnection(ENDPOINT, TOKENS));
    const query = transcriberConnection(ENDPOINT, TOKENS);
    expect(transcriberConnectionClosed(query)).toBe(false);
    expect(transcriberConnection(ENDPOINT, TOKENS).viaProtocol).toBe(true);
  });
});

describe('openTranscriberSocket', () => {
  class FakeSocket {
    static all: FakeSocket[] = [];
    listeners: Record<string, Array<() => void>> = {};
    constructor(public url: string, public protocols?: string[]) { FakeSocket.all.push(this); }
    addEventListener(type: string, listener: () => void) { (this.listeners[type] ||= []).push(listener); }
    emit(type: string) { (this.listeners[type] || []).forEach((listener) => listener()); }
  }
  const WebSocketClass = FakeSocket as unknown as typeof WebSocket;

  beforeEach(() => { FakeSocket.all = []; });

  test('opens with the subprotocols, then with the query string after a refusal before opening', () => {
    const first = openTranscriberSocket(ENDPOINT, TOKENS, WebSocketClass) as unknown as FakeSocket;
    expect(first.url).toBe(ENDPOINT);
    expect(first.protocols).toEqual(transcriberProtocols(TOKENS));
    first.emit('close');

    const second = openTranscriberSocket(ENDPOINT, TOKENS, WebSocketClass) as unknown as FakeSocket;
    expect(second.protocols).toBeUndefined();
    expect(second.url).toBe(transcriberUrl(ENDPOINT, TOKENS));
    second.emit('open');
    second.emit('close');

    const third = openTranscriberSocket(ENDPOINT, TOKENS, WebSocketClass) as unknown as FakeSocket;
    expect(third.url).toBe(ENDPOINT);
  });

  test('a socket that cannot be created is reported without its URL or subprotocols', () => {
    class Throwing {
      constructor(url: string, protocols?: string[]) {
        throw new SyntaxError(`The subprotocol '${protocols?.[1]}' is invalid (${url}).`);
      }
    }
    // The whole message is fixed, so it carries no token.
    expect(() => openTranscriberSocket(ENDPOINT, TOKENS, Throwing as unknown as typeof WebSocket))
      .toThrow(/^The transcriber connection could not be created\.$/);
  });
});
