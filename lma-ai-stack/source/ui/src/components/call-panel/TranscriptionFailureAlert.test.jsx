/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The alert that an uploaded meeting could not be transcribed: shown with the
 * meeting record's FailureReason, and only when it has one. The reason reaches
 * the page through getCall and onUpdateCall, and is kept when a later copy of
 * the meeting (the list query, another write) arrives without it.
 */
import React from 'react';
import { describe, it, expect } from 'vitest';
import { render, screen } from '@testing-library/react';

import TranscriptionFailureAlert, { FAILURE_HEADER } from './TranscriptionFailureAlert';
import mapCallsAttributes, { adoptMeetingCopy } from '../common/map-call-attributes';
import { mergeCallUpdate } from '../../hooks/use-calls-graphql-api';
import getCall from '../../graphql/queries/getCall';
import onUpdateCall from '../../graphql/queries/onUpdateCall';

const REASON = 'The file is not in an audio or video format Amazon Transcribe supports, or it is damaged.';

describe('TranscriptionFailureAlert', () => {
  it('says the meeting could not be transcribed, and why', () => {
    render(<TranscriptionFailureAlert failureReason={REASON} />);
    expect(screen.getByText(FAILURE_HEADER)).toBeTruthy();
    const body = screen.getByText(/not in an audio or video format/);
    expect(body.textContent).toContain(REASON);
    expect(body.textContent).toContain('no transcript');
  });

  it('shows nothing for a meeting with no reason', () => {
    const { container, rerender } = render(<TranscriptionFailureAlert />);
    expect(container.textContent).toBe('');
    rerender(<TranscriptionFailureAlert failureReason="   " />);
    expect(container.textContent).toBe('');
    expect(screen.queryByText(FAILURE_HEADER)).toBeNull();
  });

  it('cannot be dismissed, since the meeting stays without a transcript', () => {
    render(<TranscriptionFailureAlert failureReason={REASON} />);
    expect(screen.queryByRole('button', { name: /dismiss/i })).toBeNull();
  });
});

describe('the meeting record FailureReason', () => {
  it('is read by getCall and delivered by onUpdateCall', () => {
    expect(getCall).toMatch(/\bFailureReason\b/);
    expect(onUpdateCall).toMatch(/\bFailureReason\b/);
  });

  it('is mapped for the meeting page', () => {
    const [item] = mapCallsAttributes([
      { CallId: 'c1', CreatedAt: '2026-01-01T00:00:00Z', Status: 'ENDED', FailureReason: REASON },
    ]);
    expect(item.failureReason).toBe(REASON);
  });

  it('is kept when a later copy of the meeting arrives without it', () => {
    const current = { callId: 'c1', failureReason: REASON };
    expect(adoptMeetingCopy(current, { callId: 'c1', failureReason: null }).failureReason).toBe(REASON);
    expect(adoptMeetingCopy(current, { callId: 'c1' }).failureReason).toBe(REASON);
    const existing = { CallId: 'c1', FailureReason: REASON };
    expect(mergeCallUpdate(existing, { CallId: 'c1', Status: 'ENDED', FailureReason: null }).FailureReason).toBe(
      REASON,
    );
  });
});
