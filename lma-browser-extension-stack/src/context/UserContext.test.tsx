/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// The provider's sign-in: the code it redeems at the token endpoint is
// redeemed with the verifier whose S256 challenge the sign-in sent, in the
// extension (chrome.identity) and with the panel run as a web page. Chrome's
// extension APIs and fetch are fakes.
import { act, render, waitFor } from '@testing-library/react';
import UserProvider, { useUserContext } from './UserContext';
import { CODE_VERIFIER_STORAGE_KEY, codeChallengeFor } from '../lib/oauth';

const DOMAIN = 'https://lma-example.auth.us-east-1.amazoncognito.com';
const CLIENT = 'webclient0000000000000000a';
const TOKENS = { access_token: 'a.e30.s', id_token: 'i', refresh_token: 'r' };

vi.mock('./SettingsContext', () => ({
  useSettings: () => ({ cognitoDomain: DOMAIN, clientId: CLIENT }),
}));

let context: ReturnType<typeof useUserContext>;
function Probe() {
  context = useUserContext();
  return null;
}

const tokenRequests: URLSearchParams[] = [];

beforeEach(() => {
  tokenRequests.length = 0;
  sessionStorage.clear();
  vi.stubGlobal(
    'fetch',
    vi.fn(async (_url: string, init: { body: URLSearchParams }) => {
      tokenRequests.push(new URLSearchParams(init.body));
      return { ok: true, status: 200, json: async () => TOKENS };
    }),
  );
});

afterEach(() => {
  vi.unstubAllGlobals();
  delete (global as any).chrome;
});

describe('sign-in in the extension', () => {
  it('redeems the code with the verifier of the S256 challenge it sent', async () => {
    let authorizeUrl = '';
    (global as any).chrome = {
      runtime: { id: 'extid' },
      identity: {
        launchWebAuthFlow: vi.fn(async ({ url }: { url: string }) => {
          authorizeUrl = url;
          return 'https://extid.chromiumapp.org/?code=the-code';
        }),
      },
      storage: { local: { get: (_key: string, callback: (r: object) => void) => callback({}), set: vi.fn(), remove: vi.fn() } },
    };
    render(<UserProvider><Probe /></UserProvider>);
    await act(async () => {
      await context.login();
    });
    await waitFor(() => expect(tokenRequests).toHaveLength(1));

    const sent = new URL(authorizeUrl).searchParams;
    expect(sent.get('code_challenge_method')).toBe('S256');
    expect(sent.get('redirect_uri')).toBe('https://extid.chromiumapp.org/');
    const [body] = tokenRequests;
    expect(body.get('grant_type')).toBe('authorization_code');
    expect(body.get('code')).toBe('the-code');
    expect(body.get('redirect_uri')).toBe('https://extid.chromiumapp.org/');
    const verifier = body.get('code_verifier');
    expect(verifier).toMatch(/^[A-Za-z0-9_-]{43}$/);
    expect(sent.get('code_challenge')).toBe(await codeChallengeFor(verifier as string));
  });
});

describe('sign-in with the panel run as a web page', () => {
  beforeEach(() => {
    (global as any).chrome = {};
  });

  it('keeps the verifier across the redirect and redeems the code with it once', async () => {
    render(<UserProvider><Probe /></UserProvider>);
    // The redirect to the hosted UI itself is not followed in jsdom.
    await act(async () => {
      await context.login();
    });
    const verifier = sessionStorage.getItem(CODE_VERIFIER_STORAGE_KEY);
    expect(verifier).toMatch(/^[A-Za-z0-9_-]{43}$/);

    await act(async () => {
      await context.exchangeCodeForToken('the-code', 'authorization_code');
    });
    expect(tokenRequests).toHaveLength(1);
    expect(tokenRequests[0].get('code_verifier')).toBe(verifier);
    expect(tokenRequests[0].get('redirect_uri')).toBe('http://localhost:3000/');
    expect(sessionStorage.getItem(CODE_VERIFIER_STORAGE_KEY)).toBeNull();
  });

  it('does not redeem a code for which no sign-in made a verifier', async () => {
    vi.spyOn(console, 'error').mockImplementation(() => undefined);
    render(<UserProvider><Probe /></UserProvider>);
    let redeemed = true;
    await act(async () => {
      redeemed = await context.exchangeCodeForToken('the-code', 'authorization_code');
    });
    expect(redeemed).toBe(false);
    expect(tokenRequests).toHaveLength(0);
  });
});
