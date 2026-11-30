/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, expect, it } from 'vitest';

import { participantListRequests, personOf } from './participant-list-requests';

const request = (text, extra = {}) => ({
  NotificationId: `n-${text}`,
  Category: 'meeting',
  Type: 'participant_list_request',
  Actions: [{ Label: 'Copy name and address', Kind: 'COPY', Payload: JSON.stringify({ text }) }],
  CreatedAt: '2026-11-30T10:00:00.000Z',
  UpdatedAt: '2026-11-30T10:00:00.000Z',
  ExpiresAt: null,
  ...extra,
});

describe('personOf', () => {
  it('reads a name and address, or an address alone', () => {
    expect(personOf('Bea Ruiz <Bea@Example.com>')).toEqual({ name: 'Bea Ruiz', email: 'bea@example.com' });
    expect(personOf(' cy@example.net ')).toEqual({ name: '', email: 'cy@example.net' });
  });

  it('reads nothing from text that is not a person', () => {
    expect(personOf('')).toBeNull();
    expect(personOf('no address here')).toBeNull();
    expect(personOf(undefined)).toBeNull();
  });
});

describe('participantListRequests', () => {
  it("reads each person from the meeting's request notifications, once per address", () => {
    const items = [
      request('Bea <bea@example.com>'),
      { ...request('Bea Ruiz <BEA@example.com>'), UpdatedAt: '2026-11-30T11:00:00.000Z' },
      request('cy@example.net'),
      { ...request('dee@example.org'), Type: 'summary_ready' },
    ];
    expect(participantListRequests(items)).toEqual([
      { name: 'Bea Ruiz', email: 'bea@example.com' },
      { name: '', email: 'cy@example.net' },
    ]);
  });

  it('leaves out expired notifications and ones without a readable copy action', () => {
    const now = Date.parse('2026-11-30T12:00:00.000Z');
    const items = [
      request('old@example.com', { ExpiresAt: '2026-11-30T11:59:00.000Z' }),
      request('x@example.com', { Actions: [] }),
      request('y@example.com', { Actions: [{ Label: 'Copy', Kind: 'COPY', Payload: 'not json' }] }),
      request('kept@example.com', { ExpiresAt: '2026-12-30T00:00:00.000Z' }),
    ];
    expect(participantListRequests(items, now)).toEqual([{ name: '', email: 'kept@example.com' }]);
  });

  it('answers an empty list for no notifications', () => {
    expect(participantListRequests(null)).toEqual([]);
    expect(participantListRequests(undefined)).toEqual([]);
  });
});
