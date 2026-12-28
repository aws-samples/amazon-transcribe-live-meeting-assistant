/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { strict as assert } from 'node:assert';
import { EventEmitter } from 'node:events';
import { test } from 'node:test';
import type { ChildProcess } from 'child_process';
import {
    jobEnvironment,
    parseCredentials,
    runJob,
    serveOneJob,
    vpEnvironment,
    type LauncherDeps,
    type LocalVpCredentials,
} from './local-launcher.js';
import { isLocalLaunch, requiresAlbSelfRegistration, resolveLaunchType } from './launch-mode.js';

const CREDENTIALS: LocalVpCredentials = {
    accessKeyId: 'LMALOCALVP',
    secretAccessKey: 'secret-value',
    launcherToken: 'launcher-token',
};

class FakeChild extends EventEmitter {
    exitCode: number | null = null;
    signals: string[] = [];
    kill(signal: string): boolean {
        this.signals.push(signal);
        setImmediate(() => {
            this.exitCode = 0;
            this.emit('exit', signal === 'SIGKILL' ? null : 0, signal === 'SIGKILL' ? 'SIGKILL' : null);
        });
        return true;
    }
}

const json = (status: number, body?: unknown): Response =>
    new Response(body === undefined ? null : JSON.stringify(body), { status });

const deps = (overrides: Partial<LauncherDeps>, calls: { url: string; init?: RequestInit }[]): LauncherDeps => ({
    serverUrl: 'http://lma:8788',
    slot: 'vp-1',
    readCredentials: () => CREDENTIALS,
    fetch: async () => json(204),
    spawnVp: () => new FakeChild() as unknown as ChildProcess,
    sleep: () => new Promise((resolve) => setImmediate(resolve)),
    log: () => undefined,
    env: { PATH: '/usr/bin', AWS_ACCESS_KEY_ID: 'lmalocal', AWS_SESSION_TOKEN: 'x', AWS_PROFILE: 'p' },
    pollMs: 0,
    stopGraceMs: 0,
    ...overrides,
    ...(overrides.fetch
        ? {
              fetch: (async (input: string | URL | Request, init?: RequestInit) => {
                  calls.push({ url: String(input), init });
                  return overrides.fetch!(input as string, init);
              }) as typeof fetch,
          }
        : {}),
});

test('the local launch type registers with no ALB and is recognised case-insensitively', () => {
    assert.equal(resolveLaunchType(' local '), 'LOCAL');
    assert.equal(isLocalLaunch('LOCAL'), true);
    assert.equal(isLocalLaunch('FARGATE'), false);
    assert.equal(requiresAlbSelfRegistration('LOCAL'), false);
    assert.equal(requiresAlbSelfRegistration('MICROVM'), false);
    assert.equal(requiresAlbSelfRegistration('EC2'), true);
    assert.equal(requiresAlbSelfRegistration(undefined), true);
});

test('a job environment keeps only per-meeting keys with string values', () => {
    const env = jobEnvironment({
        MEETING_ID: '123',
        MEETING_PLATFORM: 'ZOOM',
        VIRTUAL_PARTICIPANT_ID: 'vp-1',
        PATH: '/evil',
        NODE_OPTIONS: '--require /tmp/x',
        AWS_SECRET_ACCESS_KEY: 'nope',
        LD_PRELOAD: '/x.so',
        MEETING_NAME: 42,
        VP_LAUNCH_TYPE: 'FARGATE',
    });
    assert.deepEqual(env, { MEETING_ID: '123', MEETING_PLATFORM: 'ZOOM', VIRTUAL_PARTICIPANT_ID: 'vp-1' });
    assert.deepEqual(jobEnvironment(null), {});
    assert.deepEqual(jobEnvironment(['MEETING_ID']), {});
});

test('the VP runs with the VP credential, never the container profile or session token', () => {
    const env = vpEnvironment(
        { PATH: '/usr/bin', AWS_ACCESS_KEY_ID: 'lmalocal', AWS_SESSION_TOKEN: 't', AWS_PROFILE: 'p' },
        { jobId: 'j', environment: { MEETING_ID: '9', PATH: '/evil' } as never },
        CREDENTIALS,
    );
    assert.equal(env.AWS_ACCESS_KEY_ID, 'LMALOCALVP');
    assert.equal(env.AWS_SECRET_ACCESS_KEY, 'secret-value');
    assert.equal(env.AWS_SESSION_TOKEN, undefined);
    assert.equal(env.AWS_PROFILE, undefined);
    assert.equal(env.LOCAL_JOB, 'true');
    assert.equal(env.VP_LAUNCH_TYPE, 'LOCAL');
    assert.equal(env.MEETING_ID, '9');
    assert.equal(env.PATH, '/usr/bin');
});

test('a credential file missing a value is refused', () => {
    assert.throws(() => parseCredentials('{"accessKeyId":"a","secretAccessKey":"b"}'), /launcherToken/);
    assert.deepEqual(parseCredentials(JSON.stringify(CREDENTIALS)), CREDENTIALS);
});

test('a job the server asks to stop gets SIGTERM, and its end is reported', async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    const child = new FakeChild();
    let spawnedEnv: Record<string, string | undefined> = {};
    const outcome = await runJob(
        deps(
            {
                fetch: async (input) => (String(input).endsWith('/done') ? json(200, {}) : json(200, { state: 'stop' })),
                spawnVp: (env) => {
                    spawnedEnv = env;
                    return child as unknown as ChildProcess;
                },
            },
            calls,
        ),
        CREDENTIALS,
        { jobId: 'job-1', environment: { MEETING_ID: '1' } },
    );
    assert.equal(outcome.stopped, true);
    assert.deepEqual(child.signals, ['SIGTERM']);
    assert.equal(spawnedEnv.MEETING_ID, '1');
    const done = calls.find((call) => call.url.endsWith('/local-vp/jobs/job-1/done'));
    assert.ok(done, 'the end of the job is reported');
    assert.equal((done!.init!.headers as Record<string, string>).Authorization, 'Bearer launcher-token');
});

test('a VP still running after the grace period is killed', async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    class Stubborn extends FakeChild {
        kill(signal: string): boolean {
            this.signals.push(signal);
            if (signal === 'SIGKILL') setImmediate(() => this.emit('exit', null, 'SIGKILL'));
            return true;
        }
    }
    const child = new Stubborn();
    const outcome = await runJob(
        deps(
            {
                fetch: async (input) => (String(input).endsWith('/done') ? json(200, {}) : json(404)),
                spawnVp: () => child as unknown as ChildProcess,
            },
            calls,
        ),
        CREDENTIALS,
        { jobId: 'job-2', environment: {} },
    );
    assert.deepEqual(child.signals, ['SIGTERM', 'SIGKILL']);
    assert.equal(outcome.signal, 'SIGKILL');
});

test('a VP that ends by itself is not signalled, and the launcher returns after one job', async () => {
    const calls: { url: string; init?: RequestInit }[] = [];
    const child = new FakeChild();
    let claims = 0;
    await serveOneJob(
        deps(
            {
                fetch: async (input) => {
                    const url = String(input);
                    if (url.endsWith('/claim')) {
                        claims += 1;
                        return claims === 1 ? json(204) : json(200, { jobId: 'job-3', environment: { MEETING_ID: '3' } });
                    }
                    if (url.endsWith('/done')) return json(200, {});
                    setImmediate(() => child.emit('exit', 0, null));
                    return json(200, { state: 'run' });
                },
                spawnVp: () => child as unknown as ChildProcess,
            },
            calls,
        ),
    );
    assert.equal(claims, 2, 'an empty claim is asked again');
    assert.deepEqual(child.signals, []);
    assert.ok(calls.some((call) => call.url.endsWith('/local-vp/jobs/job-3/done')));
});
