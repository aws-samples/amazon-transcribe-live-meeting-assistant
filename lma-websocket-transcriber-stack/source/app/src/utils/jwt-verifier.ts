/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { FastifyRequest, FastifyReply } from 'fastify';
import { CognitoJwtVerifier } from 'aws-jwt-verify';
import dotenv from 'dotenv';
import { normalizeErrorForLogging } from './common';
import { describeRequest, redactTokenLike } from './log-redaction';
import { claimedGroups, effectiveRole, mayUseTranscriber } from './roles';
import { tokensFromProtocols } from './token-protocol';

// dotenv v17 prints an "injected env" banner to stdout by default; quiet
// suppresses it to keep production logs clean.
dotenv.config({ quiet: true });

const USERPOOL_ID = process.env['USERPOOL_ID'] || '';
const cognitoJwtVerifier = CognitoJwtVerifier.create({
    userPoolId: USERPOOL_ID,
});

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
 * is not a valid access token of this deployment's user pool. A parameter of
 * the checks below so that tests can run them without a user pool.
 */
export type AccessTokenVerifier = (accessToken: string) => Promise<Record<string, unknown>>;

const verifyWithUserPool: AccessTokenVerifier = async (accessToken) =>
    (await cognitoJwtVerifier.verify(accessToken, { clientId: null, tokenUse: 'access' })) as unknown as Record<
        string,
        unknown
    >;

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
 * valid access token of the user pool, of a role that may use the transcriber.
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
