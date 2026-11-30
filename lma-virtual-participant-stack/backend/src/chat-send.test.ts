/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Tests for posting a chat message whole (chat-send.ts): the split of a long
 * message, the check that a compose box holds the whole message, and the
 * queue that runs one post at a time.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { composerHoldsWhole, createSendQueue, splitChatMessage } from './chat-send.js';

const NOTICE =
    'lma-cli@lma is using Live Meeting Assistant to record and transcribe this meeting (meet guest-choice live 2). ' +
    'If you do not agree, say so, and recording and transcription will stop. ' +
    'Video of the meeting, including shared screens and any visible camera feeds, is also recorded.';

test('a message that fits is posted whole, as one message', () => {
    assert.deepEqual(splitChatMessage(NOTICE, 500), [NOTICE]);
    assert.deepEqual(splitChatMessage('Live Meeting Assistant started.', 500), ['Live Meeting Assistant started.']);
});

test('a message that fits keeps its line breaks, and is only trimmed', () => {
    assert.deepEqual(splitChatMessage('  Commands:\nLMA leave\nLMA help  ', 500), ['Commands:\nLMA leave\nLMA help']);
});

test('no limit, or an empty message', () => {
    assert.deepEqual(splitChatMessage(NOTICE, 0), [NOTICE]);
    assert.deepEqual(splitChatMessage('   ', 500), []);
});

test('a long message is split at sentence ends, and each part is whole sentences', () => {
    const parts = splitChatMessage(NOTICE, 120);
    assert.deepEqual(parts, [
        'lma-cli@lma is using Live Meeting Assistant to record and transcribe this meeting (meet guest-choice live 2).',
        'If you do not agree, say so, and recording and transcription will stop.',
        'Video of the meeting, including shared screens and any visible camera feeds, is also recorded.',
    ]);
    assert.equal(parts.join(' '), NOTICE);
});

test('sentences are packed into as few messages as the limit allows', () => {
    const parts = splitChatMessage(NOTICE, 190);
    assert.equal(parts.length, 2);
    assert.ok(parts.every((p) => p.length <= 190));
    assert.equal(parts.join(' '), NOTICE);
});

test('a dot inside a word is not a sentence end, and no text is lost', () => {
    const text = 'To learn more please visit: https://amazon.com/live-meeting-assistant. Type "LMA help" for commands.';
    const parts = splitChatMessage(text, 70);
    assert.equal(parts.join(' '), text);
    assert.ok(parts[0].endsWith('https://amazon.com/live-meeting-assistant.'), parts[0]);
});

test('a sentence longer than a message is split between words, never inside one', () => {
    const sentence = 'one two three four five six seven eight nine ten eleven twelve.';
    const parts = splitChatMessage(sentence, 20);
    assert.ok(parts.every((p) => p.length <= 20), JSON.stringify(parts));
    assert.equal(parts.join(' '), sentence);
    for (const part of parts) for (const word of part.split(' ')) assert.ok(sentence.split(' ').includes(word), word);
});

test('only a single word longer than a message is cut inside the word', () => {
    const parts = splitChatMessage('see abcdefghijklmnopqrstuvwxyz now', 10);
    assert.ok(parts.every((p) => p.length <= 10), JSON.stringify(parts));
    assert.equal(parts.join('').replace(/ /g, ''), 'seeabcdefghijklmnopqrstuvwxyznow');
});

test('a compose box holds the whole message only when it holds exactly it', () => {
    assert.equal(composerHoldsWhole(NOTICE, NOTICE), true);
    assert.equal(composerHoldsWhole(`  ${NOTICE.replace(/ /g, '  ')}\n`, NOTICE), true);
    // Keystrokes still arriving (the live case: "... this meeting (meet f").
    assert.equal(composerHoldsWhole(NOTICE.slice(0, 80), NOTICE), false);
    // A message left from before, in front of this one (the live case:
    // "Live Meeting Assistant started.lma-cli@lma is ...").
    assert.equal(composerHoldsWhole(`Live Meeting Assistant started.${NOTICE}`, NOTICE), false);
    assert.equal(composerHoldsWhole('', ''), false);
});

test('the send queue runs one post at a time, in order, and goes on after a failure', async () => {
    const queue = createSendQueue();
    const events: string[] = [];
    const post = (name: string, ms: number, fail = false) => () =>
        new Promise<string>((resolve, reject) => {
            events.push(`start ${name}`);
            setTimeout(() => {
                events.push(`end ${name}`);
                if (fail) reject(new Error(name));
                else resolve(name);
            }, ms);
        });
    const a = queue(post('intro', 30));
    const b = queue(post('started', 5, true));
    const c = queue(post('notice', 1));
    assert.equal(await a, 'intro');
    await assert.rejects(b, /started/);
    assert.equal(await c, 'notice');
    assert.deepEqual(events, ['start intro', 'end intro', 'start started', 'end started', 'start notice', 'end notice']);
});
