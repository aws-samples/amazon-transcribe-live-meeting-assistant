/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// @vitest-environment node
/**
 * Files attached to the conversation in the chat frame (public/strands-chat.html):
 * the paperclip only where the page offers it, a file refused in the frame
 * before the page is asked, an attached file sent by id with each question of
 * the conversation, one past its time dropped, and the conversation's id and
 * files kept for the browser session with the conversation.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';

const PUBLIC = resolve(__dirname, '../../../public');
const ORIGIN = 'https://lma.example.com';
const KEY = 'lma-chat-conversation:alice:Weekly sync';
const DAY_MS = 24 * 60 * 60 * 1000;

const frameHtml = () => {
  const html = readFileSync(resolve(PUBLIC, 'strands-chat.html'), 'utf8');
  const script = readFileSync(resolve(PUBLIC, 'js/strands-chat.js'), 'utf8');
  return html.replace('<script src="js/strands-chat.js"></script>', () => `<script>${script}</script>`);
};

const loadFrame = (stored = {}) => {
  const posted = [];
  const errors = [];
  const dom = new JSDOM(frameHtml(), {
    url: `${ORIGIN}/strands-chat.html?callId=Weekly%20sync`,
    runScripts: 'dangerously',
    beforeParse(window) {
      Object.defineProperty(window, 'parent', {
        value: { postMessage: (message, origin) => posted.push({ message, origin }) },
      });
      window.addEventListener('error', (event) => errors.push(event.error || event.message));
      Object.defineProperty(window, 'renderMarkdownSafe', { value: () => null });
      Object.defineProperty(window, 'withKeyframePlaceholders', { value: (text) => text });
      Object.entries(stored).forEach(([key, value]) => window.sessionStorage.setItem(key, value));
    },
  });
  const { window } = dom;
  const fromPage = (data) => window.dispatchEvent(new window.MessageEvent('message', { origin: ORIGIN, data }));
  const sent = (type) => posted.filter(({ message }) => message?.type === type).map(({ message }) => message);
  const chips = () =>
    [...window.document.querySelectorAll('#attachedFilesList .attached-file')].map((chip) => [
      chip.querySelector('.attached-file-name').textContent,
      chip.querySelector('.attached-file-state').textContent,
    ]);
  const file = (name, size = 4) => {
    const made = new window.File(['x'.repeat(Math.min(size, 16))], name);
    Object.defineProperty(made, 'size', { value: size });
    return made;
  };
  const settle = () =>
    new Promise((done) => {
      setTimeout(done, 0);
    });
  return { dom, window, posted, errors, fromPage, sent, chips, file, settle };
};

// The frame on the meeting page of someone running the meeting.
const offered = (stored) => {
  const frame = loadFrame(stored);
  frame.fromPage({ type: 'STRANDS_HOST_FEATURES', attachFiles: true, conversationKey: KEY });
  return frame;
};

// A file attached, with the page's answer to its upload.
const attach = async (frame, name, answer = { success: true, attachmentId: `id-${name.replace(/\W/g, '')}` }) => {
  frame.window.attachFile(frame.file(name));
  const [request] = frame.sent('STRANDS_ATTACH_FILE').slice(-1);
  frame.fromPage({ type: 'STRANDS_ATTACH_FILE_RESPONSE', requestId: request.requestId, ...answer });
  await frame.settle();
  return request;
};

describe('the paperclip', () => {
  it('is hidden until the page offers attachments, and stays hidden where it does not', () => {
    const frame = loadFrame();
    const button = frame.window.document.getElementById('attachButton');
    expect(button.hidden).toBe(true);
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', conversationKey: KEY });
    expect(button.hidden).toBe(true);
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', attachFiles: true, conversationKey: KEY });
    expect(button.hidden).toBe(false);
    expect(button.getAttribute('aria-label')).toBe('Attach a file');
    expect(button.tagName).toBe('BUTTON');
    expect(frame.errors).toEqual([]);
    frame.dom.window.close();
  });
});

describe('attaching a file', () => {
  it('asks the page to upload it for this conversation, and shows it attached', async () => {
    const frame = offered();
    const request = await attach(frame, 'Plan.PDF');
    expect(request).toMatchObject({
      callId: 'Weekly sync',
      fileName: 'Plan.PDF',
      contentType: 'application/pdf',
    });
    expect(request.conversationId).toMatch(/^[A-Za-z0-9_-]{8,64}$/);
    expect(request.file.name).toBe('Plan.PDF');
    expect(frame.posted.find(({ message }) => message === request).origin).toBe(ORIGIN);
    expect(frame.chips()).toEqual([['Plan.PDF', 'attached']]);
    expect(frame.window.document.getElementById('attachedFiles').hidden).toBe(false);
    frame.dom.window.close();
  });

  it.each([
    ['deck.pptx', 4, 'PowerPoint files cannot be read by the assistant'],
    ['photo.png', 3750001, 'images can be at most 3.75 MB'],
    ['plan.pdf', 4500001, 'documents can be at most 4.5 MB'],
    ['tool.exe', 4, 'only images, PDF, Word, Excel, text, CSV and Markdown files can be attached'],
  ])('refuses %s without asking the page', (name, size, reason) => {
    const frame = offered();
    frame.window.attachFile(frame.file(name, size));
    expect(frame.sent('STRANDS_ATTACH_FILE')).toEqual([]);
    expect(frame.chips()).toEqual([[name, `could not attach: ${reason}`]]);
    frame.dom.window.close();
  });

  it('refuses a sixth file in one conversation', async () => {
    const frame = offered();
    for (let i = 1; i <= 5; i += 1) {
      // eslint-disable-next-line no-await-in-loop
      await attach(frame, `notes${i}.txt`);
    }
    frame.window.attachFile(frame.file('notes6.txt'));
    expect(frame.sent('STRANDS_ATTACH_FILE')).toHaveLength(5);
    expect(frame.chips()[5]).toEqual([
      'notes6.txt',
      'could not attach: at most 5 files can be attached to a conversation',
    ]);
    frame.dom.window.close();
  });

  it("shows the page's reason when the upload fails, and does not send the file", async () => {
    const frame = offered();
    await attach(frame, 'plan.pdf', { success: false, error: 'the upload was refused (HTTP 403)' });
    expect(frame.chips()).toEqual([['plan.pdf', 'could not attach: the upload was refused (HTTP 403)']]);
    frame.window.askQuestion('What does the plan say?');
    const [question] = frame.sent('STRANDS_CHAT_REQUEST');
    expect(question.attachments).toBeUndefined();
    expect(question.conversationId).toBeUndefined();
    frame.dom.window.close();
  });
});

describe('a question with files attached', () => {
  it('carries the conversation and its attached files, and shows their names', async () => {
    const frame = offered();
    const first = await attach(frame, 'plan.pdf');
    await attach(frame, 'budget.xlsx');
    frame.window.askQuestion('Compare the plan with the budget');
    const [question] = frame.sent('STRANDS_CHAT_REQUEST');
    expect(question.conversationId).toBe(first.conversationId);
    expect(question.attachments).toEqual([
      { attachmentId: 'id-planpdf', fileName: 'plan.pdf' },
      { attachmentId: 'id-budgetxlsx', fileName: 'budget.xlsx' },
    ]);
    const bubble = [...frame.window.document.querySelectorAll('#chatMessages .message.user')].pop();
    expect(bubble.querySelector('.message-files').textContent).toBe('Files: plan.pdf, budget.xlsx');
    frame.dom.window.close();
  });

  it('is sent as before when nothing is attached', () => {
    const frame = offered();
    frame.window.askQuestion('Who owns the launch?');
    const [question] = frame.sent('STRANDS_CHAT_REQUEST');
    expect(Object.keys(question).sort()).toEqual(['callId', 'conversationHistory', 'message', 'messageId', 'type']);
    frame.dom.window.close();
  });

  it('names the conversation in its later questions once its files are gone', async () => {
    const frame = offered();
    const first = await attach(frame, 'plan.pdf');
    frame.window.askQuestion('What does the plan say?');
    frame.window.document.querySelector('[aria-label="Remove plan.pdf"]').click();
    frame.window.askQuestion('And the timeline?');
    const later = frame.sent('STRANDS_CHAT_REQUEST')[1];
    expect(later.conversationId).toBe(first.conversationId);
    expect(later.attachments).toBeUndefined();
    const saved = JSON.parse(frame.window.sessionStorage.getItem(frame.window.sessionStorage.key(0)));
    expect(saved.usedFiles).toBe(true);
    frame.dom.window.close();
  });

  it('leaves out a file once it has been removed', async () => {
    const frame = offered();
    await attach(frame, 'plan.pdf');
    await attach(frame, 'notes.md');
    frame.window.document.querySelector('[aria-label="Remove plan.pdf"]').click();
    expect(frame.chips()).toEqual([['notes.md', 'attached']]);
    frame.window.askQuestion('Summarize the notes');
    expect(frame.sent('STRANDS_CHAT_REQUEST')[0].attachments).toEqual([
      { attachmentId: 'id-notesmd', fileName: 'notes.md' },
    ]);
    frame.dom.window.close();
  });
});

describe('the files kept with the conversation', () => {
  it('are saved by id and name with the conversation id, never their content', async () => {
    const frame = offered();
    const request = await attach(frame, 'plan.pdf');
    const saved = JSON.parse(frame.window.sessionStorage.getItem(KEY));
    expect(saved.conversationId).toBe(request.conversationId);
    expect(saved.attachments).toEqual([
      { attachmentId: 'id-planpdf', fileName: 'plan.pdf', attachedAt: expect.any(Number) },
    ]);
    frame.dom.window.close();
  });

  it('are shown and sent again after a reload, with the same conversation id', () => {
    const now = Date.now();
    const stored = {
      [KEY]: JSON.stringify({
        entries: [{ role: 'user', text: 'Compare them', files: ['plan.pdf'] }],
        history: [{ role: 'user', content: 'Compare them' }],
        conversationId: 'conv-1234-abcd',
        attachments: [
          { attachmentId: 'att_fresh', fileName: 'plan.pdf', attachedAt: now - 60000 },
          { attachmentId: 'att_old', fileName: 'old.pdf', attachedAt: now - DAY_MS - 1000 },
        ],
      }),
    };
    const frame = offered(stored);
    // The file attached more than a day ago is gone.
    expect(frame.chips()).toEqual([['plan.pdf', 'attached']]);
    const restored = frame.window.document.querySelector('#chatMessages .message.user .message-files');
    expect(restored.textContent).toBe('Files: plan.pdf');
    frame.window.askQuestion('And the timeline?');
    const [question] = frame.sent('STRANDS_CHAT_REQUEST');
    expect(question.conversationId).toBe('conv-1234-abcd');
    expect(question.attachments).toEqual([{ attachmentId: 'att_fresh', fileName: 'plan.pdf' }]);
    expect(frame.errors).toEqual([]);
    frame.dom.window.close();
  });

  it('drops a file whose time ran out while the page was open', async () => {
    const frame = offered();
    await attach(frame, 'plan.pdf');
    frame.window.eval('attachedFiles[0].attachedAt -= ATTACHMENT_LIFETIME_MS');
    frame.window.askQuestion('What does the plan say?');
    expect(frame.sent('STRANDS_CHAT_REQUEST')[0].attachments).toBeUndefined();
    expect(frame.chips()).toEqual([]);
    expect(JSON.parse(frame.window.sessionStorage.getItem(KEY)).attachments).toBeUndefined();
    frame.dom.window.close();
  });
});
