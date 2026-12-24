/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Amazon Transcribe custom vocabularies holding "LMA", which the session
 * listening for spoken consent replies uses (consent-listener.ts, scribe.ts).
 *
 * The stack's AddresseeVocabularyFunction owns them (one per language, named
 * `<stack>-addressee-<language>`): asked for a set of languages, it answers each
 * one's vocabulary and state and creates the missing ones, which are PENDING
 * for a few minutes. This module asks it, remembers the answers, and turns the
 * READY ones into the vocabulary parameters of a streaming request:
 *
 * - A fixed language: `VocabularyName`, when that language's vocabulary is READY.
 * - Language identification: `VocabularyNames`, one per language option, only
 *   when every option has a READY vocabulary. Amazon Transcribe fails a stream
 *   whose identified language has no vocabulary among those named, so a partial
 *   list is never sent.
 *
 * Only the consent listening session uses them: they bias recognition towards
 * "LMA", which a reply always starts with, and write it "L.M.A.", which the
 * consent flow reads as LMA. The meeting's transcription keeps the customer's
 * own vocabulary setting, untouched. On the listening session the LMA
 * vocabulary takes the place of a configured custom vocabulary, because Amazon
 * Transcribe streaming takes one vocabulary per language and the listening
 * session's text is read only for a reply.
 *
 * Everything here fails open: no function, an error or a vocabulary that is not
 * READY means the session listens with the configured custom vocabulary, if
 * any, as it did before.
 */
import { InvokeCommand, LambdaClient } from '@aws-sdk/client-lambda';
import { createLogger } from './logger.js';

const log = createLogger('addressee-vocabulary');

export interface VocabularyState {
    readonly name: string;
    /** Amazon Transcribe's state (READY, PENDING, FAILED), or UNSUPPORTED. */
    readonly state: string;
}

/** Asks the function for the vocabularies of `languages`; null when it could not be asked. */
export type VocabularyLookup = (languages: string[]) => Promise<Record<string, VocabularyState> | null>;

/** How long a PENDING answer is trusted before the function is asked again. */
export const PENDING_RECHECK_MS = 30_000;

const IDENTIFY_MODES = new Set(['identify-language', 'identify-multiple-languages']);
const LANGUAGE_CODE = /^[a-z]{2,3}-[A-Z]{2}$/;

/** The languages a stream with these settings is transcribed in: the code, or the options. */
export function streamLanguages(langCode: string, langOptions: string): string[] {
    const codes = IDENTIFY_MODES.has(langCode) ? langOptions.split(',') : [langCode];
    return [...new Set(codes.map((code) => code.trim()).filter((code) => LANGUAGE_CODE.test(code)))];
}

/**
 * The vocabulary parameters of a listening request with these settings, from
 * the READY vocabularies by language; empty when there is nothing safe to send.
 */
export function addresseeVocabularyParams(
    langCode: string,
    langOptions: string,
    ready: Readonly<Record<string, string>>,
): { VocabularyName?: string; VocabularyNames?: string } {
    const languages = streamLanguages(langCode, langOptions);
    if (languages.length === 0 || languages.some((language) => !ready[language])) {
        return {};
    }
    if (IDENTIFY_MODES.has(langCode)) {
        return { VocabularyNames: languages.map((language) => ready[language]).join(',') };
    }
    return { VocabularyName: ready[languages[0]] };
}

interface Remembered extends VocabularyState {
    readonly checkedAt: number;
}

/** The function's answers, remembered: a final state for good, PENDING for PENDING_RECHECK_MS. */
export class AddresseeVocabularies {
    private readonly known = new Map<string, Remembered>();

    private warned = false;

    constructor(
        private readonly lookup: VocabularyLookup,
        private readonly clock: () => number = Date.now,
    ) {}

    /**
     * The READY vocabulary of each of `languages` that has one, and whether any
     * of them is still being created (so asking again later may give more).
     */
    async resolve(languages: string[]): Promise<{ ready: Record<string, string>; pending: boolean }> {
        const now = this.clock();
        const stale = languages.filter((language) => {
            const known = this.known.get(language);
            return !known || (known.state === 'PENDING' && now - known.checkedAt >= PENDING_RECHECK_MS);
        });
        if (stale.length > 0) {
            let answer: Record<string, VocabularyState> | null = null;
            try {
                answer = await this.lookup(stale);
            } catch (error) {
                answer = null;
                if (!this.warned) log.warn(`[consent] could not look up the LMA custom vocabularies: ${String(error)}`);
                this.warned = true;
            }
            for (const language of stale) {
                const state = answer?.[language];
                if (state && typeof state.name === 'string' && typeof state.state === 'string') {
                    this.known.set(language, { name: state.name, state: state.state, checkedAt: now });
                } else {
                    // Not answered (the lookup failed, or the language could not be
                    // checked): asked again after the same wait as a PENDING one.
                    this.known.set(language, { name: '', state: 'PENDING', checkedAt: now });
                }
            }
        }
        const ready: Record<string, string> = {};
        let pending = false;
        for (const language of languages) {
            const known = this.known.get(language);
            if (known?.state === 'READY') ready[language] = known.name;
            else if (!known || known.state === 'PENDING') pending = true;
        }
        return { ready, pending };
    }
}

/** A lookup that invokes the stack's AddresseeVocabularyFunction; null without one. */
export function functionLookup(functionArn: string, region: string): VocabularyLookup | null {
    if (!functionArn) return null;
    let client: LambdaClient | undefined;
    return async (languages) => {
        client ??= new LambdaClient({ region });
        const response = await client.send(
            new InvokeCommand({ FunctionName: functionArn, Payload: Buffer.from(JSON.stringify({ languages })) }),
        );
        if (response.FunctionError || !response.Payload) {
            throw new Error(`the vocabulary function failed: ${response.FunctionError ?? 'no response'}`);
        }
        const body = JSON.parse(Buffer.from(response.Payload).toString('utf8')) as {
            vocabularies?: Record<string, VocabularyState>;
        };
        return body.vocabularies ?? {};
    };
}
