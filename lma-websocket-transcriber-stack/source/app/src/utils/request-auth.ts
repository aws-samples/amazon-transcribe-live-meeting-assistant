/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import type { FastifyInstance, FastifyRequest } from 'fastify';
import { getClientIP } from './headers';
import { describeRequest } from './log-redaction';
import { AccessTokenVerifier, jwtVerifier } from './jwt-verifier';

/** The load balancer's health check (HealthCheckPath in lma-websocket-transcriber.yaml). */
export const HEALTH_CHECK_PATH = '/health/check';

/** A request URL's path: everything before the query string. */
export const requestPath = (url: string): string => url.split('?')[0];

/**
 * Whether a request is answered without an access token: the load balancer's
 * health check, matched on the exact path, and CORS preflights, which carry no
 * credentials by design. Every other request, the WebSocket upgrade included,
 * is authenticated.
 */
export const isAnsweredWithoutToken = (request: Pick<FastifyRequest, 'url' | 'method'>): boolean =>
    request.method === 'OPTIONS' || requestPath(request.url) === HEALTH_CHECK_PATH;

/**
 * Authenticate at onRequest, which runs BEFORE body parsing: authentication
 * needs only the headers, and rejecting early means an unauthenticated request
 * never gets a body buffered for it on a task that is also transcribing live
 * meetings.
 */
export const registerRequestAuthentication = (server: FastifyInstance, verify?: AccessTokenVerifier): void => {
    server.addHook('onRequest', async (request, reply) => {
        if (isAnsweredWithoutToken(request)) {
            return;
        }
        server.log.debug(
            `[AUTH]: [${getClientIP(request.headers)}] - Received onRequest hook for authentication. ${describeRequest(
                request
            )}`
        );
        await jwtVerifier(request, reply, verify);
    });
};
