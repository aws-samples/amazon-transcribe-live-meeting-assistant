/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The parts of posting a chat message that do not need a browser: splitting a
 * message that is longer than the platform allows, telling whether a compose
 * box holds the whole message, and running one post at a time.
 *
 * Used by the Google Meet handler (google-meet.ts). Dependency-free, so any
 * handler can import it.
 */

/** Whitespace collapsed and trimmed, as a compose box's text is compared. */
function collapse(text: string | null | undefined): string {
    return (text || '').replace(/\s+/g, ' ').trim();
}

/**
 * The message as one or more chat messages of at most `limit` characters.
 *
 * A message that fits is returned whole, as one message, trimmed and otherwise
 * as given (its line breaks kept). A longer one has its whitespace collapsed
 * and is split at sentence ends; a sentence that is itself too long is split
 * between words; only a single word longer than `limit` is cut inside the
 * word. A `limit` of 0 or less means no limit.
 */
export function splitChatMessage(text: string, limit: number): string[] {
    const whole = (text || '').trim();
    if (!whole) return [];
    if (!(limit > 0) || whole.length <= limit) return [whole];
    const oneLine = collapse(whole);
    if (oneLine.length <= limit) return [oneLine];
    // A sentence ends at . ! or ? (and any closing quote or bracket) followed
    // by a space, so the dot in "amazon.com" or "e.g." mid-word is not an end.
    const sentences = oneLine.split(/(?<=[.!?]["')\]]*) /);
    const out: string[] = [];
    let current = '';
    const push = (piece: string): void => {
        if (!current) current = piece;
        else if (current.length + 1 + piece.length <= limit) current = `${current} ${piece}`;
        else {
            out.push(current);
            current = piece;
        }
    };
    for (const raw of sentences) {
        const sentence = raw.trim();
        if (!sentence) continue;
        if (sentence.length <= limit) {
            push(sentence);
            continue;
        }
        // A sentence longer than a message: its words, packed the same way.
        for (const word of sentence.split(' ')) {
            if (word.length <= limit) {
                push(word);
                continue;
            }
            for (let i = 0; i < word.length; i += limit) push(word.slice(i, i + limit));
        }
    }
    if (current) out.push(current);
    return out;
}

/**
 * Whether a compose box's text is the whole message: the same text, with
 * whitespace collapsed. Not a prefix, and not the message with something
 * before or after it, which is what a box that was not empty, or keystrokes
 * still arriving, would hold.
 */
export function composerHoldsWhole(composerText: string | null | undefined, message: string): boolean {
    const want = collapse(message);
    return want.length > 0 && collapse(composerText) === want;
}

/**
 * A queue that runs one post at a time, in the order asked for. Each handler
 * posts its own messages, the meeting consent flow posts its notice, and a
 * command's reply is posted while the meeting runs; two posts at once would
 * share one compose box, so the second waits for the first. A post that fails
 * does not stop the ones after it.
 */
export function createSendQueue(): <T>(post: () => Promise<T>) => Promise<T> {
    let tail: Promise<unknown> = Promise.resolve();
    return <T>(post: () => Promise<T>): Promise<T> => {
        const run = tail.then(post, post);
        tail = run.catch(() => undefined);
        return run;
    };
}
