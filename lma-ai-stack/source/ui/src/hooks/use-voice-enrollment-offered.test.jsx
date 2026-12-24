/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { renderHook, waitFor } from '@testing-library/react';
import { afterEach, describe, expect, it, vi } from 'vitest';

const { graphqlMock } = vi.hoisted(() => ({ graphqlMock: vi.fn() }));
vi.mock('../api/client-shim', () => ({ generateClient: () => ({ graphql: graphqlMock }) }));
vi.mock('aws-amplify/utils', () => ({
  ConsoleLogger: class {
    debug() {} // eslint-disable-line class-methods-use-this
  },
}));

/* eslint-disable import/first */
import useVoiceEnrollmentOffered, { resetVoiceEnrollmentOffered } from './use-voice-enrollment-offered';
/* eslint-enable import/first */

afterEach(() => {
  graphqlMock.mockReset();
  resetVoiceEnrollmentOffered();
});

describe('useVoiceEnrollmentOffered', () => {
  it('is true where voiceEnrollmentTerms answers', async () => {
    graphqlMock.mockResolvedValue({ data: { voiceEnrollmentTerms: { Success: true } } });
    const { result } = renderHook(() => useVoiceEnrollmentOffered());
    expect(result.current).toBe(false);
    await waitFor(() => expect(result.current).toBe(true));
  });

  it('is false where the field answers null, as it does with voice enrollment off', async () => {
    graphqlMock.mockResolvedValue({ data: { voiceEnrollmentTerms: null } });
    const { result } = renderHook(() => useVoiceEnrollmentOffered());
    await waitFor(() => expect(graphqlMock).toHaveBeenCalledTimes(1));
    await Promise.resolve();
    expect(result.current).toBe(false);
  });

  it('reads once for every page that asks', async () => {
    graphqlMock.mockResolvedValue({ data: { voiceEnrollmentTerms: { Success: true } } });
    const first = renderHook(() => useVoiceEnrollmentOffered());
    await waitFor(() => expect(first.result.current).toBe(true));
    const second = renderHook(() => useVoiceEnrollmentOffered());
    await waitFor(() => expect(second.result.current).toBe(true));
    expect(graphqlMock).toHaveBeenCalledTimes(1);
  });

  it('is false when the read fails, and reads again for the next page', async () => {
    graphqlMock.mockRejectedValueOnce(new Error('network'));
    const first = renderHook(() => useVoiceEnrollmentOffered());
    await waitFor(() => expect(graphqlMock).toHaveBeenCalledTimes(1));
    expect(first.result.current).toBe(false);
    graphqlMock.mockResolvedValue({ data: { voiceEnrollmentTerms: { Success: true } } });
    const second = renderHook(() => useVoiceEnrollmentOffered());
    await waitFor(() => expect(second.result.current).toBe(true));
    expect(graphqlMock).toHaveBeenCalledTimes(2);
  });
});
