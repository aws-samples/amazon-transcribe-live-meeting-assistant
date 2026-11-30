/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Which requests the transcriber answers without an access token: only the
 * load balancer's health check (by its exact path) and CORS preflights. The
 * server here is a real Fastify instance with the real hook and the real
 * WebSocket plugin; only the token verification is a stub, so no user pool is
 * needed.
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import fastify, { FastifyInstance } from 'fastify';
import websocket from '@fastify/websocket';

// jwt-verifier constructs its Cognito verifier when it is loaded, which needs a
// syntactically valid user pool id; the stub below does the verification.
process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';

const VALID = 'valid-access-token';

const stubVerify = async (token: string): Promise<Record<string, unknown>> => {
    if (token === VALID) {
        return { sub: 'sub-ana', username: 'ana', 'cognito:groups': ['User'] };
    }
    throw new Error('token is not valid');
};

const buildServer = async (): Promise<FastifyInstance> => {
    const { registerRequestAuthentication, HEALTH_CHECK_PATH } = await import('./request-auth');
    const { getAuthenticatedCaller } = await import('./jwt-verifier');
    const app = fastify({ logger: false });
    registerRequestAuthentication(app, stubVerify);
    await app.register(websocket);
    // Answers each message with the caller the connection was verified as.
    app.get('/api/v1/ws', { websocket: true }, (socket, request) => {
        socket.on('message', () => socket.send(JSON.stringify(getAuthenticatedCaller(request) ?? null)));
    });
    app.get(HEALTH_CHECK_PATH, () => ({ Healthy: true }));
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

test('an upgrade without a valid token is refused with 401 whatever its query string names', async () => {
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

test('a WebSocket upgrade without a valid token does not open whatever its query string names', async () => {
    const app = await buildServer();
    try {
        for (const url of UPGRADES_WITHOUT_VALID_TOKEN) {
            await assert.rejects(app.injectWS(url), /401/, url);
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

test('an upgrade with a valid token opens with the verified caller on the connection', async () => {
    const app = await buildServer();
    try {
        const ws = await app.injectWS(`/api/v1/ws?authorization=${encodeURIComponent(`Bearer ${VALID}`)}`);
        const answered = new Promise<string>((resolve) => ws.once('message', (data) => resolve(String(data))));
        ws.send('who');
        const first = await answered;
        assert.deepEqual(JSON.parse(first), { sub: 'sub-ana', username: 'ana', groups: ['User'] });
        ws.terminate();
    } finally {
        await app.close();
    }
});

test('only the exact health check path and CORS preflights skip authentication', async () => {
    const { isAnsweredWithoutToken } = await import('./request-auth');
    assert.equal(isAnsweredWithoutToken({ method: 'GET', url: '/health/check' }), true);
    assert.equal(isAnsweredWithoutToken({ method: 'GET', url: '/health/check?x=1' }), true);
    assert.equal(isAnsweredWithoutToken({ method: 'OPTIONS', url: '/api/v1/ws' }), true);
    for (const url of ['/api/v1/ws?health', '/api/v1/ws?x=/health/check', '/health', '/health/check/', '/HEALTH/CHECK']) {
        assert.equal(isAnsweredWithoutToken({ method: 'GET', url }), false, url);
    }
});
