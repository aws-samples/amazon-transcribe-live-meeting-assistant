/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// The web UI is served under `/` behind CloudFront, and under the REST API
// stage's path (`/prod/`) in AWS GovCloud (US), where it is built with
// LMA_UI_BASE=/prod/ (vite.config.js). Vite rewrites the bundle's own asset
// URLs for the base, but not a path the code writes itself, so every file of
// public/ the code names must be addressed through import.meta.env.BASE_URL.
import { readdirSync, readFileSync, statSync } from 'fs';
import { join, resolve } from 'path';
import { describe, expect, it } from 'vitest';

const SRC = resolve(__dirname);
const PUBLIC = resolve(__dirname, '..', 'public');

const sourceFiles = (dir) =>
  readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sourceFiles(path);
    return /\.(js|jsx)$/.test(name) && !/\.test\.(js|jsx)$/.test(name) ? [path] : [];
  });

const publicNames = () =>
  readdirSync(PUBLIC).concat(['runtime-config.json', 'lma-desktop-capture-app', 'lma-chrome-extension']);

describe('public files under the base path', () => {
  it('no source file names a public file by a root or document-relative path', () => {
    const offenders = [];
    sourceFiles(SRC).forEach((file) => {
      const text = readFileSync(file, 'utf8');
      publicNames().forEach((name) => {
        const literal = new RegExp(`['"\`](\\.?/)${name.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')}`);
        if (literal.test(text)) offenders.push(`${file.slice(SRC.length + 1)}: ${name}`);
      });
    });
    expect(offenders).toEqual([]);
  });

  it('the runtime configuration is read from under the base path', async () => {
    const { RUNTIME_CONFIG_PATH } = await import('./runtime-env');
    expect(RUNTIME_CONFIG_PATH).toBe(`${import.meta.env.BASE_URL}runtime-config.json`);
  });
});
