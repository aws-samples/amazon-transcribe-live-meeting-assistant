/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// The side panel's PKCE sign-in: the code challenge is S256 of the verifier,
// the authorization request carries the challenge and the token request the
// verifier.
import {
  LOCAL_REDIRECT_URI,
  authorizeUrl,
  base64Url,
  codeChallengeFor,
  createCodeVerifier,
  extensionRedirectUri,
  revokeRequestBody,
  takeAuthorizationCode,
  tokenRequestBody,
} from './oauth';

const DOMAIN = 'https://lma-example.auth.us-east-1.amazoncognito.com';
const CLIENT = 'webclient0000000000000000a';

describe('PKCE code verifier and challenge', () => {
  it('derives the S256 challenge of the RFC 7636 example verifier', async () => {
    // RFC 7636, Appendix B.
    expect(await codeChallengeFor('dBjftJeZ4CVP-mB92K27uhbUJU1p1r_wW1gFWFOEjXk')).toBe(
      'E9Melhoa2OwvFrEMTJguCHaoeK1t8URWbuGJSstw-cM',
    );
  });

  it('makes a new 43-character base64url verifier for each sign-in', () => {
    const first = createCodeVerifier();
    const second = createCodeVerifier();
    expect(first).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(second).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(first).not.toBe(second);
  });

  it('encodes base64url without padding', () => {
    expect(base64Url(new Uint8Array([0xfb, 0xff]))).toBe('-_8');
  });
});

describe('authorization request', () => {
  it('carries an S256 code challenge', () => {
    const url = new URL(authorizeUrl(DOMAIN, CLIENT, extensionRedirectUri('abc'), 'the-challenge'));
    expect(`${url.origin}${url.pathname}`).toBe(`${DOMAIN}/login`);
    expect(url.searchParams.get('response_type')).toBe('code');
    expect(url.searchParams.get('client_id')).toBe(CLIENT);
    expect(url.searchParams.get('redirect_uri')).toBe('https://abc.chromiumapp.org/');
    expect(url.searchParams.get('scope')).toBe('email openid profile');
    expect(url.searchParams.get('code_challenge')).toBe('the-challenge');
    expect(url.searchParams.get('code_challenge_method')).toBe('S256');
  });

  it('names the local address only as the local redirect', () => {
    expect(LOCAL_REDIRECT_URI).toBe('http://localhost:3000/');
    expect(extensionRedirectUri('abc')).toBe('https://abc.chromiumapp.org/');
  });
});

describe('token request', () => {
  it('redeems an authorization code with its code verifier', () => {
    const body = tokenRequestBody(
      { type: 'authorization_code', code: 'the-code', codeVerifier: 'the-verifier' },
      CLIENT,
      LOCAL_REDIRECT_URI,
    );
    expect(Object.fromEntries(body)).toEqual({
      grant_type: 'authorization_code',
      code: 'the-code',
      code_verifier: 'the-verifier',
      client_id: CLIENT,
      redirect_uri: LOCAL_REDIRECT_URI,
    });
  });

  it('refreshes with the refresh token and no verifier', () => {
    const body = tokenRequestBody({ type: 'refresh_token', refreshToken: 'the-refresh' }, CLIENT, LOCAL_REDIRECT_URI);
    expect(body.get('grant_type')).toBe('refresh_token');
    expect(body.get('refresh_token')).toBe('the-refresh');
    expect(body.has('code_verifier')).toBe(false);
  });
});

describe('the authorization code in the address', () => {
  afterEach(() => {
    window.history.replaceState(null, '', '/');
  });

  it('is answered once and removed from the address, keeping other parameters and the fragment', () => {
    window.history.replaceState(null, '', '/index.html?code=the-code&other=1#panel');
    expect(takeAuthorizationCode(window.location, window.history)).toBe('the-code');
    expect(window.location.search).toBe('?other=1');
    expect(window.location.hash).toBe('#panel');
    expect(takeAuthorizationCode(window.location, window.history)).toBeNull();
  });

  it('leaves an address without a code as it is', () => {
    window.history.replaceState(null, '', '/index.html?other=1');
    const replaceState = vi.spyOn(window.history, 'replaceState');
    expect(takeAuthorizationCode(window.location, window.history)).toBeNull();
    expect(replaceState).not.toHaveBeenCalled();
    replaceState.mockRestore();
  });
});

describe('revokeRequestBody', () => {
  it('names the refresh token and the client, and nothing else', () => {
    const body = revokeRequestBody('the-refresh-token', 'client123');
    expect([...body.keys()].sort()).toEqual(['client_id', 'token']);
    expect(body.get('token')).toBe('the-refresh-token');
    expect(body.get('client_id')).toBe('client123');
  });
});
