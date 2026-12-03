/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// @vitest-environment node
/**
 * The types and limits of files attached to an assistant conversation: the
 * module the page checks them with, and the chat frame's own copy of them
 * (public/js/strands-chat.js, a plain script), which must be the same.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';

import {
  ATTACHMENT_LIFETIME_MS,
  ATTACHMENT_TYPES,
  MAX_ATTACHMENTS,
  MAX_DOCUMENT_BYTES,
  MAX_FILE_NAME_CHARS,
  MAX_IMAGE_BYTES,
  attachmentRefusal,
  attachmentType,
} from './assistant-attachments';

const PUBLIC = resolve(__dirname, '../../../public');

// The frame's script, run on its own page, for the values it declares.
const frameValues = () => {
  const html = readFileSync(resolve(PUBLIC, 'strands-chat.html'), 'utf8');
  const script = readFileSync(resolve(PUBLIC, 'js/strands-chat.js'), 'utf8');
  const dom = new JSDOM(
    html.replace('<script src="js/strands-chat.js"></script>', () => `<script>${script}</script>`),
    {
      url: 'https://lma.example.com/strands-chat.html?callId=m',
      runScripts: 'dangerously',
      beforeParse(window) {
        Object.defineProperty(window, 'parent', { value: { postMessage: () => {} } });
      },
    },
  );
  const read = (expression) => JSON.parse(dom.window.eval(`JSON.stringify(${expression})`));
  const values = read(
    '{ types: ATTACHMENT_TYPES, image: MAX_IMAGE_BYTES, document: MAX_DOCUMENT_BYTES, count: MAX_ATTACHMENTS,' +
      ' lifetime: ATTACHMENT_LIFETIME_MS, name: MAX_FILE_NAME_CHARS }',
  );
  const refusals = read(
    "['a.pptx', 'a.ppt', 'a.exe', 'a.PNG', 'a.md'].map((n) => attachmentRefusal(n, 10))" +
      ".concat([attachmentRefusal('a.png', 3750001), attachmentRefusal('a.pdf', 4500001)," +
      " attachmentRefusal('a.txt', 0)])",
  );
  dom.window.close();
  return { values, refusals };
};

describe('the attachment types and limits', () => {
  it('are the same in the chat frame as in the page', () => {
    const { values } = frameValues();
    expect(values).toEqual({
      types: { ...ATTACHMENT_TYPES },
      image: MAX_IMAGE_BYTES,
      document: MAX_DOCUMENT_BYTES,
      count: MAX_ATTACHMENTS,
      lifetime: ATTACHMENT_LIFETIME_MS,
      name: MAX_FILE_NAME_CHARS,
    });
  });

  it('are refused in the same words in the frame as in the page', () => {
    const page = ['a.pptx', 'a.ppt', 'a.exe', 'a.PNG', 'a.md']
      .map((n) => attachmentRefusal(n, 10))
      .concat([
        attachmentRefusal('a.png', 3750001),
        attachmentRefusal('a.pdf', 4500001),
        attachmentRefusal('a.txt', 0),
      ]);
    expect(frameValues().refusals).toEqual(page);
  });

  it('are those the assistant reads chat attachments with, and no PowerPoint', () => {
    expect(MAX_IMAGE_BYTES).toBe(3750000);
    expect(MAX_DOCUMENT_BYTES).toBe(4500000);
    expect(attachmentType('budget.XLSX')).toBe('application/vnd.openxmlformats-officedocument.spreadsheetml.sheet');
    expect(attachmentType('notes.csv')).toBe('text/csv');
    expect(attachmentType('deck.pptx')).toBeNull();
    expect(attachmentRefusal('deck.pptx', 10)).toBe('PowerPoint files cannot be read by the assistant');
    expect(attachmentRefusal('photo.png', MAX_IMAGE_BYTES)).toBeNull();
    expect(attachmentRefusal('photo.png', MAX_IMAGE_BYTES + 1)).toBe('images can be at most 3.75 MB');
    expect(attachmentRefusal('plan.pdf', MAX_DOCUMENT_BYTES + 1)).toBe('documents can be at most 4.5 MB');
  });
});
