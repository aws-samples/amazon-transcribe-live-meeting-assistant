/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { strict as assert } from 'node:assert';
import { test } from 'node:test';
import * as fs from 'fs';
import * as path from 'path';
import { fileURLToPath } from 'url';
import {
    ComponentMissingError,
    DEPLOY_TIME_FFMPEG,
    SYSTEM_FFMPEG,
    assertBrowserInstalled,
    assertFfmpegInstalled,
    packageDirectory,
    packageFile,
} from './deploy-time-components.js';
import { ACS_SCRIPTS, resolveAcsScripts } from './teams-sdk-server.js';

const here = path.dirname(fileURLToPath(import.meta.url));
const missing = (id: string): string => {
    throw Object.assign(new Error(`Cannot find module '${id}'`), { code: 'MODULE_NOT_FOUND' });
};

test('a missing package is named, with where it comes from', () => {
    assert.throws(
        () => packageDirectory('@zoom/meetingsdk', missing),
        (err: unknown) =>
            err instanceof ComponentMissingError &&
            err.component === '@zoom/meetingsdk' &&
            /not installed in this image/.test(err.message) &&
            /adds it to the image when the stack is deployed/.test(err.message),
    );
});

test('a package without the file the page loads is refused', () => {
    const resolve = (id: string): string => path.join(here, 'no-such-package', id.split('/').pop() as string);
    assert.throws(() => packageFile('@azure/communication-calling', 'dist/sdk.bundle.js', resolve), ComponentMissingError);
});

test('the Teams page server refuses to start without the calling SDK', () => {
    assert.throws(() => resolveAcsScripts(missing), (err: unknown) => err instanceof ComponentMissingError);
    assert.deepEqual(Object.keys(ACS_SCRIPTS), ['/acs/communication-calling.js']);
});

test('the browser check refuses an absent build and leaves overrides to the wrapper', () => {
    const absent = () => ({ binaryPath: '/opt/cloakbrowser/chromium-1/chrome', installed: false, version: '1' });
    assert.throws(() => assertBrowserInstalled(absent, {}), /CloakBrowser Chromium build 1 is not installed/);
    assert.doesNotThrow(() => assertBrowserInstalled(absent, { CLOAKBROWSER_BINARY_PATH: '/x' }));
    assert.doesNotThrow(() => assertBrowserInstalled(absent, { CLOAKBROWSER_LICENSE_KEY: 'k' }));
    const present = () => ({ binaryPath: '/bin/sh', installed: true, version: '1' });
    assert.doesNotThrow(() => assertBrowserInstalled(present, {}, () => true));
    assert.throws(() => assertBrowserInstalled(present, {}, () => false), ComponentMissingError);
});

const backend = path.resolve(here, '..');

test('the browser build pinned for deployment is the one the installed wrapper launches', () => {
    const spec = JSON.parse(fs.readFileSync(path.join(backend, '..', 'deploy-time-components.json'), 'utf-8'));
    const config = fs.readFileSync(path.join(backend, 'node_modules', 'cloakbrowser', 'dist', 'config.js'), 'utf-8');
    const browser = spec.components.find((c: { name: string }) => c.name === 'CloakBrowser Chromium');
    for (const [arch, tag] of [['amd64', 'linux-x64'], ['arm64', 'linux-arm64']]) {
        const version = new RegExp(`"${tag}": "([0-9.]+)"`).exec(config)?.[1];
        assert.ok(version, `the wrapper names no ${tag} build`);
        assert.equal(browser.architectures[arch].path, `opt/cloakbrowser/chromium-${version}`);
        assert.equal(
            browser.architectures[arch].url,
            `https://github.com/CloakHQ/cloakbrowser/releases/download/chromium-v${version}/cloakbrowser-${tag}.tar.gz`,
        );
    }
});

test('the calling SDK build reads the globals the Teams entry sets', () => {
    const bundle = fs.readFileSync(
        path.join(backend, 'node_modules', '@azure', 'communication-calling', 'dist', 'sdk.bundle.js'),
        'utf-8',
    );
    const branch = /\["azure-communication-calling"\]=\{\},(\w+)\.([\w$]+),\1\.([\w$]+)\)/.exec(bundle);
    assert.ok(branch, "the calling SDK's UMD build has no global branch of the expected form");
    assert.deepEqual([branch[2], branch[3]], ['logger$1', 'communicationCommon']);
    const entry = fs.readFileSync(path.join(backend, 'src', 'teams-sdk-entry.ts'), 'utf-8');
    assert.ok(entry.includes("w['logger$1'] = azureLogger;") && entry.includes('w.communicationCommon = communicationCommon;'));
});

test('the Teams page bundle holds none of the calling SDK and reads it from its global', () => {
    const bundle = fs.readFileSync(path.join(here, 'teams-sdk-page.bundle.js'), 'utf-8');
    // A string literal of the SDK's own code (minifying drops its licence header);
    // the bundle that held the SDK was 9.1 MB, the one without it 2.3 MB.
    assert.ok(!bundle.includes('teams.microsoft.com/api'));
    assert.ok(bundle.length < 4_000_000, `the bundle is ${bundle.length} bytes`);
    assert.ok(bundle.includes('globalThis["azure-communication-calling"]'));
    assert.ok(bundle.includes('/acs/communication-calling.js'));
});

test('the ffmpeg check accepts the deploy-time tree or apt\'s, and names a missing one', () => {
    assert.doesNotThrow(() => assertFfmpegInstalled((file) => file === DEPLOY_TIME_FFMPEG));
    assert.doesNotThrow(() => assertFfmpegInstalled((file) => file === SYSTEM_FFMPEG));
    assert.throws(
        () => assertFfmpegInstalled(() => false),
        (err: unknown) =>
            err instanceof ComponentMissingError &&
            err.component === 'ffmpeg' &&
            err.message.includes(DEPLOY_TIME_FFMPEG),
    );
});
