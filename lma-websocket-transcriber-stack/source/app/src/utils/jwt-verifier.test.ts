/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The transcriber admits access tokens of its user pool only when they were
 * issued to one of its app clients. The tokens here are signed with a key made
 * for the test and checked by the real Cognito verifier, given that key's JWKS
 * in place of the user pool's published one, so the client check that runs is
 * the library's own.
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { createSign, generateKeyPairSync, randomUUID } from 'node:crypto';
import type { Jwks } from 'aws-jwt-verify/jwk';

process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';

import { allowedClientIds, checkBearer, clientConfigurationWarning, createAccessTokenVerifier } from './jwt-verifier';

const POOL = 'us-east-1_aBcDeFgHi';
const ISSUER = `https://cognito-idp.us-east-1.amazonaws.com/${POOL}`;
const WEB_CLIENT = 'webclient0000000000000000a';
const OTHER_CLIENT = 'otherclient00000000000000b';
const KID = 'test-key';

const { privateKey, publicKey } = generateKeyPairSync('rsa', { modulusLength: 2048 });
const jwks = {
    keys: [{ ...(publicKey.export({ format: 'jwk' }) as Record<string, string>), kid: KID, alg: 'RS256', use: 'sig' }],
} as unknown as Jwks;

const b64url = (value: string | Buffer): string => Buffer.from(value).toString('base64url');

const accessToken = (claims: Record<string, unknown>): string => {
    const now = Math.floor(Date.now() / 1000);
    const header = b64url(JSON.stringify({ alg: 'RS256', kid: KID, typ: 'JWT' }));
    const payload = b64url(
        JSON.stringify({
            sub: 'sub-ana',
            username: 'ana',
            'cognito:groups': ['User'],
            iss: ISSUER,
            token_use: 'access',
            client_id: WEB_CLIENT,
            jti: randomUUID(),
            iat: now,
            exp: now + 600,
            ...claims,
        })
    );
    const signer = createSign('RSA-SHA256');
    signer.update(`${header}.${payload}`);
    return `${header}.${payload}.${b64url(signer.sign(privateKey))}`;
};

test('admits an access token issued to the configured app client', async () => {
    const verify = createAccessTokenVerifier(POOL, [WEB_CLIENT], jwks);
    const check = await checkBearer(`Bearer ${accessToken({})}`, verify);
    assert.equal(check.ok, true);
    assert.equal(check.ok && check.caller.sub, 'sub-ana');
});

test('refuses an access token issued to another app client', async () => {
    const verify = createAccessTokenVerifier(POOL, [WEB_CLIENT], jwks);
    const check = await checkBearer(`Bearer ${accessToken({ client_id: OTHER_CLIENT })}`, verify);
    assert.equal(check.ok, false);
    assert.equal(!check.ok && check.status, 401);
});

test('admits a token of any app client in the configured list', async () => {
    const verify = createAccessTokenVerifier(POOL, [WEB_CLIENT, OTHER_CLIENT], jwks);
    const check = await checkBearer(`Bearer ${accessToken({ client_id: OTHER_CLIENT })}`, verify);
    assert.equal(check.ok, true);
});

test('admits no token when no app client is configured', async () => {
    const verify = createAccessTokenVerifier(POOL, [], jwks);
    const check = await checkBearer(`Bearer ${accessToken({})}`, verify);
    assert.equal(check.ok, false);
    assert.equal(!check.ok && check.status, 401);
});

test('refuses an ID token issued to the configured app client', async () => {
    const verify = createAccessTokenVerifier(POOL, [WEB_CLIENT], jwks);
    const idToken = accessToken({ token_use: 'id', client_id: undefined, aud: WEB_CLIENT });
    const check = await checkBearer(`Bearer ${idToken}`, verify);
    assert.equal(check.ok, false);
});

test('reads the app client list from a comma-separated value', () => {
    assert.deepEqual(allowedClientIds(undefined), []);
    assert.deepEqual(allowedClientIds(''), []);
    assert.deepEqual(allowedClientIds(` ${WEB_CLIENT} , ${OTHER_CLIENT},`), [WEB_CLIENT, OTHER_CLIENT]);
});

test('the startup warning names USERPOOL_CLIENT_IDS only when no app client is configured', () => {
    for (const value of [undefined, '', ' , ']) {
        const warning = clientConfigurationWarning(value);
        assert.ok(warning, `expected a warning for ${JSON.stringify(value)}`);
        assert.match(warning, /USERPOOL_CLIENT_IDS/);
    }
    assert.equal(clientConfigurationWarning(WEB_CLIENT), undefined);
    assert.equal(clientConfigurationWarning(`${WEB_CLIENT},${OTHER_CLIENT}`), undefined);
});
