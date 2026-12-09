/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import rateLimit from '@fastify/rate-limit';
import type { FastifyInstance, FastifyReply, FastifyRequest } from 'fastify';
import { describeRequest } from './log-redaction';
import { AccessTokenVerifier, jwtVerifier } from './jwt-verifier';
import { CAPABILITIES_PATH } from './token-protocol';

/** The load balancer's health check (HealthCheckPath in lma-websocket-transcriber.yaml). */
export const HEALTH_CHECK_PATH = '/health/check';

/**
 * The number of proxies in front of the server whose addresses are trusted.
 * Requests reach the task from the CloudFront distribution through the
 * Application Load Balancer. The task's security group admits connections only
 * from the load balancer's security group, so the server's immediate peer is a
 * load balancer node; the load balancer forwards a request to the target group
 * only when it carries the distribution's origin header
 * (TranscribingWebsocketLoadBalancerListenerRule1). CloudFront appends the
 * viewer's address to X-Forwarded-For, and the load balancer appends the
 * address of the CloudFront server that connected to it. Trusting those two
 * hops makes `request.ip` the viewer's address, the entry CloudFront wrote;
 * entries before it are whatever the client sent and are not used. The load
 * balancer's own health checks connect directly and carry no X-Forwarded-For,
 * so their `request.ip` is the load balancer node's address.
 */
export const TRUSTED_PROXY_HOPS = 2;

/**
 * Fastify's `trustProxy`: trust the first TRUSTED_PROXY_HOPS addresses, counted
 * from the server's immediate peer (hop 0) back along X-Forwarded-For. A
 * function, because Fastify 5 no longer takes a hop count.
 */
export const trustProxy = (_address: string, hop: number): boolean => hop < TRUSTED_PROXY_HOPS;

/** HTTP requests a client address may make per minute when REQUEST_RATE_LIMIT_PER_MINUTE is not set. */
export const DEFAULT_REQUEST_RATE_LIMIT_PER_MINUTE = 300;

/**
 * The per-client request limit from REQUEST_RATE_LIMIT_PER_MINUTE: a positive
 * whole number, else the default.
 */
export const parseRequestRateLimit = (value: string | undefined): number => {
    const parsed = Number(value);
    return Number.isInteger(parsed) && parsed > 0 ? parsed : DEFAULT_REQUEST_RATE_LIMIT_PER_MINUTE;
};

/** A request URL's path: everything before the query string. */
export const requestPath = (url: string): string => url.split('?')[0];

/**
 * The load balancer's health check: a GET of the exact health check path. The
 * target group's health check sends GET (HTTP health checks of an Application
 * Load Balancer always do), and nothing else probes the path.
 */
export const isHealthCheck = (request: Pick<FastifyRequest, 'url' | 'method'>): boolean =>
    request.method === 'GET' && requestPath(request.url) === HEALTH_CHECK_PATH;

/**
 * A GET of the exact capabilities path (token-protocol.ts), which a client
 * reads before it has decided how to send its tokens. Its answer is the same
 * fixed document for every caller.
 */
export const isCapabilitiesRequest = (request: Pick<FastifyRequest, 'url' | 'method'>): boolean =>
    request.method === 'GET' && requestPath(request.url) === CAPABILITIES_PATH;

/**
 * Whether a request is answered without an access token: the load balancer's
 * health check (GET of the exact path), the capabilities document (GET of the
 * exact path) and CORS preflights, which carry no credentials by design. Every
 * other request, the WebSocket upgrade and any other method on either path
 * included, is authenticated.
 */
export const isAnsweredWithoutToken = (request: Pick<FastifyRequest, 'url' | 'method'>): boolean =>
    request.method === 'OPTIONS' || isHealthCheck(request) || isCapabilitiesRequest(request);

type RequestLimiter = (request: FastifyRequest, reply: FastifyReply) => Promise<unknown>;

/**
 * Limit, then authenticate, every HTTP request except the health check. The
 * capabilities document and CORS preflights are limited but not authenticated.
 *
 * The limit counts HTTP requests, WebSocket upgrade attempts among them, per
 * client address (`request.ip`, with IPv6 addresses grouped by /64; see TRUSTED_PROXY_HOPS), in a fixed one-minute
 * window. A request over it is answered 429 before its token is read. Messages
 * on an established WebSocket are not HTTP requests and are not counted. The
 * default limit is far above what a client reconnecting, the browser extension
 * or a desktop app sends, and allows for several users sharing one address.
 * The counts are kept in memory in each task (an LRU of at most 5000
 * addresses, a few hundred kilobytes), so with several tasks a client's limit
 * applies per task.
 *
 * Both run at onRequest, which runs BEFORE body parsing: they need only the
 * headers, and rejecting early means a refused request never gets a body
 * buffered for it on a task that is also transcribing live meetings.
 */
export const registerRequestAuthentication = (
    server: FastifyInstance,
    verify?: AccessTokenVerifier,
    requestsPerMinute: number = parseRequestRateLimit(process.env['REQUEST_RATE_LIMIT_PER_MINUTE'])
): void => {
    // The limiter runs inside the hook below rather than as the plugin's own
    // route hook, so that it runs before authentication: route hooks run after
    // the instance's. The plugin is loaded before the server is ready, so the
    // limiter is set before any request arrives.
    let limitRequest: RequestLimiter | undefined;
    server
        .register(rateLimit, {
            global: false,
            max: requestsPerMinute,
            timeWindow: 60_000,
            errorResponseBuilder: (_request, context) =>
                Object.assign(
                    new Error(`Too many requests from this address. Retry in ${context.after}.`),
                    { statusCode: 429 }
                ),
            onExceeded: (request) => {
                request.log.debug(
                    `[RATE LIMIT]: [${request.ip}] - More than ${requestsPerMinute} requests in a minute. Returning 429. ${describeRequest(
                        request
                    )}`
                );
            },
        })
        .after(() => {
            limitRequest = server.rateLimit();
        });
    server.addHook('onRequest', async (request, reply) => {
        if (isHealthCheck(request)) {
            return;
        }
        if (!limitRequest) {
            throw new Error('The request rate limiter is not loaded.');
        }
        await limitRequest(request, reply);
        if (isAnsweredWithoutToken(request)) {
            return;
        }
        server.log.debug(
            `[AUTH]: [${request.ip}] - Received onRequest hook for authentication. ${describeRequest(
                request
            )}`
        );
        await jwtVerifier(request, reply, verify);
    });
};
