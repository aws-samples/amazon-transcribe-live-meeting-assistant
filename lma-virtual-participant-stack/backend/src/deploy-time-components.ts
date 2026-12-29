/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 */

/**
 * The third-party components that are fetched by each deployment from their
 * publishers, in the deploying account: the CloakBrowser Chromium build,
 * the Zoom Meeting SDK, the Azure Communication Services calling SDK and its
 * effects package, and ffmpeg with the Debian packages only it uses.
 *
 * Under the MICROVM launch type the image build (in the deploying account)
 * installs them. Under EC2 and FARGATE the published image is built without them
 * and the stack's ImageBootstrap adds them when the stack is deployed
 * (lma-virtual-participant-stack/deploy-time-components.json). Either way they end
 * up at the paths below; these checks turn a missing one into a message that says
 * what is missing and why, instead of a module-resolution error or, for the
 * browser, a download attempt at join time by the cloakbrowser wrapper.
 */

import * as fs from 'fs';
import * as path from 'path';
import { createRequire } from 'module';

const require = createRequire(import.meta.url);

/** One of the components is not in this image. */
export class ComponentMissingError extends Error {
    constructor(
        readonly component: string,
        detail: string,
    ) {
        super(
            `${component} is not installed in this image (${detail}). On the EC2 and FARGATE ` +
                'launch types the stack adds it to the image when the stack is deployed; ' +
                "check the ImageBootstrap resource's log in the Virtual Participant stack, " +
                'and update the stack to add it again.',
        );
        this.name = 'ComponentMissingError';
    }
}

/** The directory an npm package is installed in, or the error naming it. */
export function packageDirectory(name: string, resolve: (id: string) => string = require.resolve): string {
    try {
        return path.dirname(resolve(`${name}/package.json`));
    } catch {
        throw new ComponentMissingError(name, `node_modules/${name} is absent`);
    }
}

/** A file of an npm package, checked to exist. */
export function packageFile(name: string, relative: string, resolve?: (id: string) => string): string {
    const file = path.join(packageDirectory(name, resolve), relative);
    if (!fs.existsSync(file)) {
        throw new ComponentMissingError(name, `${relative} is absent from the package`);
    }
    return file;
}

/** What the cloakbrowser wrapper's binaryInfo() returns, as far as this check reads it. */
export interface BrowserInfo {
    binaryPath: string;
    installed: boolean;
    version: string;
}

/**
 * Refuse to start a meeting when the CloakBrowser Chromium build is absent. Without
 * this the wrapper would download it from CloakHQ at join time. A local binary
 * (CLOAKBROWSER_BINARY_PATH) or a licence key (which selects another build) is
 * left to the wrapper.
 */
export function assertBrowserInstalled(
    info: () => BrowserInfo,
    env: NodeJS.ProcessEnv = process.env,
    exists: (file: string) => boolean = fs.existsSync,
): void {
    if (env.CLOAKBROWSER_BINARY_PATH || env.CLOAKBROWSER_LICENSE_KEY) return;
    const found = info();
    if (!found.installed || !exists(found.binaryPath)) {
        throw new ComponentMissingError(
            `The CloakBrowser Chromium build ${found.version}`,
            `${found.binaryPath} is absent`,
        );
    }
}

/** Where ImageBootstrap unpacks ffmpeg's Debian packages (deploy-time-components.json). */
export const DEPLOY_TIME_FFMPEG = '/opt/lma-ffmpeg/usr/bin/ffmpeg';
/** Where apt installs it, in an image built with the components (MICROVM). */
export const SYSTEM_FFMPEG = '/usr/bin/ffmpeg';

/**
 * Refuse to start a meeting when ffmpeg is absent: it captures every audio stream
 * the VP sends to Amazon Transcribe and records, and without it a meeting would be
 * joined and then go silent. `ffmpeg` on the PATH is apt's under MICROVM and, under
 * EC2 and FARGATE, /usr/local/bin/ffmpeg, which runs the one added at deployment.
 */
export function assertFfmpegInstalled(exists: (file: string) => boolean = fs.existsSync): void {
    if (exists(DEPLOY_TIME_FFMPEG) || exists(SYSTEM_FFMPEG)) return;
    throw new ComponentMissingError('ffmpeg', `${DEPLOY_TIME_FFMPEG} is absent`);
}
