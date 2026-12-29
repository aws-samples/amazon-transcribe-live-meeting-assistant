/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable @typescript-eslint/no-explicit-any */
/*
 * The Teams embed page's entry: load the Azure Communication Services calling SDK,
 * then the page (teams-sdk-page.ts).
 *
 * The SDK is not part of dist/teams-sdk-page.bundle.js
 * (scripts/build-teams-page.mjs leaves it, and the effects package, out); the page
 * server serves the package's own UMD build from node_modules
 * (teams-sdk-server.ts). Loaded as a plain script, that build reads its
 * dependencies from globals and puts its exports on
 * globalThis['azure-communication-calling'], which is where the bundle looks for
 * them. The globals it reads are set here from the bundle's own copies, so the SDK
 * and the page share one instance of each. The page uses nothing of the effects
 * package (the bundle built before held none of its code either), so it is not
 * loaded.
 */
import * as azureLogger from '@azure/logger';
import * as communicationCommon from '@azure/communication-common';

/** The URLs teams-sdk-server.ts serves the SDK builds on, in load order. */
export const ACS_SCRIPT_PATHS = ['/acs/communication-calling.js'];

const w = window as any;
w.__lmaSdkReady = false;
w.__lmaJoinError = null;
// What the calling SDK's UMD build reads in its global branch (the effects
// package's would read logger and events).
w['logger$1'] = azureLogger;
w.communicationCommon = communicationCommon;

function loadScript(src: string): Promise<void> {
    return new Promise((resolve, reject) => {
        const script = document.createElement('script');
        script.src = src;
        script.onload = () => resolve();
        script.onerror = () => reject(new Error(`${src} could not be loaded`));
        document.head.appendChild(script);
    });
}

ACS_SCRIPT_PATHS.reduce((chain, src) => chain.then(() => loadScript(src)), Promise.resolve())
    .then(() => import('./teams-sdk-page.js'))
    .catch((e: any) => {
        const reason = `Azure Communication Services calling SDK did not load: ${(e && e.message) || e}`;
        w.__lmaJoinError = { reason, step: 'sdk' };
        try {
            console.log(`[LMA-TeamsSDK] ${reason}`);
        } catch {
            /* noop */
        }
    });
