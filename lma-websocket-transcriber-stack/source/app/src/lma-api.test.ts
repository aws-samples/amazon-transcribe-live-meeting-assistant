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

import {
    createLmaApiCaller,
    CREDENTIALS_FILE_ENV,
    DocumentError,
    fileCredentials,
    lmaApiTarget,
    parseRootField,
    selectFields,
    transportName,
    type LmaApiLambdaClient,
} from './lma-api.js';

const API_URL = 'https://r3st4p1.execute-api.us-west-2.amazonaws.com/prod/';
const FUNCTION_ARN = 'arn:aws:lambda:us-west-2:123456789012:function:LMA-TranscriberBackendApi';
const credentials = async () => ({ accessKeyId: 'AKIDEXAMPLE', secretAccessKey: 'secret', sessionToken: 'token' });

interface Sent {
    url: string;
    body: Record<string, unknown>;
    authorization: string;
}

interface Invoked {
    functionName: string;
    payload: Record<string, unknown>;
}

type Outcome = { payload?: unknown; functionError?: string } | Error;

/** A Lambda client answering each invocation with the next outcome. */
const invoker = (...outcomes: Outcome[]): { lambdaClient: LmaApiLambdaClient; invoked: Invoked[] } => {
    const invoked: Invoked[] = [];
    const lambdaClient: LmaApiLambdaClient = {
        send: async (command) => {
            const input = command.input;
            invoked.push({
                functionName: String(input.FunctionName),
                payload: JSON.parse(new TextDecoder().decode(input.Payload as Uint8Array)),
            });
            const outcome = outcomes.shift() ?? new Error('no outcome');
            if (outcome instanceof Error) {
                throw outcome;
            }
            const payload = outcome.payload === undefined ? undefined : new TextEncoder().encode(JSON.stringify(outcome.payload));
            return { StatusCode: 200, FunctionError: outcome.functionError, Payload: payload };
        },
    };
    return { lambdaClient, invoked };
};

/** The IAM route's response, as the API function answers. */
const proxied = (statusCode: number, body: unknown) => ({
    payload: { statusCode, headers: { 'Content-Type': 'application/json' }, body: typeof body === 'string' ? body : JSON.stringify(body) },
});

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

test('the transport defaults to rest, may be lambda, and refuses every other name', () => {
    const saved = process.env['LMA_API_TRANSPORT'];
    try {
        delete process.env['LMA_API_TRANSPORT'];
        assert.equal(transportName(), 'rest');
        assert.equal(transportName(' REST '), 'rest');
        assert.equal(transportName('Lambda'), 'lambda');
        assert.equal(lmaApiTarget({ transport: 'lambda', functionName: FUNCTION_ARN, apiUrl: API_URL }), FUNCTION_ARN);
        assert.throws(() => transportName('inprocess'));
        assert.throws(() => transportName('appsync'), /REST API only/);
        process.env['LMA_API_TRANSPORT'] = 'rest';
        assert.equal(transportName(), 'rest');
        assert.equal(lmaApiTarget({ apiUrl: API_URL }), API_URL);
    } finally {
        if (saved === undefined) {
            delete process.env['LMA_API_TRANSPORT'];
        } else {
            process.env['LMA_API_TRANSPORT'] = saved;
        }
    }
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

test('rest errors are answered in the GraphQL shape', async () => {
    const refused = recorder([403, { errors: [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized' }] }]);
    let call = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: refused.fetchImpl });
    let answer = await call('query { getCall(CallId: "c") { CallId } }', {});
    assert.equal(answer.data, null);
    assert.deepEqual(answer.errors, [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized', path: ['getCall'] }]);
    // A field's error: reported as HTTP 200 with errors.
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
    // API Gateway refused the request itself: its status.
    assert.equal(answer.httpStatus, 403);

    // The stack's gateway responses word a refusal in an errors body; that is
    // still the gateway refusing the request, not a field's error.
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

test('a caller without the https REST API URL is refused', () => {
    assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: '', credentials }));
    assert.throws(() => createLmaApiCaller({ region: 'us-east-1', apiUrl: 'http://x/prod', credentials }));
    assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'appsync', apiUrl: API_URL, credentials }));
});

test('lambda invokes the API function with the field and its arguments, and sends nothing over HTTPS', async () => {
    const { lambdaClient, invoked } = invoker(proxied(200, { CallId: 'c', Owner: 'o', Status: 'STARTED' }));
    const { fetchImpl, sent } = recorder();
    const call = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, apiUrl: API_URL, credentials, fetchImpl, lambdaClient });
    const answer = await call('mutation ($input: UpdateCallStatusInput!) { updateCallStatus(input: $input) { CallId s: Status } }', {
        input: { CallId: 'c', Status: 'STARTED' },
    });
    assert.deepEqual(answer, { data: { updateCallStatus: { CallId: 'c', s: 'STARTED' } }, httpStatus: 200 });
    assert.deepEqual(invoked, [{ functionName: FUNCTION_ARN, payload: { field: 'updateCallStatus', arguments: { input: { CallId: 'c', Status: 'STARTED' } } } }]);
    assert.equal(sent.length, 0);
});

test('lambda answers exactly as rest answers for the same response of the API', async () => {
    const responses: Array<[number, unknown]> = [
        [200, { CallId: 'c', Extra: 1 }],
        [200, null],
        [200, 'not json'],
        [403, { errors: [{ message: 'Not Authorized to access getCall on type Query', errorType: 'Unauthorized', authzControl: 'backend-field-list' }] }],
        [404, { errors: [{ message: 'no meeting c', errorType: 'NotFound' }] }],
        [400, { errors: [{ message: 'Validation error', errorType: 'ValidationError' }] }],
        [500, { errors: [{ message: 'The request could not be completed', errorType: 'InternalFailure' }] }],
    ];
    for (const [status, body] of responses) {
        const rest = createLmaApiCaller({ region: 'us-east-1', transport: 'rest', apiUrl: API_URL, credentials, fetchImpl: recorder([status, body]).fetchImpl });
        const direct = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, credentials, lambdaClient: invoker(proxied(status, body)).lambdaClient });
        const query = 'query { getCall(CallId: "c") { CallId } }';
        assert.deepEqual(await direct(query, {}), await rest(query, {}), `${status} ${JSON.stringify(body)}`);
    }
});

test('lambda reports failures of the invocation itself as API Gateway reports them', async () => {
    const query = 'query { getCall(CallId: "c") { CallId } }';
    // The function failed (an unhandled error), or answered something that is not the route's response.
    for (const outcome of [{ functionError: 'Unhandled', payload: { errorMessage: 'boom' } }, { payload: { unexpected: true } }, { payload: undefined }]) {
        const call = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, credentials, lambdaClient: invoker(outcome).lambdaClient });
        const answer = await call(query, {});
        assert.equal(answer.httpStatus, 502);
        assert.deepEqual(answer.data, { getCall: null });
        assert.deepEqual(answer.errors, [{ message: 'Internal server error', errorType: 'HttpError', path: ['getCall'] }]);
    }
    // Lambda refused the invocation: a role not allowed to invoke the function.
    const refusal = Object.assign(new Error('User is not authorized to perform: lambda:InvokeFunction'), {
        name: 'AccessDeniedException',
        $metadata: { httpStatusCode: 403 },
    });
    let call = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, credentials, lambdaClient: invoker(refusal).lambdaClient });
    let answer = await call(query, {});
    assert.equal(answer.httpStatus, 403);
    assert.equal(answer.data, null);
    assert.equal(answer.errors?.[0].errorType, 'Unauthorized');
    // A network failure or a timeout throws, as fetch does.
    const network = Object.assign(new Error('socket hang up'), { name: 'TimeoutError' });
    call = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, credentials, lambdaClient: invoker(network).lambdaClient });
    await assert.rejects(call(query, {}), /socket hang up/);
    // Throttled: its status, not a field's error.
    const throttled = Object.assign(new Error('Rate exceeded'), { name: 'TooManyRequestsException', $metadata: { httpStatusCode: 429 } });
    call = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, credentials, lambdaClient: invoker(throttled).lambdaClient });
    answer = await call(query, {});
    assert.equal(answer.httpStatus, 429);
    assert.deepEqual(answer.data, { getCall: null });
});

test('lambda refuses subscriptions and multi-field documents before invoking', async () => {
    const { lambdaClient, invoked } = invoker();
    const call = createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: FUNCTION_ARN, credentials, lambdaClient });
    await assert.rejects(call('subscription { onUpdateCall { CallId } }', {}), DocumentError);
    await assert.rejects(call('query { a b }', {}), DocumentError);
    assert.equal(invoked.length, 0);
});

test('a lambda caller without the ARN of the API function is refused', () => {
    const saved = process.env['LMA_API_FUNCTION'];
    try {
        delete process.env['LMA_API_FUNCTION'];
        assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', credentials }), /LMA_API_FUNCTION/);
        assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: 'LMA-TranscriberBackendApi', credentials }));
        assert.throws(() => createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', functionName: `${FUNCTION_ARN}:live`, credentials }));
        process.env['LMA_API_FUNCTION'] = FUNCTION_ARN;
        assert.doesNotThrow(() => createLmaApiCaller({ region: 'us-east-1', transport: 'lambda', credentials, lambdaClient: invoker().lambdaClient }));
    } finally {
        if (saved === undefined) {
            delete process.env['LMA_API_FUNCTION'];
        } else {
            process.env['LMA_API_FUNCTION'] = saved;
        }
    }
});

test('a credentials file, when named, gives the key the API requests are signed with', async () => {
    const { mkdtempSync, writeFileSync } = await import('node:fs');
    const { tmpdir } = await import('node:os');
    const { join } = await import('node:path');
    const directory = mkdtempSync(join(tmpdir(), 'lma-api-'));
    const good = join(directory, 'good.json');
    writeFileSync(good, JSON.stringify({ accessKeyId: 'LMALOCALKEY', secretAccessKey: 'secret' }));
    assert.deepEqual(await fileCredentials(good)(), { accessKeyId: 'LMALOCALKEY', secretAccessKey: 'secret' });
    const bad = join(directory, 'bad.json');
    writeFileSync(bad, JSON.stringify({ accessKeyId: 'LMALOCALKEY' }));
    await assert.rejects(fileCredentials(bad)(), new RegExp(CREDENTIALS_FILE_ENV));
});
