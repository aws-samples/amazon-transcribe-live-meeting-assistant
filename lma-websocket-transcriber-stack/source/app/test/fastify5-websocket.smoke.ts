/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 *
 * Smoke test for the Fastify 3->5 + @fastify/websocket 5->11 dependency
 * migration (Dependabot PRs #367 / #369, consolidated in PR #400).
 *
 * The production server (src/index.ts) auto-listens on import and requires a
 * live Cognito user pool, so it can't be imported directly in a unit test.
 * Instead this test reconstructs the two things the major-version bump actually
 * changed, wired exactly as index.ts wires them, and exercises them against the
 * REAL installed fastify@5 / @fastify/websocket@11 / pino-pretty@13 / ws@8:
 *
 *   1. fastify({ logger: buildLoggerOptions(...) }) — the logger options
 *      index.ts builds, in the default JSON format (base, timestamp,
 *      formatters, mixin, stream) and in the LOG_FORMAT=text format (the
 *      pino-pretty transport); an option fastify rejects throws at
 *      construction / ready.
 *   2. server.get(path, { websocket: true }, (socket, request) => ...)
 *      — @fastify/websocket v11 passes the WebSocket as the FIRST arg
 *        (v5 passed a { socket } wrapper as `connection`). Calling
 *        socket.on(...) proves the new signature is live.
 *
 * A real ws client connects, sends a binary "audio" frame, and asserts the
 * server echoes it back — end-to-end proof the plugin routes messages under
 * the new API. No AWS is required.
 *
 * Run: npm run smoke
 * Exit 0 = pass, non-zero = fail.
 */
import fastify from 'fastify';
import websocket from '@fastify/websocket';
import WebSocket from 'ws';
import assert from 'assert';
import { buildLoggerOptions } from '../src/utils/logger-options';

const PORT = parseInt(process.env['SMOKE_PORT'] ?? '38080', 10);
const HOST = '127.0.0.1';

async function main(): Promise<void> {
    // (1) The logger options src/index.ts builds — must not throw on fastify 5.
    // The text format is constructed and closed here; the server below runs
    // with the default JSON format, as a deployed task does.
    const textServer = fastify({
        logger: buildLoggerOptions({ level: 'warn', format: 'text' }),
        disableRequestLogging: true,
    });
    await textServer.ready();
    await textServer.close();

    const server = fastify({
        logger: buildLoggerOptions({ level: 'warn' }),
        disableRequestLogging: true,
    });

    // Mirror index.ts's exact wiring so this test guards the real production
    // setup, not an idealized one:
    //   - register(websocket) is NOT awaited
    //   - a global onRequest hook is added, which skips the requests the
    //     server answers without a token (its own isAnsweredWithoutToken)
    //   - the websocket route is registered inside server.after()
    // If the route were registered at top level (before the plugin's onRoute
    // hook is wired), fastify 5 / @fastify/websocket 11 would dispatch the
    // upgrade to the normal HTTP handler and the handler's first arg would be a
    // FastifyRequest (no .on) instead of the socket -> "ws.on is not a function"
    // -> HTTP 500 on every connect. The assertions below fail loudly in that case.
    server.register(websocket);

    // request-auth loads jwt-verifier, which builds its Cognito verifier on load
    // only when USERPOOL_CLIENT_IDS is set (a developer's .env may set it); that
    // verifier checks the format of the user pool id, so a placeholder keeps the
    // import working either way. Nothing is verified.
    process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';
    const { isAnsweredWithoutToken } = await import('../src/utils/request-auth');
    server.addHook('onRequest', async (request) => {
        if (isAnsweredWithoutToken(request)) {
            return; // the health check and CORS preflights: no token, as in index.ts
        }
        // simulate successful auth (index.ts runs jwtVerifier here)
    });

    let serverSawMessage = false;
    let handlerGotSocket = false;

    server.after(() => {
        // (2) @fastify/websocket v11 socket-first handler signature (index.ts).
        server.get('/api/v1/ws', { websocket: true }, (socket, request) => {
            assert.ok(typeof (socket as WebSocket).on === 'function',
                'handler arg 1 must be the WebSocket (v11 signature) — if this is a '
                + 'FastifyRequest, the upgrade fell through to the HTTP handler '
                + '(register/route ordering bug)');
            assert.ok(request && typeof request.url === 'string',
                'handler arg 2 must be the FastifyRequest');
            handlerGotSocket = true;
            socket.on('message', (data: WebSocket.RawData) => {
                serverSawMessage = true;
                socket.send(data); // echo the audio frame back
            });
        });
    });

    // Health route mirrors index.ts:114 — proves plain routes coexist with the WS plugin.
    server.get('/health/check', (_request, reply) => {
        reply.code(200).send({ 'Http-Status': 200, Healthy: true });
    });

    await server.listen({ port: PORT, host: HOST });

    try {
        // HTTP route works under fastify 5.
        const health = await fetch(`http://${HOST}:${PORT}/health/check`);
        assert.strictEqual(health.status, 200, '/health/check should return 200');
        const body = await health.json() as { Healthy?: boolean };
        assert.strictEqual(body.Healthy, true, '/health/check body.Healthy should be true');

        // WebSocket round-trip through @fastify/websocket v11.
        await new Promise<void>((resolve, reject) => {
            const ws = new WebSocket(`ws://${HOST}:${PORT}/api/v1/ws`);
            const timer = setTimeout(() => reject(new Error('WS round-trip timed out (10s)')), 10_000);
            const payload = Buffer.from([0x52, 0x49, 0x46, 0x46, 0x00, 0x01, 0x02, 0x03]); // fake stereo PCM frame

            ws.on('open', () => ws.send(payload));
            ws.on('message', (echo: WebSocket.RawData) => {
                clearTimeout(timer);
                assert.ok(Buffer.isBuffer(echo) || echo instanceof ArrayBuffer || Array.isArray(echo),
                    'echo should be binary');
                assert.ok(Buffer.from(echo as Buffer).equals(payload),
                    'server should echo the exact audio frame back');
                ws.close();
                resolve();
            });
            ws.on('error', reject);
        });

        assert.ok(handlerGotSocket, 'websocket route handler must have received the socket (upgrade recognized)');
        assert.ok(serverSawMessage, 'server-side message handler (v11 signature) must have fired');
        console.log('PASS: fastify 5 booted with the JSON and text logger options, health route 200, and @fastify/websocket v11 echoed the audio frame.');
    } finally {
        await server.close();
    }
}

main().then(
    () => process.exit(0),
    (err) => {
        console.error('FAIL:', err instanceof Error ? err.message : err);
        process.exit(1);
    },
);
