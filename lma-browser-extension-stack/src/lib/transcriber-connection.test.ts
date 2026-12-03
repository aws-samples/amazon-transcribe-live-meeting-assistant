/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import type { Mock } from 'vitest';
import {
  SUPPORT_CACHE_MS,
  TOKEN_PROTOCOL,
  TokenProtocolSupport,
  capabilitiesUrl,
  openTranscriberSocket,
  prepareTranscriberConnection,
  resetTokenProtocolSupport,
  supportFromResponse,
  tokenProtocolSupport,
  transcriberConnection,
  transcriberProtocols,
  transcriberUrl,
} from './transcriber-connection';

const ACCESS = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig-_1';
const ID = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ5In0.sig-_2';
const REFRESH = 'eyJjdHkiOiJKV1QifQ.part.two.three.four';
const TOKENS = { access_token: ACCESS, id_token: ID, refresh_token: REFRESH };
const ENDPOINT = 'wss://example.cloudfront.net/api/v1/ws';

beforeEach(() => resetTokenProtocolSupport());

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

describe('the capabilities document', () => {
  test('is beside the WebSocket path, over HTTPS, without the query string', () => {
    expect(capabilitiesUrl(ENDPOINT)).toBe('https://example.cloudfront.net/api/v1/capabilities');
    expect(capabilitiesUrl('wss://x/api/v1/ws?a=1#f')).toBe('https://x/api/v1/capabilities');
    expect(capabilitiesUrl('ws://localhost:8080/api/v1/ws')).toBe('http://localhost:8080/api/v1/capabilities');
    expect(capabilitiesUrl('https://x/api/v1/ws')).toBeNull();
    expect(capabilitiesUrl('not a url')).toBeNull();
  });

  test('a 200 naming lma-transcriber is support, and only a 401 is its absence', () => {
    expect(supportFromResponse(200, { tokenProtocol: 'lma-transcriber' })).toBe('supported');
    expect(supportFromResponse(401, null)).toBe('unsupported');
  });

  test('a response that a transcriber reading subprotocols could also give is not an answer', () => {
    // A rate limit, a server or CloudFront error, a refusal by something in
    // front of it, and a 200 that is not the document.
    for (const status of [0, 403, 404, 408, 429, 500, 502, 503, 504]) {
      expect(supportFromResponse(status, null)).toBe('unknown');
    }
    expect(supportFromResponse(200, null)).toBe('unknown');
    expect(supportFromResponse(200, { tokenProtocol: 'other' })).toBe('unknown');
    expect(supportFromResponse(200, '<html>')).toBe('unknown');
  });
});

const respond = (status: number, body?: unknown) => vi.fn(async () => ({
  status,
  json: async () => {
    if (body === undefined) throw new SyntaxError('not JSON');
    return body;
  },
})) as unknown as typeof fetch & Mock;

describe('tokenProtocolSupport', () => {
  test('asks without a token or credentials, and bypasses the HTTP cache', async () => {
    const fetchImpl = respond(200, { tokenProtocol: 'lma-transcriber' });
    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl })).resolves.toBe('supported');
    const [url, init] = fetchImpl.mock.calls[0] as unknown as [string, RequestInit];
    expect(url).toBe('https://example.cloudfront.net/api/v1/capabilities');
    expect(init).toMatchObject({ method: 'GET', cache: 'no-store', credentials: 'omit' });
    expect(init.headers).toBeUndefined();
  });

  test('keeps an answer for a while, then asks again', async () => {
    let clock = 1000;
    const fetchImpl = respond(401);
    const options = { fetchImpl, now: () => clock };
    await expect(tokenProtocolSupport(ENDPOINT, options)).resolves.toBe('unsupported');
    clock += SUPPORT_CACHE_MS - 1;
    await expect(tokenProtocolSupport(ENDPOINT, options)).resolves.toBe('unsupported');
    expect(fetchImpl).toHaveBeenCalledTimes(1);
    clock += 1;
    await tokenProtocolSupport(ENDPOINT, options);
    expect(fetchImpl).toHaveBeenCalledTimes(2);
  });

  test('a network error, a timeout or a server error is not an answer, and is asked again', async () => {
    const failing = vi.fn(async () => { throw new TypeError('Failed to fetch'); }) as unknown as typeof fetch & Mock;
    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl: failing })).resolves.toBe('unknown');
    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl: failing })).resolves.toBe('unknown');
    expect(failing).toHaveBeenCalledTimes(2);

    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl: respond(502) })).resolves.toBe('unknown');
    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl: respond(429) })).resolves.toBe('unknown');
    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl: respond(200) })).resolves.toBe('unknown');

    const hanging = ((_url: string, init: RequestInit) => new Promise((_resolve, reject) => {
      init.signal?.addEventListener('abort', () => reject(new Error('aborted')));
    })) as unknown as typeof fetch;
    await expect(tokenProtocolSupport(ENDPOINT, { fetchImpl: hanging, timeoutMs: 5 })).resolves.toBe('unknown');
  });
});

describe('choosing how to pass the tokens', () => {
  test('a transcriber that reads subprotocols, or one that gave no answer, gets them as subprotocols', () => {
    for (const support of ['supported', 'unknown'] as TokenProtocolSupport[]) {
      const connection = transcriberConnection(ENDPOINT, TOKENS, support);
      expect(connection.url).toBe(ENDPOINT);
      expect(connection.protocols).toEqual(transcriberProtocols(TOKENS));
    }
  });

  test('only a transcriber that answered that it does not read them gets the query string', () => {
    const connection = transcriberConnection(ENDPOINT, TOKENS, 'unsupported');
    expect(connection.protocols).toBeUndefined();
    expect(connection.url).toBe(transcriberUrl(ENDPOINT, TOKENS));
  });

  test('a token that cannot be a subprotocol is not put in the URL', () => {
    const connection = transcriberConnection(ENDPOINT, { access_token: 'a b' }, 'supported');
    expect(connection.url).toBe(ENDPOINT);
    expect(connection.protocols).toEqual(['lma-transcriber']);
  });

  test('asks the transcriber before choosing', async () => {
    const checkSupport = vi.fn(async () => 'unsupported' as TokenProtocolSupport);
    const connection = await prepareTranscriberConnection(ENDPOINT, TOKENS, checkSupport);
    expect(checkSupport).toHaveBeenCalledWith(ENDPOINT);
    expect(connection.url).toBe(transcriberUrl(ENDPOINT, TOKENS));
  });
});

describe('openTranscriberSocket', () => {
  class FakeSocket {
    static all: FakeSocket[] = [];
    constructor(public url: string, public protocols?: string[]) { FakeSocket.all.push(this); }
  }
  const WebSocketClass = FakeSocket as unknown as typeof WebSocket;

  beforeEach(() => { FakeSocket.all = []; });

  test('connections that fail before opening are each opened with the subprotocols again', async () => {
    // A transcriber that reads subprotocols but refuses, rate limits or drops
    // the connection: every connection still carries no token in its URL.
    const checkSupport = async (): Promise<TokenProtocolSupport> => 'supported';
    await openTranscriberSocket(ENDPOINT, TOKENS, WebSocketClass, checkSupport);
    await openTranscriberSocket(ENDPOINT, TOKENS, WebSocketClass, checkSupport);
    await openTranscriberSocket(ENDPOINT, TOKENS, WebSocketClass, checkSupport);
    expect(FakeSocket.all.map((socket) => socket.url)).toEqual([ENDPOINT, ENDPOINT, ENDPOINT]);
    expect(FakeSocket.all.every((socket) => socket.protocols?.[0] === 'lma-transcriber')).toBe(true);
  });

  test('a capability check that gets no answer keeps the tokens out of the URL', async () => {
    const fetchImpl = respond(503);
    const socket = await openTranscriberSocket(
      ENDPOINT, TOKENS, WebSocketClass, (endpoint) => tokenProtocolSupport(endpoint, { fetchImpl }),
    ) as unknown as FakeSocket;
    expect(socket.url).toBe(ENDPOINT);
    expect(socket.protocols).toEqual(transcriberProtocols(TOKENS));
  });

  test('a transcriber that answered 401 to the capability check gets the query string', async () => {
    const fetchImpl = respond(401);
    const socket = await openTranscriberSocket(
      ENDPOINT, TOKENS, WebSocketClass, (endpoint) => tokenProtocolSupport(endpoint, { fetchImpl }),
    ) as unknown as FakeSocket;
    expect(socket.protocols).toBeUndefined();
    expect(socket.url).toBe(transcriberUrl(ENDPOINT, TOKENS));
  });

  test('a socket that cannot be created is reported without its URL or subprotocols', async () => {
    class Throwing {
      constructor(url: string, protocols?: string[]) {
        throw new SyntaxError(`The subprotocol '${protocols?.[1]}' is invalid (${url}).`);
      }
    }
    // The whole message is fixed, so it carries no token.
    await expect(openTranscriberSocket(
      ENDPOINT, TOKENS, Throwing as unknown as typeof WebSocket, async () => 'supported',
    )).rejects.toThrow(/^The transcriber connection could not be created\.$/);
  });
});
