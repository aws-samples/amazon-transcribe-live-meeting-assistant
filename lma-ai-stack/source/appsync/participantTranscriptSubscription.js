/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { util, extensions } from '@aws-appsync/utils';

/**
 * onAddParticipantTranscriptSegment: the live transcript of a meeting shared
 * with a Participant.
 *
 * When the subscription is made, the meeting it names is read and the caller
 * is admitted only when its SharedWith names them (being its owner is not
 * enough: a Participant reads shared meetings only), and only for a selection
 * of the fields a ParticipantTranscriptSegment has, so that the segment's
 * Owner, SharedWith and sentiment are never sent. The selection is read from
 * its GraphQL text as well as from selectionSetList, which names an aliased
 * field by its alias: every field must be selected by its own name, with no
 * alias, fragment or directive (see selectsFieldsByName). Each message is then
 * filtered on the meeting, on the transcript's speech and meeting-chat
 * channels (not the meeting assistant's answers, which are the owner's), and
 * on the sharing list it is published with, so a meeting unshared while the
 * page is open stops reaching it with the next line. AppSync applies a filter
 * to the published message whatever the subscriber selected.
 *
 * AppSync accepts a filter of at most 10 filters, counting each value of an
 * `in` list as a filter of its own, and at most 5 fields to a filter (see
 * segmentFilter).
 */

// The fields a subscriber may select: ParticipantTranscriptSegment's.
const ALLOWED_FIELDS = [
  'CallId',
  'SegmentId',
  'StartTime',
  'EndTime',
  'Transcript',
  'IsPartial',
  'Channel',
  'Speaker',
  'LanguageCode',
  'CreatedAt',
  '__typename',
];

// The characters of a GraphQL name, and the characters between tokens.
const NAME_CHARS = 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz0123456789_';
const SEPARATORS = [' ', '\n', '\r', '\t', ','];

// The meeting assistant's channels: every value of the Channel enum other than
// what was said (the speech channels, under either spelling) and typed in the
// meeting chat, lma_channels.STORED_TRANSCRIPT_CHANNELS.
// test_participant_subscription_filter.py holds this list to the two.
const ASSISTANT_CHANNELS = ['AGENT_ASSISTANT', 'CHAT_ASSISTANT'];

/**
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {*} the request
 */
export function request(ctx) {
  const callId = ctx.args.CallId;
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
 * The tokens of a selection's GraphQL text: names, and each other character
 * on its own. A string is one '"' token; its content is no token.
 *
 * @param {string} text the selection set, as GraphQL
 * @returns {string[]} the tokens
 */
function selectionTokens(text) {
  const tokens = [];
  let name = '';
  let inString = false;
  let escaped = false;
  for (const character of text.split('')) {
    if (inString) {
      if (escaped) {
        escaped = false;
      } else if (character === '\\') {
        escaped = true;
      } else if (character === '"') {
        inString = false;
        tokens.push('"');
      }
    } else if (NAME_CHARS.includes(character)) {
      name += character;
    } else {
      if (name.length > 0) {
        tokens.push(name);
        name = '';
      }
      if (character === '"') {
        inString = true;
      } else if (!SEPARATORS.includes(character)) {
        tokens.push(character);
      }
    }
  }
  if (name.length > 0) {
    tokens.push(name);
  }
  if (inString) {
    tokens.push('<unterminated string>');
  }
  return tokens;
}

/**
 * Whether a selection's GraphQL text selects fields by their own names only.
 *
 * Outside parentheses (arguments and variable definitions) and strings, an
 * alias is written "alias: field", a fragment "...", and a directive "@", so
 * any of those refuses the selection. Every other name outside parentheses is
 * followed by "(" or "{" (the subscription field, or an operation name), is
 * the keyword "subscription", or is a field, which must be one of
 * ALLOWED_FIELDS. A comment ("#", outside strings) or a block string ('"""')
 * anywhere refuses it too, so that the text is read only as plain names,
 * punctuation and quoted strings. The check does not depend on how much of
 * the operation the text holds: the bare selection, the subscription field
 * around it, or the operation header as well.
 *
 * @param {string} text the selection set, as GraphQL
 * @returns {boolean} whether it selects at least one field, each by its own name
 */
function selectsFieldsByName(text) {
  let depth = 0;
  let pending = null;
  let fields = 0;
  let valid = true;
  for (const token of selectionTokens(text).concat(['<end>'])) {
    if (pending !== null) {
      if (token !== '(' && token !== '{') {
        if (ALLOWED_FIELDS.includes(pending)) {
          fields += 1;
        } else if (pending !== 'subscription') {
          valid = false;
        }
      }
      pending = null;
    }
    if (token === '<unterminated string>' || token === '#') {
      valid = false;
    } else if (token === '(') {
      depth += 1;
    } else if (token === ')') {
      if (depth === 0) {
        valid = false;
      } else {
        depth -= 1;
      }
    } else if (depth === 0) {
      if (token === ':' || token === '.' || token === '@') {
        valid = false;
      } else if (token.split('').every((character) => NAME_CHARS.includes(character))) {
        pending = token;
      }
    }
  }
  return valid && depth === 0 && fields > 0 && !text.includes('"""');
}

/**
 * The filter on each published segment: the meeting, a transcript channel,
 * and the caller an entry of the segment's SharedWith.
 *
 * Every segment is published with SharedWith as "[a, b]" (the "SharedWith
 * published" block of dDbPutCondition.response.vtl), so the caller is an entry
 * exactly when it is "[caller]", starts "[caller, ", or holds ", caller, " or
 * ", caller]", as subscription.js matches it. Those are four filters, each
 * with the meeting and the channel. The channel is held to the transcript's
 * as `notIn` the assistant's channels: Channel is an enum, so the two say the
 * same, and `notIn` is one filter where `in` would count each of its five
 * values, making 4 x 5 = 20. Four filters of three fields each, whatever the
 * caller and however long the sharing list.
 *
 * @param {string} callId the meeting
 * @param {string} username the caller
 * @returns {*} the filter, for util.transform.toSubscriptionFilter
 */
function segmentFilter(callId, username) {
  return {
    CallId: { eq: callId },
    Channel: { notIn: ASSISTANT_CHANNELS },
    or: [
      { SharedWith: { eq: `[${username}]` } },
      { SharedWith: { beginsWith: `[${username}, ` } },
      { SharedWith: { contains: `, ${username}, ` } },
      { SharedWith: { contains: `, ${username}]` } },
    ],
  };
}

/**
 * @param {import('@aws-appsync/utils').Context} ctx the context
 * @returns {*} null, as every subscription resolver returns
 */
export function response(ctx) {
  if (ctx.error) {
    util.error(ctx.error.message, ctx.error.type);
  }
  const { username, groups } = ctx.identity;
  const meeting = ctx.result;
  if (
    typeof username === 'string' &&
    username.length > 0 &&
    ['[', ']', ','].some((separator) => username.includes(separator))
  ) {
    util.unauthorized();
  }
  const admitted =
    Array.isArray(groups) &&
    groups.includes('Participant') &&
    !groups.includes('Admin') &&
    typeof username === 'string' &&
    username.length > 0 &&
    !!meeting &&
    sharedWithEntries(meeting.SharedWith).includes(username);
  if (!admitted) {
    util.unauthorized();
  }
  const { selectionSetGraphQL, selectionSetList } = ctx.info;
  const listed = Array.isArray(selectionSetList) ? selectionSetList : [];
  const byName =
    listed.length > 0 && typeof selectionSetGraphQL === 'string' && selectsFieldsByName(selectionSetGraphQL);
  if (!byName) {
    util.error("Select a Participant's transcript fields by their own names", 'Unauthorized');
  }
  const selected = listed.filter((field) => !ALLOWED_FIELDS.includes(field));
  if (selected.length > 0) {
    util.error(`Not a field of a Participant's transcript: ${selected.join(', ')}`, 'Unauthorized');
  }
  const filter = segmentFilter(ctx.args.CallId, username);
  extensions.setSubscriptionFilter(util.transform.toSubscriptionFilter(filter));
  return null;
}
