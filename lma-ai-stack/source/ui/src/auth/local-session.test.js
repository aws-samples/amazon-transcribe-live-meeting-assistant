/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import { setRuntimeConfig } from '../runtime-env';
import {
  STORAGE_KEY,
  LOCAL_CREDENTIALS,
  decodePayload,
  localAuthStatus,
  localFetchAuthSession,
  localFetchUserAttributes,
  localSignIn,
  localSignOut,
  localUser,
  reloadLocalSessionForTests,
  subscribe,
} from './local-session';
import { isLocalMode, localSettings } from './local-mode';

const b64url = (value) => btoa(JSON.stringify(value)).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
const jwt = (claims) => `${b64url({ alg: 'RS256' })}.${b64url(claims)}.sig`;
const inSeconds = (seconds) => Math.floor(Date.now() / 1000) + seconds;

const tokens = (exp = inSeconds(3600)) => ({
  idToken: jwt({
    sub: 'sub-1',
    'cognito:username': 'admin',
    email: 'admin@localhost',
    'cognito:groups': ['Admin'],
    exp,
  }),
  accessToken: jwt({ sub: 'sub-1', username: 'admin', token_use: 'access', exp }),
  refreshToken: 'refresh-1',
  username: 'admin',
});

const answering = (status, body) =>
  vi.fn(async () => ({ ok: status >= 200 && status < 300, status, json: async () => body }));

describe('the local session', () => {
  beforeEach(() => {
    window.localStorage.clear();
    reloadLocalSessionForTests();
    setRuntimeConfig({ VITE_LMA_LOCAL_MODE: 'true', VITE_LMA_LOCAL_SIGNIN_URL: 'http://127.0.0.1:8787/local' });
  });
  afterEach(() => setRuntimeConfig({}));

  it('is signed out until a sign-in succeeds', async () => {
    expect(localAuthStatus()).toBe('unauthenticated');
    expect(await localFetchAuthSession()).toEqual({ tokens: undefined, credentials: undefined });
  });

  it('signs in with the local server and hands out the tokens in the shape Amplify uses', async () => {
    const fetchImpl = answering(200, tokens());
    const changes = vi.fn();
    const unsubscribe = subscribe(changes);
    await localSignIn('admin', 'secret-password', fetchImpl);
    unsubscribe();
    expect(fetchImpl).toHaveBeenCalledWith(
      'http://127.0.0.1:8787/local/sign-in',
      expect.objectContaining({
        method: 'POST',
        body: JSON.stringify({ username: 'admin', password: 'secret-password' }),
      }),
    );
    expect(changes).toHaveBeenCalled();
    expect(localAuthStatus()).toBe('authenticated');
    const session = await localFetchAuthSession({}, fetchImpl);
    expect(session.tokens.idToken.payload['cognito:groups']).toEqual(['Admin']);
    expect(session.tokens.accessToken.payload.token_use).toBe('access');
    expect(session.tokens.accessToken.toString().split('.')).toHaveLength(3);
    expect(localUser()).toEqual({ username: 'admin', userId: 'sub-1', signInDetails: { loginId: 'admin' } });
    expect((await localFetchUserAttributes()).email).toBe('admin@localhost');
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY)).refreshToken).toBe('refresh-1');
  });

  it("reports the server's reason for a refused sign-in and stays signed out", async () => {
    await expect(
      localSignIn('admin', 'wrong', answering(401, { message: 'Incorrect username or password.' })),
    ).rejects.toThrow('Incorrect username or password.');
    expect(localAuthStatus()).toBe('unauthenticated');
  });

  it('refreshes tokens close to expiry with the refresh token', async () => {
    await localSignIn('admin', 'pw-12345678', answering(200, tokens(inSeconds(60))));
    const fresh = tokens(inSeconds(3600));
    const fetchImpl = answering(200, { idToken: fresh.idToken, accessToken: fresh.accessToken, username: 'admin' });
    const session = await localFetchAuthSession({}, fetchImpl);
    expect(fetchImpl).toHaveBeenCalledWith(
      'http://127.0.0.1:8787/local/refresh',
      expect.objectContaining({ body: JSON.stringify({ refreshToken: 'refresh-1' }) }),
    );
    expect(session.tokens.idToken.payload.exp).toBe(decodePayload(fresh.idToken).exp);
    // The refresh token is kept when the answer carries none.
    expect(JSON.parse(window.localStorage.getItem(STORAGE_KEY)).refreshToken).toBe('refresh-1');
  });

  it('signs out when the server no longer knows the refresh token', async () => {
    await localSignIn('admin', 'pw-12345678', answering(200, tokens(inSeconds(60))));
    const session = await localFetchAuthSession({ forceRefresh: true }, answering(401, { message: 'ended' }));
    expect(session.tokens).toBeUndefined();
    expect(localAuthStatus()).toBe('unauthenticated');
  });

  it('signs out locally and tells the server to forget the refresh token', async () => {
    await localSignIn('admin', 'pw-12345678', answering(200, tokens()));
    const fetchImpl = answering(200, { signedOut: true });
    await localSignOut(fetchImpl);
    expect(localAuthStatus()).toBe('unauthenticated');
    expect(window.localStorage.getItem(STORAGE_KEY)).toBeNull();
    expect(fetchImpl).toHaveBeenCalledWith('http://127.0.0.1:8787/local/sign-out', expect.anything());
  });

  it('gives the page credentials that refuse to be used', () => {
    expect(LOCAL_CREDENTIALS.local).toBe(true);
    expect(typeof LOCAL_CREDENTIALS).toBe('object');
    expect(() => LOCAL_CREDENTIALS.accessKeyId).toThrow('no AWS credentials');
    expect(() => LOCAL_CREDENTIALS.secretAccessKey).toThrow('no AWS credentials');
  });
});

describe('local mode', () => {
  afterEach(() => setRuntimeConfig({}));

  it('is on only when runtime-config.json says so', () => {
    setRuntimeConfig({});
    expect(isLocalMode()).toBe(false);
    setRuntimeConfig({ VITE_LMA_LOCAL_MODE: 'true' });
    expect(isLocalMode()).toBe(true);
  });

  it('reads the settings from runtime-config.json, and none when they are not JSON', () => {
    setRuntimeConfig({ VITE_LMA_LOCAL_SETTINGS: JSON.stringify({ WSEndpoint: 'ws://127.0.0.1:8081/api/v1/ws' }) });
    expect(localSettings().WSEndpoint).toBe('ws://127.0.0.1:8081/api/v1/ws');
    setRuntimeConfig({ VITE_LMA_LOCAL_SETTINGS: '{not json' });
    expect(localSettings()).toEqual({});
  });
});
