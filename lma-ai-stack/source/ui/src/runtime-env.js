/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// The deployment's configuration (Cognito, the LMA API and the rest) is not built
// into the bundle. The stack writes it to /runtime-config.json in the web bucket
// at deploy time, under the same VITE_* names Vite reads from .env.local, so one
// bundle serves every stack and a local dev server keeps working without the file.

// Under the app's base path: `/` behind CloudFront, the stage's path (`/prod/`)
// where the REST API serves the web UI (the AWS GovCloud (US) build).
export const RUNTIME_CONFIG_PATH = `${import.meta.env.BASE_URL}runtime-config.json`;

let runtimeConfig = {};

// Only a plain object is accepted. CloudFront answers a missing object with
// index.html and status 200, so the body may be HTML, which does not parse.
// Entries whose value is not a string are dropped (the stack writes strings only),
// so a malformed value falls back to import.meta.env rather than reaching the app.
export const parseRuntimeConfig = (value) => {
  if (!value || typeof value !== 'object' || Array.isArray(value)) return {};
  return Object.fromEntries(Object.entries(value).filter(([, v]) => typeof v === 'string'));
};

export const setRuntimeConfig = (value) => {
  runtimeConfig = parseRuntimeConfig(value);
  return runtimeConfig;
};

// Fetches and stores the runtime configuration. Never throws: without the file
// (local dev, or a failed request) every read falls back to import.meta.env.
export const loadRuntimeConfig = async (fetchImpl = globalThis.fetch) => {
  try {
    const response = await fetchImpl(RUNTIME_CONFIG_PATH, { cache: 'no-store' });
    if (!response.ok) return setRuntimeConfig({});
    const text = await response.text();
    let parsed;
    try {
      parsed = JSON.parse(text);
    } catch {
      return setRuntimeConfig({});
    }
    return setRuntimeConfig(parsed);
  } catch (error) {
    console.warn(`Could not load ${RUNTIME_CONFIG_PATH}; using build-time values`, error);
    return setRuntimeConfig({});
  }
};

// Read at access time, so a value set by the loader (or by vi.stubEnv in a test)
// is seen whenever the reading module runs.
export const getEnv = (name) =>
  Object.prototype.hasOwnProperty.call(runtimeConfig, name) ? runtimeConfig[name] : (import.meta.env || {})[name];

const env = new Proxy(
  {},
  {
    get: (_target, name) => (typeof name === 'string' ? getEnv(name) : undefined),
  },
);

export default env;
