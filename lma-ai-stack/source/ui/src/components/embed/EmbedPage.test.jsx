/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The embed page's URL parameters as the embedded component receives them:
 * autoStart is passed on only inside an allowed parent frame, and the request
 * for it is always passed on as autoStartRequested so the form is shown.
 */
import React from 'react';
import { render } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';
import { afterEach, describe, expect, it, vi } from 'vitest';

const framing = vi.hoisted(() => ({ allowed: false }));
const received = vi.hoisted(() => ({ params: null }));

vi.mock('../../hooks/embed-message-origin', async (importOriginal) => ({
  ...(await importOriginal()),
  isFramedByAllowedParent: () => framing.allowed,
}));
vi.mock('../../hooks/use-postmessage-auth', () => ({
  default: () => ({ isAuthenticated: false, isWaiting: false, error: null }),
}));
vi.mock('../../contexts/app', () => ({
  default: () => ({ currentCredentials: {}, currentSession: {}, user: { username: 'ana' } }),
}));
vi.mock('./ComponentSelector', () => ({
  default: ({ params }) => {
    received.params = params;
    return null;
  },
}));

// eslint-disable-next-line import/first
import EmbedPage from './EmbedPage';

const VP_URL = '/embed?component=vp-loader&meetingName=Weekly&meetingPlatform=ZOOM&meetingId=123&autoStart=true';

const renderAt = (url) =>
  render(
    <MemoryRouter initialEntries={[url]}>
      <EmbedPage />
    </MemoryRouter>,
  );

afterEach(() => {
  framing.allowed = false;
  received.params = null;
});

describe('EmbedPage autoStart', () => {
  it('auto-starts only when framed by an allowed origin', () => {
    framing.allowed = true;
    renderAt(VP_URL);
    expect(received.params).toMatchObject({ autoStart: true, autoStartRequested: true });
  });

  it('pre-fills the form without starting when opened top-level or by another parent', () => {
    renderAt(VP_URL);
    expect(received.params).toMatchObject({
      autoStart: false,
      autoStartRequested: true,
      meetingName: 'Weekly',
      meetingPlatform: 'ZOOM',
      meetingId: '123',
    });
  });

  it('does not auto-start when the URL does not ask for it, even in an allowed frame', () => {
    framing.allowed = true;
    renderAt('/embed?component=stream-audio&meetingTopic=Weekly');
    expect(received.params).toMatchObject({ autoStart: false, autoStartRequested: false });
  });
});
