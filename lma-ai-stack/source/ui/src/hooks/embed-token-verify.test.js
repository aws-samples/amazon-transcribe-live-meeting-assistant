/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Token mode's check of the tokens an embedding page passes: a current access
 * token Amazon Cognito accepts, from this deployment's user pool and web app
 * client, for the user signed in to the embed, with an ID token for the same.
 */
import { describe, expect, it, vi } from 'vitest';

import { TOKEN_REFUSAL, verifyEmbedTokens } from './embed-token-verify';

const REGION = 'us-east-1';
const POOL = 'us-east-1_Pool';
const CLIENT = 'web-client';
const ISSUER = `https://cognito-idp.${REGION}.amazonaws.com/${POOL}`;
const NOW = 1_800_000_000_000;
const SUB = 'sub-signed-in';

const jwt = (payload) => `e30.${btoa(JSON.stringify(payload)).replace(/=+$/, '')}.sig`;
const access = (overrides = {}) =>
  jwt({ token_use: 'access', client_id: CLIENT, iss: ISSUER, sub: SUB, exp: NOW / 1000 + 600, ...overrides });
const id = (overrides = {}) =>
  jwt({ token_use: 'id', aud: CLIENT, iss: ISSUER, sub: SUB, exp: NOW / 1000 + 600, ...overrides });

const deployment = (overrides = {}) => ({
  region: REGION,
  userPoolId: POOL,
  clientId: CLIENT,
  getUser: vi.fn(async () => ({ Username: 'u', UserAttributes: [{ Name: 'sub', Value: SUB }] })),
  currentSub: async () => SUB,
  now: () => NOW,
  ...overrides,
});

describe('verifyEmbedTokens', () => {
  it('accepts a current sign-in of the signed-in user to this deployment', async () => {
    const d = deployment();
    await expect(verifyEmbedTokens({ idToken: id(), accessToken: access() }, d)).resolves.toBeUndefined();
    expect(d.getUser).toHaveBeenCalledWith(REGION, access(), 'amazonaws.com');
  });

  it("checks the issuer and calls Cognito with the partition's domain suffix", async () => {
    const issuer = `https://cognito-idp.cn-north-1.amazonaws.com.cn/${POOL}`;
    const tokens = { idToken: id({ iss: issuer }), accessToken: access({ iss: issuer }) };
    const d = deployment({ region: 'cn-north-1', urlSuffix: 'amazonaws.com.cn' });
    await expect(verifyEmbedTokens(tokens, d)).resolves.toBeUndefined();
    expect(d.getUser).toHaveBeenCalledWith('cn-north-1', tokens.accessToken, 'amazonaws.com.cn');
    await expect(verifyEmbedTokens(tokens, deployment({ region: 'cn-north-1' }))).rejects.toThrow(TOKEN_REFUSAL);
  });

  it.each([
    ['strings that are not tokens', { idToken: 'id', accessToken: 'access' }, {}],
    [
      'an access token Cognito refuses',
      { idToken: id(), accessToken: access() },
      {
        getUser: async () => {
          throw new Error('GetUser answered 400');
        },
      },
    ],
    ['an access token from another user pool', { idToken: id(), accessToken: access({ iss: `${ISSUER}x` }) }, {}],
    ['an access token for another app client', { idToken: id(), accessToken: access({ client_id: 'other' }) }, {}],
    ['an ID token passed as the access token', { idToken: id(), accessToken: id() }, {}],
    ['an ID token for another user', { idToken: id({ sub: 'other' }), accessToken: access() }, {}],
    ['an ID token for another app client', { idToken: id({ aud: 'other' }), accessToken: access() }, {}],
    ['an expired access token', { idToken: id(), accessToken: access({ exp: NOW / 1000 - 1 }) }, {}],
    [
      'tokens of a user other than the signed-in one',
      { idToken: id(), accessToken: access() },
      {
        currentSub: async () => 'someone-else',
      },
    ],
    [
      'a Cognito answer naming another user',
      { idToken: id(), accessToken: access() },
      {
        getUser: async () => ({ UserAttributes: [{ Name: 'sub', Value: 'other' }] }),
      },
    ],
    ['a web UI without a user pool configuration', { idToken: id(), accessToken: access() }, { userPoolId: '' }],
  ])('token_mode_refuses_tokens_that_do_not_verify: %s', async (_label, tokens, overrides) => {
    await expect(verifyEmbedTokens(tokens, deployment(overrides))).rejects.toThrow(TOKEN_REFUSAL);
  });
});
