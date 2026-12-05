/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The VP's live view (the VNC server entrypoint.sh starts on the meeting's
 * display) follows the meeting's consent, as recording does.
 *
 * While the consent flow withholds capture, `hold` makes the VNC server refuse
 * new viewers and disconnects every connected one; `allow` lets viewers in
 * again. Both use x11vnc's own remote control on the X display, so they act on
 * the running server without restarting it, and a viewer holding a token it
 * was given earlier cannot connect while the view is held. The token resolvers
 * apply the same rule when a token is asked for (vp_access.py).
 */
import { execFile } from 'node:child_process';
import { createLogger } from './logger.js';

const log = createLogger('live-view');

/** What the consent flow asks of the live view. */
export interface LiveViewControl {
    /** Refuses new viewers and disconnects the connected ones. */
    hold(): Promise<void>;
    /** Lets viewers connect again. */
    allow(): Promise<void>;
}

/** Runs one program with arguments; rejects when it fails. */
export type Runner = (file: string, args: string[]) => Promise<void>;

const runFile: Runner = (file, args) =>
    new Promise((resolve, reject) => {
        execFile(file, args, { timeout: 10_000 }, (error) => (error ? reject(error) : resolve()));
    });

/**
 * x11vnc remote-control commands, in order: `deny` refuses new connections
 * before `disconnect:all` drops the current ones, so none slips in between;
 * `nodeny` admits them again.
 */
export const HOLD_COMMANDS = ['deny', 'disconnect:all'] as const;
export const ALLOW_COMMANDS = ['nodeny'] as const;

/** The live view of the VNC server on `display`, controlled through `run`. */
export function x11vncLiveView(display: string = process.env.DISPLAY || ':99', run: Runner = runFile): LiveViewControl {
    const send = async (commands: readonly string[]): Promise<void> => {
        for (const command of commands) {
            // -sync waits until the server has applied the command.
            await run('x11vnc', ['-display', display, '-sync', '-remote', command]);
        }
    };
    return {
        hold: async () => {
            await send(HOLD_COMMANDS);
            log.always('[live-view] held: the VNC server refuses viewers until the meeting may be captured');
        },
        allow: async () => {
            await send(ALLOW_COMMANDS);
            log.always('[live-view] allowed: the VNC server admits viewers again');
        },
    };
}
