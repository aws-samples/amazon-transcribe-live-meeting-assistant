/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The side panel's sign-in: an OAuth 2.0 authorization code grant against the
 * stack's Cognito hosted UI, with a PKCE (RFC 7636) S256 code challenge. Each
 * sign-in makes a new code verifier; the authorization request carries its
 * SHA-256 challenge and the token request the verifier itself, so a code can be
 * redeemed only by the sign-in that asked for it.
 */

/**
 * The redirect address of the side panel run as a web page (`npm start`). The
 * stack's web app client lists it only when it is deployed with
 * `EnableBrowserExtensionLocalSignIn=true`.
 */
export const LOCAL_REDIRECT_URI = 'http://localhost:3000/';

/** Where the code verifier of a sign-in waits while the page is redirected to the hosted UI and back. */
export const CODE_VERIFIER_STORAGE_KEY = 'lma.oauth.codeVerifier';

const SCOPE = 'email openid profile';

/** The extension's redirect address: chrome.identity's, fixed by the key in the manifest. */
export const extensionRedirectUri = (extensionId: string): string => `https://${extensionId}.chromiumapp.org/`;

/** Base64url without padding (RFC 4648 section 5), as PKCE requires. */
export const base64Url = (bytes: Uint8Array): string => {
  let binary = '';
  bytes.forEach((byte) => {
    binary += String.fromCharCode(byte);
  });
  return btoa(binary).replace(/\+/g, '-').replace(/\//g, '_').replace(/=+$/, '');
};

/** A new code verifier: 32 random bytes, which is 43 base64url characters. */
export const createCodeVerifier = (): string => base64Url(crypto.getRandomValues(new Uint8Array(32)));

/** The S256 code challenge of a verifier: base64url(SHA-256(verifier)). */
export const codeChallengeFor = async (verifier: string): Promise<string> =>
  base64Url(new Uint8Array(await crypto.subtle.digest('SHA-256', new TextEncoder().encode(verifier))));

/** The hosted UI's sign-in address for an authorization code with the given S256 challenge. */
export const authorizeUrl = (
  cognitoDomain: string,
  clientId: string,
  redirectUri: string,
  codeChallenge: string,
): string => {
  const params = new URLSearchParams({
    response_type: 'code',
    client_id: clientId,
    redirect_uri: redirectUri,
    scope: SCOPE,
    code_challenge: codeChallenge,
    code_challenge_method: 'S256',
  });
  return `${cognitoDomain}/login?${params.toString()}`;
};

/**
 * The authorization code the hosted UI redirected the page back with, or null.
 * Reading it removes it from the address (history.replaceState), so it is
 * redeemed once: a re-render, a second run of the effect that reads it, or a
 * reload of the page finds no code. Other query parameters and the fragment
 * are kept.
 */
export const takeAuthorizationCode = (location: Location, history: History): string | null => {
  const url = new URL(location.href);
  const code = url.searchParams.get('code');
  if (code === null) {
    return null;
  }
  url.searchParams.delete('code');
  history.replaceState(history.state, '', url.toString());
  return code;
};

export type TokenGrant =
  | { readonly type: 'authorization_code'; readonly code: string; readonly codeVerifier: string }
  | { readonly type: 'refresh_token'; readonly refreshToken: string };

/** The form body of a request to the token endpoint (`/oauth2/token`). */
export const tokenRequestBody = (grant: TokenGrant, clientId: string, redirectUri: string): URLSearchParams => {
  const params = new URLSearchParams();
  params.append('grant_type', grant.type);
  if (grant.type === 'authorization_code') {
    params.append('code', grant.code);
    params.append('code_verifier', grant.codeVerifier);
  } else {
    params.append('refresh_token', grant.refreshToken);
  }
  params.append('client_id', clientId);
  params.append('redirect_uri', redirectUri);
  return params;
};

/**
 * The form body of a request to the revocation endpoint (`/oauth2/revoke`),
 * which ends a refresh token and the tokens issued from it. The web app client
 * has no secret, so the client id is enough.
 */
export const revokeRequestBody = (refreshToken: string, clientId: string): URLSearchParams => {
  const params = new URLSearchParams();
  params.append('token', refreshToken);
  params.append('client_id', clientId);
  return params;
};
