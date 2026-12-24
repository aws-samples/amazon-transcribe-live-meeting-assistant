/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const subscribeSpy = vi.fn();
vi.mock('./realtime-client', () => ({
  createRealtimeClient: () => ({ subscribe: subscribeSpy, close: vi.fn() }),
}));
vi.mock('./auth-session', () => ({
  getIdToken: vi.fn(async () => ({ token: 'id-token-1', exp: 9999999999 })),
}));

const { setRuntimeConfig } = await import('../runtime-env');
const { callField, generateClient, graphql, resetRealtimeClient } = await import('./rest-client');
const { getIdToken } = await import('./auth-session');

const answer = (status, body, { raw = false } = {}) => ({
  ok: status >= 200 && status < 300,
  status,
  text: async () => (raw ? body : JSON.stringify(body)),
});

describe('rest-client', () => {
  let fetchMock;

  beforeEach(() => {
    setRuntimeConfig({
      VITE_LMA_API_URL: 'https://api.example.com/prod/',
      VITE_LMA_REALTIME_URL: 'wss://ws.example.com/live',
    });
    fetchMock = vi.fn();
    vi.stubGlobal('fetch', fetchMock);
    subscribeSpy.mockReset();
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    resetRealtimeClient();
    setRuntimeConfig({});
  });

  it('posts the root field with its arguments and the ID token, and answers in Amplify shape', async () => {
    fetchMock.mockResolvedValue(answer(200, { CallId: 'c-1', Owner: 'u', Hidden: 'x' }));
    const client = generateClient();
    const result = await client.graphql({
      query: 'query GetCall($callId: ID!) { getCall(CallId: $callId) { CallId Owner } }',
      variables: { callId: 'c-1' },
    });
    expect(result).toEqual({ data: { getCall: { CallId: 'c-1', Owner: 'u' } } });
    const [url, init] = fetchMock.mock.calls[0];
    expect(url).toBe('https://api.example.com/prod/op/getCall');
    expect(init.method).toBe('POST');
    expect(init.headers.Authorization).toBe('id-token-1');
    expect(JSON.parse(init.body)).toEqual({ arguments: { CallId: 'c-1' } });
  });

  it('sends literal arguments and defaults the document holds', async () => {
    fetchMock.mockResolvedValue(answer(200, { Calls: [] }));
    await graphql({
      query:
        'query L($s: AWSDateTime!, $n: Int = 50) ' +
        '{ listCallsDateRange(startDateTime: $s, limit: $n, x: "y") { Calls { CallId } } }',
      variables: { s: 'start' },
    });
    expect(JSON.parse(fetchMock.mock.calls[0][1].body)).toEqual({
      arguments: { startDateTime: 'start', limit: 50, x: 'y' },
    });
  });

  it("throws the API's errors as Amplify did, with the field's data null", async () => {
    fetchMock.mockResolvedValue(
      answer(403, {
        errors: [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized' }],
      }),
    );
    await expect(
      graphql({ query: 'query Q($c: ID!) { getCall(CallId: $c) { CallId } }', variables: { c: 'x' } }),
    ).rejects.toEqual({
      data: { getCall: null },
      errors: [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized' }],
    });
  });

  it('reports a gateway refusal without an errors body as HttpError with its status', async () => {
    fetchMock.mockResolvedValue(answer(504, { message: 'Endpoint request timed out' }));
    const failure = await graphql({ query: 'query { listUsers { users { username } } }' }).catch((e) => e);
    expect(failure.errors).toEqual([{ message: 'Endpoint request timed out', errorType: 'HttpError', status: 504 }]);
    fetchMock.mockResolvedValue(answer(502, '<html>bad gateway</html>', { raw: true }));
    const other = await graphql({ query: 'query { listUsers { users { username } } }' }).catch((e) => e);
    expect(other.errors[0]).toEqual({ message: 'Request failed (502)', errorType: 'HttpError', status: 502 });
  });

  it('reports a request that did not complete as NetworkError', async () => {
    fetchMock.mockRejectedValue(new TypeError('Failed to fetch'));
    const failure = await graphql({ query: 'mutation M { deleteThing { ok } }' }).catch((e) => e);
    expect(failure).toEqual({
      data: { deleteThing: null },
      errors: [{ message: 'Failed to fetch', errorType: 'NetworkError' }],
    });
  });

  it('refuses a document with several root fields before sending anything', async () => {
    const failure = await graphql({ query: 'query Q { a { x } b { y } }' }).catch((e) => e);
    expect(failure.errors[0].errorType).toBe('DocumentError');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('refuses a request without a signed-in user', async () => {
    getIdToken.mockRejectedValueOnce(new Error('No signed-in user'));
    const failure = await graphql({ query: 'query { listUsers { users { username } } }' }).catch((e) => e);
    expect(failure.errors[0].errorType).toBe('UnauthorizedException');
    expect(fetchMock).not.toHaveBeenCalled();
  });

  it('answers a subscription synchronously, reducing each message to the selection', () => {
    let observer;
    const unsubscribe = vi.fn();
    subscribeSpy.mockImplementation((field, args, obs) => {
      observer = obs;
      return unsubscribe;
    });
    const next = vi.fn();
    const handle = graphql({
      query:
        'subscription S($callId: ID, $ch: String) ' +
        '{ onAddTranscriptSegment(CallId: $callId, Channel: $ch) { SegmentId Transcript } }',
      variables: { callId: 'c-1' },
    }).subscribe({ next });
    expect(subscribeSpy).toHaveBeenCalledWith('onAddTranscriptSegment', { CallId: 'c-1' }, expect.any(Object));
    observer.next({ SegmentId: 's', Transcript: 't', Owner: 'o' });
    expect(next).toHaveBeenCalledWith({ data: { onAddTranscriptSegment: { SegmentId: 's', Transcript: 't' } } });
    handle.unsubscribe();
    expect(unsubscribe).toHaveBeenCalled();
  });

  it('reports a missing API URL', async () => {
    setRuntimeConfig({});
    vi.stubEnv('VITE_LMA_API_URL', '');
    const failure = await callField('getCall', {}).catch((e) => e);
    expect(failure.errors[0].errorType).toBe('ConfigurationError');
    vi.unstubAllEnvs();
  });
});
