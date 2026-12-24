/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { beforeEach, describe, expect, it, vi } from 'vitest';

const fetchAuthSession = vi.fn();
vi.mock('aws-amplify/auth', () => ({ fetchAuthSession: (...args) => fetchAuthSession(...args) }));

const { getIdToken, resetSharedAuthSession, tokenExpiry } = await import('./auth-session');

const jwt = (payload) => `h.${btoa(JSON.stringify(payload)).replace(/=+$/, '')}.s`;

describe('auth-session', () => {
  beforeEach(() => {
    fetchAuthSession.mockReset();
    resetSharedAuthSession();
  });

  it('answers the ID token and its expiry, sharing one session request', async () => {
    let resolve;
    fetchAuthSession.mockReturnValue(
      new Promise((r) => {
        resolve = r;
      }),
    );
    const both = Promise.all([getIdToken(), getIdToken()]);
    resolve({ tokens: { idToken: { toString: () => jwt({ exp: 123 }), payload: { exp: 123 } } } });
    expect(await both).toEqual([
      { token: jwt({ exp: 123 }), exp: 123 },
      { token: jwt({ exp: 123 }), exp: 123 },
    ]);
    expect(fetchAuthSession).toHaveBeenCalledTimes(1);
  });

  it('asks for a refreshed token separately', async () => {
    fetchAuthSession.mockResolvedValue({ tokens: { idToken: { toString: () => jwt({ exp: 5 }) } } });
    expect((await getIdToken({ forceRefresh: true })).exp).toBe(5);
    expect(fetchAuthSession).toHaveBeenCalledWith({ forceRefresh: true });
  });

  it('refuses without a signed-in user', async () => {
    fetchAuthSession.mockResolvedValue({ tokens: undefined });
    await expect(getIdToken()).rejects.toThrow(/signed-in/);
  });

  it('reads the expiry of a token, or null', () => {
    expect(tokenExpiry(jwt({ exp: 42 }))).toBe(42);
    expect(tokenExpiry('not-a-token')).toBeNull();
  });
});
