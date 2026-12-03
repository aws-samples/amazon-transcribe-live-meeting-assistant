/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Which introduction message a Virtual Participant posts: Virtual Participant ›
 * Introduction message when it holds text, else the `IntroMessage` stack
 * parameter (the task's INTRO_MESSAGE), else DEFAULT_INTRO_MESSAGE, with
 * {LMA_USER} and {LMA_HANDLE} filled in whichever it is.
 *
 * The configuration is applied by `applySections` (stack-settings.ts) to an
 * environment, and that environment is the one `details` is built from in a
 * child process of its own, since `details` reads it once, at import. With no
 * CONFIGURATION_TABLE_NAME the child reads no table, so what it posts follows
 * from the environment it was given alone.
 */
import assert from 'node:assert/strict';
import { execFileSync } from 'node:child_process';
import { fileURLToPath } from 'node:url';
import test from 'node:test';

import { DEFAULT_INTRO_MESSAGE } from './details.js';
import { applySections } from './stack-settings.js';
import { addressingVpHandle } from './vp-handle.js';

const OWNER = 'jane.doe@example.com';
/** What {LMA_HANDLE} becomes for this owner under the default display name, with no other VP known. */
const HANDLE = addressingVpHandle(`LMA - ${OWNER}`);
const PARAMETER = 'Hi, I am the note taker {LMA_USER} invited. Type "LMA {LMA_HANDLE} leave" to remove me.';

/** The introduction `details` posts when started with this environment. */
function introFor(env: Record<string, string | undefined>): string {
    const script = `
        const { details } = await import('./details.js');
        process.stdout.write('@@' + JSON.stringify(details.introMessages));
    `;
    const given: Record<string, string> = { PATH: process.env.PATH ?? '', LOG_LEVEL: 'error' };
    for (const [name, value] of Object.entries(env)) {
        if (value !== undefined) given[name] = value;
    }
    const out = execFileSync(process.execPath, ['--input-type=module', '-e', script], {
        cwd: fileURLToPath(new URL('.', import.meta.url)),
        env: given,
        encoding: 'utf8',
    });
    // Lines the modules write at import come first.
    const messages = JSON.parse(out.slice(out.lastIndexOf('@@') + 2)) as string[];
    assert.equal(messages.length, 1);
    return messages[0];
}

/** The task's environment after the configuration's sections are applied to it. */
function started(introMessage: unknown, parameter: string | undefined): Record<string, string | undefined> {
    const env: Record<string, string | undefined> = { LMA_USER: OWNER, MEETING_PLATFORM: 'ZOOM' };
    if (parameter !== undefined) env['INTRO_MESSAGE'] = parameter;
    const section = introMessage === undefined ? {} : { introMessage };
    applySections({ virtual_participant: section }, env);
    return env;
}

test('a saved introduction message is posted, with its placeholders filled', () => {
    const posted = introFor(started('LMA is taking notes for {LMA_USER}. "LMA {LMA_HANDLE} leave" removes me.', PARAMETER));
    assert.equal(posted, `LMA is taking notes for ${OWNER}. "LMA ${HANDLE} leave" removes me.`);
});

test('with the setting empty, blank or absent, a customised IntroMessage parameter is posted', () => {
    const expected = `Hi, I am the note taker ${OWNER} invited. Type "LMA ${HANDLE} leave" to remove me.`;
    for (const setting of ['', '  ', undefined]) {
        assert.equal(introFor(started(setting, PARAMETER)), expected, JSON.stringify(setting));
    }
});

test('with neither the setting nor the parameter, the built-in default is posted', () => {
    const posted = introFor(started('', undefined));
    const expected = DEFAULT_INTRO_MESSAGE.replace(/{LMA_USER}/g, OWNER).replace(/{LMA_HANDLE}/g, HANDLE);
    assert.equal(posted, expected);
    assert.equal(introFor(started(undefined, '')), expected, 'an empty parameter is no parameter');
});

test('a placeholder that is neither {LMA_USER} nor {LMA_HANDLE} is posted as written', () => {
    assert.equal(introFor(started('LMA for {OWNER} and {LMA_USER}', PARAMETER)), `LMA for {OWNER} and ${OWNER}`);
});
