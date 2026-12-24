/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The LMA API client (lma-api.ts): the document reader and both transports.
 * Two identical copies, beside each copy of lma-api.ts; kept equal by
 * lma-ai-stack/test/test_api_client_copies_agree.py. No AWS: requests go to a
 * recording fetch and the credentials are static.
 */
import assert from 'node:assert/strict';
import test from 'node:test';

import { createLmaApiCaller, DocumentError, lmaApiUrl, parseRootField, selectFields, transportName } from './lma-api.js';

const APPSYNC_URL = 'https://abc123.appsync-api.us-west-2.amazonaws.com/graphql';
const API_URL = 'https://r3st4p1.execute-api.us-west-2.amazonaws.com/prod/';
const credentials = async () => ({ accessKeyId: 'AKIDEXAMPLE', secretAccessKey: 'secret', sessionToken: 'token' });

interface Sent {
    url: string;
    body: Record<string, unknown>;
    authorization: string;
}

const recorder = (...answers: Array<[number, unknown]>): { fetchImpl: typeof fetch; sent: Sent[] } => {
    const sent: Sent[] = [];
    const fetchImpl = (async (url: string, init: { body: string; headers: Record<string, string> }) => {
        sent.push({ url, body: JSON.parse(init.body), authorization: init.headers['authorization'] ?? '' });
        const [status, answer] = answers.shift() ?? [500, ''];
        return new Response(typeof answer === 'string' ? answer : JSON.stringify(answer), { status });
    }) as unknown as typeof fetch;
    return { fetchImpl, sent };
};

test('reads the root field and resolves its arguments', () => {
    const root = parseRootField(
        `# a comment
        mutation Update($input: UpdateInput!, $n: Int = 3, $unused: String) {
          updateCallAggregation(input: $input, limit: $n, mode: FAST, tags: ["a", $missing], flag: true) {
            CallId total: TotalConversationDurationMillis Agent { Name }
          }
        }`,
        { input: { CallId: 'c1' } }
    );
    assert.equal(root.operation, 'mutation');
    assert.equal(root.name, 'updateCallAggregation');
    assert.deepEqual(root.arguments, { input: { CallId: 'c1' }, limit: 3, mode: 'FAST', tags: ['a', null], flag: true });
    assert.deepEqual(root.selections.map((f) => f.alias ?? f.name), ['CallId', 'total', 'Agent']);
});

test('a variable not given is left out and an explicit null kept', () => {
    const root = parseRootField('query ($a: ID, $b: ID) { getCall(CallId: $a, Other: $b, In: {x: $a, y: $b, z: 1}) { CallId } }', { b: null });
    assert.deepEqual(root.arguments, { Other: null, In: { y: null, z: 1 } });
});

test('strings, escapes, block strings and numbers', () => {
    const root = parseRootField(
        'mutation { addChatToken(a: "q\\"\\u00e9\\ud83d\\ude00\\n", b: """\n    line one\n      two\n    """, c: -1.5e2) { CallId } }'
    );
    assert.deepEqual(root.arguments, { a: 'q"é😀\n', b: 'line one\n  two', c: -150 });
});

test('the anonymous query shorthand', () => {
    const root = parseRootField('{ getCall(CallId: "x") { CallId } }');
    assert.deepEqual([root.operation, root.name, root.arguments], ['query', 'getCall', { CallId: 'x' }]);
});

test('refuses documents the REST API cannot serve', () => {
    for (const document of [
        'query { a { x } b { y } }',
        'query { other: getCall(CallId: "x") { CallId } }',
        'query { ...F } fragment F on Query { getCall { CallId } }',
        'query { getCall { ...F } } fragment F on Call { CallId }',
        'query A { a } query B { b }',
        '',
        'query { getCall(CallId: ) }',
    ]) {
        assert.throws(() => parseRootField(document), DocumentError, document);
    }
});

test('selection reduces a value to the selected fields under their aliases', () => {
    const root = parseRootField('query { getCall { CallId who: Owner Nested { a } Items { b } Missing ... on Call { Agent { Id } } } }');
    const value = { CallId: 'c', Owner: 'o', SharedWith: ['x'], Nested: { a: 1, z: 2 }, Items: [{ b: 1, c: 2 }, null], Agent: { Id: 'i', N: 1 } };
    assert.deepEqual(selectFields(value, root.selections), {
        CallId: 'c',
        who: 'o',
        Nested: { a: 1 },
        Items: [{ b: 1 }, null],
        Missing: null,
        Agent: { Id: 'i' },
    });
    assert.equal(selectFields(null, root.selections), null);
});

test('the transport defaults to appsync and refuses unknown names', () => {
    const saved = process.env['LMA_API_TRANSPORT'];
    try {
        delete process.env['LMA_API_TRANSPORT'];
        assert.equal(transportName(), 'appsync');
        assert.equal(transportName(' REST '), 'rest');
        assert.throws(() => transportName('inprocess'));
        process.env['LMA_API_TRANSPORT'] = 'rest';
        assert.equal(transportName(), 'rest');
        assert.equal(lmaApiUrl({ apiUrl: API_URL }), API_URL);
    } finally {
        if (saved === undefined) {
            delete process.env['LMA_API_TRANSPORT'];
        } else {
            process.env['LMA_API_TRANSPORT'] = saved;
        }
    }
});

test('appsync sends the document unchanged, signed for appsync', async () => {
    const { fetchImpl, sent } = recorder([200, { data: { getCall: { CallId: 'c' } } }]);
    const call = createLmaApiCaller({ region: 'us-east-1', transport: 'appsync', appsyncUrl: APPSYNC_URL, credentials, fetchImpl });
    const query = 'query ($CallId: ID!) { getCall(CallId: $CallId) { CallId } }';
    const answer = await call(query, { CallId: 'c' });
    assert.deepEqual(answer, { data: { getCall: { CallId: 'c' } }, httpStatus: 200 });
    assert.equal(sent[0].url, APPSYNC_URL);
    assert.deepEqual(sent[0].body, { query, variables: { CallId: 'c' } });
    assert.match(sent[0].authorization, /\/us-west-2\/appsync\/aws4_request/);
});

test('appsync answers that are not JSON become an error', async () => {
    const { fetchImpl } = recorder([502, '<html>Bad Gateway</html>']);
    const call = createLmaApiCaller({ region: 'us-east-1', transport: 'appsync', appsyncUrl: APPSYNC_URL, credentials, fetchImpl });
    const answer = await call('query { a }', {});
    assert.deepEqual(answer, { data: null, errors: [{ message: 'HTTP 502 from the AppSync API', errorType: 'HttpError' }], httpStatus: 502 });
});

test('rest posts the field and arguments to the IAM route, signed for execute-api', async () => {
    const { fetchImpl, sent } = recorder([200, { CallId: 'c', Owner: 'o', Status: 'STARTED' }]);
    const call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl });
    const answer = await call('mutation ($input: UpdateCallStatusInput!) { updateCallStatus(input: $input) { CallId s: Status } }', {
        input: { CallId: 'c', Status: 'STARTED' },
    });
    assert.deepEqual(answer, { data: { updateCallStatus: { CallId: 'c', s: 'STARTED' } }, httpStatus: 200 });
    assert.equal(sent[0].url, 'https://r3st4p1.execute-api.us-west-2.amazonaws.com/prod/iam/op/updateCallStatus');
    assert.deepEqual(sent[0].body, { arguments: { input: { CallId: 'c', Status: 'STARTED' } } });
    assert.match(sent[0].authorization, /\/us-west-2\/execute-api\/aws4_request/);
});

test('rest errors are answered in AppSync shape', async () => {
    const refused = recorder([403, { errors: [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized' }] }]);
    let call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: refused.fetchImpl });
    let answer = await call('query { getCall(CallId: "c") { CallId } }', {});
    assert.equal(answer.data, null);
    assert.deepEqual(answer.errors, [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized', path: ['getCall'] }]);
    // A field's error, as AppSync answered it: HTTP 200 with errors.
    assert.equal(answer.httpStatus, 200);

    const failed = recorder([404, { errors: [{ message: 'no meeting c', errorType: 'NotFound' }] }]);
    call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: failed.fetchImpl });
    answer = await call('mutation { reopenMeeting(CallId: "c") { CallId } }', {});
    assert.deepEqual(answer.data, { reopenMeeting: null });
    assert.equal(answer.errors?.[0].errorType, 'NotFound');
    assert.equal(answer.httpStatus, 200);

    const gateway = recorder([403, { message: 'Missing Authentication Token' }]);
    call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: gateway.fetchImpl });
    answer = await call('query { getCall(CallId: "c") { CallId } }', {});
    assert.deepEqual(answer.errors, [{ message: 'Missing Authentication Token', errorType: 'Unauthorized', path: ['getCall'] }]);
    // API Gateway refused the request itself: its status, as AppSync's refusals.
    assert.equal(answer.httpStatus, 403);

    // The stack's gateway responses word a refusal as AppSync did, in an errors
    // body; that is still the gateway refusing the request, not a field's error.
    const denied = recorder([403, { errors: [{ message: 'You are not authorized to make this call.', errorType: 'UnauthorizedException' }] }]);
    call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: denied.fetchImpl });
    answer = await call('query { getCall(CallId: "c") { CallId } }', {});
    assert.equal(answer.data, null);
    assert.equal(answer.errors?.[0].errorType, 'UnauthorizedException');
    assert.equal(answer.httpStatus, 403);

    // The IAM route without a signature, or a path the API has no route for.
    const missing = recorder([403, { errors: [{ message: 'Missing Authentication Token', errorType: 'MissingAuthenticationTokenException' }] }]);
    call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: missing.fetchImpl });
    answer = await call('query { getCall(CallId: "c") { CallId } }', {});
    assert.equal(answer.httpStatus, 403);
});

test('rest refuses subscriptions and multi-field documents before sending', async () => {
    const { fetchImpl, sent } = recorder();
    const call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl });
    await assert.rejects(call('subscription { onUpdateCall { CallId } }', {}), DocumentError);
    await assert.rejects(call('query { a b }', {}), DocumentError);
    assert.equal(sent.length, 0);
});

test('a transport without its https URL is refused', () => {
    assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: '', credentials }));
    assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'appsync', appsyncUrl: 'http://x/graphql', credentials }));
});
