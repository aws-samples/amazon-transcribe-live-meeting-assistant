/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting player: which element it plays, its chapter marks, its
 * controls, a seek asked for before the recording has loaded, and what it
 * tells the page about where it is.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import React, { createRef } from 'react';
import { describe, it, expect, vi, beforeAll, afterEach } from 'vitest';
import { act, render, screen, fireEvent, waitFor } from '@testing-library/react';

import { installMediaElementStub, loadMedia } from './media-element-stub';
import { createPlaybackStore } from './playback-store';

// eslint-disable-next-line import/first
import MeetingPlayer, { EARLY_RETRY_DELAYS_MS } from './MeetingPlayer';
// eslint-disable-next-line import/first
import { meetingRecordingLinks } from '../common/recording-links';

const CHAPTERS = [
  { seconds: 0, label: '00:00', title: 'Welcome' },
  { seconds: 300, label: '05:00', title: 'Budget review' },
];

beforeAll(installMediaElementStub);

const renderPlayer = async (props = {}) => {
  const controllerRef = createRef();
  const store = createPlaybackStore();
  const sign = vi.fn().mockResolvedValue('https://signed.example/recording');
  const view = render(
    <MeetingPlayer
      kind="video"
      url="https://bucket.s3.us-east-1.amazonaws.com/v.mp4"
      chapters={CHAPTERS}
      store={store}
      controllerRef={controllerRef}
      sign={sign}
      // eslint-disable-next-line react/jsx-props-no-spreading
      {...props}
    />,
  );
  const media = view.container.querySelector('video, audio');
  await waitFor(() => expect(media.getAttribute('src')).toBe('https://signed.example/recording'));
  return { ...view, media, store, controllerRef, sign };
};

describe('MeetingPlayer', () => {
  it('plays the video in a video element, and the audio in an audio element', async () => {
    const { media, unmount } = await renderPlayer();
    expect(media.tagName).toBe('VIDEO');
    unmount();
    const audio = await renderPlayer({ kind: 'audio' });
    expect(audio.media.tagName).toBe('AUDIO');
    expect(screen.queryByRole('button', { name: 'Full screen' })).toBeNull();
  });

  it('names every control', async () => {
    const { media } = await renderPlayer();
    loadMedia(media, 600);
    expect(screen.getByRole('button', { name: 'Play' })).toBeTruthy();
    expect(screen.getByRole('slider', { name: 'Seek' })).toBeTruthy();
    expect(screen.getByRole('button', { name: /Playback speed, 1x/ })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Mute' })).toBeTruthy();
    expect(screen.getByRole('button', { name: 'Full screen' })).toBeTruthy();
  });

  it('marks the chapters on the seek bar at their share of the recording, titled', async () => {
    const { media } = await renderPlayer();
    loadMedia(media, 600);
    const markers = screen.getAllByTestId('meeting-player-marker');
    expect(markers.map((m) => m.style.left)).toEqual(['0%', '50%']);
    expect(markers[1].getAttribute('aria-label')).toBe('Chapter at 05:00: Budget review');
    expect(markers[1].textContent).toContain('Budget review');
  });

  it('marks each screen share as a dot of its own, named as a screen share, apart from the chapters', async () => {
    const shares = [
      { FrameId: '0000060000-a', Timestamp: 60, VideoOffset: 60, Title: 'Q3 budget' },
      { FrameId: '0000120000-b', Timestamp: 120, VideoOffset: 120, Title: null },
      { FrameId: '0000420000-c', Timestamp: 420, VideoOffset: 420, Title: 'Hiring plan' },
    ];
    const { media } = await renderPlayer({ screenShares: shares });
    loadMedia(media, 600);
    const dots = screen.getAllByTestId('meeting-player-share-marker');
    expect(dots.map((m) => m.style.left)).toEqual(['10%', '20%', '70%']);
    expect(dots.map((m) => m.getAttribute('aria-label'))).toEqual([
      'Screen share at 1:00: Q3 budget',
      'Screen share at 2:00',
      'Screen share at 7:00: Hiring plan',
    ]);
    expect(dots[0].textContent).toContain('Screen share: Q3 budget');
    expect(dots[0].className).toContain('meeting-player-marker-share');
    const chapterMarks = screen.getAllByTestId('meeting-player-marker');
    expect(chapterMarks[1].textContent).toContain('Chapter: Budget review');
    expect(chapterMarks[1].className).toContain('meeting-player-marker-chapter');
    // The legend says what each kind is and how many there are.
    expect(screen.getByTestId('meeting-player-legend').textContent).toBe('2 chapters3 screen shares');
  });

  it('plays from a screen share mark when it is clicked', async () => {
    const shares = [{ FrameId: '0000060000-a', Timestamp: 60, VideoOffset: 75, Title: 'Q3 budget' }];
    const { media } = await renderPlayer({ screenShares: shares });
    loadMedia(media, 600);
    fireEvent.click(screen.getByRole('button', { name: 'Screen share at 1:00: Q3 budget' }));
    expect(media.currentTime).toBe(75);
    expect(media.paused).toBe(false);
  });

  it('shows no legend when there are no marks', async () => {
    const { media } = await renderPlayer({ chapters: [] });
    loadMedia(media, 600);
    expect(screen.queryByTestId('meeting-player-legend')).toBeNull();
  });

  it('places the marks on the recording clock', async () => {
    const { media } = await renderPlayer({ clock: { anchors: [{ transcript: 0, recording: 60 }] } });
    loadMedia(media, 600);
    expect(screen.getAllByTestId('meeting-player-marker').map((m) => m.style.left)).toEqual(['10%', '60%']);
  });

  it('plays from a chapter mark when it is clicked', async () => {
    const { media } = await renderPlayer();
    loadMedia(media, 600);
    fireEvent.click(screen.getByRole('button', { name: 'Chapter at 05:00: Budget review' }));
    expect(media.currentTime).toBe(300);
    expect(media.paused).toBe(false);
    expect(screen.getByTestId('meeting-player-chapter').textContent).toBe('Chapter: Budget review');
  });

  it('keeps a seek asked for before the recording has loaded, and applies it once it has', async () => {
    const { media, controllerRef } = await renderPlayer();
    act(() => controllerRef.current.seek(120, { play: true }));
    expect(media.currentTime).toBe(0);
    loadMedia(media, 600);
    expect(media.currentTime).toBe(120);
    expect(media.paused).toBe(false);
  });

  it('moves without playing when asked to, and pauses a recording that was playing', async () => {
    const { media, controllerRef } = await renderPlayer();
    loadMedia(media, 600);
    act(() => controllerRef.current.seek(10, { play: true }));
    act(() => controllerRef.current.seek(42, { play: false }));
    expect(media.currentTime).toBe(42);
    expect(media.paused).toBe(true);
  });

  it('tells the page where it is on the transcript clock', async () => {
    const { media, controllerRef, store } = await renderPlayer({
      clock: { anchors: [{ transcript: 100, recording: 130 }] },
    });
    expect(store.get().engaged).toBe(false);
    loadMedia(media, 600);
    act(() => controllerRef.current.seek(160, { play: true }));
    expect(store.get()).toMatchObject({ seconds: 130, playing: true, engaged: true, seekCount: 1 });
    act(() => controllerRef.current.toggle());
    expect(store.get().playing).toBe(false);
  });

  it('moves by a number of seconds, within the recording', async () => {
    const { media, controllerRef } = await renderPlayer();
    loadMedia(media, 600);
    act(() => controllerRef.current.seek(3, {}));
    act(() => controllerRef.current.nudge(-5));
    expect(media.currentTime).toBe(0);
    act(() => controllerRef.current.nudge(5));
    expect(media.currentTime).toBe(5);
  });

  it('plays and pauses from its button', async () => {
    const { media } = await renderPlayer();
    loadMedia(media, 600);
    fireEvent.click(screen.getByRole('button', { name: 'Play' }));
    expect(media.paused).toBe(false);
    fireEvent.click(screen.getByRole('button', { name: 'Pause' }));
    expect(media.paused).toBe(true);
  });

  it('offers the other recording when the meeting has both', async () => {
    const onSwitch = vi.fn();
    await renderPlayer({ alternative: 'audio', onSwitch });
    fireEvent.click(screen.getByRole('button', { name: 'Audio only' }));
    expect(onSwitch).toHaveBeenCalledWith('audio');
  });

  it('signs the link again when the recording stops loading, and carries on from the same place', async () => {
    const { media, sign } = await renderPlayer();
    loadMedia(media, 600);
    // eslint-disable-next-line no-param-reassign
    media.currentTime = 200;
    sign.mockResolvedValueOnce('https://signed.example/renewed');
    fireEvent(media, new Event('error'));
    await waitFor(() => expect(media.getAttribute('src')).toBe('https://signed.example/renewed'));
    expect(sign).toHaveBeenCalledTimes(2);
    expect(sign).toHaveBeenLastCalledWith('https://bucket.s3.us-east-1.amazonaws.com/v.mp4', { fresh: true });
    loadMedia(media, 600);
    expect(media.currentTime).toBe(200);
  });

  it('asks the server for a fresh link when its link has lapsed, and plays on from the same place', async () => {
    const stored = 'https://bucket.s3.us-east-1.amazonaws.com/lma-video-recordings/m.mp4';
    const fetchLinks = vi
      .fn()
      .mockResolvedValueOnce([{ Kind: 'VIDEO', RecordingUrl: stored, Url: 'https://signed.example/first' }])
      .mockResolvedValueOnce([{ Kind: 'VIDEO', RecordingUrl: stored, Url: 'https://signed.example/fresh' }]);
    // The page's reader, as CallPanel makes it; a read is reused for half a minute.
    const { sign } = meetingRecordingLinks('m', { fetchLinks });
    const view = render(<MeetingPlayer kind="video" url={stored} sign={sign} />);
    const media = view.container.querySelector('video');
    await waitFor(() => expect(media.getAttribute('src')).toBe('https://signed.example/first'));
    loadMedia(media, 3600);
    // eslint-disable-next-line no-param-reassign
    media.currentTime = 1800;
    // A range request after the link lapsed fails (S3 answers 403), which the element reports as an error.
    fireEvent(media, new Event('error'));
    await waitFor(() => expect(media.getAttribute('src')).toBe('https://signed.example/fresh'));
    expect(fetchLinks).toHaveBeenCalledTimes(2);
    expect(fetchLinks).toHaveBeenCalledWith('m');
    loadMedia(media, 3600);
    expect(media.currentTime).toBe(1800);
    expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
  });

  describe('a recording that cannot be read yet', () => {
    afterEach(() => {
      vi.useRealTimers();
    });

    const fail = (media) => fireEvent(media, new Event('error'));
    const wait = (ms) =>
      act(async () => {
        await vi.advanceTimersByTimeAsync(ms);
      });

    it('tries again after a short wait, with a fresh link each time, and plays once it loads', async () => {
      const { media, sign } = await renderPlayer();
      vi.useFakeTimers();
      sign.mockResolvedValueOnce('https://signed.example/second').mockResolvedValueOnce('https://signed.example/third');
      fail(media);
      expect(screen.getByTestId('meeting-player-waiting')).toBeTruthy();
      await wait(EARLY_RETRY_DELAYS_MS[0] - 1);
      expect(sign).toHaveBeenCalledTimes(1);
      await wait(1);
      expect(sign).toHaveBeenCalledTimes(2);
      expect(sign).toHaveBeenLastCalledWith('https://bucket.s3.us-east-1.amazonaws.com/v.mp4', { fresh: true });
      expect(media.getAttribute('src')).toBe('https://signed.example/second');
      fail(media);
      await wait(EARLY_RETRY_DELAYS_MS[1]);
      expect(sign).toHaveBeenCalledTimes(3);
      expect(media.getAttribute('src')).toBe('https://signed.example/third');
      loadMedia(media, 600);
      expect(screen.queryByTestId('meeting-player-waiting')).toBeNull();
      expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
      fireEvent.click(screen.getByRole('button', { name: 'Play' }));
      expect(media.paused).toBe(false);
    });

    it('reloads the element when the fresh link is the same as the last one', async () => {
      const { media, sign } = await renderPlayer();
      vi.useFakeTimers();
      const load = vi.spyOn(media, 'load');
      fail(media);
      await wait(EARLY_RETRY_DELAYS_MS[0]);
      expect(sign).toHaveBeenCalledTimes(2);
      expect(load).toHaveBeenCalledTimes(1);
    });

    it('gives up once the waits are used up, after a bounded number of tries', async () => {
      const { media, sign } = await renderPlayer();
      vi.useFakeTimers();
      sign.mockImplementation(async () => `https://signed.example/${sign.mock.calls.length}`);
      await EARLY_RETRY_DELAYS_MS.reduce(async (previous, delay) => {
        await previous;
        fail(media);
        expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
        await wait(delay);
      }, Promise.resolve());
      expect(sign).toHaveBeenCalledTimes(EARLY_RETRY_DELAYS_MS.length + 1);
      fail(media);
      expect(screen.getByText('The recording could not be loaded.')).toBeTruthy();
      await wait(60 * 1000);
      expect(sign).toHaveBeenCalledTimes(EARLY_RETRY_DELAYS_MS.length + 1);
      // The waits add up to about a minute and a half.
      const total = EARLY_RETRY_DELAYS_MS.reduce((sum, delay) => sum + delay, 0);
      expect(total).toBeGreaterThanOrEqual(60 * 1000);
      expect(total).toBeLessThanOrEqual(120 * 1000);
    });

    it('says at once that a recording the browser cannot decode could not be loaded', async () => {
      const { media, sign } = await renderPlayer();
      vi.useFakeTimers();
      Object.defineProperty(media, 'error', { configurable: true, value: { code: 3 } });
      fail(media);
      expect(screen.getByText('The recording could not be loaded.')).toBeTruthy();
      await wait(EARLY_RETRY_DELAYS_MS[0]);
      expect(sign).toHaveBeenCalledTimes(1);
    });

    it('keeps a failed fresh link for an earlier recording from failing the next one', async () => {
      const { media, sign, rerender } = await renderPlayer();
      vi.useFakeTimers();
      let reject;
      sign.mockImplementationOnce(
        () =>
          new Promise((resolveLink, rejectLink) => {
            reject = rejectLink;
          }),
      );
      fail(media);
      await wait(EARLY_RETRY_DELAYS_MS[0]);
      expect(sign).toHaveBeenCalledTimes(2);
      rerender(
        <MeetingPlayer
          kind="video"
          url="https://bucket.s3.us-east-1.amazonaws.com/other.mp4"
          chapters={CHAPTERS}
          sign={sign}
        />,
      );
      await act(async () => {
        reject(new Error('expired'));
      });
      expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
    });

    it('does not try again once the player has moved to another recording', async () => {
      const { media, sign, rerender } = await renderPlayer();
      vi.useFakeTimers();
      fail(media);
      rerender(
        <MeetingPlayer
          kind="video"
          url="https://bucket.s3.us-east-1.amazonaws.com/other.mp4"
          chapters={CHAPTERS}
          sign={sign}
        />,
      );
      await wait(EARLY_RETRY_DELAYS_MS[0]);
      expect(sign.mock.calls.map(([url]) => url)).toEqual([
        'https://bucket.s3.us-east-1.amazonaws.com/v.mp4',
        'https://bucket.s3.us-east-1.amazonaws.com/other.mp4',
      ]);
    });

    it('fails at once on a second error within a minute of signing, once the recording has loaded', async () => {
      const { media, sign } = await renderPlayer();
      loadMedia(media, 600);
      sign.mockResolvedValueOnce('https://signed.example/renewed');
      fail(media);
      await waitFor(() => expect(media.getAttribute('src')).toBe('https://signed.example/renewed'));
      fail(media);
      expect(screen.getByText('The recording could not be loaded.')).toBeTruthy();
      expect(sign).toHaveBeenCalledTimes(2);
    });
  });

  describe('a video the browser cannot decode, with an audio recording beside it', () => {
    const undecodable = (media) => {
      Object.defineProperty(media, 'error', { configurable: true, value: { code: 3 } });
      fireEvent(media, new Event('error'));
    };

    it('tells the page, rather than failing, when the video cannot be decoded before it loads', async () => {
      const onUndecodable = vi.fn();
      const { media, sign } = await renderPlayer({ alternative: 'audio', onUndecodable });
      undecodable(media);
      expect(onUndecodable).toHaveBeenCalledWith(null);
      expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
      expect(sign).toHaveBeenCalledTimes(1);
    });

    it('passes on a seek asked for before the video loaded', async () => {
      const onUndecodable = vi.fn();
      const { media, controllerRef } = await renderPlayer({ alternative: 'audio', onUndecodable });
      act(() => controllerRef.current.seek(42, { play: true }));
      undecodable(media);
      expect(onUndecodable).toHaveBeenCalledWith({ seconds: 42, playing: true });
    });

    it('tells the page where it was playing when the video stops decoding part of the way through', async () => {
      const onUndecodable = vi.fn();
      const { media, sign } = await renderPlayer({ alternative: 'audio', onUndecodable });
      loadMedia(media, 600);
      act(() => {
        media.play();
        // eslint-disable-next-line no-param-reassign
        media.currentTime = 33;
      });
      undecodable(media);
      expect(onUndecodable).toHaveBeenCalledWith({ seconds: 33, playing: true });
      expect(screen.queryByText('The recording could not be loaded.')).toBeNull();
      // A fresh link would not decode any better: none is asked for.
      expect(sign).toHaveBeenCalledTimes(1);
    });

    it('says the recording could not be loaded when there is no audio recording to play', async () => {
      const onUndecodable = vi.fn();
      const { media } = await renderPlayer({ onUndecodable });
      undecodable(media);
      expect(onUndecodable).not.toHaveBeenCalled();
      expect(screen.getByText('The recording could not be loaded.')).toBeTruthy();
    });

    it('keeps signing a fresh link for an error that is not a decoding one', async () => {
      const onUndecodable = vi.fn();
      const { media, sign } = await renderPlayer({ alternative: 'audio', onUndecodable });
      loadMedia(media, 600);
      sign.mockResolvedValueOnce('https://signed.example/renewed');
      Object.defineProperty(media, 'error', { configurable: true, value: { code: 2 } });
      fireEvent(media, new Event('error'));
      await waitFor(() => expect(media.getAttribute('src')).toBe('https://signed.example/renewed'));
      expect(onUndecodable).not.toHaveBeenCalled();
    });
  });

  it('says so when the recording cannot be loaded', async () => {
    render(
      <MeetingPlayer kind="audio" url="https://b.s3.us-east-1.amazonaws.com/a.wav" sign={() => Promise.reject()} />,
    );
    expect(await screen.findByText('The recording could not be loaded.')).toBeTruthy();
  });
});

describe("the player's colours", () => {
  const css = readFileSync(resolve(__dirname, 'MeetingPlayer.css'), 'utf8').replace(/\/\*[\s\S]*?\*\//g, '');
  const block = (selector) => {
    const start = css.indexOf(`${selector} {`);
    return css.slice(start, css.indexOf('}', start));
  };
  const variables = (text) => [...text.matchAll(/(--meeting-player-[a-z-]+):/g)].map((m) => m[1]);

  it('are set again for the dark mode, every one of them', () => {
    const light = variables(block('.meeting-player'));
    expect(light).toContain('--meeting-player-bg');
    expect(variables(block('.awsui-dark-mode .meeting-player')).sort()).toEqual([...light].sort());
  });

  it('are taken from those variables, the video frame apart', () => {
    const declarations = css
      .split('}')
      .filter((rule) => !rule.includes('.meeting-player-video'))
      .flatMap((rule) => rule.split(/[;{]/))
      .map((line) => line.trim())
      .filter((line) => /^(background|color|border|outline)[a-z-]*:/.test(line));
    const literal = declarations.filter((line) => /#[0-9a-f]{3,6}\b/i.test(line));
    expect(literal).toEqual([]);
  });
});
