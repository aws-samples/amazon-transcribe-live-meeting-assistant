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

// The audio connection: `connect` is the hook's third argument, and each time
// it turns on stands for a new socket (`lastSocket`, what getWebSocket returns).
const socket: { sent: any[], options: any, url: any, closed: number, connect: boolean, lastSocket: any } = {
  sent: [], options: null, url: null, closed: 0, connect: false, lastSocket: null,
};
const capabilities: { status: number, requests: string[] } = { status: 200, requests: [] };

vi.mock('react-use-websocket', async (importOriginal) => {
  const actual = await importOriginal<typeof import('react-use-websocket')>();
  return {
    ...actual,
    default: (url: any, options: any, connect: boolean) => {
      socket.url = url;
      socket.options = options;
      if (connect && !socket.connect) socket.lastSocket = { close: () => { socket.closed += 1; } };
      socket.connect = connect;
      return {
        sendMessage: (message: any) => socket.sent.push(message),
        readyState: actual.ReadyState.OPEN,
        getWebSocket: () => socket.lastSocket,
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
// Who is signed in; a test that signs out replaces it and renders again.
const signedIn: { user: Record<string, string> } = { user: USER };
vi.mock('./UserContext', () => ({
  useUserContext: () => ({ user: signedIn.user, checkTokenExpired: async () => false, login: () => undefined }),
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
  signedIn.user = USER;
  socket.sent = [];
  socket.closed = 0;
  socket.connect = false;
  socket.lastSocket = null;
  socket.options = null;
  socket.url = null;
  resetTokenProtocolSupport();
  // The transcriber's capabilities document (lib/transcriber-connection.ts).
  capabilities.status = 200;
  capabilities.requests = [];
  (global as any).fetch = async (url: string) => {
    // The recorder's audio blocks arrive as data URLs, which the provider decodes with fetch.
    if (url.startsWith('data:')) return { arrayBuffer: async () => new Uint8Array([0, 1, 2, 3]).buffer };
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

// What the provider asked the recorder to start, newest last.
const starts = () => tabMessages.filter(([, m]) => m.action === 'StartTranscription').map(([, m]) => m);
// The capture the recorder was last asked to start.
const captureId = () => starts().at(-1)?.captureId;

// A message from the recorder in tab 7, for the capture it was last asked to
// start unless the request names another (or `captureId: undefined`).
const fromRecorder = async (request: any, tabId = 7) => {
  const message = 'captureId' in request ? request : { ...request, captureId: captureId() };
  await act(async () => {
    await Promise.all(listeners.map((listener) => listener(message, { tab: { id: tabId, url: 'https://zoom.us/wc/1' } }, () => undefined)));
  });
};

// The recorder in the captured tab reports its sampling rate once its audio
// runs; the provider sends START then.
const audioBlock = (captureIdOf?: string) => ({
  action: 'AudioData', audio: 'data:application/octet-stream;base64,AAECAw==', captureId: captureIdOf,
});
const audioFrames = () => socket.sent.filter((m) => typeof m !== 'string');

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
  expect(runtimeMessages).toContainEqual(expect.objectContaining({ action: 'StopTranscription', captureId: captureId() }));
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

// ── one capture at a time ──────────────────────────────────────────────────

const stopsSent = () => runtimeMessages.filter((m) => m.action === 'StopTranscription');

test('a second Start while the first is still starting asks the recorder to start once', async () => {
  renderProvider();
  await act(async () => {
    await Promise.all([
      integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT),
      integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT),
    ]);
  });
  expect(starts()).toHaveLength(1);
  expect(integration.isStarting).toBe(true);
  expect(integration.isTranscribing).toBe(false);
  // Start again while the browser is still asking which tab to share.
  await act(async () => {
    await integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT);
  });
  expect(starts()).toHaveLength(1);
  expect(starts()[0]).toMatchObject({ captureId: expect.stringMatching(/^capture-/), leaseMs: 30000 });
});

test('the recorder reporting twice that its audio runs sends one START', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  await fromRecorder({ action: 'SamplingRate', samplingRate: 16000 });
  expect(ofEvent('START')).toHaveLength(1);
});

test('only the audio of the capture this panel started is sent', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  await fromRecorder(audioBlock(captureId()));
  expect(audioFrames()).toHaveLength(1);
  // A capture a closed panel left running, in this tab or another, and a
  // recorder that names no capture.
  await fromRecorder(audioBlock('capture-left-running'));
  await fromRecorder(audioBlock('capture-left-running'), 9);
  await fromRecorder(audioBlock(undefined));
  // This capture's id from another tab.
  await fromRecorder(audioBlock(captureId()), 9);
  expect(audioFrames()).toHaveLength(1);
});

test('a SamplingRate from another capture neither starts nor shows a capture', async () => {
  renderProvider();
  await fromRecorder({ action: 'SamplingRate', samplingRate: 8000, captureId: 'capture-left-running' });
  expect(ofEvent('START')).toHaveLength(0);
  expect(integration.isTranscribing).toBe(false);
});

test('another capture stopping does not stop this one', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  await fromRecorder({ action: 'TranscriptionStopped', captureId: 'capture-left-running' });
  expect(integration.isTranscribing).toBe(true);
  await fromRecorder({ action: 'TranscriptionStopped', reason: 'ended' });
  await waitFor(() => expect(integration.isTranscribing).toBe(false));
  expect(ofEvent('END')).toHaveLength(1);
});

test('Stop while the capture is starting tells the recorder, closes the connection and allows a new Start', async () => {
  renderProvider();
  await act(async () => {
    await integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT);
  });
  const first = captureId();
  expect(socket.connect).toBe(true);
  act(() => integration.stopTranscription());
  expect(stopsSent()).toEqual([{ action: 'StopTranscription', captureId: first }]);
  expect(tabMessages).toContainEqual([7, { action: 'StopTranscription', captureId: first }]);
  expect(socket.connect).toBe(false);
  expect(integration.isStarting).toBe(false);
  // No START was sent, so no END either.
  expect(ofEvent('END')).toHaveLength(0);
  // The cancelled capture reporting late is not taken for the next one.
  await fromRecorder({ action: 'SamplingRate', samplingRate: 8000, captureId: first });
  expect(ofEvent('START')).toHaveLength(0);
  await startCapture(NOTIFY_CONSENT);
  expect(captureId()).not.toBe(first);
  expect(ofEvent('START')).toHaveLength(1);
});

test('a recorder that cannot start the capture ends it in the panel', async () => {
  renderProvider();
  await act(async () => {
    await integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT);
  });
  // The user cancelled the browser's share prompt.
  await fromRecorder({ action: 'TranscriptionStopped', reason: 'failed' });
  await waitFor(() => expect(integration.isStarting).toBe(false));
  expect(socket.connect).toBe(false);
  expect(ofEvent('END')).toHaveLength(0);
});

test('a tab with no recorder to answer leaves nothing starting or connected', async () => {
  (global as any).chrome.tabs.sendMessage = async () => { throw new Error('Receiving end does not exist.'); };
  renderProvider();
  await act(async () => {
    await integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT);
  });
  expect(integration.isStarting).toBe(false);
  expect(socket.connect).toBe(false);
  expect(window.alert).toHaveBeenCalled();
});

test('the recorder lease is renewed while the capture starts and runs', async () => {
  renderProvider();
  await act(async () => {
    await integration.startTranscription(USER, 'Ana', 'Weekly', undefined, NOTIFY_CONSENT);
  });
  const keepAlives = () => tabMessages.filter(([, m]) => m.action === 'CaptureKeepAlive');
  await waitFor(() => expect(keepAlives().length).toBeGreaterThan(0));
  expect(keepAlives()[0]).toEqual([7, { action: 'CaptureKeepAlive', captureId: captureId() }]);
});

test('closing the side panel ends the capture, with END', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  const id = captureId();
  act(() => { window.dispatchEvent(new Event('pagehide')); });
  expect(ofEvent('END')).toHaveLength(1);
  expect(stopsSent()).toEqual([{ action: 'StopTranscription', captureId: id }]);
  expect(socket.closed).toBeGreaterThan(0);
});

test('signing out ends the capture, with END', async () => {
  const view = renderProvider();
  await startCapture(NOTIFY_CONSENT);
  signedIn.user = {};
  view.rerender(<IntegrationProvider><Probe /></IntegrationProvider>);
  await waitFor(() => expect(integration.isTranscribing).toBe(false));
  expect(ofEvent('END')).toHaveLength(1);
  expect(stopsSent()).toHaveLength(1);
});

test('the connection a Stop closed does not stop the next capture when its close arrives', async () => {
  renderProvider();
  await startCapture(NOTIFY_CONSENT);
  const stopped = socket.lastSocket;
  act(() => integration.stopTranscription());
  await startCapture(NOTIFY_CONSENT);
  act(() => socket.options.onClose({ code: 1000, target: stopped }));
  expect(integration.isTranscribing).toBe(true);
  // A close of the connection in use stops the capture.
  act(() => socket.options.onClose({ code: 1006, target: { close: () => undefined } }));
  await waitFor(() => expect(integration.isTranscribing).toBe(false));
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
  expect(tabMessages).toContainEqual([7, { action: 'StartVideo', captureId: captureId() }]);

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
  expect(tabMessages).toContainEqual([7, { action: 'StopVideo', captureId: captureId() }]);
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
  await fromRecorder({ action: 'VideoStarted' }, 8);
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
