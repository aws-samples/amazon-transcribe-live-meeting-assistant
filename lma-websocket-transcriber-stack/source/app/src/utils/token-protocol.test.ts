/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Tokens offered as WebSocket subprotocols (token-protocol.ts): how they are
 * read, which subprotocol the server answers with, and, on a real server
 * listening on the loopback address with the real WebSocket plugin options and
 * authentication hook, that a client offering them is admitted with the
 * verified caller and answered with a subprotocol that carries no token. Only
 * the token verification is a stub.
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import type { AddressInfo } from 'node:net';
import fastify, { FastifyInstance } from 'fastify';
import websocket from '@fastify/websocket';
import WebSocket from 'ws';

// jwt-verifier builds its Cognito verifier at load only when USERPOOL_CLIENT_IDS
// is set (a developer's .env may set it), and that verifier checks the format of
// the user pool id; the placeholder keeps the import working either way.
process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';

import { TOKEN_PROTOCOL, WEBSOCKET_PLUGIN_OPTIONS, offeredProtocols, selectProtocol, tokensFromProtocols } from './token-protocol';

const VALID = 'eyJhbGciOiJSUzI1NiJ9.eyJzdWIiOiJ4In0.sig1';

const stubVerify = async (token: string): Promise<Record<string, unknown>> => {
    if (token === VALID) {
        return { sub: 'sub-ana', username: 'ana', 'cognito:groups': ['User'] };
    }
    throw new Error('token is not valid');
};

test('the offered subprotocols are read from one or several headers, in order', () => {
    assert.deepEqual(offeredProtocols(' a, b ,c'), ['a', 'b', 'c']);
    assert.deepEqual(offeredProtocols(['a, b', 'c']), ['a', 'b', 'c']);
    assert.deepEqual(offeredProtocols(undefined), []);
    assert.deepEqual(offeredProtocols(''), []);
});

test('each token is read from its own subprotocol value', () => {
    const header = [
        TOKEN_PROTOCOL,
        `${TOKEN_PROTOCOL}.access-token.${VALID}`,
        `${TOKEN_PROTOCOL}.id-token.id.part.sig`,
        `${TOKEN_PROTOCOL}.refresh-token.r1.r2.r3.r4.r5`,
    ].join(', ');
    assert.deepEqual(tokensFromProtocols(header), { access: VALID, id: 'id.part.sig', refresh: 'r1.r2.r3.r4.r5' });
});

test('a subprotocol without a value, or of another scheme, carries no token', () => {
    assert.deepEqual(tokensFromProtocols(`${TOKEN_PROTOCOL}, ${TOKEN_PROTOCOL}.access-token.`), {});
    assert.deepEqual(tokensFromProtocols('chat, other.access-token.abc'), {});
});

test('the first value of each kind is used', () => {
    const header = `${TOKEN_PROTOCOL}.access-token.first, ${TOKEN_PROTOCOL}.access-token.second`;
    assert.equal(tokensFromProtocols(header).access, 'first');
});

test('the server answers with lma-transcriber, never with a value that carries a token', () => {
    assert.equal(selectProtocol(new Set([`${TOKEN_PROTOCOL}.access-token.${VALID}`, TOKEN_PROTOCOL])), TOKEN_PROTOCOL);
    assert.equal(selectProtocol(new Set([`${TOKEN_PROTOCOL}.access-token.${VALID}`])), false);
    // Other subprotocols are answered as ws answers them by default: the first offered.
    assert.equal(selectProtocol(new Set(['chat', 'superchat'])), 'chat');
});

const listen = async (): Promise<{ app: FastifyInstance; url: string }> => {
    const { registerRequestAuthentication, trustProxy } = await import('./request-auth');
    const { getAuthenticatedCaller } = await import('./jwt-verifier');
    // Wired as index.ts wires it.
    const app = fastify({ logger: false, trustProxy });
    app.register(websocket, WEBSOCKET_PLUGIN_OPTIONS);
    registerRequestAuthentication(app, stubVerify);
    await app.after();
    app.get('/api/v1/ws', { websocket: true }, (socket, request) => {
        socket.on('message', () => socket.send(JSON.stringify(getAuthenticatedCaller(request) ?? null)));
    });
    await app.listen({ host: '127.0.0.1', port: 0 });
    const { port } = app.server.address() as AddressInfo;
    return { app, url: `ws://127.0.0.1:${port}/api/v1/ws` };
};

const opened = (ws: WebSocket): Promise<void> =>
    new Promise((resolve, reject) => {
        ws.once('open', () => resolve());
        ws.once('unexpected-response', (_request, response) => reject(new Error(`HTTP ${response.statusCode}`)));
        ws.once('error', reject);
    });

test('a client offering its access token as a subprotocol is admitted with the verified caller', async () => {
    const { app, url } = await listen();
    try {
        // The token's value offered first: ws's default would answer with it.
        const ws = new WebSocket(url, [`${TOKEN_PROTOCOL}.access-token.${VALID}`, TOKEN_PROTOCOL]);
        await opened(ws);
        assert.equal(ws.protocol, TOKEN_PROTOCOL);
        const answered = new Promise<string>((resolve) => ws.once('message', (data) => resolve(String(data))));
        ws.send('who');
        assert.deepEqual(JSON.parse(await answered), { sub: 'sub-ana', username: 'ana', groups: ['User'] });
        ws.terminate();
    } finally {
        await app.close();
    }
});

test('an access token offered as a subprotocol is verified like one in the query string', async () => {
    const { app, url } = await listen();
    try {
        const ws = new WebSocket(url, [TOKEN_PROTOCOL, `${TOKEN_PROTOCOL}.access-token.not.a.token`]);
        await assert.rejects(opened(ws), /HTTP 401/);
        ws.terminate();
    } finally {
        await app.close();
    }
});

test('a client that offers no token is refused, and one using the query string is unchanged', async () => {
    const { app, url } = await listen();
    try {
        const refused = new WebSocket(url, [TOKEN_PROTOCOL]);
        await assert.rejects(opened(refused), /HTTP 401/);
        refused.terminate();
        const viaQuery = new WebSocket(`${url}?authorization=${encodeURIComponent(`Bearer ${VALID}`)}`);
        await opened(viaQuery);
        assert.equal(viaQuery.protocol, '');
        viaQuery.terminate();
    } finally {
        await app.close();
    }
});
