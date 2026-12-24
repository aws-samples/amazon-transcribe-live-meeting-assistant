/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// @vitest-environment node
import { readFileSync, readdirSync, statSync } from 'node:fs';
import { join, relative } from 'node:path';
import { fileURLToPath } from 'node:url';
import { describe, expect, it } from 'vitest';
import { ESLint } from 'eslint';
import { generateClient } from './client-shim';

const UI_ROOT = fileURLToPath(new URL('../..', import.meta.url));
const SRC = join(UI_ROOT, 'src');

const sources = (dir) =>
  readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sources(path);
    return /\.(js|jsx)$/.test(name) ? [path] : [];
  });

describe('client-shim', () => {
  it('gives the GraphQL-shaped client', () => {
    expect(typeof generateClient().graphql).toBe('function');
  });

  it('is what every module imports: no source file names the Amplify API category', () => {
    const offenders = sources(SRC)
      .filter((path) => !path.startsWith(join(SRC, 'api')))
      .filter((path) => /['"](@?aws-amplify\/api)(['"/-])/.test(readFileSync(path, 'utf8')))
      .map((path) => relative(UI_ROOT, path));
    expect(offenders).toEqual([]);
  });

  it('is enforced by the lint configuration', async () => {
    const eslint = new ESLint({ cwd: UI_ROOT });
    const [result] = await eslint.lintText("import { generateClient } from 'aws-amplify/api';\n\ngenerateClient();\n", {
      filePath: join(SRC, 'lint-rule-probe.js'),
    });
    const rules = result.messages.map((message) => message.ruleId);
    expect(rules).toContain('no-restricted-imports');
    const [scoped] = await eslint.lintText("import x from '@aws-amplify/api-graphql';\n\nx();\n", {
      filePath: join(SRC, 'lint-rule-probe.js'),
    });
    expect(scoped.messages.map((message) => message.ruleId)).toContain('no-restricted-imports');
  }, 60000);
});
