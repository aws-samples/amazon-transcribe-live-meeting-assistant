/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Virtual Participant container of the local deployment
 * (docs/local-deployment.md#virtual-participant), under VP_LAUNCH_TYPE=LOCAL.
 *
 * On a stack the launcher state machine starts one ECS task (or MicroVM) per
 * meeting. A local deployment has no ECS, so its `vp` container runs this
 * instead, and it serves one meeting at a time:
 *
 * 1. It asks the local server for a launch job (`POST /local-vp/claim`, a long
 *    poll on the server's internal port, which only the deployment's containers
 *    reach). The job is what the state machine would have put in the task's
 *    environment: the per-meeting values of launch-mode.ts PER_MEETING_KEYS, and
 *    nothing else.
 * 2. It runs the VP exactly as a task does, `entrypoint.sh` with that
 *    environment (LOCAL_JOB=true, so the script boots the stack and the app
 *    rather than this launcher again). The VP signs its requests to the server
 *    with the deployment's VP credential, read from the file the server writes
 *    (LMA_LOCAL_VP_CREDENTIALS), which the server accepts as the VP's backend
 *    identity and no other.
 * 3. While the VP runs it asks the server every few seconds whether the job
 *    should stop (the meeting was ended from LMA: the stand-in for ECS
 *    StopTask). When it should, the VP gets SIGTERM, as ECS sends it, and leaves
 *    the meeting; if it is still running after the grace period it is killed.
 * 4. When the VP exits, the launcher reports the exit and exits itself. Compose
 *    restarts the container, whose temporary directories are tmpfs mounts, so
 *    the next meeting starts from a clean browser, display and audio state.
 */

import { spawn, type ChildProcess } from 'child_process';
import { readFileSync, realpathSync } from 'fs';
import { hostname } from 'os';
import { pathToFileURL } from 'url';
import { PER_MEETING_KEYS, isAllowedConfigKey, redactPerMeetingConfig, type PerMeetingConfig } from './launch-mode.js';

/** The credential file the local server writes for this container. */
export interface LocalVpCredentials {
    accessKeyId: string;
    secretAccessKey: string;
    /** Authorizes this container's requests for jobs (Authorization: Bearer). */
    launcherToken: string;
}

export interface LaunchJob {
    jobId: string;
    environment: PerMeetingConfig;
}

export type JobState = 'run' | 'stop';

export interface LauncherDeps {
    /** The server's internal URL, e.g. http://lma:8788. */
    serverUrl: string;
    /** This container's name, for the server's log. */
    slot: string;
    readCredentials: () => LocalVpCredentials;
    fetch: typeof fetch;
    spawnVp: (env: Record<string, string | undefined>) => ChildProcess;
    sleep: (ms: number) => Promise<void>;
    log: (message: string) => void;
    env: Record<string, string | undefined>;
    /** How often to ask whether the job should stop. */
    pollMs?: number;
    /** How long the VP has to leave after SIGTERM before it is killed. */
    stopGraceMs?: number;
}

const PER_MEETING = new Set<string>(PER_MEETING_KEYS);

/** The job's environment, keeping only per-meeting keys with string values. */
export function jobEnvironment(raw: unknown): PerMeetingConfig {
    const out: Record<string, string> = {};
    if (!raw || typeof raw !== 'object' || Array.isArray(raw)) return out;
    for (const [key, value] of Object.entries(raw as Record<string, unknown>)) {
        if (!PER_MEETING.has(key) || !isAllowedConfigKey(key) || typeof value !== 'string') continue;
        out[key] = value;
    }
    return out as PerMeetingConfig;
}

/** A credential file the launcher can use, or an error saying what is wrong with it. */
export function parseCredentials(text: string): LocalVpCredentials {
    const parsed = JSON.parse(text) as Partial<LocalVpCredentials>;
    for (const name of ['accessKeyId', 'secretAccessKey', 'launcherToken'] as const) {
        if (typeof parsed[name] !== 'string' || !parsed[name]) {
            throw new Error(`the local VP credential file has no ${name}`);
        }
    }
    return parsed as LocalVpCredentials;
}

/**
 * The VP's environment: this container's own, the job's per-meeting values over
 * it, and the VP credential for every AWS SDK call (all of them go to the
 * deployment's local endpoints).
 */
export function vpEnvironment(
    base: Record<string, string | undefined>,
    job: LaunchJob,
    credentials: LocalVpCredentials,
): Record<string, string | undefined> {
    const env: Record<string, string | undefined> = { ...base };
    delete env.AWS_SESSION_TOKEN;
    delete env.AWS_PROFILE;
    for (const [key, value] of Object.entries(jobEnvironment(job.environment))) {
        env[key] = value;
    }
    env.AWS_ACCESS_KEY_ID = credentials.accessKeyId;
    env.AWS_SECRET_ACCESS_KEY = credentials.secretAccessKey;
    env.LOCAL_JOB = 'true';
    env.VP_LAUNCH_TYPE = 'LOCAL';
    return env;
}

const authorized = (credentials: LocalVpCredentials): Record<string, string> => ({
    Authorization: `Bearer ${credentials.launcherToken}`,
    'Content-Type': 'application/json',
});

/** Waits for a job; null when the server had none to give (ask again). */
export async function claimJob(deps: LauncherDeps, credentials: LocalVpCredentials): Promise<LaunchJob | null> {
    const response = await deps.fetch(`${deps.serverUrl}/local-vp/claim`, {
        method: 'POST',
        headers: authorized(credentials),
        body: JSON.stringify({ slot: deps.slot }),
    });
    if (response.status === 204) return null;
    if (response.status !== 200) {
        throw new Error(`the local server answered ${response.status} to a claim`);
    }
    const body = (await response.json()) as { jobId?: unknown; environment?: unknown };
    if (typeof body.jobId !== 'string' || !body.jobId) {
        throw new Error('the local server sent a job without an id');
    }
    return { jobId: body.jobId, environment: jobEnvironment(body.environment) };
}

/** Whether the job should go on: 'stop' when the server says so or no longer knows it. */
export async function jobState(deps: LauncherDeps, credentials: LocalVpCredentials, jobId: string): Promise<JobState> {
    const response = await deps.fetch(`${deps.serverUrl}/local-vp/jobs/${encodeURIComponent(jobId)}`, {
        method: 'GET',
        headers: authorized(credentials),
    });
    if (response.status === 404) return 'stop';
    if (response.status !== 200) {
        throw new Error(`the local server answered ${response.status} for job state`);
    }
    const body = (await response.json()) as { state?: unknown };
    return body.state === 'stop' ? 'stop' : 'run';
}

async function reportDone(
    deps: LauncherDeps,
    credentials: LocalVpCredentials,
    jobId: string,
    exitCode: number | null,
    signal: string | null,
): Promise<void> {
    try {
        await deps.fetch(`${deps.serverUrl}/local-vp/jobs/${encodeURIComponent(jobId)}/done`, {
            method: 'POST',
            headers: authorized(credentials),
            body: JSON.stringify({ exitCode, signal }),
        });
    } catch (error) {
        deps.log(`[local-launcher] could not report the end of job ${jobId}: ${error}`);
    }
}

/**
 * Runs one job: spawns the VP, stops it when the server asks, and resolves with
 * its exit once it has exited and the exit is reported.
 */
export async function runJob(
    deps: LauncherDeps,
    credentials: LocalVpCredentials,
    job: LaunchJob,
): Promise<{ exitCode: number | null; signal: string | null; stopped: boolean }> {
    deps.log(`[local-launcher] job ${job.jobId}: ${JSON.stringify(redactPerMeetingConfig(job.environment))}`);
    const child = deps.spawnVp(vpEnvironment(deps.env, job, credentials));
    let exited = false;
    let stopped = false;
    const exit = new Promise<{ exitCode: number | null; signal: string | null }>((resolve) => {
        child.once('exit', (code, signal) => {
            exited = true;
            resolve({ exitCode: code, signal: signal ?? null });
        });
    });
    const pollMs = deps.pollMs ?? 3000;
    const graceMs = deps.stopGraceMs ?? 90_000;
    const watch = (async () => {
        while (!exited) {
            await Promise.race([deps.sleep(pollMs), exit]);
            if (exited) return;
            let state: JobState = 'run';
            try {
                state = await jobState(deps, credentials, job.jobId);
            } catch (error) {
                // The server restarting does not end a meeting: it keeps its jobs
                // (local_vp.py), so ask again until it answers.
                deps.log(`[local-launcher] job ${job.jobId}: state unknown (${error})`);
            }
            if (state === 'stop' && !stopped) {
                stopped = true;
                deps.log(`[local-launcher] job ${job.jobId}: asked to stop; sending SIGTERM`);
                child.kill('SIGTERM');
                await Promise.race([deps.sleep(graceMs), exit]);
                if (!exited) {
                    deps.log(`[local-launcher] job ${job.jobId}: still running after the grace period; killing it`);
                    child.kill('SIGKILL');
                }
                return;
            }
        }
    })();
    const outcome = await exit;
    await watch;
    await reportDone(deps, credentials, job.jobId, outcome.exitCode, outcome.signal);
    deps.log(`[local-launcher] job ${job.jobId}: VP exited (code ${outcome.exitCode}, signal ${outcome.signal})`);
    return { ...outcome, stopped };
}

/** Waits for one job and runs it; resolves when the container should exit. */
export async function serveOneJob(deps: LauncherDeps): Promise<void> {
    let credentials: LocalVpCredentials | null = null;
    for (;;) {
        try {
            credentials ??= deps.readCredentials();
            const job = await claimJob(deps, credentials);
            if (job) {
                await runJob(deps, credentials, job);
                return;
            }
        } catch (error) {
            // The server is starting, or its credential file is not written yet.
            credentials = null;
            deps.log(`[local-launcher] waiting for the local server: ${error}`);
            await deps.sleep(5000);
        }
    }
}

/* c8 ignore start */
async function main(): Promise<void> {
    const credentialsFile = process.env.LMA_LOCAL_VP_CREDENTIALS || '/run/lma-local-vp/credentials.json';
    const entrypoint = process.env.VP_ENTRYPOINT || '/srv/entrypoint.sh';
    let current: ChildProcess | null = null;
    const deps: LauncherDeps = {
        serverUrl: (process.env.LMA_LOCAL_VP_SERVER || 'http://lma:8788').replace(/\/+$/, ''),
        slot: hostname(),
        readCredentials: () => parseCredentials(readFileSync(credentialsFile, 'utf8')),
        fetch: (input, init) => fetch(input, { ...init, signal: AbortSignal.timeout(60_000) }),
        spawnVp: (env) => {
            current = spawn(entrypoint, [], { env, stdio: 'inherit' });
            return current;
        },
        sleep: (ms) => new Promise((resolve) => setTimeout(resolve, ms)),
        log: (message) => console.log(message),
        env: process.env,
    };
    // `docker compose down` while a meeting runs: the VP leaves it first.
    for (const name of ['SIGTERM', 'SIGINT'] as const) {
        process.on(name, () => {
            if (current && current.exitCode === null) {
                current.kill('SIGTERM');
            } else {
                process.exit(0);
            }
        });
    }
    console.log(`[local-launcher] waiting for a Virtual Participant launch from ${deps.serverUrl}`);
    await serveOneJob(deps);
    // Compose restarts the container, which starts the next meeting clean.
    process.exit(0);
}

const isEntrypoint = ((): boolean => {
    const invoked = process.argv[1];
    if (!invoked) return false;
    try {
        return pathToFileURL(realpathSync(invoked)).href === import.meta.url;
    } catch {
        return false;
    }
})();

if (isEntrypoint) {
    void main();
}
/* c8 ignore stop */
