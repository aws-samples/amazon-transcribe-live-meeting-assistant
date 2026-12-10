/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { util, extensions } from '@aws-appsync/utils';

/**
 * The getCall access rule for an operation that names a meeting by CallId:
 * the operation is answered to a signed-in caller who is an Admin, the
 * meeting's owner or an entry of its SharedWith, and to a backend role with
 * IAM credentials. Anyone else is refused.
 *
 * Used as the resolver of the subscriptions whose messages carry no Owner or
 * SharedWith, so they cannot be filtered on them as subscription.js filters
 * meeting messages -- onSendChatMessage, onAddChatToken and onVNCPreviewToggle.
 * The meeting is read when the subscription is made. onVNCPreviewToggle's
 * messages then reach it through the CallId argument, which AppSync applies
 * as a filter; the chat subscriptions set a filter of their own (below).
 *
 * Also the first function of the toggleVNCPreview pipeline, which names the
 * meeting as input.CallId: the write that follows runs only for a caller
 * accepted here.
 *
 * A signed-in caller who is not an Admin has to name the meeting. A
 * Participant (who may subscribe to onAddChatToken only) is answered as an
 * entry of SharedWith alone, not as the meeting's owner.
 *
 * The two chat subscriptions then deliver a message only to the person who
 * asked the question it belongs to: each message carries the asker as
 * Requester, and the subscription is filtered on the caller's own username
 * (chatFilter), for an Admin as for anyone else. When a resolver sets a
 * filter, AppSync does not apply the subscription's arguments on their own
 * (measured), so the filter names the meeting and the message as well.
 */

// The subscriptions whose messages belong to the person who asked.
const CHAT_SUBSCRIPTIONS = ['onSendChatMessage', 'onAddChatToken'];

function isChatSubscription(ctx) {
    return CHAT_SUBSCRIPTIONS.includes(ctx.info && ctx.info.fieldName);
}

/**
 * The filter of a chat subscription: the caller's own messages, of the
 * meeting and the message the subscription names.
 *
 * @param {*} args the subscription's arguments
 * @param {string} username the caller
 * @returns {*} the filter, for util.transform.toSubscriptionFilter
 */
function chatFilter(args, username) {
    const filter = { Requester: { eq: username } };
    if (args.CallId) {
        filter.CallId = { eq: args.CallId };
    }
    if (args.MessageId) {
        filter.MessageId = { eq: args.MessageId };
    }
    return filter;
}

function setChatFilter(ctx) {
    const { username } = ctx.identity || {};
    if (typeof username !== 'string' || username.length === 0) {
        util.unauthorized();
    }
    const filter = chatFilter(ctx.args, username);
    // Kept in the stash too, where test_shared_with_access_evaluated.py reads it.
    ctx.stash.subscriptionFilter = filter;
    extensions.setSubscriptionFilter(util.transform.toSubscriptionFilter(filter));
}

// A Lambda calling with IAM credentials arrives as an assumed role; a signed-in
// user arrives through Cognito. Same detection as getCall.response.vtl.
function isBackendRole(identity) {
    return typeof identity?.userArn === 'string' && identity.userArn.includes(':assumed-role/');
}

function isAdmin(identity) {
    return Array.isArray(identity?.groups) && identity.groups.includes('Admin');
}

/**
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {*} the request
 */
export function request(ctx) {
    if (isBackendRole(ctx.identity)) {
        runtime.earlyReturn(null);
    }
    if (isAdmin(ctx.identity)) {
        // An Admin may open every meeting, so it is not read; a chat
        // subscription is still held to the Admin's own questions.
        if (isChatSubscription(ctx)) {
            setChatFilter(ctx);
        }
        runtime.earlyReturn(null);
    }
    // A subscription names the meeting as an argument; a mutation in its input.
    const callId = ctx.args.CallId || (ctx.args.input && ctx.args.input.CallId);
    if (!callId) {
        util.unauthorized();
    }
    const key = `c#${callId}`;
    return {
        operation: 'GetItem',
        key: util.dynamodb.toMapValues({ PK: key, SK: key }),
        consistentRead: true,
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

/**
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {*} null: a subscription resolver returns no data, and the pipeline
 *   function that follows in toggleVNCPreview reads its own arguments
 */
export function response(ctx) {
    if (ctx.error) {
        util.error(ctx.error.message, ctx.error.type);
    }
    const meeting = ctx.result;
    const { username } = ctx.identity;
    const allowed =
        !!meeting &&
        typeof username === 'string' &&
        username.length > 0 &&
        (meeting.Owner === username || sharedWithEntries(meeting.SharedWith).includes(username));
    // A Participant reads the meetings shared with them only: owning one, as
    // an account whose role changed may, is not enough (as for sendChatMessage).
    const participant = Array.isArray(ctx.identity.groups) && ctx.identity.groups.includes('Participant');
    if (allowed && participant && !sharedWithEntries(meeting.SharedWith).includes(username)) {
        util.unauthorized();
    }
    if (!allowed) {
        util.unauthorized();
    }
    if (isChatSubscription(ctx)) {
        setChatFilter(ctx);
    }
    return null;
}
