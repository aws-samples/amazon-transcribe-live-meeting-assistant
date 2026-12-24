/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { afterEach, describe, expect, it, vi } from 'vitest';
import runtimeEnv, { RUNTIME_CONFIG_PATH, getEnv, loadRuntimeConfig, setRuntimeConfig } from './runtime-env';

const respond = (body, ok = true) => vi.fn().mockResolvedValue({ ok, text: () => Promise.resolve(body) });

afterEach(() => {
  setRuntimeConfig({});
  vi.unstubAllEnvs();
});

describe('loadRuntimeConfig', () => {
  it('fetches the config file uncached and uses its values', async () => {
    const fetchImpl = respond(JSON.stringify({ VITE_USER_POOL_ID: 'us-east-1_pool' }));
    await loadRuntimeConfig(fetchImpl);
    expect(fetchImpl).toHaveBeenCalledWith(RUNTIME_CONFIG_PATH, { cache: 'no-store' });
    expect(runtimeEnv.VITE_USER_POOL_ID).toBe('us-east-1_pool');
  });

  it('prefers the runtime value over import.meta.env', async () => {
    vi.stubEnv('VITE_AWS_REGION', 'eu-west-1');
    await loadRuntimeConfig(respond(JSON.stringify({ VITE_AWS_REGION: 'us-west-2' })));
    expect(getEnv('VITE_AWS_REGION')).toBe('us-west-2');
  });

  it('ignores the index.html body CloudFront returns for a missing object', async () => {
    vi.stubEnv('VITE_AWS_REGION', 'eu-west-1');
    const config = await loadRuntimeConfig(respond('<!doctype html><html></html>'));
    expect(config).toEqual({});
    expect(runtimeEnv.VITE_AWS_REGION).toBe('eu-west-1');
  });

  it.each([['[]'], ['"text"'], ['null'], ['42']])('ignores a body that is not an object: %s', async (body) => {
    expect(await loadRuntimeConfig(respond(body))).toEqual({});
  });

  it('drops entries whose value is not a string', async () => {
    const config = await loadRuntimeConfig(
      respond(JSON.stringify({ VITE_ENABLE_MCP_SERVER: true, VITE_AWS_REGION: 'us-east-1', VITE_X: { a: 1 } })),
    );
    expect(config).toEqual({ VITE_AWS_REGION: 'us-east-1' });
  });

  it('ignores an error status', async () => {
    expect(await loadRuntimeConfig(respond('{"VITE_AWS_REGION":"x"}', false))).toEqual({});
  });

  it('falls back when the request fails', async () => {
    const warn = vi.spyOn(console, 'warn').mockImplementation(() => {});
    vi.stubEnv('VITE_AWS_REGION', 'eu-west-1');
    await loadRuntimeConfig(vi.fn().mockRejectedValue(new Error('offline')));
    expect(runtimeEnv.VITE_AWS_REGION).toBe('eu-west-1');
    expect(warn).toHaveBeenCalled();
    warn.mockRestore();
  });
});

describe('runtimeEnv', () => {
  it('reads import.meta.env at read time when no runtime value is set', () => {
    vi.stubEnv('VITE_SETTINGS_PARAMETER', 'first');
    expect(runtimeEnv.VITE_SETTINGS_PARAMETER).toBe('first');
    vi.stubEnv('VITE_SETTINGS_PARAMETER', 'second');
    expect(runtimeEnv.VITE_SETTINGS_PARAMETER).toBe('second');
  });
});
