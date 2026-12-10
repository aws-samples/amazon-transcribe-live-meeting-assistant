/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The origins an embed accepts messages from, and token passing's use of them:
 * the web UI's own origin and the origins of AllowedEmbedOrigins
 * (VITE_ALLOWED_EMBED_ORIGINS), of which the allowedOrigins query parameter
 * may only choose.
 */
import { act, renderHook, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

import {
  configuredEmbedOrigins,
  embedMessageOrigins,
  isAcceptedEmbedMessage,
  isConfiguredEmbedOrigin,
  isFramedByAllowedParent,
} from './embed-message-origin';
import usePostMessageAuth from './use-postmessage-auth';

const OWN = window.location.origin;
const CRM = 'https://crm.example.com';
const PORTAL = 'https://portal.example.org:8443';
const OTHER = 'https://other.example.com';
const CONFIGURED = `${CRM},${PORTAL},https://*.intranet.example.net`;

const message = (origin, data) => new MessageEvent('message', { origin, data });
const tokens = { type: 'LMA_AUTH', idToken: 'id', accessToken: 'access', refreshToken: 'refresh' };

beforeEach(() => {
  vi.stubEnv('VITE_ALLOWED_EMBED_ORIGINS', CONFIGURED);
});

afterEach(() => {
  vi.unstubAllEnvs();
});

describe('configuredEmbedOrigins', () => {
  it('is the AllowedEmbedOrigins list the UI was built with', () => {
    expect(configuredEmbedOrigins()).toEqual([CRM, PORTAL, 'https://*.intranet.example.net']);
  });

  it('is empty when AllowedEmbedOrigins is', () => {
    vi.stubEnv('VITE_ALLOWED_EMBED_ORIGINS', '');
    expect(configuredEmbedOrigins()).toEqual([]);
  });
});

describe('isConfiguredEmbedOrigin', () => {
  it('matches a listed origin exactly, port included', () => {
    expect(isConfiguredEmbedOrigin(CRM)).toBe(true);
    expect(isConfiguredEmbedOrigin(PORTAL)).toBe(true);
    expect(isConfiguredEmbedOrigin('https://portal.example.org')).toBe(false);
    expect(isConfiguredEmbedOrigin('http://crm.example.com')).toBe(false);
    expect(isConfiguredEmbedOrigin('https://crm.example.com.evil.example')).toBe(false);
  });

  it('matches a *. entry for every subdomain and not for the domain itself', () => {
    expect(isConfiguredEmbedOrigin('https://app.intranet.example.net')).toBe(true);
    expect(isConfiguredEmbedOrigin('https://a.b.intranet.example.net')).toBe(true);
    expect(isConfiguredEmbedOrigin('https://intranet.example.net')).toBe(false);
    expect(isConfiguredEmbedOrigin('https://app.intranet.example.net:8443')).toBe(false);
    expect(isConfiguredEmbedOrigin('https://appintranet.example.net')).toBe(false);
  });

  it('matches nothing that is not an origin', () => {
    expect(isConfiguredEmbedOrigin(`${CRM}/`)).toBe(false);
    expect(isConfiguredEmbedOrigin('')).toBe(false);
    expect(isConfiguredEmbedOrigin('null')).toBe(false);
  });
});

describe('embedMessageOrigins', () => {
  it('is the embed own origin when allowedOrigins is empty', () => {
    expect(embedMessageOrigins([])).toEqual([OWN]);
    expect(embedMessageOrigins()).toEqual([OWN]);
  });

  it('is the configured origins allowedOrigins names, in its order', () => {
    expect(embedMessageOrigins([PORTAL, CRM])).toEqual([PORTAL, CRM]);
    expect(embedMessageOrigins(['https://app.intranet.example.net'])).toEqual(['https://app.intranet.example.net']);
  });

  it('ignores_url_origins_outside_the_configured_list', () => {
    expect(embedMessageOrigins([OTHER, CRM])).toEqual([CRM]);
    expect(embedMessageOrigins([OTHER])).toEqual([OWN]);
    vi.stubEnv('VITE_ALLOWED_EMBED_ORIGINS', '');
    expect(embedMessageOrigins([CRM])).toEqual([OWN]);
  });
});

describe('isAcceptedEmbedMessage', () => {
  it('accepts_messages_only_from_configured_embed_origins', () => {
    expect(isAcceptedEmbedMessage(message(CRM, {}), [CRM])).toBe(true);
    expect(isAcceptedEmbedMessage(message(OWN, {}), [CRM])).toBe(false);
    expect(isAcceptedEmbedMessage(message(OTHER, {}), [OTHER])).toBe(false);
    expect(isAcceptedEmbedMessage(message(OTHER, {}), [OTHER, CRM])).toBe(false);
  });

  it('accepts only the embed own origin when allowedOrigins is empty or names no configured origin', () => {
    expect(isAcceptedEmbedMessage(message(OWN, {}), [])).toBe(true);
    expect(isAcceptedEmbedMessage(message(CRM, {}), [])).toBe(false);
    expect(isAcceptedEmbedMessage(message('', {}), [])).toBe(false);
    expect(isAcceptedEmbedMessage(message(OWN, {}), [OTHER])).toBe(true);
    expect(isAcceptedEmbedMessage(message(OTHER, {}), [OTHER])).toBe(false);
  });

  it('accepts only the embed own origin when AllowedEmbedOrigins is empty', () => {
    vi.stubEnv('VITE_ALLOWED_EMBED_ORIGINS', '');
    expect(isAcceptedEmbedMessage(message(CRM, {}), [CRM])).toBe(false);
    expect(isAcceptedEmbedMessage(message(OWN, {}), [CRM])).toBe(true);
  });
});

describe('usePostMessageAuth', () => {
  const accept = async () => {};
  const render = (allowedOrigins, verifyTokens = accept) =>
    renderHook(() => usePostMessageAuth({ enabled: true, allowedOrigins, verifyTokens }));

  it('takes tokens only from the embed own origin when allowedOrigins is empty', async () => {
    const { result } = render([]);
    act(() => window.dispatchEvent(message(CRM, tokens)));
    expect(result.current.isAuthenticated).toBe(false);
    act(() => window.dispatchEvent(message(OWN, tokens)));
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));
  });

  it('takes tokens only from a configured origin that allowedOrigins names', async () => {
    const { result } = render([CRM, OTHER]);
    act(() => window.dispatchEvent(message(OTHER, tokens)));
    act(() => window.dispatchEvent(message(OWN, tokens)));
    expect(result.current.isAuthenticated).toBe(false);
    act(() => window.dispatchEvent(message(CRM, tokens)));
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));
    expect(result.current.tokens).toEqual({ idToken: 'id', accessToken: 'access', refreshToken: 'refresh' });
  });

  it('token_mode_refuses_tokens_that_do_not_verify', async () => {
    const verifyTokens = vi.fn(async () => {
      throw new Error('The tokens are not a current sign-in to LMA of the user signed in to this embed');
    });
    const { result } = render([CRM], verifyTokens);
    act(() => window.dispatchEvent(message(CRM, tokens)));
    await waitFor(() => expect(result.current.error).toMatch(/not a current sign-in/));
    expect(verifyTokens).toHaveBeenCalledWith({ idToken: 'id', accessToken: 'access' });
    expect(result.current.isAuthenticated).toBe(false);
    expect(result.current.tokens).toBeNull();
  });

  it('keeps the outcome of the latest token message when an earlier verification finishes last', async () => {
    let releaseFirst;
    const verifyTokens = vi.fn(({ accessToken }) =>
      accessToken === 'stale'
        ? new Promise((resolve, reject) => {
            releaseFirst = () => reject(new Error('refused'));
          })
        : Promise.resolve(),
    );
    const { result } = render([CRM], verifyTokens);
    act(() => window.dispatchEvent(message(CRM, { ...tokens, accessToken: 'stale' })));
    act(() => window.dispatchEvent(message(CRM, { ...tokens, type: 'LMA_AUTH_REFRESH' })));
    await waitFor(() => expect(result.current.isAuthenticated).toBe(true));
    await act(async () => releaseFirst());
    expect(result.current.isAuthenticated).toBe(true);
    expect(result.current.error).toBeNull();
  });
});

describe('isFramedByAllowedParent', () => {
  // A window as the embed sees it: framed or top-level, with the parent named by
  // location.ancestorOrigins (Chromium, Safari) or only by document.referrer.
  const win = ({ framed = true, ancestors, referrer = '' } = {}) => {
    const self = {};
    return Object.assign(self, {
      self,
      top: framed ? {} : self,
      location: { origin: OWN, ...(ancestors ? { ancestorOrigins: ancestors } : {}) },
      document: { referrer },
    });
  };

  it('auto-starts only when framed by an allowed origin', () => {
    expect(isFramedByAllowedParent(win({ ancestors: [CRM] }))).toBe(true);
    expect(isFramedByAllowedParent(win({ ancestors: ['https://app.intranet.example.net'] }))).toBe(true);
    expect(isFramedByAllowedParent(win({ ancestors: [OWN] }))).toBe(true);
    expect(isFramedByAllowedParent(win({ ancestors: [OTHER] }))).toBe(false);
  });

  it('judges the immediate parent named by ancestorOrigins over the referrer', () => {
    expect(isFramedByAllowedParent(win({ ancestors: [OTHER], referrer: `${CRM}/page` }))).toBe(false);
  });

  it('falls back to the referrer origin where ancestorOrigins is unavailable', () => {
    expect(isFramedByAllowedParent(win({ referrer: `${CRM}/crm/deal?id=7` }))).toBe(true);
    expect(isFramedByAllowedParent(win({ referrer: `${OTHER}/page` }))).toBe(false);
  });

  it('does not auto-start when the parent origin cannot be established', () => {
    expect(isFramedByAllowedParent(win())).toBe(false);
    expect(isFramedByAllowedParent(win({ referrer: 'not a url' }))).toBe(false);
    expect(isFramedByAllowedParent(win({ ancestors: ['null'] }))).toBe(false);
  });

  it('pre-fills the form without starting when opened top-level', () => {
    expect(isFramedByAllowedParent(win({ framed: false, referrer: `${CRM}/page` }))).toBe(false);
    expect(isFramedByAllowedParent(window)).toBe(false);
  });

  it('does not auto-start in a frame when AllowedEmbedOrigins is empty, except for the own origin', () => {
    vi.stubEnv('VITE_ALLOWED_EMBED_ORIGINS', '');
    expect(isFramedByAllowedParent(win({ ancestors: [CRM] }))).toBe(false);
    expect(isFramedByAllowedParent(win({ ancestors: [OWN] }))).toBe(true);
  });
});
