/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reading a chat message as a consent reply (consent-matcher.ts): the whole
 * message, as the VP's chat commands are matched, with an "LMA" addressee
 * allowed; "LMA" followed at once by a consent phrase anywhere in a short
 * message; and the built-in "LMA consent" / "LMA no consent" forms.
 */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import {
    atLeastAsStrict,
    classifyChatReply,
    classifySpokenReply,
    isNearMissOfLma,
    isSpokenReplyCandidate,
    SPOKEN_CONSENT_PHRASE_MISHEARINGS,
    SPOKEN_LMA_NEAR_MISS_PHRASES,
    LMA_NEAR_MISS_EXCLUSIONS,
    spokenLmaMishearingPattern,
    noticeChatMessages,
    normalizeReplyText,
    renderNotice,
    splitPhrases,
    strictness,
} from './consent-matcher.js';
import { consentHelpLineFor } from './consent-help.js';
import { DEFAULT_CONSENT_SETTINGS } from './meeting-consent.js';

const CONSENT = DEFAULT_CONSENT_SETTINGS.consentPhrases;
const OBJECTION = DEFAULT_CONSENT_SETTINGS.objectionPhrases;
const classify = (message: string) => classifyChatReply(message, CONSENT, OBJECTION);
const classifySpoken = (utterance: string) => classifySpokenReply(utterance, CONSENT, OBJECTION);

test('a spoken reply addressed to a measured mis-hearing of LMA counts', () => {
    // Transcripts a speech engine produced for "LMA, please stop recording now".
    assert.equal(classifySpoken('Alame, please stop recording now.'), 'objection');
    assert.equal(classifySpoken('alame I consent'), 'consent');
    assert.equal(classifySpoken('ALAME consent'), 'consent');
});

test('the three measured Amazon Transcribe transcripts of "LMA, I object" are all objections', () => {
    // A Zoom VP, Amazon Transcribe en-US: one participant said "LMA, I object" three times.
    assert.equal(classifySpoken('EMA, I object.'), 'objection');
    assert.equal(classifySpoken('LME, I object'), 'objection');
    assert.equal(classifySpoken('LMA, I object.'), 'objection');
});

test('the measured mis-hearings ema and lme count for consent as for objections, next to the phrase', () => {
    assert.equal(classifySpoken('EMA, I consent.'), 'consent');
    assert.equal(classifySpoken('LME I agree'), 'consent');
    // Ema is also a given name: the accepted trade-off (LMA_NEAR_MISS_EXCLUSIONS).
    assert.equal(classifySpoken('Ema, I agree.'), 'consent');
    assert.equal(classifySpoken('the EMA approved it'), null, 'no reply phrase');
    assert.equal(classifySpoken('Ema, I agree with the plan.'), null, 'a sentence that goes on');
    assert.equal(classifySpoken('Ema thinks we should stop recording'), null, 'not next to the phrase');
    // The chat reads what was typed.
    assert.equal(classify('EMA, I consent'), null);
});

test('a near miss of LMA is three or four letters one edit away, and not an excluded word', () => {
    for (const word of ['lna', 'mma', 'lmb', 'lme', 'ema', 'xma', 'lmaa', 'llma', 'lmna', 'olma', 'lmá']) {
        assert.equal(isNearMissOfLma(word), true, word);
    }
    for (const word of ['lma', 'la', 'ma', 'lm', 'lmao', 'alma', 'elma', 'uma', 'lms', 'lmk', 'lima', 'lm4', 'emma', 'ella', 'lmaaa', 'abc', 'lam']) {
        assert.equal(isNearMissOfLma(word), false, word);
    }
    for (const word of LMA_NEAR_MISS_EXCLUSIONS) {
        assert.equal(isNearMissOfLma(word), false, `excluded ${word}`);
    }
});

test('consent and an objection addressed to a near miss of LMA both count', () => {
    const cases: [string, string][] = [
        ['LNA, I object.', 'LNA, I consent.'],
        ['MMA I object', 'MMA I consent'],
        ['LMB, please stop recording now.', 'LMB, I agree.'],
        ['Elmar? no. LMAA, do not record', 'Elmar? no. LMAA, I accept'],
        ['I do not consent, LNA.', 'I consent, LNA.'],
        ['LNA object', 'LNA consent'],
        ['lmna no consent', 'lmna consent'],
        ['Stop recording, LNA.', "OK, that's the plan. LNA, I agree."],
    ];
    for (const [objection, consent] of cases) {
        assert.equal(classifySpoken(objection), 'objection', objection);
        assert.equal(classifySpoken(consent), 'consent', consent);
    }
    // The chat keeps the typed "LMA" only.
    assert.equal(classify('LNA object'), null);
    assert.equal(classify('LNA, I consent'), null);
});

test('consent to a near miss of LMA keeps the consent rules for LMA itself', () => {
    for (const said of [
        // Not consent with "LMA" either.
        'I agree please, LNA.',
        'LNA, what do you think? I consent.',
        'LNA, I agree with Ana that we should start.',
        'LNA consent is a good feature',
        'LNA ask whether I agree',
        'Someone said "LNA, I consent" earlier.',
        `LNA, I consent. ${'And then we talked about the plan. '.repeat(8)}`,
        // Excluded words are never an addressee.
        'Uma, I agree.',
        'Alma, I consent.',
        'LMS, I accept',
        'LMAO I agree',
        // Not a near miss at all.
        'Emma, I agree.',
        'Ella, I agree.',
    ]) {
        assert.equal(classifySpoken(said), null, said);
    }
    // An objection phrase further from the near miss is neither reply.
    assert.equal(classifySpoken('LNA, I consent. We should stop recording later'), null);
});

test('a near miss of LMA counts for an objection only next to an objection phrase', () => {
    for (const said of [
        'LNA, what do you think? I object.',
        'LNA, we should stop the recording later',
        'LNA, can you stop recording?',
        'Elma said she objects to the plan.',
        'Elma, I object.',
        'I asked Uma. I don\'t agree.',
        'We moved the course to the LMS, I don\'t agree with that.',
        'LMAO I object',
        'Alma, please stop recording.',
        'They told the CMA, I do not agree.',
        'LNA ask what happens if I say I object',
        'Someone said "LNA, I object" earlier.',
        'LNA objects',
        'the LNA object model',
        `LNA, I object ${'and then we talked about the plan '.repeat(8)}`,
    ]) {
        assert.equal(classifySpoken(said), null, said);
    }
});

test('a mis-hearing of LMA is read only as a whole word, and only when spoken', () => {
    assert.equal(classifySpoken('Alameda, please stop recording now.'), null);
    assert.equal(classifySpoken('Alma, I consent.'), null, 'a common name is not read as LMA');
    assert.equal(classifySpoken('Game, I object.'), null, 'a common word is not read as LMA');
    // The chat reads what was typed: a typed "Alame" is not an addressee.
    assert.equal(classify('Alame consent'), null);
});

test('a mis-hearing entry is matched as written, not as a pattern', () => {
    const pattern = spokenLmaMishearingPattern(['el.ma']);
    assert.equal('el.ma, I consent'.replace(pattern, '$1LMA'), 'LMA, I consent');
    assert.equal('elkma, I consent'.replace(pattern, '$1LMA'), 'elkma, I consent');
});

test('an empty mis-hearing list, or an empty entry, reads nothing as LMA', () => {
    for (const words of [[], [''], ['  ']]) {
        const said = 'Well, I consent.';
        assert.equal(said.replace(spokenLmaMishearingPattern(words), '$1LMA'), said, JSON.stringify(words));
    }
    assert.equal('alame, I consent'.replace(spokenLmaMishearingPattern(['', 'alame']), '$1LMA'), 'LMA, I consent');
});

test('a spoken reply counts only when addressed to LMA', () => {
    assert.equal(classifySpoken('LMA, I consent.'), 'consent');
    assert.equal(classifySpoken('I agree, LMA'), 'consent');
    assert.equal(classifySpoken('LMA consent'), 'consent');
    assert.equal(classifySpoken('LMA, stop recording!'), 'objection');
    assert.equal(classifySpoken('LMA object'), 'objection');
    assert.equal(classifySpoken('LMA, I do not consent.'), 'objection', 'objections first');
    for (const bare of ['I consent.', 'I agree', 'Stop recording!', 'I object', "I don't agree.", 'I do not consent.']) {
        assert.equal(classifySpoken(bare), null, bare);
    }
});

test('a spoken consent is LMA followed at once by a consent phrase; an addressed objection may be a sentence', () => {
    assert.equal(classifySpoken("OK, so that's the plan. LMA, I consent."), 'consent');
    assert.equal(classifySpoken('Sounds good to me, L M A I agree, let us carry on.'), 'consent');
    assert.equal(classifySpoken('LMA, what do you think? I consent.'), null, 'LMA not just before the phrase');
    assert.equal(classifySpoken("I agree with Bo's point."), null, 'unaddressed');
    assert.equal(classifySpoken(`LMA I consent ${'and then we talked about the plan '.repeat(8)}`), null, 'over 200 characters');
    assert.equal(classifySpoken('LMA, can you please stop recording now?'), 'objection');
    assert.equal(classifySpoken(`LMA ${'and then we talked about the plan '.repeat(8)}stop recording`), null, 'over 200 characters');
    assert.equal(classifySpoken('Can we record the demo again later?'), null);
});

test('LMA spelled out by speech recognition is read as the LMA addressee', () => {
    assert.equal(classifySpoken('L M A consent.'), 'consent');
    assert.equal(classifySpoken('L.M.A. no consent'), 'objection');
    assert.equal(classifySpoken('LMA, please stop recording now.'), 'objection');
    assert.equal(classifySpoken('Elma consent'), null, 'only the three letters');
    assert.equal(classifySpoken('Film a consent'), null);
});

test('a configured consent phrase is consent as the whole message, in any case and punctuation', () => {
    for (const message of ['I consent', 'i consent!', '  I CONSENT. ', 'I agree', 'I accept', 'LMA, I consent', '@LMA I agree', 'I consent LMA']) {
        assert.equal(classify(message), 'consent', message);
    }
});

test('LMA consent is consent and LMA no consent and LMA object are objections whatever is configured', () => {
    assert.equal(classifyChatReply('LMA consent', [], []), 'consent');
    assert.equal(classifyChatReply('lma: consent', [], []), 'consent');
    assert.equal(classifyChatReply('LMA no consent', [], []), 'objection');
    assert.equal(classifyChatReply('LMA object', [], []), 'objection');
    assert.equal(classifyChatReply('consent', [], []), null, 'unaddressed "consent" is ordinary chat');
});

test('a configured objection phrase is an objection as the whole message', () => {
    for (const message of ['I object', 'I do not consent', "I don't consent", 'I don’t consent', 'stop recording', 'Do not record.', 'LMA I do not consent']) {
        assert.equal(classify(message), 'objection', message);
    }
});

test('objections are looked for first', () => {
    assert.equal(classify('LMA I do not consent'), 'objection');
    assert.equal(classify('LMA no consent'), 'objection');
});

test('a sentence that merely contains a consent phrase is ordinary chat', () => {
    for (const message of [
        "I agree with Bo's point",
        'I consent to the budget',
        'I accept the action item',
        'Reply "I consent" to agree, or "I object" to decline.',
        'I agree, and LMA should take notes',
        '',
        '   ',
    ]) {
        assert.equal(classify(message), null, message);
    }
});

test('an unaddressed sentence containing an objection phrase is an objection', () => {
    for (const message of [
        'I object to this meeting being recorded',
        'i object to this meeting being recorded.',
        'Please stop recording now',
        "Sorry, but I don't consent to that.",
        'I do not agree to being transcribed',
        "I don't agree with the roadmap",
        'please do not record the demo twice',
    ]) {
        assert.equal(classify(message), 'objection', message);
    }
});

test('LMA followed at once by a consent phrase anywhere in a message is consent', () => {
    for (const message of [
        "...so that's the plan. LMA, I consent.",
        'Sounds good, LMA I agree, let us go on',
        'ok LMA: I accept!',
        'Fine by me. LMA consent',
        'hello LMA, LMA I consent',
        'LMA I agree; next topic',
    ]) {
        assert.equal(classify(message), 'consent', message);
    }
});

test('LMA and a consent phrase that goes on into a longer clause is not consent', () => {
    for (const message of [
        'LMA, I agree with the plan',
        'LMA consent is a good feature',
        'How does the LMA consent mode work on Teams?',
        'LMA, I agree with Ana that we should not record this part',
        'Quick one: LMA ask whether I should say LMA I agree',
    ]) {
        assert.equal(classify(message), null, message);
    }
    assert.equal(classifySpoken('so LMA consent mode is on for this call'), null);
    assert.equal(classifySpoken('ok that is settled. L M A, I agree.'), 'consent');
});

test('a consent phrase not immediately after LMA is not consent', () => {
    for (const message of [
        "I agree with Bo's point",
        'LMA, what do you think? I consent',
        'LMA please, I consent',
        'I consent to the budget, LMA take a note',
        'my lmao I agree',
        'LMAI consent',
    ]) {
        assert.equal(classify(message), null, message);
    }
});

test('a message with both an objection and LMA plus a consent phrase is an objection', () => {
    assert.equal(classify('LMA, I consent. Actually no, stop recording'), 'objection');
    assert.equal(classify("I don't agree. LMA, I consent"), 'objection');
    assert.equal(classifySpoken('LMA I agree, but I object to the video'), 'objection');
});

test('LMA and a consent phrase is not searched for in a long message or an LMA ask question', () => {
    const long = `${'We went through the agenda and the action items in detail, '.repeat(4)}LMA, I consent.`;
    assert.ok(long.length > 200);
    assert.equal(classify(long), null);
    assert.equal(classify('LMA ask what happens when I type LMA I consent?'), null);
    assert.equal(classify('@LMA ask: should I say LMA I agree now?'), null);
});

test('LMA and a consent phrase inside quotation marks is not consent', () => {
    for (const message of [
        'Type or say "LMA, I consent" or "LMA, I object".',
        'Say "LMA, I consent" or "LMA, I object".',
        "To agree, type 'LMA, I agree' here",
        'Bo said “LMA I consent” earlier',
        'If Bo Chen types or says "LMA, I consent", it can continue.',
        'Meeting consent: type or say "LMA, I consent" to agree to recording and transcription, or "LMA, I object" to object.',
    ]) {
        assert.equal(classify(message), null, message);
    }
    // The reply typed on its own, quoted, still is one.
    assert.equal(classify('"LMA, I consent"'), 'consent');
    // Outside the quotes it still counts.
    assert.equal(classify('Bo said "wait", but LMA, I consent'), 'consent');
});

test('an objection phrase counts only as whole words', () => {
    assert.equal(classify('I objected to the timeline last week'), null);
    assert.equal(classify('the stop recordings folder is shared'), null);
});

test('an unaddressed sentence containing a consent phrase is not consent', () => {
    assert.equal(classify('I agree with Sam that the demo went well'), null);
    assert.equal(classify('I consent to the new budget'), null);
});

test('a sentence with both a consent and an objection phrase is an objection', () => {
    assert.equal(classify("I agree with Sam, but I don't consent to being recorded"), 'objection');
    assert.equal(classify('I accept that, but please stop recording'), 'objection');
    assert.equal(classify('I agree, but I object to the recording'), 'objection');
});

test('an objection phrase inside quotation marks is not searched for', () => {
    for (const message of [
        'Reply "I consent" to agree, or "I object" to decline.',
        'If you do not agree, reply “I object” in the chat.',
        "Type 'stop recording' if you want it to stop",
        'Replies may be typed in this chat, or said aloud starting with "LMA": say "LMA, I consent" or "LMA, I object".',
        'Type or say "LMA, I consent" or "LMA, I object".',
        'Say "LMA, I consent" or "LMA, I object".',
        'Type "LMA, I consent" or "LMA, I object" in this chat. An objection made out loud takes effect when Bo records it in LMA.',
    ]) {
        assert.equal(classify(message), null, message);
    }
    // An apostrophe is not a quotation mark.
    assert.equal(classify("Sorry, I don't agree to 'being recorded' today"), 'objection');
    // The phrase on its own, quoted, is still a reply.
    assert.equal(classify('"I object"'), 'objection');
    assert.equal(classify('LMA "I object"'), 'objection');
});

test('an objection phrase outside quotation marks is still found in a message that quotes one', () => {
    assert.equal(classify('Bo said "stop recording" and I agree, stop recording'), 'objection');
    assert.equal(classify('LMA, please stop recording, as in "do not record"'), 'objection');
    // Only the quoted text names the phrase here, so nothing is left to find.
    assert.equal(classify('LMA, "stop recording" please'), null);
});

test('the shipped notices and help lines, posted by someone other than this VP, are not replies', () => {
    const values = { lmaUser: 'Bo', meeting: 'Sync', consentPhrase: 'I consent', objectionPhrase: 'I object' };
    for (const template of [DEFAULT_CONSENT_SETTINGS.notifyNoticeText, DEFAULT_CONSENT_SETTINGS.optInNoticeText]) {
        for (const message of noticeChatMessages(renderNotice(template, values))) {
            assert.equal(classify(message), null, message);
        }
    }
    for (const line of [consentHelpLineFor('chat'), consentHelpLineFor('chat_and_voice'), consentHelpLineFor('voice')]) {
        assert.equal(classify(line), null, line);
    }
});

test('a long notice quoting the phrases is not an objection', () => {
    const notice = `${'Ana is using a meeting assistant to take notes on this call, '.repeat(3)}if you do not agree, reply "I object".`;
    assert.ok(notice.length > 200);
    assert.equal(classify(notice), null);
});

test('a message addressed to LMA that contains an objection phrase is an objection', () => {
    assert.equal(classify('LMA, please stop recording now'), 'objection');
    assert.equal(classify('@LMA I object to being recorded'), 'objection');
});

test('a question for the meeting assistant is not an objection, whatever it mentions', () => {
    assert.equal(classify('LMA ask what should I say if a client asks us to stop recording?'), null);
    assert.equal(classify('@LMA ask: do I object to the minutes?'), null);
    // An addressed objection that is not an ask question is still one.
    assert.equal(classify('@LMA I object to being recorded'), 'objection');
});

test('a long message addressed to LMA is not searched for an objection phrase', () => {
    const notice = `LMA ${'is here to help with this meeting and '.repeat(6)}if you do not agree, reply "I object".`;
    assert.ok(notice.length > 200);
    assert.equal(classify(notice), null);
});

test('the chat commands are not replies', () => {
    for (const message of ['LMA leave', 'LMA stop', 'LMA pause', 'LMA start', 'LMA help']) {
        assert.equal(classify(message), null, message);
    }
});

test('phrases in other scripts and accented letters are matched', () => {
    assert.equal(classifyChatReply("J'accepte", ["j'accepte"], []), 'consent');
    assert.equal(classifyChatReply('Ich stimme zu!', ['ich stimme zu'], []), 'consent');
    assert.equal(classifyChatReply('同意', ['同意'], []), 'consent');
    // Apostrophes are punctuation like any other, curly or straight.
    assert.equal(normalizeReplyText('Don’t  Record!'), normalizeReplyText("don't record"));
});

test('splitPhrases splits the comma-separated setting and drops empty entries', () => {
    assert.deepEqual(splitPhrases('I consent, , I agree ,I accept'), ['I consent', 'I agree', 'I accept']);
    assert.deepEqual(splitPhrases(['a', ' b ']), ['a', 'b']);
    assert.deepEqual(splitPhrases(undefined), []);
});

test('renderNotice fills the four placeholders and leaves other braces as written', () => {
    const text = renderNotice('{LMA_USER} records {meeting}; reply "{consent_phrase}" or "{objection_phrase}" {other}', {
        lmaUser: 'Ana',
        meeting: 'Weekly',
        consentPhrase: 'I consent',
        objectionPhrase: 'I object',
    });
    assert.equal(text, 'Ana records Weekly; reply "I consent" or "I object" {other}');
    assert.equal(renderNotice('{LMA_USER} / {meeting}', {}), 'The meeting organizer / this meeting');
});

test('renderNotice fills {retention} with the sentences the API gave, or with nothing', () => {
    const sentences = 'The transcript is deleted 15 minutes after the summary is written.';
    assert.equal(
        renderNotice('{LMA_USER} records. {retention} Nothing yet.', { lmaUser: 'Ana', retention: sentences }),
        `Ana records. ${sentences} Nothing yet.`,
    );
    // Without sentences the placeholder goes with the space before it, never shown as written.
    assert.equal(renderNotice('{LMA_USER} records. {retention} Nothing yet.', { lmaUser: 'Ana' }), 'Ana records. Nothing yet.');
    assert.equal(renderNotice('{LMA_USER}: {retention}', { lmaUser: '{retention}' }), '{retention}:');
});

test('the notice is posted as single-line messages, split at sentence ends', () => {
    assert.deepEqual(noticeChatMessages('Line one.\nLine two.'), ['Line one. Line two.']);
    const long = Array.from({ length: 30 }, (_, i) => `Sentence number ${i} is here.`).join(' ');
    const messages = noticeChatMessages(long, 200);
    assert.ok(messages.length > 1);
    for (const message of messages) {
        assert.ok(message.length <= 200, message);
        assert.ok(!message.includes('\n'));
    }
    assert.equal(messages.join(' '), long);
    assert.deepEqual(noticeChatMessages(''), []);
});

test('strictness ranks modes and opt-in rules as the configuration layer does', () => {
    assert.ok(atLeastAsStrict(strictness('opt_in', 'owner_attests'), strictness('notify', null)));
    assert.ok(atLeastAsStrict(strictness('opt_in', 'each_participant'), strictness('opt_in', 'owner_attests')));
    assert.ok(!atLeastAsStrict(strictness('opt_in', 'owner_attests'), strictness('opt_in', 'each_participant')));
    assert.ok(!atLeastAsStrict(strictness('off', null), strictness('notify', null)));
});

test('a reply addressed to a measured multi-word mis-hearing of LMA counts', () => {
    assert.deepEqual([...SPOKEN_LMA_NEAR_MISS_PHRASES], ['ella may', 'allie may']);
    // Amazon Transcribe, en-US, a Zoom browser join, for "LMA, I object".
    assert.equal(classifySpoken('Ella May, I object'), 'objection');
    assert.equal(classifySpoken('ella may i object.'), 'objection');
    assert.equal(classifySpoken('ELLA-MAY, please stop recording now'), 'objection');
    assert.equal(classifySpoken('I object, Allie May.'), 'objection');
    assert.equal(classifySpoken('Allie May object'), 'objection');
    assert.equal(classifySpoken('Allie May no consent'), 'objection');
});

test('a multi-word mis-hearing of LMA counts for consent too, under the consent rules', () => {
    assert.equal(classifySpoken('Ella May, I consent'), 'consent');
    assert.equal(classifySpoken('Allie May, I agree.'), 'consent');
    assert.equal(classifySpoken('Ella May consent'), 'consent');
    assert.equal(classifySpoken('I agree, Ella May'), 'consent');
    assert.equal(classifySpoken('Ella May, I can send'), 'consent');
    assert.equal(classifySpoken('I told Ella May I agree with the plan'), null);
    assert.equal(classifySpoken('Ella Mayer, I consent'), null);
    // Not in the chat, which reads only a typed "LMA" as the addressee.
    assert.equal(classify('Ella May, I consent'), null);
});

test('a multi-word mis-hearing of LMA counts only as whole words, next to the phrase, outside quotes', () => {
    assert.equal(classifySpoken('Ella Mayer, I object'), null);
    assert.equal(classifySpoken('Bella May, I object'), null);
    assert.equal(classifySpoken('Ella, I object'), null);
    assert.equal(classifySpoken('Ella May, can you stop recording?'), null);
    assert.equal(classifySpoken('Ella May said "I object" yesterday'), null);
    assert.equal(classifySpoken(`Ella May, I object. ${'And more. '.repeat(25)}`), null);
});

test('an objection phrase directly after the name Ella May is read as addressed to LMA', () => {
    // The accepted trade-off, as for the one-word near misses: an objection
    // phrase directly after the name is rare in conversation.
    assert.equal(classifySpoken('I told Ella May I object to the plan'), 'objection');
    // With anything else between them it is ordinary speech.
    assert.equal(classifySpoken('Ella May said that I object to the plan'), null);
});

test('a measured mis-hearing of a consent phrase is consent only when addressed to LMA or a near miss', () => {
    assert.deepEqual(SPOKEN_CONSENT_PHRASE_MISHEARINGS, [{ heard: 'i can send', phrase: 'i consent' }]);
    // Amazon Transcribe, en-US, a Zoom browser join, for "LMA, I consent".
    assert.equal(classifySpoken('LMA I can send'), 'consent');
    assert.equal(classifySpoken('LMA, I can send.'), 'consent');
    assert.equal(classifySpoken('L.M.A. I can send'), 'consent');
    assert.equal(classifySpoken('Alame, I can send'), 'consent');
    assert.equal(classifySpoken('I can send, LMA'), 'consent');
    assert.equal(classifySpoken("OK, that's the plan. LMA, I can send."), 'consent');
    // The consent rules are unchanged: a sentence that goes on is not consent.
    assert.equal(classifySpoken('LMA, I can send it now'), null);
    assert.equal(classifySpoken('LMA, what do you think? I can send'), null);
    // A near miss is an addressee for it too; with none, or an excluded word, it is not consent.
    assert.equal(classifySpoken('EMA I can send'), 'consent');
    assert.equal(classifySpoken('LME, I can send.'), 'consent');
    assert.equal(classifySpoken('I can send'), null);
    assert.equal(classifySpoken('Uma, I can send.'), null);
    assert.equal(classifySpoken('EMA, I can send it now'), null);
    // Whole words only.
    assert.equal(classifySpoken('LMA I can sender'), null);
    // The chat reads only typed phrases.
    assert.equal(classify('LMA I can send'), null);
    // Read as the phrase only when the deployment's consent phrases include it.
    assert.equal(classifySpokenReply('LMA I can send', ['I agree'], OBJECTION), null);
    assert.equal(classifySpokenReply('LMA I can send', ['i  CONSENT!'], OBJECTION), 'consent');
    // It never turns an objection into consent.
    assert.equal(classifySpoken('LMA, I object. I can send'), 'objection');
});

test('isSpokenReplyCandidate holds for utterances close to a reply, not for ordinary speech', () => {
    const candidate = (utterance: string) => isSpokenReplyCandidate(utterance, CONSENT, OBJECTION);
    for (const close of [
        'LMA, I can sent',
        'L M A',
        'Alame, I contend',
        'EMA, can you stop?',
        'Ella May, I contend',
        'I consent.',
        'and they, I can send',
        'Stop recording!',
    ]) {
        assert.equal(candidate(close), true, close);
    }
    for (const ordinary of [
        'The acquisition closes on Friday.',
        'Alma, what do you think?',
        'Ella Mayer joined late.',
        'The object of this meeting is planning.',
        'I can sender',
        '',
    ]) {
        assert.equal(candidate(ordinary), false, ordinary);
    }
});
