/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { test } from 'node:test';
import assert from 'node:assert/strict';
import { readFileSync } from 'node:fs';
import { fileURLToPath } from 'node:url';
import path from 'node:path';
import {
    AddresseeVocabularies,
    PENDING_RECHECK_MS,
    addresseeVocabularyParams,
    streamLanguages,
    type VocabularyState,
} from './addressee-vocabulary.js';

const here = path.dirname(fileURLToPath(import.meta.url));
const source = (name: string): string => readFileSync(path.join(here, '..', 'src', name), 'utf8');

const EN = 'LMA-Dev-addressee-en-US';
const ES = 'LMA-Dev-addressee-es-US';

test('a fixed language uses its own vocabulary, by VocabularyName', () => {
    assert.deepEqual(addresseeVocabularyParams('en-US', '', { 'en-US': EN }), { VocabularyName: EN });
    assert.deepEqual(addresseeVocabularyParams('en-US', '', {}), {});
});

test('language identification names one vocabulary per language option, only when every option has one', () => {
    assert.deepEqual(addresseeVocabularyParams('identify-language', 'en-US, es-US', { 'en-US': EN, 'es-US': ES }), {
        VocabularyNames: `${EN},${ES}`,
    });
    assert.deepEqual(
        addresseeVocabularyParams('identify-multiple-languages', 'en-US,es-US', { 'en-US': EN, 'es-US': ES }),
        { VocabularyNames: `${EN},${ES}` },
    );
    // A stream whose identified language had no vocabulary among those named would fail.
    assert.deepEqual(addresseeVocabularyParams('identify-language', 'en-US,es-US', { 'en-US': EN }), {});
});

test('the stream languages are the code, or the valid language options', () => {
    assert.deepEqual(streamLanguages('en-GB', 'fr-FR'), ['en-GB']);
    assert.deepEqual(streamLanguages('identify-language', ' en-US, es-US,,en-US, bogus'), ['en-US', 'es-US']);
    assert.deepEqual(streamLanguages('', ''), []);
});

test('answers are remembered: a final state for good, a pending one for the recheck interval', async () => {
    let now = 0;
    const asked: string[][] = [];
    const answers: Record<string, VocabularyState>[] = [
        { 'en-US': { name: EN, state: 'READY' }, 'es-US': { name: ES, state: 'PENDING' } },
        { 'es-US': { name: ES, state: 'READY' } },
    ];
    const vocabularies = new AddresseeVocabularies(
        async (languages) => {
            asked.push(languages);
            return answers.shift() ?? {};
        },
        () => now,
    );
    assert.deepEqual(await vocabularies.resolve(['en-US', 'es-US']), { ready: { 'en-US': EN }, pending: true });
    now += PENDING_RECHECK_MS - 1;
    assert.deepEqual(await vocabularies.resolve(['en-US', 'es-US']), { ready: { 'en-US': EN }, pending: true });
    now += 1;
    assert.deepEqual(await vocabularies.resolve(['en-US', 'es-US']), {
        ready: { 'en-US': EN, 'es-US': ES },
        pending: false,
    });
    assert.deepEqual(asked, [['en-US', 'es-US'], ['es-US']]);
});

test('a language whose vocabulary cannot be made is not waited for, and a failed lookup is retried later', async () => {
    let now = 0;
    let calls = 0;
    const vocabularies = new AddresseeVocabularies(async () => {
        calls += 1;
        if (calls === 1) throw new Error('throttled');
        return { 'ja-JP': { name: 'x', state: 'UNSUPPORTED' } };
    }, () => now);
    assert.deepEqual(await vocabularies.resolve(['ja-JP']), { ready: {}, pending: true });
    assert.deepEqual(await vocabularies.resolve(['ja-JP']), { ready: {}, pending: true });
    assert.equal(calls, 1, 'not asked again before the recheck interval');
    now += PENDING_RECHECK_MS;
    assert.deepEqual(await vocabularies.resolve(['ja-JP']), { ready: {}, pending: false });
});

test('only the Amazon Transcribe session listening for spoken replies uses the LMA vocabulary', () => {
    const scribe = source('scribe.ts');
    const listener = scribe.slice(
        scribe.indexOf('private openListenerTranscribe('),
        scribe.indexOf('private async finishListenerSession('),
    );
    assert.match(listener, /addresseeVocabularyParams\(langCode, langOptions, ready\)/);
    assert.match(listener, /delete params\.VocabularyName;/);
    // Nowhere else: the meeting's transcription keeps its own vocabulary setting.
    assert.equal(scribe.split('addresseeVocabularyParams(').length - 1, 2);
    assert.equal(scribe.split('delete params.VocabularyName').length - 1, 1);
});
