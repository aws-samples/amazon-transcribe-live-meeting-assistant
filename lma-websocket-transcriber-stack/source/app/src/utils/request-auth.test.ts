/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Which requests the transcriber answers without an access token: only the
 * load balancer's health check (GET of its exact path), the capabilities
 * document (GET of its exact path) and CORS preflights;
 * and how many requests one client address may make. The server here is a
 * real Fastify instance with the real hook, the real rate limit plugin and the
 * real WebSocket plugin; only the token verification is a stub, so no user
 * pool is needed.
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import fastify, { FastifyInstance } from 'fastify';
import websocket from '@fastify/websocket';
import type { IncomingMessage } from 'node:http';

// jwt-verifier builds its Cognito verifier at load only when USERPOOL_CLIENT_IDS
// is set (a developer's .env may set it), and that verifier checks the format of
// the user pool id; the placeholder keeps the import working either way. The
// stub below does the verification.
process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';

const VALID = 'valid-access-token';

const stubVerify = async (token: string): Promise<Record<string, unknown>> => {
    if (token === VALID) {
        return { sub: 'sub-ana', username: 'ana', 'cognito:groups': ['User'] };
    }
    throw new Error('token is not valid');
};

// injectWS builds the upgrade request from this context; unlike a connection
// it has no socket unless given one, and request.ip reads the socket's address.
const viaSocket = (headers: Record<string, string> = {}): Partial<IncomingMessage> =>
    ({ socket: { remoteAddress: '10.0.1.25' }, headers }) as unknown as Partial<IncomingMessage>;

const buildServer = async (requestsPerMinute?: number, logLines?: string[]): Promise<FastifyInstance> => {
    const { registerRequestAuthentication, HEALTH_CHECK_PATH, trustProxy } = await import('./request-auth');
    const { getAuthenticatedCaller } = await import('./jwt-verifier');
    const { CAPABILITIES_PATH, sendCapabilities } = await import('./token-protocol');
    // Wired as index.ts wires it: the WebSocket plugin registered unawaited
    // before the hook, and the routes added once it has loaded.
    const logger = logLines
        ? { level: 'debug', stream: { write: (chunk: string) => logLines.push(chunk) } }
        : false;
    const app = fastify({ logger, trustProxy });
    app.register(websocket);
    registerRequestAuthentication(app, stubVerify, requestsPerMinute);
    await app.after();
    // Answers each message with the caller the connection was verified as.
    app.get('/api/v1/ws', { websocket: true }, (socket, request) => {
        socket.on('message', () => socket.send(JSON.stringify(getAuthenticatedCaller(request) ?? null)));
    });
    app.get(HEALTH_CHECK_PATH, () => ({ Healthy: true }));
    app.get(CAPABILITIES_PATH, (_request, reply) => sendCapabilities(reply));
    await app.ready();
    return app;
};

// Upgrade URLs without a valid token, with query strings of every kind,
// including ones that name other routes.
const UPGRADES_WITHOUT_VALID_TOKEN = [
    '/api/v1/ws',
    '/api/v1/ws?x=1',
    '/api/v1/ws?health',
    '/api/v1/ws?x=health',
    '/api/v1/ws?next=/health/check',
    '/api/v1/ws?probe=healthcheck&authorization=Bearer%20not-a-token',
    '/api/v1/ws?authorization=not-a-bearer-value',
];

test('an upgrade with any query string needs a valid token', async () => {
    const app = await buildServer();
    try {
        for (const url of UPGRADES_WITHOUT_VALID_TOKEN) {
            const response = await app.inject({
                method: 'GET',
                url,
                headers: { connection: 'upgrade', upgrade: 'websocket', 'sec-websocket-version': '13' },
            });
            assert.equal(response.statusCode, 401, url);
        }
    } finally {
        await app.close();
    }
});

test('a WebSocket with any query string opens only with a valid token', async () => {
    const app = await buildServer();
    try {
        for (const url of UPGRADES_WITHOUT_VALID_TOKEN) {
            await assert.rejects(app.injectWS(url, viaSocket()), /401/, url);
        }
    } finally {
        await app.close();
    }
});

test('the health check answers without a token', async () => {
    const app = await buildServer();
    try {
        for (const url of ['/health/check', '/health/check?from=elb']) {
            const response = await app.inject({ method: 'GET', url });
            assert.equal(response.statusCode, 200, url);
        }
    } finally {
        await app.close();
    }
});

test('only the exact health check path is answered without a token', async () => {
    const app = await buildServer();
    try {
        for (const url of ['/health/check/', '/healthz', '/api/v1/ws/health/check', '/health/check/../../api/v1/ws']) {
            const response = await app.inject({ method: 'GET', url });
            assert.equal(response.statusCode, 401, url);
        }
    } finally {
        await app.close();
    }
});

test('the capabilities document answers without a token, and names the token subprotocol', async () => {
    const app = await buildServer();
    try {
        for (const url of ['/api/v1/capabilities', '/api/v1/capabilities?x=1']) {
            const response = await app.inject({ method: 'GET', url });
            assert.equal(response.statusCode, 200, url);
            assert.deepEqual(response.json(), { tokenProtocol: 'lma-transcriber' }, url);
            assert.equal(response.headers['cache-control'], 'no-store', url);
            assert.equal(response.headers['access-control-allow-origin'], '*', url);
        }
    } finally {
        await app.close();
    }
});

test('only a GET of the exact capabilities path is answered without a token', async () => {
    const app = await buildServer();
    try {
        for (const url of ['/api/v1/capabilities/', '/api/v1/capability', '/api/v1/ws/capabilities', '/api/v2/capabilities']) {
            const response = await app.inject({ method: 'GET', url });
            assert.equal(response.statusCode, 401, url);
        }
        for (const method of ['POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'] as const) {
            const response = await app.inject({ method, url: '/api/v1/capabilities' });
            assert.equal(response.statusCode, 401, method);
        }
    } finally {
        await app.close();
    }
});

test('a GET without a token of a path the server does not exempt is answered 401', async () => {
    // What a client reads as "this transcriber does not accept tokens as
    // subprotocols": a transcriber without the capabilities route exempts no
    // such path, and its hook answers a GET of it, like any other path, 401.
    const app = await buildServer();
    try {
        const response = await app.inject({ method: 'GET', url: '/api/v1/not-a-route' });
        assert.equal(response.statusCode, 401);
    } finally {
        await app.close();
    }
});

test('an upgrade with a valid token opens with the verified caller on the connection', async () => {
    const app = await buildServer();
    try {
        const ws = await app.injectWS(`/api/v1/ws?authorization=${encodeURIComponent(`Bearer ${VALID}`)}`, viaSocket());
        const answered = new Promise<string>((resolve) => ws.once('message', (data) => resolve(String(data))));
        ws.send('who');
        const first = await answered;
        assert.deepEqual(JSON.parse(first), { sub: 'sub-ana', username: 'ana', groups: ['User'] });
        ws.terminate();
    } finally {
        await app.close();
    }
});

test('only a GET of the exact health check or capabilities path and CORS preflights skip authentication', async () => {
    const { isAnsweredWithoutToken } = await import('./request-auth');
    assert.equal(isAnsweredWithoutToken({ method: 'GET', url: '/health/check' }), true);
    assert.equal(isAnsweredWithoutToken({ method: 'GET', url: '/api/v1/capabilities' }), true);
    assert.equal(isAnsweredWithoutToken({ method: 'GET', url: '/api/v1/capabilities?x=1' }), true);
    for (const url of ['/api/v1/capabilities/', '/API/V1/CAPABILITIES', '/api/v1/ws?/api/v1/capabilities']) {
        assert.equal(isAnsweredWithoutToken({ method: 'GET', url }), false, url);
    }
    for (const method of ['HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']) {
        assert.equal(isAnsweredWithoutToken({ method, url: '/api/v1/capabilities' }), false, method);
    }
    assert.equal(isAnsweredWithoutToken({ method: 'GET', url: '/health/check?x=1' }), true);
    assert.equal(isAnsweredWithoutToken({ method: 'OPTIONS', url: '/api/v1/ws' }), true);
    assert.equal(isAnsweredWithoutToken({ method: 'OPTIONS', url: '/health/check' }), true);
    for (const url of ['/api/v1/ws?health', '/api/v1/ws?x=/health/check', '/health', '/health/check/', '/HEALTH/CHECK']) {
        assert.equal(isAnsweredWithoutToken({ method: 'GET', url }), false, url);
    }
    for (const method of ['HEAD', 'POST', 'PUT', 'PATCH', 'DELETE']) {
        assert.equal(isAnsweredWithoutToken({ method, url: '/health/check' }), false, method);
    }
});

test('a method other than GET on the health check path needs a token', async () => {
    const app = await buildServer();
    try {
        for (const method of ['POST', 'PUT', 'PATCH', 'DELETE', 'HEAD'] as const) {
            const response = await app.inject({ method, url: '/health/check' });
            assert.equal(response.statusCode, 401, method);
        }
        const withToken = await app.inject({
            method: 'POST',
            url: '/health/check',
            headers: { authorization: `Bearer ${VALID}` },
        });
        // Authenticated, then not found: the path has no POST route.
        assert.equal(withToken.statusCode, 404);
    } finally {
        await app.close();
    }
});

// The X-Forwarded-For a request carries when it reaches the task: the viewer's
// address, which CloudFront appends, then the CloudFront server's, which the
// load balancer appends.
const forwardedFor = (viewer: string, claimed?: string): Record<string, string> => ({
    'x-forwarded-for': [claimed, viewer, '198.51.100.7'].filter(Boolean).join(', '),
});

const upgradeFrom = (viewer: string, claimed?: string) => ({
    connection: 'upgrade',
    upgrade: 'websocket',
    'sec-websocket-version': '13',
    ...forwardedFor(viewer, claimed),
});

test('upgrade attempts from one client over the limit are answered 429', async () => {
    const app = await buildServer(3);
    try {
        const statuses: number[] = [];
        for (let i = 0; i < 5; i += 1) {
            const response = await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('203.0.113.10') });
            statuses.push(response.statusCode);
            if (response.statusCode === 429) {
                assert.match(response.json().message, /^Too many requests from this address\. Retry in /);
                assert.ok(Number(response.headers['retry-after']) > 0);
            }
        }
        assert.deepEqual(statuses, [401, 401, 401, 429, 429]);
        // A valid token does not lift the limit.
        await assert.rejects(
            app.injectWS(`/api/v1/ws?authorization=${encodeURIComponent(`Bearer ${VALID}`)}`, viaSocket(forwardedFor('203.0.113.10'))),
            /429/
        );
    } finally {
        await app.close();
    }
});

test('requests from different clients are limited separately', async () => {
    const app = await buildServer(2);
    try {
        for (const viewer of ['203.0.113.20', '203.0.113.21']) {
            for (let i = 0; i < 2; i += 1) {
                const response = await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom(viewer) });
                assert.equal(response.statusCode, 401, viewer);
            }
        }
        const over = await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('203.0.113.20') });
        assert.equal(over.statusCode, 429);
        const other = await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('203.0.113.22') });
        assert.equal(other.statusCode, 401);
    } finally {
        await app.close();
    }
});

test('the client is the address CloudFront forwarded, whatever the client put before it', async () => {
    const app = await buildServer(2);
    try {
        for (const claimed of ['192.0.2.1', '192.0.2.2', '192.0.2.3']) {
            await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('203.0.113.30', claimed) });
        }
        const response = await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('203.0.113.30', '192.0.2.4') });
        assert.equal(response.statusCode, 429);
    } finally {
        await app.close();
    }
});

test('the auth log names the address the server resolved', async () => {
    const lines: string[] = [];
    const app = await buildServer(undefined, lines);
    try {
        await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('203.0.113.40', '192.0.2.9') });
        const authorized = await app.injectWS(
            `/api/v1/ws?authorization=${encodeURIComponent(`Bearer ${VALID}`)}`,
            viaSocket(forwardedFor('203.0.113.41', '192.0.2.10'))
        );
        authorized.terminate();
    } finally {
        await app.close();
    }
    const auth = lines
        .map((line) => JSON.parse(line) as { level: number; msg: string })
        .filter((record) => record.msg.startsWith('[AUTH]'));
    const refused = auth.filter((record) => record.msg.includes('Returning 401'));
    const opened = auth.filter((record) => record.msg.includes('Connection request authorized'));
    assert.equal(refused.length, 1, JSON.stringify(auth));
    assert.equal(opened.length, 1, JSON.stringify(auth));
    for (const record of auth) {
        assert.match(record.msg, /^\[AUTH\]: \[203\.0\.113\.4[01]\] - /, record.msg);
    }
    assert.match(refused[0].msg, /^\[AUTH\]: \[203\.0\.113\.40\] /);
    assert.match(opened[0].msg, /^\[AUTH\]: \[203\.0\.113\.41\] /);
    // Lines at info level (30) and above leave out the X-Forwarded-For entries
    // the client sent; the debug line before verification keeps the header.
    for (const record of auth.filter((r) => r.level >= 30)) {
        assert.ok(!/192\.0\.2\./.test(record.msg), record.msg);
    }
});

test('the health check GET is never limited or authenticated', async () => {
    const app = await buildServer(2);
    try {
        for (let i = 0; i < 20; i += 1) {
            const response = await app.inject({ method: 'GET', url: '/health/check' });
            assert.equal(response.statusCode, 200);
            assert.equal(response.headers['x-ratelimit-limit'], undefined);
        }
        // Nor do health checks use up a client's allowance.
        const response = await app.inject({ method: 'GET', url: '/api/v1/ws', headers: upgradeFrom('127.0.0.1') });
        assert.equal(response.statusCode, 401);
    } finally {
        await app.close();
    }
});

test('messages on an established WebSocket are not counted against the limit', async () => {
    const app = await buildServer(2);
    try {
        const url = `/api/v1/ws?authorization=${encodeURIComponent(`Bearer ${VALID}`)}`;
        const ws = await app.injectWS(url, viaSocket(forwardedFor('203.0.113.40')));
        for (let i = 0; i < 10; i += 1) {
            const answered = new Promise<string>((resolve) => ws.once('message', (data) => resolve(String(data))));
            ws.send(`message ${i}`);
            assert.equal(JSON.parse(await answered).sub, 'sub-ana');
        }
        // One request of the allowance of two is used: the upgrade.
        const second = await app.injectWS(url, viaSocket(forwardedFor('203.0.113.40')));
        second.terminate();
        ws.terminate();
        await assert.rejects(app.injectWS(url, viaSocket(forwardedFor('203.0.113.40'))), /429/);
    } finally {
        await app.close();
    }
});

test('the request limit is a positive whole number, else 300 a minute', async () => {
    const { parseRequestRateLimit, DEFAULT_REQUEST_RATE_LIMIT_PER_MINUTE } = await import('./request-auth');
    assert.equal(DEFAULT_REQUEST_RATE_LIMIT_PER_MINUTE, 300);
    assert.equal(parseRequestRateLimit('1000'), 1000);
    for (const value of [undefined, '', '0', '-5', '2.5', 'many']) {
        assert.equal(parseRequestRateLimit(value), 300, String(value));
    }
});
