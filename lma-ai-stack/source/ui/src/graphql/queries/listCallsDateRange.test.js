/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, expect, it } from 'vitest';
import getCall from './getCall';
import listCallsDateRange from './listCallsDateRange';

const deletionFields = (query) =>
  [...new Set(query.match(/^\s*(?:Transcript|Recording)\w*Delet\w*\s*$/gm) || [])].map((line) => line.trim());

describe('listCallsDateRange', () => {
  it('selects every deletion field getCall selects, so the deletion notices render from a list row', () => {
    const fromGetCall = deletionFields(getCall);
    expect(fromGetCall).toEqual(expect.arrayContaining(['TranscriptDeletionScheduledFor', 'RecordingsDeletedAt']));
    expect(deletionFields(listCallsDateRange).sort()).toEqual([...fromGetCall].sort());
  });
});
