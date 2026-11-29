/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

import { readdirSync, readFileSync, statSync } from 'node:fs';
import { join, resolve } from 'node:path';
import { describe, expect, it } from 'vitest';
import { startErrorText, startVirtualParticipantMutation, startVirtualParticipantVariables } from './launch-request';

describe('startVirtualParticipant', () => {
  it('names the Virtual Participant only', () => {
    expect(startVirtualParticipantVariables('vp-1')).toEqual({ input: { id: 'vp-1' } });
    expect(startVirtualParticipantMutation).toContain('startVirtualParticipant(input: $input)');
  });

  it("answers with the server's reason when it refuses", () => {
    const refused = { errors: [{ message: 'The Virtual Participant has already been started.' }] };
    expect(startErrorText(refused, 'fallback')).toBe('The Virtual Participant has already been started.');
    expect(startErrorText(new Error('Network error'), 'fallback')).toBe('Network error');
    expect(startErrorText(undefined, 'fallback')).toBe('fallback');
  });
});

// Both places a Virtual Participant starts now launch it through the API, and
// no part of the UI calls AWS Step Functions.
describe.each([
  ['VirtualParticipantList.jsx', resolve(__dirname, 'VirtualParticipantList.jsx')],
  ['EmbedVpLoader.jsx', resolve(__dirname, '../embed/EmbedVpLoader.jsx')],
])('%s', (_name, path) => {
  const source = readFileSync(path, 'utf8');

  it('starts the Virtual Participant with startVirtualParticipant', () => {
    expect(source).toContain('query: startVirtualParticipantMutation');
    expect(source).toContain('startVirtualParticipantVariables(');
  });
});

const sourceFiles = (dir) =>
  readdirSync(dir).flatMap((name) => {
    const path = join(dir, name);
    if (statSync(path).isDirectory()) return sourceFiles(path);
    return /\.(js|jsx)$/.test(name) && !/\.test\./.test(name) ? [path] : [];
  });

it('no UI source imports the Step Functions client', () => {
  const importing = sourceFiles(resolve(__dirname, '../..')).filter((path) =>
    readFileSync(path, 'utf8').includes('@aws-sdk/client-sfn'),
  );
  expect(importing).toEqual([]);
});
