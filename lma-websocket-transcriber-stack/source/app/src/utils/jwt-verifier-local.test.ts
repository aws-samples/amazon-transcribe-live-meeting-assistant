/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A local deployment of LMA (docs/local-deployment.md) has no user pool: its
 * one user's access tokens are signed with a key generated on the machine, and
 * the transcriber is given the public half as a JWKS file. These tests sign
 * tokens with a key made for the test and check them with the verifier the
 * transcriber builds from LMA_LOCAL_JWKS_FILE and LMA_LOCAL_ISSUER.
 */
import assert from 'node:assert/strict';
import test from 'node:test';
import { createSign, generateKeyPairSync, randomUUID } from 'node:crypto';
import { mkdtempSync, writeFileSync } from 'node:fs';
import { tmpdir } from 'node:os';
import { join } from 'node:path';
import type { Jwks } from 'aws-jwt-verify/jwk';

process.env['USERPOOL_ID'] = process.env['USERPOOL_ID'] || 'us-east-1_aBcDeFgHi';

import { checkBearer, configuredVerifier, createLocalAccessTokenVerifier } from './jwt-verifier';

const ISSUER = 'https://lma-local.invalid/local-user';
const CLIENT = 'lma-local-ui';
const KID = 'lma-local-1';

const keyPair = () => generateKeyPairSync('rsa', { modulusLength: 2048 });
const { privateKey, publicKey } = keyPair();
const jwksOf = (key: typeof publicKey): Jwks =>
    ({
        keys: [{ ...(key.export({ format: 'jwk' }) as Record<string, string>), kid: KID, alg: 'RS256', use: 'sig' }],
    }) as unknown as Jwks;
const jwks = jwksOf(publicKey);

const b64url = (value: string | Buffer): string => Buffer.from(value).toString('base64url');

const token = (claims: Record<string, unknown>, signingKey = privateKey): string => {
    const now = Math.floor(Date.now() / 1000);
    const header = b64url(JSON.stringify({ alg: 'RS256', kid: KID, typ: 'JWT' }));
    const payload = b64url(
        JSON.stringify({
            sub: 'sub-admin',
            username: 'admin',
            'cognito:groups': ['Admin'],
            iss: ISSUER,
            token_use: 'access',
            client_id: CLIENT,
            jti: randomUUID(),
            iat: now,
            exp: now + 600,
            ...claims,
        })
    );
    const signer = createSign('RSA-SHA256');
    signer.update(`${header}.${payload}`);
    return `${header}.${payload}.${b64url(signer.sign(signingKey))}`;
};

test('admits the local user\'s access token', async () => {
    const verify = createLocalAccessTokenVerifier(ISSUER, [CLIENT], jwks);
    const check = await checkBearer(`Bearer ${token({})}`, verify);
    assert.equal(check.ok, true);
    if (check.ok) {
        assert.equal(check.caller.sub, 'sub-admin');
        assert.deepEqual(check.caller.groups, ['Admin']);
    }
});

test('rejects an ID token', async () => {
    const verify = createLocalAccessTokenVerifier(ISSUER, [CLIENT], jwks);
    const check = await checkBearer(`Bearer ${token({ token_use: 'id' })}`, verify);
    assert.equal(check.ok, false);
});

test('rejects a token issued to another client', async () => {
    const verify = createLocalAccessTokenVerifier(ISSUER, [CLIENT], jwks);
    const check = await checkBearer(`Bearer ${token({ client_id: 'another' })}`, verify);
    assert.equal(check.ok, false);
});

test('rejects a token signed with another key', async () => {
    const verify = createLocalAccessTokenVerifier(ISSUER, [CLIENT], jwks);
    const other = keyPair().privateKey;
    const check = await checkBearer(`Bearer ${token({}, other)}`, verify);
    assert.equal(check.ok, false);
});

test('rejects a token from another issuer', async () => {
    const verify = createLocalAccessTokenVerifier(ISSUER, [CLIENT], jwks);
    const check = await checkBearer(`Bearer ${token({ iss: 'https://lma-local.invalid/other' })}`, verify);
    assert.equal(check.ok, false);
});

test('rejects an expired token', async () => {
    const verify = createLocalAccessTokenVerifier(ISSUER, [CLIENT], jwks);
    const past = Math.floor(Date.now() / 1000) - 7200;
    const check = await checkBearer(`Bearer ${token({ iat: past, exp: past + 600 })}`, verify);
    assert.equal(check.ok, false);
});

test('refuses an issuer outside the local deployment\'s reserved name', () => {
    assert.throws(() => createLocalAccessTokenVerifier('https://example.com/issuer', [CLIENT], jwks));
});

test('configuredVerifier reads the JWKS file and issuer together', async () => {
    const directory = mkdtempSync(join(tmpdir(), 'lma-local-jwks-'));
    const file = join(directory, 'jwks.json');
    writeFileSync(file, JSON.stringify(jwks));
    const verify = configuredVerifier({
        LMA_LOCAL_JWKS_FILE: file,
        LMA_LOCAL_ISSUER: ISSUER,
        USERPOOL_CLIENT_IDS: CLIENT,
    });
    const check = await checkBearer(`Bearer ${token({})}`, verify);
    assert.equal(check.ok, true);
});

test('configuredVerifier refuses one of the two local settings without the other', () => {
    assert.throws(() => configuredVerifier({ LMA_LOCAL_ISSUER: ISSUER, USERPOOL_CLIENT_IDS: CLIENT }));
});
