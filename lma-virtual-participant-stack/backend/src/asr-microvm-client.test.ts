/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// Timings are read at import time.
process.env.ASR_RETRY_BACKOFF_MS = '20';
process.env.ASR_MIN_BACKOFF_MS = '20';
process.env.ASR_MAX_RETRIES = '2';
process.env.ASR_READY_TIMEOUT_MS = '5000';
process.env.ASR_FINISH_TIMEOUT_MS = '500';
process.env.ASR_HANDSHAKE_TIMEOUT_MS = '200';
process.env.ASR_MAX_PENDING_BYTES = '64000'; // 2 s, so a drop is reachable in a test
process.env.AWS_REGION = process.env.AWS_REGION || 'us-east-1';
delete process.env.ASR_ENGINE;
delete process.env.ASR_LAUNCHER_FUNCTION_ARN;
process.env.ASR_DIRECT_ENDPOINT = 'ws://127.0.0.1:1'; // marks the engine as configured for resolve tests

import assert from 'node:assert/strict';
import test from 'node:test';
import { AddressInfo } from 'node:net';
import WebSocket, { WebSocketServer } from 'ws';
import type { AsrSegment } from './asr-microvm-client.js';

// A static import would be hoisted above the process.env assignments (this
// package is ESM), so the module would read its production defaults - 5 retries
// at 2 s backoff, no endpoint - and the timing and fallback tests below would run
// against those. A dynamic import after the assignments is what makes the env
// actually apply.
const {
    MicrovmAsrSession,
    acquireRequest,
    coalesceBacklog,
    fetchAsrRuntimeSwitches,
    finishWaitMs,
    resolveVpAsrEngine,
    speakerNameFor,
} = await import('./asr-microvm-client.js');

interface FakeAsr {
    url: string;
    connections: number;
    audioBytes: number;
    close: () => Promise<void>;
}

const startFakeAsr = async (script: (socket: WebSocket, connection: number) => void): Promise<FakeAsr> => {
    const wss = new WebSocketServer({ port: 0 });
    const fake: FakeAsr = {
        url: '',
        connections: 0,
        audioBytes: 0,
        close: () =>
            new Promise<void>((resolve) => {
                for (const client of wss.clients) client.terminate();
                wss.close(() => resolve());
            }),
    };
    wss.on('connection', (socket) => {
        fake.connections += 1;
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) fake.audioBytes += (data as Buffer).length;
        });
        script(socket, fake.connections);
    });
    await new Promise<void>((resolve) => wss.on('listening', () => resolve()));
    fake.url = `ws://127.0.0.1:${(wss.address() as AddressInfo).port}`;
    return fake;
};

const ready = (socket: WebSocket, diarize = true) =>
    socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
        if (isBinary) return;
        const message = JSON.parse(data.toString());
        if (message.type === 'config') {
            socket.send(JSON.stringify({ type: 'ready', effective_config: { diarize: diarize && message.diarize } }));
        }
        if (message.type === 'eos') {
            socket.send(JSON.stringify({ type: 'termination', audio_seconds: 1, segments: 1 }));
        }
    });

const newSession = (
    asr: FakeAsr,
    rows: AsrSegment[],
    live = { value: true },
    diarize = true,
    channel: 'REMOTE' | 'LOCAL' = 'REMOTE',
) =>
    new MicrovmAsrSession({
        callId: 'vp-test-call',
        lease: { endpointUrl: asr.url },
        diarize,
        channel,
        onSegment: (segment) => rows.push(segment),
        isMeetingLive: () => live.value,
    });

test('a partial and its final land on one row, and speaker labels follow the engine', async () => {
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            socket.send(JSON.stringify({ type: 'partial', segment: 3, text: 'hello there', start: 1.0, end: 1.8 }));
            socket.send(
                JSON.stringify({ type: 'final', segment: 3, text: 'Hello there.', start: 1.0, end: 2.1, speaker: 'spk_1' }),
            );
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows);
    try {
        assert.equal(await session.start(), true);
        assert.equal(session.speakerLabelsActive, true);
        session.pushPcm(Buffer.alloc(3200));
        await new Promise((resolve) => setTimeout(resolve, 150));
        await session.finish();

        assert.equal(rows.length, 2);
        assert.equal(rows[0].segmentId, rows[1].segmentId, 'partial and final must share a row');
        assert.equal(rows[0].isPartial, true);
        assert.equal(rows[0].speaker, undefined, 'partials name nobody');
        assert.equal(rows[1].isPartial, false);
        assert.equal(rows[1].speaker, 'spk_1');
        assert.equal(rows[1].text, 'Hello there.');
        assert.ok(asr.audioBytes >= 3200, 'audio reached the engine');
    } finally {
        await asr.close();
    }
});

test('a diarized session asks for voice labels on partials too, and passes them through', async () => {
    const configs: Record<string, unknown>[] = [];
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) {
                const message = JSON.parse(data.toString());
                if (message.type === 'config') configs.push(message);
                return;
            }
            socket.send(
                JSON.stringify({ type: 'partial', segment: 4, text: 'so what', start: 2.0, end: 3.1, speaker: 'spk_0' }),
            );
        });
    });
    const rows: AsrSegment[] = [];
    const diarized = newSession(asr, rows);
    const plain = newSession(asr, [], { value: true }, false);
    try {
        assert.equal(await diarized.start(), true);
        assert.equal(await plain.start(), true);
        diarized.pushPcm(Buffer.alloc(3200));
        await new Promise((resolve) => setTimeout(resolve, 150));
        await diarized.finish();
        await plain.finish();

        assert.deepEqual(
            configs.map((config) => [config.diarize, config.partial_speakers]),
            [
                [true, true],
                [false, false],
            ],
        );
        assert.equal(rows[0]?.isPartial, true);
        assert.equal(rows[0]?.speaker, 'spk_0');
    } finally {
        await asr.close();
    }
});

test('only a session given hotwords sends them, and an image without support is reported unbiased', async () => {
    const configs: Record<string, unknown>[] = [];
    const asr = await startFakeAsr((socket) => {
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) return;
            const message = JSON.parse(data.toString());
            if (message.type !== 'config') return;
            configs.push(message);
            // An image without hotword support echoes none.
            socket.send(JSON.stringify({ type: 'ready', session_id: 's', effective_config: { diarize: false, hotwords: [] } }));
        });
    });
    const biased = new MicrovmAsrSession({
        callId: 'vp-test-call',
        lease: { endpointUrl: asr.url },
        diarize: false,
        hotwords: ['LMA'],
        onSegment: () => undefined,
        isMeetingLive: () => true,
    });
    const plain = newSession(asr, [], { value: true }, false);
    try {
        assert.equal(await biased.start(), true);
        assert.equal(await plain.start(), true);
        await biased.finish();
        await plain.finish();
        assert.deepEqual(
            configs.map((config) => config.hotwords),
            [['LMA'], undefined],
        );
    } finally {
        await asr.close();
    }
});

test('a reconnect keeps segment ids unique and the timeline monotonic', async () => {
    const asr = await startFakeAsr((socket, connection) => {
        ready(socket);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            // Both connections report the engine's own clock restarting at 0.
            socket.send(JSON.stringify({ type: 'final', segment: 1, text: `turn ${connection}`, start: 0.5, end: 4.0 }));
            if (connection === 1) socket.close(1011, 'engine restart');
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows);
    try {
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await new Promise((resolve) => setTimeout(resolve, 400)); // close + backoff + reconnect
        session.pushPcm(Buffer.alloc(3200));
        await new Promise((resolve) => setTimeout(resolve, 200));
        await session.finish();

        assert.equal(asr.connections, 2);
        assert.equal(rows.length, 2);
        assert.notEqual(rows[0].segmentId, rows[1].segmentId);
        assert.ok(rows[1].startSec >= rows[0].endSec, 'second connection continues the meeting timeline');
    } finally {
        await asr.close();
    }
});

test('audio pushed before the session connects is buffered, not dropped', async () => {
    const asr = await startFakeAsr((socket) => ready(socket));
    const session = newSession(asr, []);
    try {
        session.pushPcm(Buffer.alloc(6400));
        assert.equal(await session.start(), true);
        await new Promise((resolve) => setTimeout(resolve, 100));
        assert.ok(asr.audioBytes >= 6400);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('a diarization request the image cannot serve degrades to roster names only', async () => {
    const asr = await startFakeAsr((socket) => ready(socket, false));
    const session = newSession(asr, []);
    try {
        assert.equal(await session.start(), true);
        assert.equal(session.speakerLabelsActive, false);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('an engine that keeps dying is given up on after the retry budget', async () => {
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        setTimeout(() => socket.close(1011, 'boom'), 30);
    });
    const session = newSession(asr, []);
    try {
        assert.equal(await session.start(), true);
        await new Promise((resolve) => setTimeout(resolve, 600));
        assert.equal(session.hasGivenUp, true);
        assert.ok(asr.connections >= 3);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('a closed socket is not reconnected once the meeting is over', async () => {
    const live = { value: true };
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        setTimeout(() => {
            live.value = false;
            socket.close(1011, 'meeting over');
        }, 30);
    });
    const session = newSession(asr, [], live);
    try {
        assert.equal(await session.start(), true);
        await new Promise((resolve) => setTimeout(resolve, 200));
        assert.equal(asr.connections, 1);
        assert.equal(session.hasGivenUp, false);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('finishing a session that never became ready stops its reconnect loop', async () => {
    // The contract scribe's fallback relies on (see scribe-asr-fallback.test.ts).
    const asr = await startFakeAsr((socket) => {
        setTimeout(() => socket.close(1011, 'never ready'), 10);
    });
    const session = newSession(asr, []);
    try {
        assert.equal(await session.start(), false);
        await session.finish();
        await new Promise((resolve) => setTimeout(resolve, 300));
        assert.equal(asr.connections, 1);
        assert.equal(session.hasGivenUp, false);
    } finally {
        await asr.close();
    }
});

test('the per-VP override beats the Virtual Participant engine setting, and both fall back when unconfigured', () => {
    assert.equal(resolveVpAsrEngine({ virtualParticipantEngineMicrovm: false, diarizeVirtualParticipant: false }), 'transcribe');
    assert.equal(resolveVpAsrEngine({ virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: false }), 'microvm');
    assert.equal(
        resolveVpAsrEngine({ virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: false }, 'transcribe'),
        'transcribe',
    );
    assert.equal(
        resolveVpAsrEngine({ virtualParticipantEngineMicrovm: false, diarizeVirtualParticipant: false }, 'MicroVM'),
        'microvm',
    );
});

const answering = (record: unknown) => async () => ({ data: { getAsrConfig: record }, httpStatus: 200 });

test('the runtime switches are read from getAsrConfig; any failure means Amazon Transcribe with voice separation', async () => {
    assert.deepEqual(
        await fetchAsrRuntimeSwitches(
            'https://example/graphql',
            answering({ virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: true }),
        ),
        { virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: true },
    );

    assert.deepEqual(await fetchAsrRuntimeSwitches('https://example/graphql', answering(null)), {
        virtualParticipantEngineMicrovm: false,
        diarizeVirtualParticipant: true,
    });

    const failing = async (): Promise<never> => {
        throw new Error('network');
    };
    assert.deepEqual(await fetchAsrRuntimeSwitches('https://example/graphql', failing), {
        virtualParticipantEngineMicrovm: false,
        diarizeVirtualParticipant: true,
    });

    assert.deepEqual(await fetchAsrRuntimeSwitches(''), {
        virtualParticipantEngineMicrovm: false,
        diarizeVirtualParticipant: true,
    });

    const refused = async () => ({ errors: [{ message: 'Unauthorized' }], httpStatus: 401 });
    assert.deepEqual(await fetchAsrRuntimeSwitches('https://example/graphql', refused), {
        virtualParticipantEngineMicrovm: false,
        diarizeVirtualParticipant: true,
    });
});

test('a saved choice of no voice separation wins over the default', async () => {
    assert.deepEqual(
        await fetchAsrRuntimeSwitches(
            'https://example/graphql',
            answering({ virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: false }),
        ),
        { virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: false },
    );
    // A record without the field takes the default.
    assert.deepEqual(
        await fetchAsrRuntimeSwitches('https://example/graphql', answering({ virtualParticipantEngineMicrovm: true })),
        { virtualParticipantEngineMicrovm: true, diarizeVirtualParticipant: true },
    );
});

test('speaker names are the roster name plus the voice id in the shared label format', () => {
    assert.equal(speakerNameFor('Feldman, Jeremy', 'spk_1'), 'Feldman, Jeremy (spk_1)');
    assert.equal(speakerNameFor('Feldman, Jeremy', '2'), 'Feldman, Jeremy (spk_2)');
    assert.equal(speakerNameFor('Feldman, Jeremy', undefined), 'Feldman, Jeremy');
    assert.equal(speakerNameFor('Feldman, Jeremy', null), 'Feldman, Jeremy');
});

test('a buffered backlog is flushed as a few large frames, losing nothing', () => {
    const frames = coalesceBacklog([Buffer.alloc(1000), Buffer.alloc(1000), Buffer.alloc(500)], 1500);
    assert.deepEqual(
        frames.map((f) => f.length),
        [2000, 500],
    );
    assert.deepEqual(coalesceBacklog([]), []);
});

const until = async (condition: () => boolean, ms = 1500): Promise<void> => {
    const started = Date.now();
    while (!condition()) {
        if (Date.now() - started > ms) throw new Error('timed out waiting for a condition');
        await new Promise((resolve) => setTimeout(resolve, 10));
    }
};

test('two sessions on one engine never share a segment id', async () => {
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        let sent = false;
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary || sent) return;
            sent = true;
            socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'hi', start: 0, end: 1 }));
        });
    });
    const meeting: AsrSegment[] = [];
    const agent: AsrSegment[] = [];
    const a = newSession(asr, meeting, { value: true }, true, 'REMOTE');
    const b = newSession(asr, agent, { value: true }, false, 'LOCAL');
    try {
        assert.deepEqual(await Promise.all([a.start(), b.start()]), [true, true]);
        a.pushPcm(Buffer.alloc(3200));
        b.pushPcm(Buffer.alloc(3200));
        await until(() => meeting.length === 1 && agent.length === 1);
        assert.equal(meeting[0].segmentId, 'vp-remote-r0-g0-s1');
        assert.equal(agent[0].segmentId, 'vp-local-r0-g0-s1');
        await Promise.all([a.finish(), b.finish()]);
    } finally {
        await asr.close();
    }
});

test('audioSeconds follows meeting time, including audio dropped while the engine was away', async () => {
    const asr = await startFakeAsr((socket) => ready(socket));
    const session = newSession(asr, []);
    try {
        session.pushPcm(Buffer.alloc(32000));
        assert.equal(session.audioSeconds, 1.0);
        assert.equal(await session.start(), true);
        assert.equal(session.audioSeconds, 1.0);
        session.pushPcm(Buffer.alloc(16000));
        assert.equal(session.audioSeconds, 1.5);
        await session.finish();
    } finally {
        await asr.close();
    }
    const orphan = new MicrovmAsrSession({
        callId: 'vp-test-call',
        lease: { endpointUrl: 'ws://127.0.0.1:1' },
        diarize: false,
        onSegment: () => {},
        isMeetingLive: () => true,
    });
    for (let i = 0; i < 3; i += 1) orphan.pushPcm(Buffer.alloc(32000));
    assert.equal(orphan.audioSeconds, 3.0);
    await orphan.finish();
});

test('after a reconnect the audio clock continues from the last row the engine reported', async () => {
    const asr = await startFakeAsr((socket, connection) => {
        ready(socket);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary || connection !== 1) return;
            socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'turn', start: 0.5, end: 4.0 }));
            socket.close(1011, 'engine restart');
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows);
    try {
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await until(() => asr.connections === 2 && rows.length === 1);
        await new Promise((resolve) => setTimeout(resolve, 100));
        session.pushPcm(Buffer.alloc(6400));
        assert.equal(session.audioSeconds, 4.0 + 6400 / 32000);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('a later run continues the meeting timeline and never reuses an earlier segment id', async () => {
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        let sent = false;
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary || sent) return;
            sent = true;
            socket.send(JSON.stringify({ type: 'final', segment: 0, text: 'again', start: 0.5, end: 2.0 }));
        });
    });
    const rows: AsrSegment[] = [];
    const session = new MicrovmAsrSession({
        callId: 'vp-test-call',
        lease: { endpointUrl: asr.url },
        diarize: false,
        onSegment: (segment) => rows.push(segment),
        isMeetingLive: () => true,
        channel: 'REMOTE',
        run: 1,
        timeBaseSeconds: 600,
    });
    try {
        assert.equal(session.audioSeconds, 600);
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await until(() => rows.length === 1);
        assert.equal(rows[0].segmentId, 'vp-remote-r1-g0-s0');
        assert.equal(rows[0].startSec, 600.5);
        assert.equal(rows[0].endSec, 602);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('rows after a reconnect start where the audio sent before it left off, not at the last row', async () => {
    let received = 0;
    const asr = await startFakeAsr((socket, connection) => {
        ready(socket);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            if (connection === 1) {
                received += (data as Buffer).length;
                if (received === 3200) {
                    socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'early', start: 0.0, end: 0.1 }));
                }
                if (received >= 64000) socket.close(1011, 'engine restart');
                return;
            }
            socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'after', start: 0.0, end: 0.5 }));
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows);
    try {
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await until(() => rows.length === 1);
        session.pushPcm(Buffer.alloc(64000 - 3200));
        await until(() => asr.connections === 2);
        await new Promise((resolve) => setTimeout(resolve, 100));
        session.pushPcm(Buffer.alloc(3200));
        await until(() => rows.length === 2);
        assert.equal(rows[1].startSec, 64000 / 32000);
        assert.ok(rows[1].startSec > rows[0].endSec);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('a second finish waits for the engine to deliver the last row', async () => {
    const asr = await startFakeAsr((socket) => {
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) return;
            const message = JSON.parse(data.toString());
            if (message.type === 'config') {
                socket.send(JSON.stringify({ type: 'ready', effective_config: { diarize: true } }));
            }
            if (message.type === 'eos') {
                setTimeout(() => {
                    socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'last words', start: 0, end: 0.5 }));
                    socket.send(JSON.stringify({ type: 'termination', audio_seconds: 1, segments: 1 }));
                }, 200);
            }
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows);
    try {
        assert.equal(await session.start(), true);
        const first = session.finish();
        await session.finish();
        assert.deepEqual(
            rows.map((row) => row.text),
            ['last words'],
        );
        await first;
    } finally {
        await asr.close();
    }
});

test('the audio clock does not drop back while the socket is down', async () => {
    let upgrades = 0;
    let received = 0;
    const wss = new WebSocketServer({ port: 0, verifyClient: () => ++upgrades === 1 });
    wss.on('connection', (socket) => {
        ready(socket);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            received += (data as Buffer).length;
            if (received === 3200) {
                socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'early', start: 0.0, end: 0.1 }));
            }
            if (received >= 64000) socket.close(1011, 'engine restart');
        });
    });
    await new Promise<void>((resolve) => wss.on('listening', () => resolve()));
    const url = `ws://127.0.0.1:${(wss.address() as AddressInfo).port}`;
    const rows: AsrSegment[] = [];
    const session = newSession({ url, connections: 0, audioBytes: 0, close: async () => {} }, rows);
    try {
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await until(() => rows.length === 1);
        session.pushPcm(Buffer.alloc(64000 - 3200));
        await until(() => upgrades >= 2);
        assert.equal(session.audioSeconds, 64000 / 32000);
        await session.finish();
    } finally {
        for (const client of wss.clients) client.terminate();
        await new Promise<void>((resolve) => wss.close(() => resolve()));
    }
});

test('a reconnect whose upgrade never completes still counts against the retry budget', async () => {
    const server = (await import('node:net')).createServer((socket) => socket.on('data', () => undefined));
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()));
    const url = `ws://127.0.0.1:${(server.address() as AddressInfo).port}`;
    const rows: AsrSegment[] = [];
    const session = newSession({ url, connections: 0, audioBytes: 0, close: async () => {} }, rows);
    try {
        assert.equal(await session.start(), false);
        await until(() => session.hasGivenUp, 5000);
    } finally {
        await session.finish();
        await new Promise<void>((resolve) => server.close(() => resolve()));
    }
});

test('finishing a session that is still waiting for the engine settles its start at once', async () => {
    const server = (await import('node:net')).createServer((socket) => socket.on('data', () => undefined));
    await new Promise<void>((resolve) => server.listen(0, '127.0.0.1', () => resolve()));
    const url = `ws://127.0.0.1:${(server.address() as AddressInfo).port}`;
    const session = newSession({ url, connections: 0, audioBytes: 0, close: async () => {} }, []);
    try {
        const started = Date.now();
        const ready = session.start();
        await new Promise((resolve) => setTimeout(resolve, 50));
        await session.finish();
        assert.equal(await ready, false);
        assert.ok(Date.now() - started < 1000, `start took ${Date.now() - started} ms`);
    } finally {
        await new Promise<void>((resolve) => server.close(() => resolve()));
    }
});

test('after an outage longer than the buffer, the newest audio is kept and rows keep meeting time', async () => {
    const asr = await startFakeAsr((socket) => {
        ready(socket);
        let got = 0;
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            got += (data as Buffer).length;
            if (got >= 64000) {
                socket.send(JSON.stringify({ type: 'final', segment: 1, text: 'newest', start: 1.0, end: 1.5 }));
            }
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows);
    try {
        for (let i = 0; i < 3; i += 1) session.pushPcm(Buffer.alloc(32000, i + 1));
        assert.equal(session.audioSeconds, 3.0);
        assert.equal(await session.start(), true);
        await until(() => asr.audioBytes >= 64000);
        assert.equal(asr.audioBytes, 64000);
        await until(() => rows.length === 1);
        assert.equal(rows[0].startSec, 2.0);
        await session.finish();
    } finally {
        await asr.close();
    }
});

test('an enrolled name is not turned into a voice id', () => {
    // With voice enrollment on, the engine reports the enrolled person's NAME
    // in the field that otherwise carries a voice id. Prefixing it produced
    // "spk_Sarah Lee"; the WebSocket transcriber had the same defect.
    assert.equal(speakerNameFor('Conference Room', 'Sarah Lee'), 'Conference Room (Sarah Lee)');
    assert.equal(speakerNameFor('Conference Room', '李雷'), 'Conference Room (李雷)');
});

test('a bare Transcribe index still becomes spk_N', () => {
    assert.equal(speakerNameFor('Conference Room', '0'), 'Conference Room (spk_0)');
    assert.equal(speakerNameFor('Conference Room', '29'), 'Conference Room (spk_29)');
});

test('a final row carries the language the engine named, as a locale; a partial carries none', async () => {
    const asr = await startFakeAsr((socket) => {
        ready(socket, false);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            socket.send(JSON.stringify({ type: 'partial', segment: 0, text: 'hola a', start: 0.5, end: 1 }));
            socket.send(
                JSON.stringify({ type: 'final', segment: 0, text: 'Hola a todos.', start: 0.5, end: 1.5, language: 'es' }),
            );
            socket.send(
                JSON.stringify({
                    type: 'final',
                    segment: 1,
                    text: 'Thanks everyone for joining.',
                    start: 2,
                    end: 3,
                    language: 'en',
                }),
            );
            socket.send(JSON.stringify({ type: 'final', segment: 2, text: 'Okay.', start: 3.5, end: 4 }));
        });
    });
    const rows: AsrSegment[] = [];
    const session = new MicrovmAsrSession({
        callId: 'vp-test-call',
        lease: { endpointUrl: asr.url },
        diarize: false,
        onSegment: (segment) => rows.push(segment),
        isMeetingLive: () => true,
        meetingLanguageCode: () => 'en-GB',
    });
    try {
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await new Promise((resolve) => setTimeout(resolve, 150));
        await session.finish();

        assert.equal(rows.length, 4);
        assert.equal('languageCode' in rows[0], false, 'a partial names no language');
        assert.equal(rows[1].languageCode, 'es-US', 'another language gets its default region');
        assert.equal(rows[2].languageCode, 'en-GB', 'a row in the meeting language keeps the meeting region');
        assert.equal('languageCode' in rows[3], false, 'a row the engine named no language for has none');
    } finally {
        await asr.close();
    }
});

test('without a meeting language option a row takes the Virtual Participant language setting', async () => {
    const previous = process.env.TRANSCRIBE_LANGUAGE_CODE;
    process.env.TRANSCRIBE_LANGUAGE_CODE = 'es-ES';
    const asr = await startFakeAsr((socket) => {
        ready(socket, false);
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (!isBinary) return;
            socket.send(
                JSON.stringify({ type: 'final', segment: 0, text: 'Hola a todos.', start: 0.5, end: 1.5, language: 'es' }),
            );
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows, { value: true }, false);
    try {
        assert.equal(await session.start(), true);
        session.pushPcm(Buffer.alloc(3200));
        await new Promise((resolve) => setTimeout(resolve, 150));
        await session.finish();
        assert.equal(rows[0]?.languageCode, 'es-ES');
    } finally {
        await asr.close();
        if (previous === undefined) delete process.env.TRANSCRIBE_LANGUAGE_CODE;
        else process.env.TRANSCRIBE_LANGUAGE_CODE = previous;
    }
});

test('a session created before its MicroVM exists sends what it held once it is given one, even after the meeting ended', async () => {
    // The engine answers eos only after a second, twice the usual grace in this
    // file (ASR_FINISH_TIMEOUT_MS=500), as it would while decoding a backlog.
    const asr = await startFakeAsr((socket) => {
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) return;
            const message = JSON.parse(data.toString());
            if (message.type === 'config') {
                socket.send(JSON.stringify({ type: 'ready', effective_config: { diarize: false } }));
            }
            if (message.type === 'eos') {
                setTimeout(() => {
                    socket.send(JSON.stringify({ type: 'final', segment: 0, text: 'said while it launched', start: 0.2, end: 1.4 }));
                    socket.send(JSON.stringify({ type: 'termination', audio_seconds: 1.5, segments: 1 }));
                }, 1000);
            }
        });
    });
    const rows: AsrSegment[] = [];
    const live = { value: true };
    const session = new MicrovmAsrSession({
        callId: 'vp-test-call',
        lease: { endpointUrl: '' },
        diarize: false,
        onSegment: (segment) => rows.push(segment),
        isMeetingLive: () => live.value,
    });
    try {
        // A second and a half captured while the MicroVM launches, then the meeting ends.
        for (let i = 0; i < 15; i += 1) {
            session.pushPcm(Buffer.alloc(3200, 1));
        }
        live.value = false;
        assert.equal(session.heldSeconds, 1.5);
        session.updateLease({ endpointUrl: asr.url, microvmId: 'm-1' });
        assert.equal(session.microvmId, 'm-1');
        assert.equal(await session.start(), true);
        await session.finish();
        assert.equal(asr.audioBytes, 3200 * 15, 'every held byte reached the engine');
        assert.deepEqual(rows.map((row) => [row.text, row.startSec]), [['said while it launched', 0.2]]);
    } finally {
        await asr.close();
    }
});

test('a stream that ends mid-utterance gets that utterance\'s final before finish returns', async () => {
    // Only partials have been sent for the utterance in progress when the
    // meeting ends; on eos the engine closes it, and its final takes three
    // times the usual grace in this file (ASR_FINISH_TIMEOUT_MS=500) to arrive.
    const asr = await startFakeAsr((socket) => {
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) return;
            const message = JSON.parse(data.toString());
            if (message.type === 'config') {
                socket.send(JSON.stringify({ type: 'ready', effective_config: { diarize: false } }));
                socket.send(JSON.stringify({ type: 'partial', segment: 0, text: 'I bumped into', start: 0.5, end: 2 }));
            }
            if (message.type === 'eos') {
                setTimeout(() => {
                    socket.send(
                        JSON.stringify({ type: 'final', segment: 0, text: 'I bumped into the wall.', start: 0.5, end: 3 }),
                    );
                    socket.send(JSON.stringify({ type: 'termination', audio_seconds: 3, segments: 1 }));
                }, 1500);
            }
        });
    });
    const rows: AsrSegment[] = [];
    const session = newSession(asr, rows, { value: true }, false);
    try {
        assert.equal(await session.start(), true);
        // Three seconds of live audio, none of it finalised.
        for (let i = 0; i < 30; i += 1) {
            session.pushPcm(Buffer.alloc(3200, 1));
        }
        await session.finish();
        assert.deepEqual(
            rows.map((row) => [row.text, row.isPartial]),
            [
                ['I bumped into', true],
                ['I bumped into the wall.', false],
            ],
        );
        assert.equal(rows[0].segmentId, rows[1].segmentId, 'the final closes the row its partial opened');
    } finally {
        await asr.close();
    }
});

test('finishing stops waiting when the engine closes the connection', async () => {
    const asr = await startFakeAsr((socket) => {
        socket.on('message', (data: WebSocket.RawData, isBinary: boolean) => {
            if (isBinary) return;
            const message = JSON.parse(data.toString());
            if (message.type === 'config') {
                socket.send(JSON.stringify({ type: 'ready', effective_config: { diarize: false } }));
            }
            if (message.type === 'eos') socket.close();
        });
    });
    const session = newSession(asr, [], { value: true }, false);
    try {
        assert.equal(await session.start(), true);
        // Ten seconds unfinalised: a wait of several seconds were the close ignored.
        for (let i = 0; i < 100; i += 1) {
            session.pushPcm(Buffer.alloc(3200, 1));
        }
        const started = Date.now();
        await session.finish();
        assert.ok(Date.now() - started < 1000, `finish took ${Date.now() - started} ms`);
    } finally {
        await asr.close();
    }
});

test('a rejoined session names itself in the ASR acquire; the first session does not', () => {
    assert.deepEqual(acquireRequest('call-1'), { action: 'acquire', callId: 'call-1' });
    assert.deepEqual(acquireRequest('call-1', 1), { action: 'acquire', callId: 'call-1' });
    assert.deepEqual(acquireRequest('call-1', 2), { action: 'acquire', callId: 'call-1', session: 2 });
    assert.deepEqual(acquireRequest('call-1', Number.NaN), { action: 'acquire', callId: 'call-1' });
});

test('the finish wait grows with the audio not yet finalised, within its bounds', () => {
    assert.equal(finishWaitMs(0, 5000, 2000, 60000), 5000);
    assert.equal(finishWaitMs(17, 5000, 2000, 60000), 39000);
    assert.equal(finishWaitMs(3600, 5000, 2000, 60000), 60000);
    assert.equal(finishWaitMs(10, 5000, 2000, 1000), 5000);
});
