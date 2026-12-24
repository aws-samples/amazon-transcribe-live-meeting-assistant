/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The embeddable Virtual Participant loader with URL parameters: it creates and
 * starts the Virtual Participant on its own only with autoStart (which EmbedPage
 * sets inside an allowed parent frame only); otherwise it shows the form,
 * pre-filled, and creates it when the user presses Create & Join.
 */
import React from 'react';
import { fireEvent, render, screen, waitFor } from '@testing-library/react';
import { beforeEach, describe, expect, it, vi } from 'vitest';

const api = vi.hoisted(() => ({ graphql: vi.fn() }));

vi.mock('../../api/client-shim', () => ({ generateClient: () => api }));
vi.mock('../../contexts/app', () => ({
  default: () => ({ currentCredentials: {}, currentSession: {}, user: { username: 'ana' } }),
}));
vi.mock('../../contexts/settings', () => ({ default: () => ({ settings: {} }) }));
vi.mock('../virtual-participant-layout/VirtualParticipantDetails', () => ({
  StatusDetails: () => null,
  ConnectionDetails: () => null,
}));

// eslint-disable-next-line import/first
import EmbedVpLoader from './EmbedVpLoader';

const URL_PARAMS = { meetingName: 'Weekly', meetingPlatform: 'ZOOM', meetingId: '123 456', meetingPassword: '' };

const mutations = () =>
  api.graphql.mock.calls.map(([request]) => request.query.match(/(mutation|query|subscription) (\w+)/)[2]);

// The implementation stays in place between tests: the status subscription is
// opened after the create resolves, which can land after a test has finished.
const respond = () =>
  api.graphql.mockImplementation((request) => {
    if (request.query.includes('subscription')) return { subscribe: () => ({ unsubscribe: vi.fn() }) };
    if (request.query.includes('CreateVirtualParticipant')) {
      return Promise.resolve({ data: { createVirtualParticipant: { id: 'vp-1', meetingName: 'Weekly' } } });
    }
    return Promise.resolve({ data: {} });
  });

beforeEach(() => {
  api.graphql.mockClear();
  respond();
});

describe('EmbedVpLoader', () => {
  it('pre-fills the form without starting when autoStart is not granted', async () => {
    render(
      <EmbedVpLoader params={{ ...URL_PARAMS, autoStart: false, autoStartRequested: true }} sendToParent={vi.fn()} />,
    );
    const button = screen.getByRole('button', { name: 'Create & Join' });
    expect(screen.getByDisplayValue('Weekly')).toBeTruthy();
    expect(screen.getByDisplayValue('123 456')).toBeTruthy();
    await new Promise((resolve) => {
      setTimeout(resolve, 1000);
    });
    expect(api.graphql).not.toHaveBeenCalled();

    fireEvent.click(button);
    await waitFor(() => expect(mutations()).toContain('StartVirtualParticipant'));
    expect(mutations()[0]).toBe('CreateVirtualParticipant');
  });

  it('shows the form for an autoStart request without meeting details', () => {
    render(<EmbedVpLoader params={{ autoStart: false, autoStartRequested: true }} sendToParent={vi.fn()} />);
    expect(screen.getByRole('button', { name: 'Create & Join' })).toBeTruthy();
  });

  it('creates and starts the Virtual Participant on load when autoStart is granted', async () => {
    render(
      <EmbedVpLoader params={{ ...URL_PARAMS, autoStart: true, autoStartRequested: true }} sendToParent={vi.fn()} />,
    );
    await waitFor(() => expect(mutations()).toContain('StartVirtualParticipant'), { timeout: 3000 });
    expect(mutations()[0]).toBe('CreateVirtualParticipant');
  });
});
