/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable @typescript-eslint/no-explicit-any */
// The recorder page's script (public/content_scripts/recorder/recorder.js), run
// as the browser runs it, a plain script, against fake browser objects: the
// share, the microphone, the audio context and its worklet, and MediaRecorder.
// What it holds to is one capture at a time: whatever starts, stops or goes
// quiet, only one capture's audio is ever sent to the side panel, and a capture
// that ends releases everything it was granted.
import fs from 'fs';
import path from 'path';
import vm from 'vm';

const SOURCE = fs.readFileSync(path.join(__dirname, '../../public/content_scripts/recorder/recorder.js'), 'utf8');

class FakeTrack {
  stopped = false;
  onended: (() => void) | null = null;
  kind: string;
  constructor(kind: string) { this.kind = kind; }
  stop() { this.stopped = true; }
  addEventListener() { /* ended is not fired by these tests */ }
}

class FakeStream {
  tracks: FakeTrack[];
  constructor(tracks: FakeTrack[]) { this.tracks = tracks; }
  getTracks() { return this.tracks; }
  getAudioTracks() { return this.tracks.filter((t) => t.kind === 'audio'); }
  getVideoTracks() { return this.tracks.filter((t) => t.kind === 'video'); }
  allStopped() { return this.tracks.every((t) => t.stopped); }
}

class FakeNode {
  connect() { /* the graph is not simulated */ }
  disconnect() { /* nor its teardown */ }
}

type Harness = ReturnType<typeof loadRecorder>;

/** Loads recorder.js into a fresh context; every fake it touches is reachable from the result. */
const loadRecorder = () => {
  const clock = { now: 1_000_000 };
  const toPanel: any[] = [];
  const contexts: any[] = [];
  const worklets: any[] = [];
  const recorders: any[] = [];
  const shares: { resolve: (s: FakeStream) => void, reject: (e: Error) => void, stream: FakeStream }[] = [];
  const mics: FakeStream[] = [];
  const timers: ((() => void) | null)[] = [];
  let listener: ((request: any, sender: any, respond: any) => unknown) | null = null;

  class FakeAudioContext {
    state = 'running';
    sampleRate: number;
    audioWorklet = { addModule: async () => undefined };
    constructor(options: { sampleRate: number }) {
      this.sampleRate = options.sampleRate;
      contexts.push(this);
    }
    createMediaStreamSource() { return new FakeNode(); }
    createChannelSplitter() { return new FakeNode(); }
    createChannelMerger() { return new FakeNode(); }
    async close() { this.state = 'closed'; }
  }
  class FakeWorkletNode extends FakeNode {
    context: FakeAudioContext;
    port = {
      closed: false,
      onmessage: null as ((event: { data: unknown }) => Promise<void> | void) | null,
      onmessageerror: null as unknown,
      postMessage() { /* the worklet itself is not run */ },
      close() { this.closed = true; },
    };
    constructor(context: FakeAudioContext) {
      super();
      this.context = context;
      worklets.push(this);
    }
  }
  class FakeMediaRecorder {
    static isTypeSupported() { return true; }
    state = 'inactive';
    ondataavailable: unknown = null;
    onstop: (() => void) | null = null;
    constructor() { recorders.push(this); }
    start() { this.state = 'recording'; }
    stop() {
      this.state = 'inactive';
      this.onstop?.();
    }
  }
  class FakeFileReader {
    result = '';
    onload: (() => void) | null = null;
    readAsDataURL() {
      this.result = 'data:application/octet-stream;base64,AAAA';
      queueMicrotask(() => this.onload?.());
    }
  }

  const sandbox: any = {
    console: { log: () => undefined },
    Date: { now: () => clock.now },
    Promise,
    queueMicrotask,
    setInterval: (fn: () => void) => timers.push(fn),
    clearInterval: (id: number) => { timers[id - 1] = null; },
    chrome: {
      runtime: {
        onMessage: { addListener: (fn: typeof listener) => { listener = fn; } },
        sendMessage: (message: any) => {
          toPanel.push(message);
          return Promise.resolve();
        },
      },
    },
    navigator: {
      mediaDevices: {
        // Answered by the test, as the user answers the browser's share prompt.
        getDisplayMedia: () => new Promise((resolve, reject) => {
          shares.push({ resolve, reject, stream: new FakeStream([new FakeTrack('video'), new FakeTrack('audio')]) });
        }),
        getUserMedia: async () => {
          const mic = new FakeStream([new FakeTrack('audio')]);
          mics.push(mic);
          return mic;
        },
      },
    },
    AudioWorkletNode: FakeWorkletNode,
    MediaRecorder: FakeMediaRecorder,
    MediaStream: FakeStream,
    FileReader: FakeFileReader,
    File: class { },
    lmaLabelMeetingTab: async () => 'label',
    lmaMeetingTabCheck: () => null,
  };
  sandbox.window = { AudioContext: FakeAudioContext };
  vm.createContext(sandbox);
  vm.runInContext(SOURCE, sandbox);

  const settle = async () => {
    for (let i = 0; i < 10; i += 1) await new Promise((resolve) => setTimeout(resolve, 0));
  };
  return {
    clock,
    toPanel,
    contexts,
    worklets,
    recorders,
    shares,
    mics,
    settle,
    /** A message from the side panel, as chrome.runtime.onMessage delivers it. */
    fromPanel: async (request: any) => {
      listener?.(request, {}, () => undefined);
      await settle();
    },
    /** The user shares the tab the i-th share prompt asked for. */
    share: async (i: number) => {
      shares[i].resolve(shares[i].stream);
      await settle();
    },
    /** One render quantum: every worklet node whose context runs and whose port is open posts a block. */
    quantum: async () => {
      worklets
        .filter((w) => w.context.state === 'running' && !w.port.closed && w.port.onmessage)
        .forEach((w) => w.port.onmessage({ data: new Int16Array(256) }));
      await settle();
    },
    /** The recorder's lease timer fires. */
    tick: async () => {
      timers.forEach((fn) => fn?.());
      await settle();
    },
    sent: (action: string) => toPanel.filter((m) => m.action === action),
  };
};

const startAndShare = async (h: Harness, captureId: string, extra: Record<string, unknown> = {}) => {
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId, ...extra });
  await h.share(h.shares.length - 1);
};

test('a capture runs one audio pipeline, sent with its id once its audio runs', async () => {
  const h = loadRecorder();
  await startAndShare(h, 'capture-a');
  expect(h.sent('SamplingRate')).toEqual([{ action: 'SamplingRate', samplingRate: 8000, captureId: 'capture-a' }]);
  await h.quantum();
  expect(h.sent('AudioData')).toEqual([expect.objectContaining({ action: 'AudioData', captureId: 'capture-a' })]);
});

test('starting another capture ends the running one first, so one capture\'s audio is sent', async () => {
  const h = loadRecorder();
  await startAndShare(h, 'capture-a');
  await startAndShare(h, 'capture-b');
  h.toPanel.length = 0;
  await h.quantum();
  // One block per quantum, from the capture started last.
  expect(h.sent('AudioData').map((m) => m.captureId)).toEqual(['capture-b']);
  // The first capture's share, microphone and audio context were released.
  expect(h.shares[0].stream.allStopped()).toBe(true);
  expect(h.mics[0].allStopped()).toBe(true);
  expect(h.contexts[0].state).toBe('closed');
});

test('a start overtaken while the share is being chosen releases its share and reports nothing', async () => {
  const h = loadRecorder();
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId: 'capture-a' });
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId: 'capture-b' });
  // Both prompts are answered, the first one last.
  await h.share(1);
  await h.share(0);
  expect(h.sent('SamplingRate').map((m) => m.captureId)).toEqual(['capture-b']);
  expect(h.shares[0].stream.allStopped()).toBe(true);
  h.toPanel.length = 0;
  await h.quantum();
  expect(h.sent('AudioData').map((m) => m.captureId)).toEqual(['capture-b']);
});

test('the same StartTranscription delivered twice asks for one share', async () => {
  const h = loadRecorder();
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId: 'capture-a' });
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId: 'capture-a' });
  expect(h.shares).toHaveLength(1);
});

test('StopTranscription ends the whole capture, its video included, and says so', async () => {
  const h = loadRecorder();
  await h.fromPanel({ action: 'StartTranscription', video: true, captureId: 'capture-a' });
  await h.share(0);
  await h.fromPanel({ action: 'StartVideo', captureId: 'capture-a' });
  expect(h.recorders[0].state).toBe('recording');
  await h.fromPanel({ action: 'StopTranscription', captureId: 'capture-a' });
  expect(h.recorders[0].state).toBe('inactive');
  expect(h.sent('VideoStopped')).toEqual([{ action: 'VideoStopped', reason: 'stopped', captureId: 'capture-a' }]);
  expect(h.shares[0].stream.allStopped()).toBe(true);
  expect(h.mics[0].allStopped()).toBe(true);
  expect(h.contexts[0].state).toBe('closed');
  expect(h.sent('TranscriptionStopped')).toEqual([{ action: 'TranscriptionStopped', captureId: 'capture-a', reason: 'stopped' }]);
  h.toPanel.length = 0;
  await h.quantum();
  expect(h.sent('AudioData')).toEqual([]);
});

test('StopTranscription for another capture leaves this one running', async () => {
  const h = loadRecorder();
  await startAndShare(h, 'capture-a');
  await h.fromPanel({ action: 'StopTranscription', captureId: 'capture-in-another-tab' });
  h.toPanel.length = 0;
  await h.quantum();
  expect(h.sent('AudioData').map((m) => m.captureId)).toEqual(['capture-a']);
});

test('a capture whose panel stops renewing its lease ends on its own', async () => {
  const h = loadRecorder();
  await startAndShare(h, 'capture-a', { leaseMs: 5000 });
  h.clock.now += 4000;
  await h.fromPanel({ action: 'CaptureKeepAlive', captureId: 'capture-a' });
  h.clock.now += 4000;
  await h.tick();
  await h.quantum();
  expect(h.sent('TranscriptionStopped')).toEqual([]);
  // The side panel was closed: nothing renews the lease.
  h.clock.now += 6000;
  h.toPanel.length = 0;
  await h.quantum();
  expect(h.sent('AudioData')).toEqual([]);
  expect(h.sent('TranscriptionStopped')).toEqual([{ action: 'TranscriptionStopped', captureId: 'capture-a', reason: 'lease' }]);
  expect(h.shares[0].stream.allStopped()).toBe(true);
  expect(h.contexts[0].state).toBe('closed');
});

test('a lease that runs out while no audio flows is ended by the timer', async () => {
  const h = loadRecorder();
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId: 'capture-a', leaseMs: 5000 });
  h.clock.now += 6000;
  await h.tick();
  expect(h.sent('TranscriptionStopped')).toEqual([{ action: 'TranscriptionStopped', captureId: 'capture-a', reason: 'lease' }]);
  // The share answered afterwards is released at once.
  await h.share(0);
  expect(h.shares[0].stream.allStopped()).toBe(true);
  expect(h.sent('SamplingRate')).toEqual([]);
});

test('a refused share is reported, so the panel does not wait for it', async () => {
  const h = loadRecorder();
  await h.fromPanel({ action: 'StartTranscription', video: false, captureId: 'capture-a' });
  h.shares[0].reject(new Error('Permission denied'));
  await h.settle();
  expect(h.sent('TranscriptionStopped')).toEqual([{ action: 'TranscriptionStopped', captureId: 'capture-a', reason: 'failed' }]);
  expect(h.contexts[0].state).toBe('closed');
});
