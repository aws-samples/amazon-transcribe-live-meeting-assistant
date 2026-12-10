/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { util } from '@aws-appsync/utils';

/**
 * Sends a request to a Lambda function. Passes all information about the request from the `info` object.
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {import('@aws-appsync/utils').LambdaRequest} the request
 */
export function request(ctx) {
    return {
        operation: 'Invoke',
        payload: ctx
    };
}

// BEGIN sharedWithEntries -- one text in every resolver that has it;
// test_shared_with_access.py holds the copies to it.
// The entries of a SharedWith value, in canonical form and non-empty, read as
// the "SharedWith entries" block of the VTL templates reads them: from a list, a
// comma-separated string and an "[a, b]" string. "[", "]" and "," only ever
// separate entries: a string is split at each of them, and a list element that
// contains one is not an entry.
// An entry's canonical form is the entry without Unicode separator, control or
// format characters ([\p{Z}\p{Cc}\p{Cf}]) at either end, as the VTL block and
// canonical_recipient in the Lambda resolvers give it. APPSYNC_JS has no regex
// literals or `for` statements, so the characters are compared one at a time
// with util.matches, which applies a Java pattern to whole code points: a
// surrogate pair is kept together.
const RECIPIENT_LAYOUT = '[\\p{Z}\\p{Cc}\\p{Cf}]';

function canonicalRecipient(entry) {
    if (!util.matches(`(?s).*${RECIPIENT_LAYOUT}.*`, entry)) {
        return entry;
    }
    const chars = [];
    for (const unit of entry) {
        const last = chars.length - 1;
        if (
            last >= 0 &&
            chars[last].length === 1 &&
            util.matches('[\\uDC00-\\uDFFF]', unit) &&
            util.matches('[\\uD800-\\uDBFF]', chars[last])
        ) {
            chars[last] = chars[last] + unit;
        } else {
            chars.push(unit);
        }
    }
    const first = chars.findIndex((char) => !util.matches(RECIPIENT_LAYOUT, char));
    if (first === -1) {
        return '';
    }
    const fromEnd = chars
        .slice()
        .reverse()
        .findIndex((char) => !util.matches(RECIPIENT_LAYOUT, char));
    return chars.slice(first, chars.length - fromEnd).join('');
}

function sharedWithEntries(value) {
    let entries = [];
    if (Array.isArray(value)) {
        entries = value.filter(
            (entry) =>
                typeof entry === 'string' && !['[', ']', ','].some((separator) => entry.includes(separator)),
        );
    } else if (typeof value === 'string') {
        entries = value.split('[').join(',').split(']').join(',').split(',');
    }
    return entries.map((entry) => canonicalRecipient(entry)).filter((entry) => entry.length > 0);
}
// END sharedWithEntries

// BEGIN publishedSharedWith -- one text in every resolver that has it;
// test_shared_with_access.py holds the copies to it.
// SharedWith as "[a, b]", the form the "SharedWith published" block of the VTL
// templates gives it, so the filters in subscription.js see one shape. A value
// with no entries is returned as it is.
function publishedSharedWith(value) {
    const entries = sharedWithEntries(value);
    if (entries.length === 0) {
        return value;
    }
    return `[${entries.join(', ')}]`;
}
// END publishedSharedWith

/**
 * Process a Lambda function response
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {*} the Lambda function response
 */
export function response(ctx) {
    const { result, error } = ctx;
    if (error) {
        util.error(error.message, error.type, result);
    }
    // A meeting's sharing list was not the one the caller read (ExpectedSharedWith):
    // nothing was changed, and the share dialog shows the message and reads the list again.
    if (result && result.ErrorType) {
        util.error(result.Result, result.ErrorType);
    }
    // Published to the onShareMeetings subscription, filtered on SharedWith in
    // subscription.js; the Lambda returns the recipients as they were typed.
    if (result && result.SharedWith !== undefined && result.SharedWith !== null) {
        result.SharedWith = publishedSharedWith(result.SharedWith);
    }
    return result;
}
