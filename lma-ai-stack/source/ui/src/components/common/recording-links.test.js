/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The recording links the server signs: an Admin's or a User's links are
 * matched by the stored link they play, reads are reused briefly, and a link
 * that stopped working is replaced by a fresh read.
 */
import { describe, it, expect, vi } from 'vitest';

const graphql = vi.hoisted(() => vi.fn());
vi.mock('../../api/client-shim', () => ({ generateClient: () => ({ graphql }) }));

// eslint-disable-next-line import/first
import getMeetingRecordingLinks from '../../graphql/queries/getMeetingRecordingLinks';
// eslint-disable-next-line import/first
import { LINKS_REUSE_MS, fetchMeetingRecordingLinks, meetingRecordingLinks } from './recording-links';

const AUDIO = 'https://bucket.s3.us-east-1.amazonaws.com/lma-audio-recordings/m.wav';
const VIDEO = 'https://bucket.s3.us-east-1.amazonaws.com/lma-video-recordings/m_2026.mp4';
const link = (kind, stored, signed) => ({ Kind: kind, SessionNumber: 1, RecordingUrl: stored, Url: signed });

describe('a meeting’s recording links', () => {
  it('gives the signed link of the recording a stored link names', async () => {
    const fetchLinks = vi
      .fn()
      .mockResolvedValue([link('AUDIO', AUDIO, 'https://s/a?1'), link('VIDEO', VIDEO, 'https://s/v?1')]);
    const links = meetingRecordingLinks('m', { fetchLinks });
    expect(await links.sign(VIDEO)).toBe('https://s/v?1');
    expect(await links.sign(AUDIO)).toBe('https://s/a?1');
    // One read serves both requests.
    expect(fetchLinks).toHaveBeenCalledTimes(1);
    expect(fetchLinks).toHaveBeenCalledWith('m');
  });

  it('reads again once the read is old, and at once when asked for a fresh link', async () => {
    let now = 0;
    const fetchLinks = vi
      .fn()
      .mockResolvedValueOnce([link('AUDIO', AUDIO, 'https://s/a?first')])
      .mockResolvedValueOnce([link('AUDIO', AUDIO, 'https://s/a?second')])
      .mockResolvedValueOnce([link('AUDIO', AUDIO, 'https://s/a?third')]);
    const links = meetingRecordingLinks('m', { fetchLinks, now: () => now });
    expect(await links.sign(AUDIO)).toBe('https://s/a?first');
    now += 1000;
    expect(await links.sign(AUDIO)).toBe('https://s/a?first');
    // A link that stopped working (a media error or a 403) is replaced at once.
    expect(await links.sign(AUDIO, { fresh: true })).toBe('https://s/a?second');
    now += LINKS_REUSE_MS + 1;
    expect(await links.sign(AUDIO)).toBe('https://s/a?third');
    expect(fetchLinks).toHaveBeenCalledTimes(3);
  });

  it('refuses a recording the server does not give, and reads again after a failed read', async () => {
    const fetchLinks = vi
      .fn()
      .mockRejectedValueOnce(new Error('Unauthorized'))
      .mockResolvedValueOnce([link('AUDIO', AUDIO, 'https://s/a')]);
    const links = meetingRecordingLinks('m', { fetchLinks });
    await expect(links.sign(AUDIO)).rejects.toThrow('Unauthorized');
    await expect(links.sign(VIDEO)).rejects.toThrow('no longer available');
    expect(fetchLinks).toHaveBeenCalledTimes(2);
  });

  it('reads the links through getMeetingRecordingLinks for the meeting', async () => {
    graphql.mockResolvedValueOnce({ data: { getMeetingRecordingLinks: [link('AUDIO', AUDIO, 'https://s/a')] } });
    expect(await fetchMeetingRecordingLinks('Stream Audio - 2026-11-28')).toHaveLength(1);
    expect(graphql).toHaveBeenCalledWith({
      query: getMeetingRecordingLinks,
      variables: { CallId: 'Stream Audio - 2026-11-28' },
    });
    graphql.mockResolvedValueOnce({ data: { getMeetingRecordingLinks: null } });
    expect(await fetchMeetingRecordingLinks('m')).toEqual([]);
  });
});
