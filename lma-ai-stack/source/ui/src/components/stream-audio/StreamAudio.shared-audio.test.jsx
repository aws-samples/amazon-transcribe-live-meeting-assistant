/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Starting Stream Audio with a share that has no audio track (the share
 * picker's audio switch left off): the page says so and sends no START, so no
 * meeting is created; with an audio track it streams as before.
 */
import React from 'react';
import { act, fireEvent, render, screen, waitFor } from '@testing-library/react';
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest';

const socket = vi.hoisted(() => ({ options: null }));

vi.mock('react-use-websocket', () => ({
  default: (url, options) => {
    socket.options = options;
    return { sendMessage: vi.fn() };
  },
}));
vi.mock('../../api/client-shim', () => ({
  generateClient: () => ({ graphql: vi.fn().mockResolvedValue({ data: {} }) }),
}));
vi.mock('aws-amplify/auth', () => ({
  fetchUserAttributes: vi.fn().mockResolvedValue({}),
  fetchAuthSession: vi.fn().mockResolvedValue({}),
}));
vi.mock('../../contexts/app', () => ({
  default: () => ({
    currentSession: { tokens: { accessToken: 'access', idToken: 'id' } },
    user: { username: 'ana' },
    authState: 'authenticated',
  }),
}));
vi.mock('../../contexts/settings', () => ({
  default: () => ({ settings: { WSEndpoint: 'wss://transcriber.example/api/v1/ws', recordingDisclaimer: 'OK?' } }),
}));

// eslint-disable-next-line import/first
import StreamAudio, { NO_SHARED_AUDIO } from './StreamAudio';

const node = () => ({ connect: vi.fn(), disconnect: vi.fn() });
const stream = (audioTracks, stop = vi.fn()) => ({
  getVideoTracks: () => [],
  getAudioTracks: () => audioTracks,
  getTracks: () => [{ stop }],
});
function FakeAudioContext() {
  return {
    sampleRate: 16000,
    audioWorklet: { addModule: vi.fn().mockResolvedValue(undefined) },
    createMediaStreamSource: () => node(),
    createChannelSplitter: () => node(),
    createChannelMerger: () => node(),
    close: vi.fn(),
  };
}
function FakeWorkletNode() {
  return { port: { postMessage: vi.fn(), close: vi.fn() }, connect: vi.fn(), disconnect: vi.fn() };
}

const openSocket = () => {
  const target = {
    sent: [],
    send(message) {
      this.sent.push(typeof message === 'string' ? JSON.parse(message) : 'audio');
    },
  };
  act(() => socket.options.onOpen({ target }));
  return target;
};
const startFrame = (target) => target.sent.find((f) => f.callEvent === 'START');

describe('StreamAudio: a share without audio', () => {
  beforeEach(() => {
    vi.stubGlobal('AudioContext', FakeAudioContext);
    vi.stubGlobal('AudioWorkletNode', FakeWorkletNode);
    vi.spyOn(window, 'confirm').mockReturnValue(true);
    vi.spyOn(window, 'alert').mockImplementation(() => undefined);
    Object.defineProperty(window.navigator, 'mediaDevices', {
      configurable: true,
      value: {
        getDisplayMedia: vi.fn(),
        getUserMedia: vi.fn().mockResolvedValue(stream([{ enabled: true }])),
      },
    });
  });

  afterEach(() => {
    vi.unstubAllGlobals();
    vi.restoreAllMocks();
  });

  it('says the share has no audio, stops the share and sends no START', async () => {
    const stop = vi.fn();
    window.navigator.mediaDevices.getDisplayMedia.mockResolvedValue(stream([], stop));
    render(<StreamAudio mode="stream" />);
    const target = openSocket();
    fireEvent.click(screen.getByRole('button', { name: 'Start Streaming' }));

    expect(await screen.findByText(NO_SHARED_AUDIO)).toBeTruthy();
    expect(startFrame(target)).toBeUndefined();
    expect(stop).toHaveBeenCalled();
    // The microphone is not asked for, and no generic alert is shown.
    expect(window.navigator.mediaDevices.getUserMedia).not.toHaveBeenCalled();
    expect(window.alert).not.toHaveBeenCalled();
    expect(screen.getByRole('button', { name: 'Start Streaming' })).toBeTruthy();
  });

  it('asks the picker to offer system audio, and streams a share that has audio', async () => {
    window.navigator.mediaDevices.getDisplayMedia.mockResolvedValue(stream([{ enabled: true }]));
    render(<StreamAudio mode="stream" />);
    const target = openSocket();
    fireEvent.click(screen.getByRole('button', { name: 'Start Streaming' }));

    await waitFor(() => expect(startFrame(target)).toBeTruthy());
    expect(window.navigator.mediaDevices.getDisplayMedia).toHaveBeenCalledWith(
      expect.objectContaining({ audio: true, systemAudio: 'include' }),
    );
    expect(screen.queryByText(NO_SHARED_AUDIO)).toBeNull();
  });
});
