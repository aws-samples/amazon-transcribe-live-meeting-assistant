/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { FastifyRequest, FastifyReply } from 'fastify';
import { readFileSync } from 'node:fs';
import { CognitoJwtVerifier, JwtVerifier } from 'aws-jwt-verify';
import type { Jwks } from 'aws-jwt-verify/jwk';
import dotenv from 'dotenv';
import { normalizeErrorForLogging } from './common';
import { describeRequest, redactTokenLike } from './log-redaction';
import { claimedGroups, effectiveRole, mayUseTranscriber } from './roles';
import { tokensFromProtocols } from './token-protocol';

// dotenv v17 prints an "injected env" banner to stdout by default; quiet
// suppresses it to keep production logs clean.
dotenv.config({ quiet: true });

const USERPOOL_ID = process.env['USERPOOL_ID'] || '';

type queryobj = {
    authorization: string
};

type headersobj = {
    authorization: string
};

/**
 * Identity of the authenticated caller, taken from the VERIFIED access token
 * and stashed on the request so the websocket handlers can authorize per-call
 * actions (see requireCallOwner in index.ts).
 *
 * `sub` is the Cognito user id — stable, and not something the client can
 * choose. Anything the client sends in a message body (including callId) is
 * untrusted; only this is trustworthy.
 */
export type AuthenticatedCaller = {
    sub: string;
    username?: string;
    /** Cognito groups from the verified token; 'Admin' gates admin-only routes. */
    groups: string[];
};

/** Retrieve the identity established by jwtVerifier for this connection. */
export const getAuthenticatedCaller = (
    request: FastifyRequest
): AuthenticatedCaller | undefined =>
    (request as FastifyRequest & { lmaCaller?: AuthenticatedCaller }).lmaCaller;

/**
 * Verifies a Cognito access token and answers its claims; throws when the token
 * is not a valid access token of this deployment's user pool, issued to one of
 * the transcriber's app clients. A parameter of the checks below so that tests
 * can run them without a user pool.
 */
export type AccessTokenVerifier = (accessToken: string) => Promise<Record<string, unknown>>;

/**
 * The app clients whose access tokens the transcriber admits, from a
 * comma-separated value (USERPOOL_CLIENT_IDS). The stack sets it to the web app
 * client, which the web UI, the browser extension and the Desktop Capture Apps
 * all sign in through.
 */
export const allowedClientIds = (value: string | undefined): string[] =>
    (value ?? '')
        .split(',')
        .map((id) => id.trim())
        .filter((id) => id.length > 0);

/**
 * The warning the server logs once at startup when no app client is configured
 * (USERPOOL_CLIENT_IDS is empty or unset), or undefined when one is. With no
 * client the transcriber answers every connection with 401, so a local run
 * without the variable is named in the log before the first request arrives.
 */
export const clientConfigurationWarning = (value: string | undefined): string | undefined =>
    allowedClientIds(value).length === 0
        ? 'USERPOOL_CLIENT_IDS is empty or unset: no app client is configured, so every connection will be ' +
          'answered with 401. Set it to the web app client id (comma-separated for several).'
        : undefined;

/**
 * A verifier for access tokens of `userPoolId` issued to one of `clientIds`.
 * With no client id it admits no token. `jwks`, when given, is used in place of
 * the user pool's published keys (tests).
 */
export const createAccessTokenVerifier = (
    userPoolId: string,
    clientIds: readonly string[],
    jwks?: Jwks
): AccessTokenVerifier => {
    if (clientIds.length === 0) {
        return async () => {
            throw new Error('No app client is configured for the transcriber (USERPOOL_CLIENT_IDS).');
        };
    }
    const verifier = CognitoJwtVerifier.create({ userPoolId, tokenUse: 'access', clientId: [...clientIds] });
    if (jwks) {
        verifier.cacheJwks(jwks);
    }
    return async (accessToken) => (await verifier.verify(accessToken)) as unknown as Record<string, unknown>;
};

/**
 * The only issuer a local deployment's tokens may name (docs/local-deployment.md).
 * Names under `.invalid` cannot resolve, so the local verifier can never be
 * pointed at an identity provider on the network.
 */
export const LOCAL_ISSUER_PREFIX = 'https://lma-local.invalid/';

/**
 * A verifier for access tokens of a local deployment of LMA, which has one
 * local user and no user pool: tokens issued by `issuer` (under
 * LOCAL_ISSUER_PREFIX), signed with a key of `jwks`, with `token_use` access and
 * a `client_id` among `clientIds`. The keys are given, never fetched.
 */
export const createLocalAccessTokenVerifier = (
    issuer: string,
    clientIds: readonly string[],
    jwks: Jwks
): AccessTokenVerifier => {
    if (!issuer.startsWith(LOCAL_ISSUER_PREFIX)) {
        throw new Error(`A local deployment's issuer must start with ${LOCAL_ISSUER_PREFIX}`);
    }
    if (clientIds.length === 0) {
        return async () => {
            throw new Error('No app client is configured for the transcriber (USERPOOL_CLIENT_IDS).');
        };
    }
    const verifier = JwtVerifier.create({
        issuer,
        audience: null,
        // Never contacted: the keys are cached below, and a token naming another
        // key is rejected when this name does not resolve.
        jwksUri: `${LOCAL_ISSUER_PREFIX}jwks.json`,
        customJwtCheck: ({ payload }) => {
            if (payload['token_use'] !== 'access') {
                throw new Error('Not an access token.');
            }
            if (!clientIds.includes(String(payload['client_id']))) {
                throw new Error('Not issued to an allowed client.');
            }
        },
    });
    verifier.cacheJwks(jwks);
    return async (accessToken) => (await verifier.verify(accessToken)) as unknown as Record<string, unknown>;
};

/**
 * The verifier this server uses: the user pool's, or, when LMA_LOCAL_JWKS_FILE
 * and LMA_LOCAL_ISSUER are both set (only the local deployment's compose file
 * sets them), the local deployment's.
 */
export const configuredVerifier = (environ: NodeJS.ProcessEnv = process.env): AccessTokenVerifier => {
    const clientIds = allowedClientIds(environ['USERPOOL_CLIENT_IDS']);
    const jwksFile = environ['LMA_LOCAL_JWKS_FILE'] || '';
    const issuer = environ['LMA_LOCAL_ISSUER'] || '';
    if (jwksFile || issuer) {
        if (!jwksFile || !issuer) {
            throw new Error('LMA_LOCAL_JWKS_FILE and LMA_LOCAL_ISSUER are set together or not at all.');
        }
        const jwks = JSON.parse(readFileSync(jwksFile, 'utf-8')) as Jwks;
        return createLocalAccessTokenVerifier(issuer, clientIds, jwks);
    }
    return createAccessTokenVerifier(environ['USERPOOL_ID'] || USERPOOL_ID, clientIds);
};

const verifyWithUserPool: AccessTokenVerifier = configuredVerifier();

/** The result of checking an `authorization` value: the verified caller, or why it was not admitted. */
export type BearerCheck =
    | { readonly ok: true; readonly caller: AuthenticatedCaller }
    | { readonly ok: false; readonly status: 401 | 403; readonly reason: string };

/**
 * The `authorization` value a request carries: the query string's, else the
 * header's, else `Bearer <token>` for an access token offered as a WebSocket
 * subprotocol (utils/token-protocol.ts).
 */
export const authorizationOf = (request: FastifyRequest): string | undefined => {
    const query = (request.query ?? {}) as Partial<queryobj>;
    const headers = (request.headers ?? {}) as Partial<headersobj>;
    const auth = query.authorization || headers.authorization;
    if (typeof auth === 'string' && auth) {
        return auth;
    }
    const { access } = tokensFromProtocols(request.headers?.['sec-websocket-protocol']);
    return access ? `Bearer ${access}` : undefined;
};

/**
 * Check an `authorization` value (`Bearer <access token>`): the token must be a
 * valid access token of the user pool, issued to one of the transcriber's app
 * clients, of a role that may use the transcriber.
 * The reason never quotes the token.
 */
export const checkBearer = async (
    auth: string | undefined,
    verify: AccessTokenVerifier = verifyWithUserPool
): Promise<BearerCheck> => {
    if (!auth) {
        return { ok: false, status: 401, reason: 'No authorization query string or header found.' };
    }
    const match = auth.match(/^Bearer (.+)$/);
    if (!match) {
        return { ok: false, status: 401, reason: 'No Bearer token found in header or query string.' };
    }
    let payload: Record<string, unknown> | undefined;
    try {
        payload = await verify(match[1]);
    } catch (err) {
        return {
            ok: false,
            status: 401,
            reason: `Error Authorizing client connection. ${redactTokenLike(normalizeErrorForLogging(err))}`,
        };
    }
    const sub = payload?.['sub'];
    if (!payload || typeof sub !== 'string' || !sub) {
        return { ok: false, status: 401, reason: 'Connection not authorized.' };
    }
    const groups = claimedGroups(payload);
    // Only the roles the role matrix lists for meeting capture may stream.
    // 403 rather than 401: the token is valid, its role is not admitted.
    if (!mayUseTranscriber(groups)) {
        return { ok: false, status: 403, reason: `Role ${effectiveRole(groups)} may not use the transcriber.` };
    }
    const username = payload['username'];
    return {
        ok: true,
        caller: { sub, username: typeof username === 'string' && username ? username : undefined, groups },
    };
};

export const jwtVerifier = async (
    request: FastifyRequest,
    reply: FastifyReply,
    verify: AccessTokenVerifier = verifyWithUserPool
) => {
    // The address the server resolved through its trustProxy setting, the one
    // the request rate limit counts (see TRUSTED_PROXY_HOPS in request-auth.ts).
    const clientIP = request.ip;
    // The bearer token may arrive in the query string as well as in a header, so
    // every log line below describes the request through describeRequest(): the
    // path with the query string dropped, plus an allowlist of header names.
    // These lines are written at info level and above, so the whole
    // X-Forwarded-For is left out; the debug line in request-auth.ts has it.
    const requestDescription = describeRequest(request, { describeBriefly: true });

    const check = await checkBearer(authorizationOf(request), verify);
    if (!check.ok) {
        const message = `[AUTH]: [${clientIP}] - ${check.reason} Returning ${check.status}. ${requestDescription}`;
        if (check.status === 403) {
            request.log.warn(message);
        } else {
            request.log.error(message);
        }
        return reply.status(check.status).send();
    }
    // Stash the verified identity for downstream per-call authorization.
    // Without this the handlers only know "some valid pool user", which is
    // not enough to stop one user acting on another user's call.
    (request as FastifyRequest & { lmaCaller?: AuthenticatedCaller }).lmaCaller = check.caller;
    request.log.info(`[AUTH]: [${clientIP}] - Connection request authorized. ${requestDescription}`);

    return;
};
