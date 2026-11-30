/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Tests for HTTP header canonicalization. The client address in log lines is
 * `request.ip`, which Fastify resolves through the server's `trustProxy`
 * setting (see request-auth.ts and its tests), not a value read here.
 */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import { canonicalizeHeaderFieldValue, queryCanonicalizedHeaderField } from './headers';

test('surrounding whitespace is stripped from a header value', () => {
    assert.equal(canonicalizeHeaderFieldValue('  10.0.0.1  '), '10.0.0.1');
});

test('an obs-folded header is unfolded to a single space', () => {
    // RFC 9112 obsolete line folding: a CRLF followed by whitespace continues the
    // value. Left in place it would inject a newline into every log line built
    // from this value, splitting one entry into two in CloudWatch.
    assert.equal(canonicalizeHeaderFieldValue('first\r\n  second'), 'first second');
    assert.equal(canonicalizeHeaderFieldValue('a \r\n\tb'), 'a b');
});

test('a value with no folding is returned unchanged', () => {
    assert.equal(canonicalizeHeaderFieldValue('keep internal  spaces'), 'keep internal  spaces');
});

test('a repeated header arriving as an array is joined per RFC', () => {
    // Node hands repeated headers over as an array; they are semantically one
    // comma-separated field.
    assert.equal(
        queryCanonicalizedHeaderField({ 'x-forwarded-for': [' 10.0.0.1 ', '10.0.0.2'] }, 'x-forwarded-for'),
        '10.0.0.1, 10.0.0.2',
    );
});

test('a missing header queries as null rather than undefined', () => {
    // Callers branch on truthiness, so null and undefined behave the same here —
    // but the declared return type is `string | null` and this keeps it honest.
    assert.equal(queryCanonicalizedHeaderField({}, 'x-forwarded-for'), null);
});
