/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting header renders whether or not the Share control is offered, and
 * keeps rendering when that changes after the first render (the owner's rights
 * are known only once the meeting record has loaded).
 */
import React from 'react';
import { afterEach, describe, it, expect, vi } from 'vitest';
import { cleanup, render, screen } from '@testing-library/react';
import { MemoryRouter } from 'react-router-dom';

vi.mock('./MeetingDownloadMenu', () => ({ default: () => <span>Download</span> }));
vi.mock('../troubleshooting/DiagnoseButton', () => ({ default: () => null }));

// eslint-disable-next-line import/first -- after the mocks
import MeetingHeader from './MeetingHeader';

const ITEM = {
  callId: 'Weekly sync-2026-11-03-14-05-09-123',
  initiationTimeStamp: '2026-11-03T14:05:09.123Z',
  recordingStatusLabel: 'Started',
};

afterEach(cleanup);

describe('MeetingHeader share control', () => {
  it('offers Share only when the meeting can be managed', () => {
    const header = (canManage) => (
      <MemoryRouter>
        <MeetingHeader item={ITEM} cost={{}} canManage={canManage} />
      </MemoryRouter>
    );
    const { rerender } = render(header(false));
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
    rerender(header(true));
    expect(screen.getByRole('button', { name: 'Share' })).toBeTruthy();
    rerender(header(false));
    expect(screen.queryByRole('button', { name: 'Share' })).toBeNull();
  });
});
