/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The consent API's sender on the REST transport (lma-api.ts): a resolver's
 * error, which the REST API answers with a 4xx or 5xx status and its errors, is
 * raised as the ConsentApiError the consent flow's retries read, as AppSync's
 * HTTP 200 with errors was; API Gateway refusing the request is a plain failure.
 * No AWS: the fetch is a stand-in and the credentials are static.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { ConsentApiError, signedGraphqlSender } from './consent-api.js';
import { createLmaApiCaller } from './lma-api.js';

const credentials = async () => ({ accessKeyId: 'AKIDEXAMPLE', secretAccessKey: 'secret' });

const restCaller = (status: number, body: unknown) =>
    createLmaApiCaller({
        region: 'us-east-1',
        transport: 'rest',
        apiUrl: 'https://r3st4p1.execute-api.us-east-1.amazonaws.com/prod',
        credentials,
        fetchImpl: (async () => new Response(JSON.stringify(body), { status })) as unknown as typeof fetch,
    });

const MUTATION = 'mutation ($input: StartMeetingConsentInput!) { startMeetingConsent(input: $input) { CallId } }';

test('a resolver error answered by the REST API is a ConsentApiError with its type', async () => {
    const send = signedGraphqlSender('us-east-1', 1000, restCaller(404, { errors: [{ message: 'no meeting c1', errorType: 'NotFound' }] }));
    await assert.rejects(send(MUTATION, { input: { CallId: 'c1' } }), (error: unknown) => {
        assert.ok(error instanceof ConsentApiError);
        assert.match((error as Error).message, /no meeting c1/);
        return true;
    });
});

test('API Gateway refusing the request is a plain failure, as an AppSync refusal was', async () => {
    const send = signedGraphqlSender('us-east-1', 1000, restCaller(403, { message: 'Missing Authentication Token' }));
    await assert.rejects(send(MUTATION, { input: { CallId: 'c1' } }), (error: unknown) => {
        assert.ok(!(error instanceof ConsentApiError));
        assert.match((error as Error).message, /HTTP 403/);
        return true;
    });
});

test('an answer is returned as its data', async () => {
    const send = signedGraphqlSender('us-east-1', 1000, restCaller(200, { CallId: 'c1', Owner: 'o' }));
    assert.deepEqual(await send(MUTATION, { input: { CallId: 'c1' } }), { startMeetingConsent: { CallId: 'c1' } });
});
