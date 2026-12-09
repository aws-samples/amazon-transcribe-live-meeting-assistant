/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Reading a meeting chat message as a consent reply, and the other pure rules
 * of the Virtual Participant's consent flow that need no AWS and no page.
 *
 * Consent is either the whole message or "LMA" followed at once by a consent
 * phrase somewhere in it. Case, punctuation and spacing are ignored, as for
 * the VP's chat commands (details.ts `matchesChatCommand`).
 *
 * - The whole message: a consent phrase and nothing else, with an "LMA"
 *   addressee anywhere or none ("I consent", "i consent!", "I agree, LMA").
 * - Contained: "LMA" immediately followed by a consent phrase, or by the
 *   built-in "consent", anywhere in a message of up to a sentence's length
 *   ("...so that's the plan. LMA, I consent.", "sounds good, LMA I agree").
 *   "LMA" with anything else between it and the phrase ("LMA, what do you
 *   think? I consent") is not consent, and nor is a sentence that contains a
 *   consent phrase without "LMA" just before it ("I agree with Bo's point"):
 *   a meeting chat is full of sentences that contain "I agree" without being
 *   about the recording, and reading one as consent would start capture.
 *   That is stricter than the reply classifier in the configuration layer
 *   (lma_consent.classify_reply), which looks for a phrase anywhere.
 *
 * An objection may also be part of a sentence, in the direction of stopping: a
 * message of up to a sentence's length that contains an objection phrase as
 * whole words ("LMA, please stop recording now", "I object to this meeting
 * being recorded", "I agree with Sam, but I don't consent to being recorded")
 * is an objection, addressed to LMA or not. Reading more messages as
 * objections can only stop capture, never start it.
 *
 * Both contained readings search only the text outside quotation marks, so a
 * phrase quoted to tell people how to reply ('Type or say "LMA, I consent" or
 * "LMA, I object".', another LMA's notice) is neither, while the reply typed
 * on its own, quoted or not, still is. Two kinds of message are not searched
 * at all: a longer one, which explains the phrases rather than using them
 * (another bot's notice), and an `LMA ask` question, which is a question for
 * the meeting assistant, whatever it mentions.
 *
 * Besides the configured phrases, "LMA consent" is always consent and "LMA no
 * consent" and "LMA object" are always objections, so a participant can reply
 * in a form that cannot be mistaken for conversation whatever the deployment
 * configured. Objections are looked for first, so "LMA I do not consent" is an
 * objection although it contains "consent", and so is a message that contains
 * both an objection and "LMA, I consent".
 */

export type ConsentDecision = 'consent' | 'objection';
export type ConsentMode = 'off' | 'notify' | 'opt_in';
export type ConsentRule = 'each_participant' | 'owner_attests';

export const CONSENT_MODES: readonly ConsentMode[] = ['off', 'notify', 'opt_in'];
/** From least to most strict, as in lma_consent.RULES. */
export const CONSENT_RULES: readonly ConsentRule[] = ['owner_attests', 'each_participant'];

/** Always consent when addressed to LMA, whatever is configured. */
export const BUILT_IN_CONSENT_PHRASES: readonly string[] = ['consent'];
/** Always an objection when addressed to LMA, whatever is configured. */
export const BUILT_IN_OBJECTION_PHRASES: readonly string[] = ['no consent', 'object'];

/**
 * Longest message that is searched for an objection phrase, or for "LMA" and
 * a consent phrase, anywhere in it.
 */
export const MAX_CONTAINED_REPLY_LENGTH = 200;

/**
 * Text as replies are compared: Unicode-normalised, lower-cased, and every run
 * of anything that is not a letter or a digit made one space, apostrophes
 * included, so "don't", "don’t" and "dont" are told apart only by the last.
 * Letters of every script are kept, so a phrase configured in another language
 * matches.
 */
export function normalizeReplyText(text: string): string {
    return text
        .normalize('NFKC')
        .toLowerCase()
        .replace(/[^\p{L}\p{N}]+/gu, ' ')
        .trim();
}

/** Comma-separated phrases as a list, trimmed, empty ones dropped (lma_consent.split_phrases). */
export function splitPhrases(value: unknown): string[] {
    const parts = Array.isArray(value) ? value.map(String) : typeof value === 'string' ? value.split(',') : [];
    return parts.map((part) => part.trim()).filter((part) => part.length > 0);
}

/**
 * Text between quotation marks: double quotes straight or curly, guillemets,
 * corner brackets, and single quotes whose closing mark is not followed by a
 * letter, so the apostrophe in "don't" closes nothing.
 */
const QUOTED =
    /["“”„«»「」『』][^"“”„«»「」『』]+["“”„«»「」『』]|(?:^|[^\p{L}\p{N}])['‘].+?['’](?=$|[^\p{L}\p{N}])/gu;

function containsPhrase(words: string, phrase: string): boolean {
    return phrase.length > 0 && ` ${words} `.includes(` ${phrase} `);
}

const escapeRegExp = (text: string): string => text.replace(/[.*+?^${}()|[\]\\]/g, '\\$&');

/**
 * Whether `text` (lower-cased, quotes removed) holds "LMA" followed at once by
 * `phrase` (already normalised) with nothing but the end of the text or a
 * clause-ending mark (. ! ? , ; :) after it, ignoring spacing and punctuation
 * between the words.
 */
function endsClauseAfterLma(text: string, phrase: string): boolean {
    const words = phrase.split(' ').filter(Boolean).map(escapeRegExp);
    if (words.length === 0) return false;
    const gap = '[^\\p{L}\\p{N}]+';
    const pattern = new RegExp(`(?:^|[^\\p{L}\\p{N}])lma${gap}${words.join(gap)}\\s*(?:[.!?,;:]|$)`, 'u');
    return pattern.test(text.trim());
}

/**
 * `consent`, `objection` or null for one chat message.
 *
 * Pass the message body only, with any sender prefix the platform adds
 * removed: the same string each platform hands to the chat command matchers.
 */
export function classifyChatReply(
    message: string,
    consentPhrases: readonly string[],
    objectionPhrases: readonly string[],
): ConsentDecision | null {
    if (!message) return null;
    const whole = normalizeReplyText(message);
    if (!whole) return null;
    const tokens = whole.split(' ');
    const addressee = tokens.indexOf('lma');
    const addressed = addressee !== -1;
    const rest = addressed ? [...tokens.slice(0, addressee), ...tokens.slice(addressee + 1)].join(' ') : whole;
    const objections = objectionPhrases.map(normalizeReplyText).filter(Boolean);
    const consents = consentPhrases.map(normalizeReplyText).filter(Boolean);

    // The contains tests are held to a sentence's length, so a long message
    // that merely explains the phrases (another bot's notice, say) is not
    // read as a reply. They search only the text outside quotation marks, so
    // a phrase quoted to tell people how to reply ('type or say "LMA, I
    // consent"') is not read as one either.
    const rawUnquoted = message.replace(QUOTED, ' ').normalize('NFKC').toLowerCase();
    const unquoted = message.trim().length <= MAX_CONTAINED_REPLY_LENGTH ? normalizeReplyText(rawUnquoted) : '';
    const unaddressed = unquoted
        .split(' ')
        .filter((token) => token !== 'lma')
        .join(' ');
    const containedObjection = objections.some((phrase) => containsPhrase(unaddressed, phrase));
    // "LMA" and then at once a consent phrase that ends its clause (the end of
    // the message, or . ! ? , ; :), anywhere outside quotes: "...the plan.
    // LMA, I consent." and "LMA I agree, let's go on" are consent, while
    // "LMA, I agree with Ana that ..." and "LMA consent is a good feature",
    // which talk about something, are not.
    const containedConsent =
        unquoted !== '' &&
        [...BUILT_IN_CONSENT_PHRASES, ...consents].some((phrase) => endsClauseAfterLma(rawUnquoted, phrase));

    if (addressed) {
        // Nor is a question for the meeting assistant ("LMA ask what do we
        // say if a client asks us to stop recording?"), which is answered as
        // one: only the exact forms are replies there.
        const question = rest === 'ask' || rest.startsWith('ask ') || containsPhrase(unquoted, 'lma ask');
        if (BUILT_IN_OBJECTION_PHRASES.includes(rest) || objections.includes(rest) || (containedObjection && !question)) {
            return 'objection';
        }
        if (BUILT_IN_CONSENT_PHRASES.includes(rest) || consents.includes(rest) || (containedConsent && !question)) {
            return 'consent';
        }
        return null;
    }
    // Unaddressed, a sentence that contains an objection phrase is an
    // objection too. Consent is the whole message only.
    if (objections.includes(whole)) return 'objection';
    if (consents.includes(whole)) return 'consent';
    if (containedObjection) return 'objection';
    return null;
}

/**
 * Words a speech engine has been seen to write for a spoken "LMA", read as
 * "LMA" in spoken replies only (never in the chat, where "LMA" is typed).
 * Each entry is a transcript actually observed for "LMA", and no common
 * English word or common name is added, so ordinary speech is not read as
 * addressed to LMA: "Alma" and "game", say, stay out. Grow it from real
 * transcripts only, and note where each one was seen. An entry is read
 * exactly as "LMA" is, so an addressed sentence that holds an objection
 * phrase anywhere is an objection. A transcript that is also a name or an
 * acronym said in meetings therefore stays out of this list even when it was
 * seen for "LMA", and is read only as a near miss, next to a reply phrase:
 * "EMA" and "LME" (Amazon Transcribe, en-US, a Zoom browser join, for "LMA, I
 * object", 2026-12-09) are near misses (isNearMissOfLma), so "Ema thinks we
 * should stop recording" is not an objection.
 *
 * - "alame": the ASR MicroVM engine's parakeet-tdt-0.6b-v3 bundle, English, a
 *   Zoom browser join, for "LMA, please stop recording now" (issue #1096).
 */
export const SPOKEN_LMA_MISHEARINGS: readonly string[] = ['alame'];

/**
 * Whole words only; an entry is matched as written, its punctuation included.
 * Empty entries are dropped, and with none left the pattern matches nothing,
 * so an empty alternation can never read every utterance as addressed to LMA.
 */
export function spokenLmaMishearingPattern(words: readonly string[]): RegExp {
    const entries = words.map((word) => word.trim()).filter((word) => word.length > 0);
    if (entries.length === 0) return /(?!)/gu;
    return new RegExp(`(^|[^\\p{L}\\p{N}])(?:${entries.map(escapeRegExp).join('|')})(?=$|[^\\p{L}\\p{N}])`, 'giu');
}

const SPOKEN_LMA_MISHEARING = spokenLmaMishearingPattern(SPOKEN_LMA_MISHEARINGS);

/**
 * Phrases of more than one word a speech engine has been seen to write for a
 * spoken "LMA", each read as a near miss of it, as a word for which
 * isNearMissOfLma holds is: for consent and objections alike, next to a reply
 * phrase, in spoken replies only. They are names people have, so a sentence
 * such as "I told Ella May I object to the plan" is read as an objection
 * addressed to LMA, and "Ella May, I agree." as consent. That is accepted, as
 * for the one-word near misses, because a reply that a mis-heard "LMA" makes
 * the VP miss is a failure the participant sees at once, and a name followed
 * at once by a reply phrase is rare in conversation. Matched as whole words,
 * ignoring case and punctuation, so "Ella Mayer" is not one. Grow it from
 * real transcripts only, and note where each one was seen.
 *
 * - "ella may": Amazon Transcribe, en-US, a Zoom browser join, for "LMA, I
 *   object", 2026-12-09.
 * - "allie may": Amazon Transcribe, en-US, for "LMA" in a synthesized reply
 *   (Amazon Polly, degraded audio; the experiment in #1580), 2026-12-09.
 */
export const SPOKEN_LMA_NEAR_MISS_PHRASES: readonly string[] = ['ella may', 'allie may'];

/**
 * Words a speech engine has been seen to write for a spoken consent phrase,
 * each with the phrase it was heard for. In a spoken reply only, the heard
 * words are read as that phrase when the deployment's consent phrases include
 * it. The consent rules then apply unchanged, with "LMA" or a near miss of it
 * as the addressee: the phrase is read only as the whole reply with the
 * addressee, or following the addressee at once and ending its clause, so
 * "LMA I can send" and "EMA, I can send." are consent, while "I can send",
 * and "LMA, I can send it now", which is ordinary English, are not. The chat
 * never reads them. Grow it from real transcripts only, and note where each
 * one was seen.
 *
 * - "i can send" for "i consent": Amazon Transcribe, en-US, a Zoom browser
 *   join, for "LMA, I consent", 2026-12-09.
 */
export const SPOKEN_CONSENT_PHRASE_MISHEARINGS: readonly { heard: string; phrase: string }[] = [
    { heard: 'i can send', phrase: 'i consent' },
];

/** `phrase` as whole words, any case, with any run of spacing or punctuation between them. */
function wholeWordsPattern(phrase: string): RegExp {
    const words = normalizeReplyText(phrase).split(' ').filter(Boolean).map(escapeRegExp);
    if (words.length === 0) return /(?!)/gu;
    return new RegExp(`(^|[^\\p{L}\\p{N}])${words.join('[^\\p{L}\\p{N}]+')}(?=$|[^\\p{L}\\p{N}])`, 'giu');
}

/**
 * `utterance` with each of SPOKEN_CONSENT_PHRASE_MISHEARINGS written as the
 * consent phrase it was heard for, when that phrase is one of `consentPhrases`.
 */
function withConsentPhrasesHeard(utterance: string, consentPhrases: readonly string[]): string {
    const configured = consentPhrases.map(normalizeReplyText);
    return SPOKEN_CONSENT_PHRASE_MISHEARINGS.filter((entry) => configured.includes(normalizeReplyText(entry.phrase))).reduce(
        (text, entry) => text.replace(wholeWordsPattern(entry.heard), `$1${entry.phrase}`),
        utterance,
    );
}

/**
 * Stands for one of SPOKEN_LMA_NEAR_MISS_PHRASES among the normalised
 * words of an utterance. It holds a character no normalised word has, so no
 * word spoken can be it.
 */
const NEAR_MISS_PHRASE = '#lma';

const NEAR_MISS_PHRASE_WORDS: readonly string[][] = SPOKEN_LMA_NEAR_MISS_PHRASES.map((entry) =>
    normalizeReplyText(entry).split(' ').filter(Boolean),
).filter((entry) => entry.length > 0);

/** Normalised words, each run that is one of SPOKEN_LMA_NEAR_MISS_PHRASES made one NEAR_MISS_PHRASE. */
function withNearMissPhrases(words: readonly string[]): string[] {
    const out: string[] = [];
    for (let i = 0; i < words.length; ) {
        const entry = NEAR_MISS_PHRASE_WORDS.find((parts) => parts.every((part, j) => words[i + j] === part));
        if (entry) {
            out.push(NEAR_MISS_PHRASE);
            i += entry.length;
        } else {
            out.push(words[i]);
            i += 1;
        }
    }
    return out;
}

/**
 * Words within one edit of "lma" that are never read as a near miss of it
 * (isNearMissOfLma): English words, common given names, and acronyms that are
 * themselves said in meetings, any of which can come just before or after "I
 * agree" or "I don't agree" in conversation ("Uma, I agree.", "I asked Uma. I
 * don't agree.", "the LMS, I don't agree"). Near misses are read for consent
 * as well as objections, so this list is what keeps ordinary speech from
 * being read as a reply. "lmao" is here too: it is an expression of its own,
 * not the letters L, M, A mis-heard. What is left are strings a speech engine
 * writes when it hears spelled letters, since for ordinary speech it writes
 * words.
 *
 * Two are left in on purpose, as the strings a speech engine was measured to
 * write for "LMA". "mma": Amazon Transcribe, for a synthesized "LMA, I object"
 * (Amazon Polly, en-GB, 2026-12-09); it is rarely said in a meeting just
 * before or after a reply phrase. "ema": Amazon Transcribe, en-US, a Zoom
 * browser join, for "LMA, I object" (2026-12-09). Ema is also a given name,
 * so "Ema, I agree." said to a colleague called Ema is read as consent from
 * the speaker; it stays a near miss because it is the measured transcript of
 * a live reply, and leaving it out would miss that reply again, while a
 * consent read by mistake can be withdrawn at any time by objecting.
 */
export const LMA_NEAR_MISS_EXCLUSIONS: readonly string[] = [
    'alma', 'elma', 'lama', 'lima', 'loma', 'luma', 'lmao',
    'ama', 'uma', 'oma', 'ima', 'lea', 'lia', 'loa', 'lua',
    'bma', 'cma', 'dma', 'gma', 'pma', 'rma', 'lca', 'lda', 'lga', 'lmk', 'lms',
];

/**
 * Whether a normalised word is a near miss of "lma": three or four letters,
 * one substitution or one insertion away from it, and not "lma" itself nor one
 * of LMA_NEAR_MISS_EXCLUSIONS. "ema", "lme", "lna" and "mma" are; "la" (too
 * short), "alma" (a name), "lmk" (an acronym said in meetings) and "lm4" (not
 * letters only) are not.
 */
export function isNearMissOfLma(word: string): boolean {
    if (!/^\p{L}{3,4}$/u.test(word) || word === 'lma' || LMA_NEAR_MISS_EXCLUSIONS.includes(word)) return false;
    const chars = [...word];
    if (chars.length === 3) return chars.filter((c, i) => c !== 'lma'[i]).length === 1;
    return chars.some((_, i) => [...chars.slice(0, i), ...chars.slice(i + 1)].join('') === 'lma');
}

/** A near miss of "LMA" among words from withNearMissPhrases. */
const isNearMissAddressee = (word: string): boolean => word === NEAR_MISS_PHRASE || isNearMissOfLma(word);

/**
 * `utterance` with every near miss of "LMA" written as "LMA": each of
 * SPOKEN_LMA_NEAR_MISS_PHRASES, and each word for which isNearMissOfLma
 * holds, as whole words. Used to read consent with a near miss as the
 * addressee, under the consent rules for "LMA" itself.
 */
function withNearMissesAsLma(utterance: string): string {
    const phrases = SPOKEN_LMA_NEAR_MISS_PHRASES.reduce((text, entry) => text.replace(wholeWordsPattern(entry), '$1LMA'), utterance);
    return phrases.replace(/(^|[^\p{L}\p{N}])(\p{L}{3,4})(?=$|[^\p{L}\p{N}])/gu, (match, before: string, word: string) =>
        isNearMissOfLma(normalizeReplyText(word)) ? `${before}LMA` : match,
    );
}

/**
 * Whether an utterance is an objection addressed to a near miss of "LMA": a
 * word for which isNearMissOfLma holds directly before or directly after one
 * of the objection phrases, or with only "please" between them, outside
 * quotation marks, in an utterance of up to
 * MAX_CONTAINED_REPLY_LENGTH characters ("EMA, I object.", "LNA please stop
 * recording now", "I object, LME"); or such a word and a built-in objection
 * and nothing else ("EMA object"), as for "LMA" itself. Each of
 * SPOKEN_LMA_NEAR_MISS_PHRASES counts as such a word ("Ella May, I
 * object").
 */
function isNearMissObjection(utterance: string, objectionPhrases: readonly string[]): boolean {
    if (utterance.trim().length > MAX_CONTAINED_REPLY_LENGTH) return false;
    const words = withNearMissPhrases(normalizeReplyText(utterance.replace(QUOTED, ' ')).split(' ').filter(Boolean));
    if (containsPhrase(words.join(' '), 'lma ask')) return false;
    if (words.length >= 2 && isNearMissAddressee(words[0]) && BUILT_IN_OBJECTION_PHRASES.includes(words.slice(1).join(' '))) {
        return true;
    }
    for (const phrase of objectionPhrases.map(normalizeReplyText).filter(Boolean)) {
        const length = phrase.split(' ').length;
        for (let i = 0; i + length <= words.length; i += 1) {
            if (words.slice(i, i + length).join(' ') !== phrase) continue;
            const before = words[i - 1] === 'please' ? i - 2 : i - 1;
            const after = words[i + length] === 'please' ? i + length + 1 : i + length;
            if ((before >= 0 && isNearMissAddressee(words[before])) || (after < words.length && isNearMissAddressee(words[after]))) {
                return true;
            }
        }
    }
    return false;
}

/**
 * `consent`, `objection` or null for one final utterance heard in the meeting.
 *
 * Only an utterance addressed to LMA is a reply: people say "I agree" and
 * "I don't agree" in conversation far more often than they type them, so the
 * unaddressed sentence that is an objection in the chat is ordinary speech.
 * Addressed, it is read as an addressed chat message is
 * (classifyChatReply): "LMA consent", LMA plus a consent phrase and nothing
 * else ("I agree, LMA"), or "LMA" followed at once by a consent phrase in an
 * utterance of up to 200 characters ("so that's the plan. LMA, I consent."),
 * is consent; "LMA object", "LMA no consent", LMA plus an objection phrase,
 * or an addressed sentence of up to 200 characters that contains an
 * objection phrase, is an objection. A bare phrase is not.
 *
 * Speech recognition often writes "LMA" as its letters ("L M A", "L.M.A."),
 * so a run of those three single letters is read as "LMA" before matching,
 * and so is each of SPOKEN_LMA_MISHEARINGS, as a whole word.
 *
 * A reply is also read when it is addressed to a near miss of "LMA": a
 * three- or four-letter word one edit from "lma" (isNearMissOfLma), or one of
 * SPOKEN_LMA_NEAR_MISS_PHRASES. Consent and objections are equally tolerant
 * of it, since a reply the VP misses is as much a failure one way as the
 * other, and LMA_NEAR_MISS_EXCLUSIONS keeps names and words said in meetings
 * out. The near miss has to be next to the phrase. An objection is the near
 * miss directly before or after an objection phrase, or with only "please"
 * between (isNearMissObjection: "EMA, I object.", "LNA, please stop recording
 * now", "Ella May, I object"); a sentence that merely holds the near miss and
 * an objection phrase is not one. Consent is read by the consent rules for
 * "LMA" itself, with the near miss as the addressee ("EMA, I consent.", "I
 * agree, LNA", "so that's the plan. Ella May, I consent.").
 *
 * A consent phrase written as a speech engine was seen to mis-hear it
 * (SPOKEN_CONSENT_PHRASE_MISHEARINGS: "LMA I can send") is read as that
 * phrase, under the same consent rules, with "LMA" or a near miss of it as
 * the addressee, and only for consent.
 */
export function classifySpokenReply(
    utterance: string,
    consentPhrases: readonly string[],
    objectionPhrases: readonly string[],
): ConsentDecision | null {
    if (!utterance) return null;
    const spelled = utterance.replace(/(^|[^\p{L}\p{N}])l[\s.]*m[\s.]*a(?=$|[^\p{L}\p{N}])/giu, '$1LMA');
    const heard = spelled.replace(SPOKEN_LMA_MISHEARING, '$1LMA');
    if (isNearMissObjection(heard, objectionPhrases)) return 'objection';
    const addressed = (text: string) => normalizeReplyText(text).split(' ').includes('lma');
    if (addressed(heard)) {
        const decision = classifyChatReply(heard, consentPhrases, objectionPhrases);
        if (decision) return decision;
    }
    // Consent only from here: to a near miss of "LMA", or in a consent phrase
    // as it was seen mis-heard. An objection to a near miss was looked for
    // above, next to its phrase; one found here, further from it, is not read.
    const tolerant = withNearMissesAsLma(heard);
    const readings = [tolerant, withConsentPhrasesHeard(heard, consentPhrases), withConsentPhrasesHeard(tolerant, consentPhrases)];
    const consent = readings.some(
        (text) => text !== heard && addressed(text) && classifyChatReply(text, consentPhrases, objectionPhrases) === 'consent',
    );
    return consent ? 'consent' : null;
}

/** Longest text of a reply candidate that is logged (isSpokenReplyCandidate). */
export const MAX_LOGGED_CANDIDATE_LENGTH = 200;

/**
 * Whether a final utterance looks close enough to a spoken reply that, when
 * classifySpokenReply does not read it as one, its text is worth logging at
 * DEBUG, so a missed reply can be diagnosed while ordinary speech stays
 * unlogged. It is when it holds, as whole words, "LMA" (or its letters, or
 * one of SPOKEN_LMA_MISHEARINGS), a near miss of it (isNearMissOfLma, or one
 * of SPOKEN_LMA_NEAR_MISS_PHRASES), one of the deployment's consent or
 * objection phrases, or one of SPOKEN_CONSENT_PHRASE_MISHEARINGS. The
 * built-in one-word phrases ("consent", "object") do not count on their own,
 * since "the object of this meeting" is ordinary speech.
 */
export function isSpokenReplyCandidate(
    utterance: string,
    consentPhrases: readonly string[],
    objectionPhrases: readonly string[],
): boolean {
    if (!utterance) return false;
    const spelled = utterance.replace(/(^|[^\p{L}\p{N}])l[\s.]*m[\s.]*a(?=$|[^\p{L}\p{N}])/giu, '$1LMA');
    const heard = normalizeReplyText(spelled.replace(SPOKEN_LMA_MISHEARING, '$1LMA'));
    if (!heard) return false;
    if (withNearMissPhrases(heard.split(' ')).some((word) => word === 'lma' || isNearMissAddressee(word))) return true;
    return [...consentPhrases, ...objectionPhrases, ...SPOKEN_CONSENT_PHRASE_MISHEARINGS.map((entry) => entry.heard)]
        .map(normalizeReplyText)
        .some((phrase) => containsPhrase(heard, phrase));
}

/** A display name as replies are matched to participants by (lma_consent.normalize_name). */
export function normalizeParticipantName(name: string | null | undefined): string {
    if (typeof name !== 'string') return '';
    return name.normalize('NFKC').toLowerCase().replace(/\s+/g, ' ').trim();
}

/** The placeholder a notice names the deployment's retention with (lma_consent.retention). */
export const RETENTION_PLACEHOLDER = '{retention}';

/**
 * Same rule as lma_consent.render_notice: the five placeholders, anything else
 * as written. `retention` is the meeting consent API's RetentionText; with none,
 * {retention} is removed with the space before it.
 */
export function renderNotice(
    template: string,
    values: { lmaUser?: string; meeting?: string; consentPhrase?: string; objectionPhrase?: string; retention?: string },
): string {
    const replacements: Record<string, string> = {
        '{LMA_USER}': values.lmaUser || 'The meeting organizer',
        '{meeting}': values.meeting || 'this meeting',
        '{consent_phrase}': values.consentPhrase || '',
        '{objection_phrase}': values.objectionPhrase || '',
        '{retention}': values.retention || '',
    };
    // Removed first when empty, so a name holding the placeholder's text is kept as written.
    const text = values.retention ? template || '' : (template || '').replace(/ ?\{retention\}/g, '');
    return text
        .replace(/\{LMA_USER\}|\{meeting\}|\{consent_phrase\}|\{objection_phrase\}|\{retention\}/g, (key) => replacements[key])
        .slice(0, 2000);
}

/** Longest chat message posted in one piece. Under every platform's limit. */
export const MAX_CHAT_MESSAGE_LENGTH = 900;

/**
 * The notice as chat messages: one line each, because Chime and Webex post by
 * typing into the composer, where a newline is an Enter key (see chat-help.ts),
 * and split at sentence ends into messages of at most MAX_CHAT_MESSAGE_LENGTH.
 */
export function noticeChatMessages(notice: string, limit: number = MAX_CHAT_MESSAGE_LENGTH): string[] {
    const oneLine = (notice || '').replace(/\s*[\r\n]+\s*/g, ' ').replace(/\s+/g, ' ').trim();
    if (!oneLine) return [];
    if (oneLine.length <= limit) return [oneLine];
    const sentences = oneLine.match(/[^.!?]+[.!?]+["')\]]*\s*|[^.!?]+$/g) || [oneLine];
    const messages: string[] = [];
    let current = '';
    for (const sentence of sentences) {
        const piece = sentence.trim();
        if (!piece) continue;
        if (current && current.length + 1 + piece.length > limit) {
            messages.push(current);
            current = '';
        }
        if (piece.length > limit) {
            for (let i = 0; i < piece.length; i += limit) messages.push(piece.slice(i, i + limit));
            continue;
        }
        current = current ? `${current} ${piece}` : piece;
    }
    if (current) messages.push(current);
    return messages;
}

/** How strict a mode and rule are, as lma_consent.strictness ranks them. */
export function strictness(mode: ConsentMode, rule: ConsentRule | null | undefined): [number, number] {
    const modeRank = Math.max(0, CONSENT_MODES.indexOf(mode));
    const ruleRank = mode === 'opt_in' && rule && CONSENT_RULES.includes(rule) ? CONSENT_RULES.indexOf(rule) : -1;
    return [modeRank, ruleRank];
}

/** Whether `a` is at least as strict as `b`. */
export function atLeastAsStrict(a: [number, number], b: [number, number]): boolean {
    return a[0] > b[0] || (a[0] === b[0] && a[1] >= b[1]);
}

export function isConsentMode(value: unknown): value is ConsentMode {
    return typeof value === 'string' && (CONSENT_MODES as readonly string[]).includes(value);
}

export function isConsentRule(value: unknown): value is ConsentRule {
    return typeof value === 'string' && (CONSENT_RULES as readonly string[]).includes(value);
}
