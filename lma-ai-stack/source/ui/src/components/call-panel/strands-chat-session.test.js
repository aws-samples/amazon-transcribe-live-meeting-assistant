/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// @vitest-environment node
/**
 * The chat frame (public/strands-chat.html) on a laptop's screen: one row of
 * chat buttons at the composer and none under the answers, the box kept at the
 * start of the newest answer, and the conversation kept for the browser
 * session under the key the meeting page gives.
 */
import { readFileSync } from 'node:fs';
import { resolve } from 'node:path';
import { JSDOM } from 'jsdom';
import { describe, expect, it } from 'vitest';

const PUBLIC = resolve(__dirname, '../../../public');
const ORIGIN = 'https://lma.example.com';
const KEY = 'lma-chat-conversation:alice:Weekly sync';

const frameHtml = () => {
  const html = readFileSync(resolve(PUBLIC, 'strands-chat.html'), 'utf8');
  const script = readFileSync(resolve(PUBLIC, 'js/strands-chat.js'), 'utf8');
  return html.replace('<script src="js/strands-chat.js"></script>', () => `<script>${script}</script>`);
};

// The frame as the meeting page loads it, with what this tab's sessionStorage already holds.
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
      // js/render-markdown.js is not loaded here: plain text.
      Object.defineProperty(window, 'renderMarkdownSafe', { value: () => null });
      Object.defineProperty(window, 'withKeyframePlaceholders', { value: (text) => text });
      Object.entries(stored).forEach(([key, value]) => window.sessionStorage.setItem(key, value));
    },
  });
  const { window } = dom;
  const fromPage = (data) => window.dispatchEvent(new window.MessageEvent('message', { origin: ORIGIN, data }));
  const messages = () =>
    [...window.document.querySelectorAll('#chatMessages > .message')].map((m) => [m.className, m.textContent]);
  return { dom, window, posted, errors, fromPage, messages };
};

// An answer streamed in and completed.
const answer = (frame, messageId, text) => {
  frame.window.subscribeToTokenStream(messageId);
  frame.fromPage({
    type: 'STRANDS_TOKEN_MESSAGE',
    token: { MessageId: messageId, IsComplete: true, Token: text },
  });
};

describe('the chat buttons', () => {
  const CONFIG = { '1#SUMMARIZE': 'Summarize this meeting', '2#ACTIONS': 'What are the action items?' };

  it('are one row at the composer, and are not repeated under each answer', () => {
    const frame = loadFrame();
    const request = frame.posted.find(({ message }) => message?.type === 'STRANDS_BUTTON_CONFIG_REQUEST').message;
    frame.fromPage({
      type: 'STRANDS_BUTTON_CONFIG_RESPONSE',
      requestId: request.requestId,
      success: true,
      config: CONFIG,
    });
    return new Promise((done) => {
      setTimeout(() => {
        const { document } = frame.window;
        const row = document.getElementById('suggestionsContainer');
        expect(row.closest('#chatMessages')).toBeNull();
        expect(row.nextElementSibling.id).toBe('askContext');
        expect([...row.querySelectorAll('.suggestion-button')].map((b) => b.textContent)).toEqual([
          'SUMMARIZE',
          'ACTIONS',
        ]);
        answer(frame, 'm1', 'The first answer.');
        answer(frame, 'm2', 'The second answer.');
        expect(document.querySelectorAll('#chatMessages .suggestions-container')).toHaveLength(0);
        expect(document.querySelectorAll('.suggestion-button')).toHaveLength(2);
        expect(frame.errors).toEqual([]);
        frame.dom.window.close();
        done();
      }, 0);
    });
  });
});

describe('the newest answer', () => {
  it('keeps the start of a long answer in view rather than its end', () => {
    const frame = loadFrame();
    const { window } = frame;
    const box = window.document.getElementById('chatMessages');
    let scrollTop = 0;
    Object.defineProperty(box, 'scrollTop', {
      get: () => scrollTop,
      set: (value) => {
        scrollTop = value;
      },
    });
    Object.defineProperty(box, 'scrollHeight', { get: () => 2000 });
    Object.defineProperty(box, 'clientHeight', { get: () => 300 });
    box.getBoundingClientRect = () => ({ top: 100 });
    const long = window.document.createElement('div');
    // The answer starts 600 pixels down the box's content, and ends 1400 pixels below that.
    long.getBoundingClientRect = () => ({ top: 100 + 600 - scrollTop });
    window.followAnswer(long);
    expect(scrollTop).toBe(592);
  });

  it('scrolls to the end when the whole answer fits below its start', () => {
    const frame = loadFrame();
    const { window } = frame;
    const box = window.document.getElementById('chatMessages');
    let scrollTop = 0;
    Object.defineProperty(box, 'scrollTop', {
      get: () => scrollTop,
      set: (value) => {
        scrollTop = value;
      },
    });
    Object.defineProperty(box, 'scrollHeight', { get: () => 900 });
    Object.defineProperty(box, 'clientHeight', { get: () => 300 });
    box.getBoundingClientRect = () => ({ top: 100 });
    const short = window.document.createElement('div');
    short.getBoundingClientRect = () => ({ top: 100 + 750 - scrollTop });
    window.followAnswer(short);
    expect(scrollTop).toBe(600);
  });
});

describe('the conversation kept for the browser session', () => {
  it('is saved under the key the page gives, with the history the assistant is sent', () => {
    const frame = loadFrame();
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', pinToWhiteboard: true, conversationKey: KEY });
    frame.window.addMessage('Who owns the launch?', 'user');
    answer(frame, 'm1', 'Ben owns the payments integration.');
    const saved = JSON.parse(frame.window.sessionStorage.getItem(KEY));
    expect(saved.entries).toEqual([
      { role: 'user', text: 'Who owns the launch?' },
      { role: 'assistant', text: 'Ben owns the payments integration.' },
    ]);
    expect(saved.history.map((item) => [item.role, item.content])).toEqual([
      ['user', 'Who owns the launch?'],
      ['assistant', 'Ben owns the payments integration.'],
    ]);
    frame.dom.window.close();
  });

  it('keeps a question in the saved history from the moment it is asked', () => {
    const frame = loadFrame();
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', conversationKey: KEY });
    frame.window.addMessage('Who owns the launch?', 'user');
    const saved = JSON.parse(frame.window.sessionStorage.getItem(KEY));
    expect(saved.history.map((item) => item.content)).toEqual(['Who owns the launch?']);
    frame.dom.window.close();
  });

  it('is shown again when the frame loads with it, with its answer actions, and sent with the next question', () => {
    const stored = {
      [KEY]: JSON.stringify({
        entries: [
          { role: 'user', text: 'Make a timeline', about: 'Guidance: Launch date' },
          { role: 'assistant', text: 'Done: a timeline.', boards: [['wb-1', 'Launch timeline']] },
        ],
        history: [
          { role: 'user', content: 'Make a timeline', timestamp: '2026-11-29T10:00:00Z' },
          { role: 'assistant', content: 'Done: a timeline.', timestamp: '2026-11-29T10:00:05Z' },
        ],
      }),
    };
    const frame = loadFrame(stored);
    frame.fromPage({
      type: 'STRANDS_HOST_FEATURES',
      pinToWhiteboard: true,
      openWhiteboard: true,
      conversationKey: KEY,
    });
    expect(frame.messages().slice(1)).toEqual([
      ['message user', 'Make a timelineAbout: Guidance: Launch date'],
      ['message assistant', 'Done: a timeline.'],
    ]);
    const actions = [...frame.window.document.querySelectorAll('.answer-action')].map((b) => b.textContent);
    expect(actions).toEqual(['Open "Launch timeline"', 'Pin to whiteboard']);
    expect(frame.window.eval('conversationHistory.length')).toBe(2);
    // A second notice from the page does not show it twice.
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', conversationKey: KEY });
    expect(frame.messages()).toHaveLength(3);
    expect(frame.errors).toEqual([]);
    frame.dom.window.close();
  });

  it('is kept for the page only when the page gives no key, and another key is another conversation', () => {
    const frame = loadFrame({ 'lma-chat-conversation:bob:Weekly sync': JSON.stringify({ entries: [] }) });
    frame.window.addMessage('A question', 'user');
    expect(frame.window.sessionStorage.length).toBe(1);
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', conversationKey: KEY });
    expect(frame.messages().slice(1)).toEqual([['message user', 'A question']]);
    frame.dom.window.close();
  });
});
