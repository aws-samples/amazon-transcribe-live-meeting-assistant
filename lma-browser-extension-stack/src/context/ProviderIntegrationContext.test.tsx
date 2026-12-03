/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// The provider's wiring of the consent step to the transcriber: what START,
// SPEAKER_CHANGE, END and CONSENT_OBJECTION carry, and when no END is sent; and
// of the screen video, from the recorder's messages to the video connection.
// The sockets (react-use-websocket, WebSocket) and Chrome's extension APIs are
// fakes.
import React from 'react';
import { act, render, waitFor } from '@testing-library/react';
import IntegrationProvider, { useIntegration } from './ProviderIntegrationContext';
import { resetTokenProtocolSupport } from '../lib/transcriber-connection';

const socket: { sent: any[], options: any, url: any } = { sent: [], options: null, url: null };
const capabilities: { status: number, requests: string[] } = { status: 200, requests: [] };

vi.mock('react-use-websocket', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-use-websocket')>();
  return {
    ...actual,
    default: (url: any, options: any) => {
      socket.url = url;
      socket.options = options;
      return {
        sendMessage: (message: any) => socket.sent.push(message),
        readyState: actual.ReadyState.OPEN,
        getWebSocket: () => ({ close: () => undefined }),
      };
    },
  };
});

vi.mock('./SettingsContext', () => ({
  useSettings: () => ({
    wssEndpoint: 'wss://transcriber.example/api/v1/ws',
    graphqlEndpoint: 'https://api.example/graphql',
    recordingMessage: 'LMA is recording.',
    stopRecordingMessage: 'LMA stopped recording.',
  }),
}));

const USER = { access_token: 'access', id_token: 'id', refresh_token: 'refresh' };
vi.mock('./UserContext', () => ({
  useUserContext: () => ({ user: USER, checkTokenExpired: async () => false, login: () => undefined }),
}));

type Listener = (request: any, sender: any, sendResponse: any) => unknown;
let listeners: Listener[] = [];
const runtimeMessages: any[] = [];
// What the provider sends to the recorder in a tab, as [tabId, message].
const tabMessages: [number, any][] = [];

// The video connections the provider opens (lib/panel-video.ts).
class FakeVideoSocket {
  static opened: FakeVideoSocket[] = [];
  url: string;
  sent: any[] = [];
  binaryType = '';
  onopen: (() => void) | null = null;
  onclose: ((event: { code: number, reason?: string }) => void) | null = null;
  onmessage: ((event: { data: any }) => void) | null = null;
  onerror: (() => void) | null = null;
  protocols?: string[];
  listeners: Array<[string, () => void]> = [];
  constructor(url: string, protocols?: string[]) {
    this.url = url;
    this.protocols = protocols;
    FakeVideoSocket.opened.push(this);
  }
  addEventListener(type: string, listener: () => void) { this.listeners.push([type, listener]); }
  send(data: any) { this.sent.push(data); }
  close(code?: number) { setTimeout(() => this.onclose?.({ code: code ?? 1000 }), 0); }
}

beforeEach(() => {
  socket.sent = [];
  socket.options = null;
  socket.url = null;
  resetTokenProtocolSupport();
  // The transcriber's capabilities document (lib/transcriber-connection.ts).
  capabilities.status = 200;
  capabilities.requests = [];
  (global as any).fetch = async (url: string) => {
    capabilities.requests.push(url);
    return { status: capabilities.status, json: async () => ({ tokenProtocol: 'lma-transcriber' }) };
  };
  listeners = [];
  runtimeMessages.length = 0;
  tabMessages.length = 0;
  FakeVideoSocket.opened = [];
  (global as any).WebSocket = FakeVideoSocket;
  (global as any).chrome = {
    runtime: {
      sendMessage: (message: any) => { runtimeMessages.push(message); },
      onMessage: {
        addListener: (listener: Listener) => { listeners.push(listener); },
        removeListener: (listener: Listener) => { listeners = listeners.filter((l) => l !== listener); },
      },
    },
    tabs: {
      query: async () => [{ id: 7, url: 'https://zoom.us/wc/1' }],
      sendMessage: async (tabId: number, message: any) => { tabMessages.push([tabId, message]); return {}; },
      onActivated: { addListener: () => undefined, removeListener: () => undefined },
    },
  };
  window.alert = vi.fn();
});

const frames = () => socket.sent.filter((m) => typeof m === 'string').map((m) => JSON.parse(m));
const ofEvent = (event: string) => frames().filter((f) => f.callEvent === event);

// The recorder in the captured tab reports its sampling rate once capture runs;
// the provider sends START then.
const fromRecorder = async (request: any) => {
  await act(async () => {
    await Promise.all(listeners.map((listener) => listener(request, { tab: { id: 7, url: 'https://zoom.us/wc/1' } }, () => undefined)));
  });
};

let integration: ReturnType<typeof useIntegration>;
const Probe = () => {
  integration = useIntegration();
  return null;
};

const renderProvider = () => render(<IntegrationProvider><Probe /></IntegrationProvider>);

const NOTIFY_CONSENT = { mode: 'notify', noticeText: 'This meeting is recorded.', noticeConfirmed: true };

const startCapture = async (consent?: Record<string, unknown>, video = false) => {
  await act(async () => {
    await integration.startTranscription(USER, 'Ana', 'Weekly', undefined, consent, video);
  });
  await fromRecorder({ action: 'SamplingRate', samplingRate: 16000 });
  await waitFor(() => expect(integration.isTranscribing).toBe(true));
};

test('START carries the consent step the panel gave', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  const [start] = ofEvent('START');
  expect(start).toMatchObject({ clientType: 'BROWSER_EXTENSION', localSpeakerName: 'Ana', samplingRate: 16000 });
  expect(start.consent).toEqual(NOTIFY_CONSENT);
});

test('START without a consent step sends mode off, so an opt-in deployment can refuse it', async () => {
  renderProvider();
  await startCapture(undefined);
  const [start] = ofEvent('START');
  expect(start.consent).toMatchObject({ mode: 'off' });
});

test('SPEAKER_CHANGE and END leave the consent step out', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  await fromRecorder({ action: 'ActiveSpeakerChange', active_speaker: 'Bo' });
  const [change] = ofEvent('SPEAKER_CHANGE');
  expect(change.activeSpeaker).toBe('Bo');
  expect(change).not.toHaveProperty('consent');
  act(() => integration.stopTranscription());
  const ends = ofEvent('END');
  expect(ends).toHaveLength(1);
  expect(ends[0]).not.toHaveProperty('consent');
});

test('Participant objected sends CONSENT_OBJECTION and no END', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  act(() => integration.reportObjection('Bo'));
  expect(ofEvent('CONSENT_OBJECTION')).toEqual([{ callEvent: 'CONSENT_OBJECTION', participantName: 'Bo', source: 'voice' }]);
  expect(ofEvent('END')).toHaveLength(0);
  expect(runtimeMessages).toContainEqual({ action: 'StopTranscription' });
  await waitFor(() => expect(integration.isTranscribing).toBe(false));
  expect(integration.consentFrame).toMatchObject({ status: 'objected', captureAllowed: false });
});

test('no END is sent after the transcriber stops capture for the meeting\'s consent', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  act(() => {
    socket.options.onMessage({ data: JSON.stringify({ event: 'CONSENT_STATE', mode: 'notify', status: 'objected', captureAllowed: false }) });
  });
  await waitFor(() => expect(integration.consentFrame).toMatchObject({ captureAllowed: false }));
  // The transcriber closes the connection next.
  act(() => socket.options.onClose({ code: 1008 }));
  await waitFor(() => expect(integration.isTranscribing).toBe(false));
  expect(ofEvent('END')).toHaveLength(0);
});

test('a capture that ends normally sends END once', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  act(() => {
    socket.options.onMessage({ data: JSON.stringify({ event: 'CONSENT_STATE', mode: 'notify', status: 'notified', captureAllowed: true }) });
  });
  act(() => integration.stopTranscription());
  await waitFor(() => expect(integration.isTranscribing).toBe(false));
  expect(ofEvent('END')).toHaveLength(1);
});

// ── screen video ───────────────────────────────────────────────────────────

const videoJson = (ws: FakeVideoSocket) => ws.sent.filter((m) => typeof m === 'string').map((m) => JSON.parse(m));
const videoChunks = (ws: FakeVideoSocket) => ws.sent.filter((m) => typeof m !== 'string').map((m) => Array.from(new Uint8Array(m)));
const chunk = (bytes: number[]) => ({ action: 'VideoChunk', data: `data:video/webm;base64,${btoa(String.fromCharCode(...bytes))}` });

test('screen video: START_VIDEO with the chunks, VIDEO_STARTED, a resumed connection, then END_VIDEO', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT, true);
  const [start] = ofEvent('START');
  // Outside opt-in the video starts with START: the captured tab's recorder is told.
  expect(tabMessages).toContainEqual([7, { action: 'StartVideo' }]);

  await fromRecorder({ action: 'VideoStarted' });
  await waitFor(() => expect(integration.videoState.status).toBe('on'));
  await fromRecorder(chunk([0, 0, 0, 8]));
  await waitFor(() => expect(FakeVideoSocket.opened).toHaveLength(1));
  const first = FakeVideoSocket.opened[0];
  // The tokens are offered as subprotocols, with none in the URL.
  expect(first.url).toBe('wss://transcriber.example/api/v1/ws');
  expect(first.protocols).toContain('lma-transcriber.access-token.access');
  act(() => first.onopen?.());
  expect(videoJson(first)).toEqual([
    expect.objectContaining({ callEvent: 'START_VIDEO', callId: start.callId, handlesRefusal: true }),
  ]);
  expect(videoJson(first)[0]).not.toHaveProperty('videoResume');
  expect(videoChunks(first)).toEqual([[0, 0, 0, 8]]);

  // The transcriber made a session for the stream; then the connection drops,
  // and a chunk is recorded while it is down.
  act(() => first.onmessage?.({ data: JSON.stringify({ event: 'VIDEO_STARTED', callId: start.callId }) }));
  act(() => first.onclose?.({ code: 1006 }));
  await fromRecorder(chunk([1, 2, 3, 4]));
  await waitFor(() => expect(FakeVideoSocket.opened).toHaveLength(2), { timeout: 3000 });
  const second = FakeVideoSocket.opened[1];
  act(() => second.onopen?.());
  // It resumes that session, with only what was recorded meanwhile.
  expect(videoJson(second)[0]).toMatchObject({ callEvent: 'START_VIDEO', callId: start.callId, videoResume: true });
  expect(videoChunks(second)).toEqual([[1, 2, 3, 4]]);

  // Stop video: the recorder stops, and its last chunk is followed by END_VIDEO.
  act(() => integration.stopVideo());
  expect(tabMessages).toContainEqual([7, { action: 'StopVideo' }]);
  await fromRecorder(chunk([5, 6]));
  await fromRecorder({ action: 'VideoStopped', reason: 'stopped' });
  expect(videoChunks(second)).toEqual([[1, 2, 3, 4], [5, 6]]);
  expect(videoJson(second).at(-1)).toEqual({ callEvent: 'END_VIDEO', callId: start.callId });
  await waitFor(() => expect(integration.videoState.status).toBe('stopped'));
  // The audio goes on until the capture is stopped.
  expect(ofEvent('END')).toHaveLength(0);
  act(() => integration.stopTranscription());
  expect(ofEvent('END')).toHaveLength(1);
});

test('screen video: a message from the recorder in another tab is ignored', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT, true);
  await act(async () => {
    await Promise.all(listeners.map((listener) => listener({ action: 'VideoStarted' }, { tab: { id: 8 } }, () => undefined)));
  });
  expect(integration.videoState.status).toBe('waiting');
  await fromRecorder(chunk([0, 0, 0, 8]));
  expect(FakeVideoSocket.opened).toHaveLength(0);
});

describe('the audio connection\'s tokens', () => {
  const ENDPOINT = 'wss://transcriber.example/api/v1/ws';

  test('are offered as subprotocols, with none in the URL', async () => {
    renderProvider();
    expect(typeof socket.url).toBe('function');
    await expect(socket.url()).resolves.toBe(ENDPOINT);
    expect(socket.options.protocols).toEqual([
      'lma-transcriber',
      'lma-transcriber.access-token.access',
      'lma-transcriber.id-token.id',
      'lma-transcriber.refresh-token.refresh',
    ]);
    expect(socket.options).not.toHaveProperty('queryParams');
  });

  test('stay out of the URL when the connection is refused before opening, which stops the capture', async () => {
    renderProvider();
    await startCapture(NOTIFY_CONSENT);
    await act(async () => { await socket.url(); });
    act(() => socket.options.onError({ type: 'error' }));
    act(() => socket.options.onClose({ code: 1006 }));
    expect(socket.options.shouldReconnect({ code: 1006 })).toBe(false);
    await waitFor(() => expect(integration.isTranscribing).toBe(false));
    // The next connection (the user starts again) offers the subprotocols again.
    await expect(socket.url()).resolves.toBe(ENDPOINT);
    expect(socket.options.protocols?.[0]).toBe('lma-transcriber');
  });

  test('stay out of the URL when the capability check gets no answer', async () => {
    capabilities.status = 502;
    renderProvider();
    await expect(socket.url()).resolves.toBe(ENDPOINT);
    expect(socket.options.protocols?.[0]).toBe('lma-transcriber');
    expect(capabilities.requests).toEqual(['https://transcriber.example/api/v1/capabilities']);
  });

  test('go in the query string for a transcriber that answers the capability check 401', async () => {
    capabilities.status = 401;
    renderProvider();
    await expect(socket.url()).resolves.toBe(
      `${ENDPOINT}?authorization=Bearer%20access&id_token=id&refresh_token=refresh`,
    );
    expect(socket.options.protocols).toBeUndefined();
  });

  test('a subprotocol connection that opened and then closed stops the capture, as before', async () => {
    renderProvider();
    await startCapture(NOTIFY_CONSENT);
    await act(async () => { await socket.url(); });
    act(() => socket.options.onOpen({ type: 'open' }));
    act(() => socket.options.onClose({ code: 1001 }));
    expect(socket.options.shouldReconnect({ code: 1001 })).toBe(false);
    await waitFor(() => expect(integration.isTranscribing).toBe(false));
  });
});
