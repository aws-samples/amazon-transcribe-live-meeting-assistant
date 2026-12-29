// Copyright (c) 2025 Amazon.com
// This file is licensed under the MIT-0 License.
// See the LICENSE file in the project root for full license information.
// Bundle the Teams embed page (src/teams-sdk-entry.ts, which loads
// src/teams-sdk-page.ts) for the browser, leaving out the Azure Communication
// Services calling SDK and its effects package. Every import of either resolves to
// the global its UMD build defines when the page loads it from node_modules (see
// teams-sdk-entry.ts), so dist/teams-sdk-page.bundle.js holds none of their code.
import { build } from 'esbuild';

/** Package -> the global its UMD build defines. */
export const ACS_GLOBALS = {
    '@azure/communication-calling': 'azure-communication-calling',
    '@azure/communication-calling-effects': 'azure-communication-calling-effects',
};

const acsGlobals = {
    name: 'lma-acs-globals',
    setup(context) {
        context.onResolve({ filter: /^@azure\/communication-calling(-effects)?$/ }, (args) => ({
            path: args.path,
            namespace: 'lma-acs-global',
        }));
        context.onLoad({ filter: /.*/, namespace: 'lma-acs-global' }, (args) => {
            const name = JSON.stringify(ACS_GLOBALS[args.path]);
            const what = JSON.stringify(args.path);
            return {
                loader: 'js',
                contents:
                    `var m = globalThis[${name}];\n` +
                    `if (!m) throw new Error(${what} + " is not loaded; teams-sdk-entry.ts loads it first");\n` +
                    'module.exports = m;\n',
            };
        });
    },
};

const outfile = process.argv[2] || 'dist/teams-sdk-page.bundle.js';
await build({
    entryPoints: ['src/teams-sdk-entry.ts'],
    bundle: true,
    format: 'iife',
    platform: 'browser',
    minify: true,
    outfile,
    plugins: [acsGlobals],
    logLevel: 'warning',
});
