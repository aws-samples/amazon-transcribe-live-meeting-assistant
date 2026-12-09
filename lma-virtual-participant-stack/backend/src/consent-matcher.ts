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
 * transcripts only, and note where each one was seen. An entry counts for
 * consent as well as objections, so weigh how often it is said in meetings:
 * "ema" is also an acronym and a given name, and is kept because it was seen
 * for "LMA": read as "LMA", it makes "Ema, I agree." and "I agree, Ema."
 * consent as "LMA, I agree." and "I agree, LMA" are.
 *
 * - "alame": the ASR MicroVM engine's parakeet-tdt-0.6b-v3 bundle, English, a
 *   Zoom browser join, for "LMA, please stop recording now" (issue #1096).
 * - "ema": Amazon Transcribe, en-US, a Zoom browser join, for "LMA, I object",
 *   2026-12-09.
 * - "lme": Amazon Transcribe, en-US, a Zoom browser join, for "LMA, I object",
 *   2026-12-09.
 */
export const SPOKEN_LMA_MISHEARINGS: readonly string[] = ['alame', 'ema', 'lme'];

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
 * Words within one edit of "lma" that are never read as a near miss of it
 * (isNearMissOfLma): English words, common given names, and acronyms that are
 * themselves said in meetings, any of which can come just before or after "I
 * don't agree" in conversation ("I asked Uma. I don't agree.", "the LMS, I
 * don't agree"). "lmao" is here too: it is an expression of its own, not the
 * letters L, M, A mis-heard. What is left are strings a speech engine writes
 * when it hears spelled letters, since for ordinary speech it writes words.
 * "mma" is left in on purpose: Amazon Transcribe wrote it for a synthesized
 * "LMA, I object" (Amazon Polly, en-GB, 2026-12-09), and it is rarely said in
 * a meeting just before or after an objection phrase.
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

/**
 * Whether an utterance is an objection addressed to a near miss of "LMA": a
 * word for which isNearMissOfLma holds directly before or directly after one
 * of the objection phrases, or with only "please" between them, outside
 * quotation marks, in an utterance of up to
 * MAX_CONTAINED_REPLY_LENGTH characters ("EMA, I object.", "LNA please stop
 * recording now", "I object, LME"); or such a word and a built-in objection
 * and nothing else ("EMA object"), as for "LMA" itself.
 */
function isNearMissObjection(utterance: string, objectionPhrases: readonly string[]): boolean {
    if (utterance.trim().length > MAX_CONTAINED_REPLY_LENGTH) return false;
    const words = normalizeReplyText(utterance.replace(QUOTED, ' ')).split(' ').filter(Boolean);
    if (containsPhrase(words.join(' '), 'lma ask')) return false;
    if (words.length >= 2 && isNearMissOfLma(words[0]) && BUILT_IN_OBJECTION_PHRASES.includes(words.slice(1).join(' '))) {
        return true;
    }
    for (const phrase of objectionPhrases.map(normalizeReplyText).filter(Boolean)) {
        const length = phrase.split(' ').length;
        for (let i = 0; i + length <= words.length; i += 1) {
            if (words.slice(i, i + length).join(' ') !== phrase) continue;
            const before = words[i - 1] === 'please' ? i - 2 : i - 1;
            const after = words[i + length] === 'please' ? i + length + 1 : i + length;
            if ((before >= 0 && isNearMissOfLma(words[before])) || (after < words.length && isNearMissOfLma(words[after]))) {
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
 * An objection is also read when it is addressed to a near miss of "LMA"
 * (isNearMissObjection): a three- or four-letter word one edit from "lma",
 * directly before or after an objection phrase ("EMA, I object.", "LNA,
 * please stop recording now"). Consent is not: it keeps the exact addressee.
 * The two directions differ on purpose. A near miss read as an objection
 * stops capture, which a participant can undo by consenting; a near miss read
 * as consent would start recording somebody who never agreed to it.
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
    if (!normalizeReplyText(heard).split(' ').includes('lma')) return null;
    return classifyChatReply(heard, consentPhrases, objectionPhrases);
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
