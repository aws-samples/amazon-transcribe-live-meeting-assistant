/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Spoken consent replies read from the meeting's live captions
 * (docs/meeting-consent.md, "Replies read from the meeting's captions").
 *
 * A consumer of the caption reader (caption-reader.ts) that hands the meeting
 * consent flow (meeting-consent.ts `handleCaptionReply`) each caption line that
 * holds a consent or objection reply, with the name the captions show for its
 * speaker. The flow treats it as a second signal beside its own listening: it
 * acts on whichever hears a reply first and records which signals heard it.
 *
 * Before consent, other speakers' caption text reaches this module only to be
 * matched against the reply phrases, by the same rules as the listening
 * session's (classifySpokenReply), and is then dropped: nothing here stores,
 * keeps or logs it. What is kept from a line that holds a reply is the part
 * that matched (a sentence or two, as the reply's words on its event) and a
 * picture of just those words and the speaker's name, taken while the line is
 * still on screen, as the reply's evidence. Per line, only how many replies it
 * has held and the last one's decision are remembered, so a line that keeps
 * growing is not read as a second reply.
 */
import type { CaptionLine, CaptionListener } from './caption-reader.js';
import { ConsentDecision, MAX_CONTAINED_REPLY_LENGTH, classifySpokenReply } from './consent-matcher.js';
import type { CaptionShot } from './meeting-consent.js';

/** What this module needs of the consent flow. */
export interface CaptionReplyFlow {
    readonly wantsCaptionReplies: boolean;
    readonly settings: { consentPhrases: string[]; objectionPhrases: string[] };
    handleCaptionReply(speaker: string, text: string, captureShot?: () => Promise<CaptionShot | null>): ConsentDecision | null;
    /** Tells the flow how to know whether the captions are on now. */
    setCaptionsOn?(on: () => boolean): void;
}

/** A reply found in a caption line: its decision and the words it was read from. */
export interface CaptionReplyMatch {
    decision: ConsentDecision;
    words: string;
    /**
     * Whether the reply's sentence is over: it ends in . ! or ?, or the line
     * goes on after it. Captions show words as they are said, so an open
     * sentence that reads as consent now ("LMA, I consent") may still become
     * something else ("... only to the transcript").
     */
    closed: boolean;
}

/** Sentences of a caption line: each run ending in . ! or ?, and what is left after the last. */
const SENTENCE = /[^.!?]+[.!?]*/g;

/**
 * Every reply in a caption line, in the order it was said, read by the rules
 * of a spoken reply (classifySpokenReply). A platform such as Google Meet
 * shows a speaker's whole turn as one growing line, often longer than a reply
 * may be, so the line is read sentence by sentence: a sentence is a reply when
 * it is one on its own, or else when it is one together with the sentence
 * before it (captions can write "LMA. I consent."), and the words kept are the
 * sentence, or the two. A line with no reply in any sentence is read whole
 * when it is no longer than a contained reply may be.
 */
export function matchCaptionReplies(
    text: string,
    consentPhrases: readonly string[],
    objectionPhrases: readonly string[],
): CaptionReplyMatch[] {
    const tidy = text.replace(/\s+/g, ' ').trim();
    if (!tidy) return [];
    const sentences = (tidy.match(SENTENCE) ?? []).map((part) => part.trim()).filter(Boolean);
    const matches: CaptionReplyMatch[] = [];
    for (let i = 0; i < sentences.length; i += 1) {
        const windows = i > 0 ? [sentences[i], `${sentences[i - 1]} ${sentences[i]}`] : [sentences[i]];
        const read = windows.map((words) => ({ words, decision: classifySpokenReply(words, consentPhrases, objectionPhrases) }));
        // The sentence on its own first: the pair is only for a reply split
        // over two sentences, and must not let the sentence before it decide
        // ("LMA, I object. LMA, I agree." is an objection, then a consent).
        const found = read[0].decision ? read[0] : read[1];
        if (!found || !found.decision) continue;
        // The reply of the sentence before, read again in this pair, is the same reply.
        const previous = matches[matches.length - 1];
        if (previous && found.words !== sentences[i] && previous.words === sentences[i - 1] && previous.decision === found.decision) {
            continue;
        }
        const closed = i < sentences.length - 1 || /[.!?]$/.test(sentences[i]);
        matches.push({ decision: found.decision, words: found.words, closed });
    }
    if (matches.length === 0 && tidy.length <= MAX_CONTAINED_REPLY_LENGTH) {
        const decision = classifySpokenReply(tidy, consentPhrases, objectionPhrases);
        if (decision) matches.push({ decision, words: tidy, closed: /[.!?]$/.test(tidy) });
    }
    return matches;
}

/** How long a line's progress is remembered after it was first read. */
const LINE_MEMORY_MS = 10 * 60_000;

/** How long a consent in an open sentence must stay as it is before it counts. */
export const OPEN_CONSENT_SETTLE_MS = 1500;

export interface CaptionReplyListenerOptions {
    /** Gives a caption speaker's name the spelling the rest of the VP uses for them, where one is known. */
    alignName?: (name: string) => string;
    clock?: () => number;
    /** Runs `fn` after `ms`; answers a function that cancels it. */
    after?: (fn: () => void, ms: number) => () => void;
}

/**
 * The consent flow's caption consumer. `shoot` takes the picture of a line's
 * reply (CaptionReader.shootLine).
 *
 * A line is handed on each time a reply in it changes what it says: its first
 * reply, then each later one that decides otherwise ("LMA, I object" and then,
 * in the same growing line, "LMA, I consent"). The same reply read again as the
 * line grows is not handed on again. An objection is handed on as soon as it
 * is read; a consent once its sentence is over (CaptionReplyMatch.closed), or
 * once the line has shown it unchanged for OPEN_CONSENT_SETTLE_MS.
 */
export function captionReplyListener(
    flow: CaptionReplyFlow,
    shoot: (key: string, words: string, speaker: string) => Promise<CaptionShot | null>,
    options: CaptionReplyListenerOptions = {},
): CaptionListener {
    const alignName = options.alignName ?? ((name: string) => name);
    const clock = options.clock ?? Date.now;
    const after =
        options.after ??
        ((fn: () => void, ms: number) => {
            const timer = setTimeout(fn, ms);
            timer.unref?.();
            return () => clearTimeout(timer);
        });
    const progress = new Map<string, { read: number; last: ConsentDecision | null; at: number; cancel?: () => void }>();
    const forget = (): void => {
        for (const seen of progress.values()) seen.cancel?.();
        progress.clear();
    };
    return {
        accepting: () => {
            const wanted = flow.wantsCaptionReplies;
            if (!wanted) forget();
            return wanted;
        },
        onLine: (line: CaptionLine) => {
            const now = clock();
            for (const [key, seen] of progress) {
                if (now - seen.at > LINE_MEMORY_MS) {
                    seen.cancel?.();
                    progress.delete(key);
                }
            }
            const matches = matchCaptionReplies(line.text, flow.settings.consentPhrases, flow.settings.objectionPhrases);
            const seen = progress.get(line.key);
            // The line changed, so a consent waiting for it to settle is read again.
            seen?.cancel?.();
            if (seen) seen.cancel = undefined;
            // Anything else in the line goes no further than this.
            if (matches.length === 0) return;
            const state = seen ?? { read: 0, last: null, at: now };
            progress.set(line.key, state);
            // Only the key and the name are kept past this call, never the line's text.
            const { key, speakerName } = line;
            const speaker = alignName(speakerName);
            const give = (match: CaptionReplyMatch): void => {
                state.last = match.decision;
                flow.handleCaptionReply(speaker, match.words, () => shoot(key, match.words, speakerName));
            };
            // A platform can rewrite a line's earlier words; never read past its end.
            for (let i = Math.min(state.read, matches.length); i < matches.length; i += 1) {
                const match = matches[i];
                if (match.decision !== state.last) {
                    if (match.decision === 'consent' && !match.closed) {
                        state.cancel = after(() => {
                            state.cancel = undefined;
                            if (!flow.wantsCaptionReplies || progress.get(key) !== state) return;
                            give(match);
                            state.read = i + 1;
                        }, OPEN_CONSENT_SETTLE_MS);
                        return;
                    }
                    give(match);
                }
                state.read = i + 1;
            }
        },
    };
}
