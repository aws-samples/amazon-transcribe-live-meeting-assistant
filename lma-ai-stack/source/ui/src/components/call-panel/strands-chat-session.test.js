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

describe('a question longer than the assistant accepts', () => {
  const requests = (frame) =>
    frame.posted.filter(({ message }) => message?.type === 'STRANDS_CHAT_REQUEST').map(({ message }) => message);

  it('is refused in the chat, kept in the composer, and never sent, then or later as history', () => {
    const frame = loadFrame();
    frame.fromPage({ type: 'STRANDS_HOST_FEATURES', conversationKey: KEY });
    const { document } = frame.window;
    const input = document.getElementById('messageInput');
    const limit = frame.window.eval('MAX_QUESTION_CHARS');
    const tooLong = 'q'.repeat(limit + 1);
    input.value = tooLong;
    document.getElementById('sendButton').click();
    expect(requests(frame)).toEqual([]);
    expect(input.value).toBe(tooLong);
    expect(frame.messages().pop()).toEqual(['message error', frame.window.eval('QUESTION_TOO_LONG')]);
    // The next question carries no trace of it.
    input.value = 'q'.repeat(limit);
    document.getElementById('sendButton').click();
    const [sent] = requests(frame);
    expect(sent.message).toHaveLength(limit);
    expect(sent.conversationHistory.map((item) => item.content.length)).toEqual([limit]);
    const saved = JSON.parse(frame.window.sessionStorage.getItem(KEY));
    expect(saved.history.map((item) => item.content.length)).toEqual([limit]);
    expect(frame.errors).toEqual([]);
    frame.dom.window.close();
  });
});

describe("the playbook's quick actions in the row of chat buttons", () => {
  const CONFIG = {
    '1#SUMMARIZE': 'Summarize this meeting',
    '2#ACTIONS': 'What are the action items?',
    '3#TOPICS': 'What topics were discussed?',
  };
  const QUICK = {
    type: 'STRANDS_QUICK_ACTIONS',
    label: 'Sprint planning',
    actions: [
      { label: 'Scope vs capacity', prompt: 'Compare the scope with the capacity.' },
      { label: 'Sprint summary', prompt: 'Summarize the sprint plan.' },
    ],
  };

  // The frame once the page has answered its request for the chat buttons.
  const withButtons = (config = CONFIG) => {
    const frame = loadFrame();
    const request = frame.posted.find(({ message }) => message?.type === 'STRANDS_BUTTON_CONFIG_REQUEST').message;
    frame.fromPage({ type: 'STRANDS_BUTTON_CONFIG_RESPONSE', requestId: request.requestId, success: true, config });
    return new Promise((done) => {
      setTimeout(() => done(frame), 0);
    });
  };
  const row = (frame) => frame.window.document.getElementById('suggestionsContainer');
  const shownButtons = (frame) =>
    [...row(frame).querySelectorAll('.suggestion-button')].filter((b) => !b.hidden).map((b) => b.textContent);
  const chatRequests = (frame) =>
    frame.posted
      .filter(({ message }) => message?.type === 'STRANDS_CHAT_REQUEST')
      .map(({ message }) => message.message);
  // A row `width` pixels wide whose buttons are each 100 pixels wide, the More button 50 and the separator 8.
  const sizeRow = (frame, width) => {
    const element = row(frame);
    Object.defineProperty(element, 'clientWidth', { configurable: true, get: () => width });
    Object.defineProperty(element, 'scrollWidth', {
      configurable: true,
      get: () =>
        [...element.children]
          .filter((child) => !child.hidden)
          .reduce((sum, child) => {
            if (child.id === 'moreButton') return sum + 50;
            return sum + (child.classList.contains('row-separator') ? 8 : 100);
          }, 0),
    });
    frame.window.dispatchEvent(new frame.window.Event('resize'));
  };

  it('are the first buttons of the one row, set apart from the chat buttons', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    const buttons = [...row(frame).querySelectorAll('.suggestion-button')];
    expect(buttons.map((b) => b.textContent)).toEqual([
      'Scope vs capacity',
      'Sprint summary',
      'SUMMARIZE',
      'ACTIONS',
      'TOPICS',
    ]);
    expect(buttons.map((b) => b.classList.contains('quick-action'))).toEqual([true, true, false, false, false]);
    expect(row(frame).querySelector('.row-separator').previousElementSibling.textContent).toBe('Sprint summary');
    expect(buttons[0].title).toBe('Sprint planning: Compare the scope with the capacity.');
    // One row: nothing above the composer but it.
    expect(frame.window.document.querySelectorAll('.suggestions-container')).toHaveLength(1);
    expect(frame.errors).toEqual([]);
    frame.dom.window.close();
  });

  it('send their question when pressed, as a chat button does', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    row(frame).querySelector('.quick-action').click();
    expect(chatRequests(frame)).toEqual(['Compare the scope with the capacity.']);
    frame.dom.window.close();
  });

  // The page's answer to the frame's last chat request: the message id the answer streams under.
  const acceptLastRequest = async (frame, messageId) => {
    const request = frame.posted.filter(({ message }) => message?.type === 'STRANDS_CHAT_REQUEST').pop().message;
    frame.fromPage({
      type: 'STRANDS_CHAT_RESPONSE',
      messageId: request.messageId,
      success: true,
      result: { data: { sendChatMessage: { MessageId: messageId } } },
    });
    await new Promise((done) => {
      setTimeout(done, 0);
    });
  };
  const completeAnswer = (frame, messageId, text) =>
    frame.fromPage({ type: 'STRANDS_TOKEN_MESSAGE', token: { MessageId: messageId, IsComplete: true, Token: text } });
  const rowButtons = (frame) => [...row(frame).querySelectorAll('.suggestion-button')];

  it('are unavailable, with the reason, while an answer is coming, and ask nothing when pressed then', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    const [scope, summary] = rowButtons(frame);
    scope.click();
    expect(rowButtons(frame).every((b) => b.getAttribute('aria-disabled') === 'true')).toBe(true);
    expect(summary.title).toBe('Available when the current answer has finished');
    await acceptLastRequest(frame, 'answer-1');
    // The answer is streaming: a press now is not sent, and not kept for later either.
    frame.fromPage({ type: 'STRANDS_TOKEN_MESSAGE', token: { MessageId: 'answer-1', Token: 'Part', Sequence: 1 } });
    summary.click();
    expect(chatRequests(frame)).toEqual(['Compare the scope with the capacity.']);
    completeAnswer(frame, 'answer-1', 'The answer.');
    expect(rowButtons(frame).some((b) => b.hasAttribute('aria-disabled'))).toBe(false);
    expect(summary.title).toBe('Sprint planning: Summarize the sprint plan.');
    summary.click();
    expect(chatRequests(frame)).toEqual(['Compare the scope with the capacity.', 'Summarize the sprint plan.']);
    frame.dom.window.close();
  });

  it('are unavailable in the More menu too while an answer is coming', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    sizeRow(frame, 160);
    rowButtons(frame)[0].click();
    frame.window.document.getElementById('moreButton').click();
    const items = [...frame.window.document.querySelectorAll('#moreMenu [role="menuitem"]')];
    expect(items.length).toBeGreaterThan(0);
    expect(items.every((item) => item.getAttribute('aria-disabled') === 'true')).toBe(true);
    items[0].click();
    expect(chatRequests(frame)).toHaveLength(1);
    frame.dom.window.close();
  });

  it('are available again when the question fails, or when its answer goes quiet', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    rowButtons(frame)[0].click();
    const request = frame.posted.filter(({ message }) => message?.type === 'STRANDS_CHAT_REQUEST').pop().message;
    frame.fromPage({ type: 'STRANDS_CHAT_RESPONSE', messageId: request.messageId, success: false, error: 'Busy' });
    await new Promise((done) => {
      setTimeout(done, 0);
    });
    expect(rowButtons(frame).some((b) => b.hasAttribute('aria-disabled'))).toBe(false);

    // A stream that never completes: the buttons come back after the idle limit.
    frame.window.answerIdleLimitMs = () => 5;
    rowButtons(frame)[1].click();
    await acceptLastRequest(frame, 'answer-2');
    expect(rowButtons(frame)[0].getAttribute('aria-disabled')).toBe('true');
    await new Promise((done) => {
      setTimeout(done, 30);
    });
    expect(rowButtons(frame).some((b) => b.hasAttribute('aria-disabled'))).toBe(false);
    frame.dom.window.close();
  });

  it('leave a draft in the composer, and what is attached with Ask, for the question they belong to', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    const { document } = frame.window;
    frame.fromPage({ type: 'STRANDS_ASK_WITH_CONTEXT', label: 'Risk: vendor delay', text: 'The vendor may slip.' });
    const input = document.getElementById('messageInput');
    input.value = 'What is the fallback if';
    rowButtons(frame)[0].click();
    expect(chatRequests(frame)).toEqual(['Compare the scope with the capacity.']);
    expect(input.value).toBe('What is the fallback if');
    expect(document.getElementById('askContext').hidden).toBe(false);
    await acceptLastRequest(frame, 'answer-1');
    completeAnswer(frame, 'answer-1', 'The answer.');
    // The draft, sent, goes with what it was asked about.
    input.value = 'What is the fallback if the vendor slips?';
    document.getElementById('sendButton').click();
    const sent = chatRequests(frame)[1];
    expect(sent.startsWith('What is the fallback if the vendor slips?')).toBe(true);
    expect(sent).toContain('Risk: vendor delay');
    expect(input.value).toBe('');
    frame.dom.window.close();
  });

  it('are shown without chat buttons, and are taken away when the page sends none', async () => {
    const frame = await withButtons({});
    frame.fromPage(QUICK);
    expect(shownButtons(frame)).toEqual(['Scope vs capacity', 'Sprint summary']);
    expect(row(frame).querySelector('.row-separator')).toBeNull();
    frame.fromPage({ type: 'STRANDS_QUICK_ACTIONS', label: '', actions: [] });
    // Nothing at all in the row, so it is not shown and the composer keeps its own divider.
    expect(row(frame).childElementCount).toBe(0);
    frame.dom.window.close();
  });

  it('ignore entries that are not a label and a prompt', async () => {
    const frame = await withButtons({});
    frame.fromPage({
      type: 'STRANDS_QUICK_ACTIONS',
      label: 'Retro',
      actions: [{ label: 'Went well' }, { label: 7, prompt: 'x' }, null, { label: 'Next steps', prompt: 'List them.' }],
    });
    expect(shownButtons(frame)).toEqual(['Next steps']);
    frame.dom.window.close();
  });

  it('keep to one line: what does not fit is in the More menu, the chat buttons first', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    const more = frame.window.document.getElementById('moreButton');
    sizeRow(frame, 1000);
    expect(more.hidden).toBe(true);
    expect(shownButtons(frame)).toHaveLength(5);

    // Room for two buttons and More.
    sizeRow(frame, 260);
    expect(more.hidden).toBe(false);
    expect(shownButtons(frame)).toEqual(['Scope vs capacity', 'Sprint summary']);
    expect(row(frame).querySelector('.row-separator').hidden).toBe(true);
    more.click();
    const menu = frame.window.document.getElementById('moreMenu');
    expect(menu.hidden).toBe(false);
    expect(more.getAttribute('aria-expanded')).toBe('true');
    expect([...menu.querySelectorAll('[role="menuitem"]')].map((item) => item.textContent)).toEqual([
      'SUMMARIZE',
      'ACTIONS',
      'TOPICS',
    ]);
    expect(frame.window.document.activeElement.textContent).toBe('SUMMARIZE');
    // A resize that leaves the row's width as it was keeps the menu open.
    frame.window.dispatchEvent(new frame.window.Event('resize'));
    expect(menu.hidden).toBe(false);
    menu.querySelectorAll('[role="menuitem"]')[1].click();
    expect(chatRequests(frame)).toEqual(['What are the action items?']);
    expect(menu.hidden).toBe(true);
    frame.dom.window.close();
  });

  it('list the quick actions under the playbook name in the menu when they do not fit either', async () => {
    const frame = await withButtons();
    frame.fromPage(QUICK);
    sizeRow(frame, 160);
    expect(shownButtons(frame)).toEqual(['Scope vs capacity']);
    frame.window.document.getElementById('moreButton').click();
    const menu = frame.window.document.getElementById('moreMenu');
    expect([...menu.children].map((child) => child.textContent)).toEqual([
      'Sprint planning',
      'Sprint summary',
      '',
      'SUMMARIZE',
      'ACTIONS',
      'TOPICS',
    ]);
    frame.dom.window.close();
  });

  it('close the More menu on Escape without closing the panel', async () => {
    const frame = await withButtons();
    sizeRow(frame, 160);
    const more = frame.window.document.getElementById('moreButton');
    more.click();
    const menu = frame.window.document.getElementById('moreMenu');
    const item = menu.querySelector('[role="menuitem"]');
    item.dispatchEvent(new frame.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    expect(menu.hidden).toBe(true);
    expect(frame.window.document.activeElement).toBe(more);
    expect(frame.posted.some(({ message }) => message?.type === 'STRANDS_ESCAPE')).toBe(false);
    // With the menu closed, Escape closes the panel as before.
    more.dispatchEvent(new frame.window.KeyboardEvent('keydown', { key: 'Escape', bubbles: true, cancelable: true }));
    expect(frame.posted.some(({ message }) => message?.type === 'STRANDS_ESCAPE')).toBe(true);
    frame.dom.window.close();
  });

  it('leave the composer its own divider when the row is empty', () => {
    const css = readFileSync(resolve(PUBLIC, 'css/strands-chat.css'), 'utf8');
    const rules = css.match(/[^{}]*\.input-container\s*\{[^}]*border-top:\s*0[^}]*\}/g) || [];
    expect(rules.length).toBeGreaterThan(0);
    rules.forEach((rule) => {
      const selectors = rule.slice(0, rule.indexOf('{')).split(',');
      selectors
        .filter((selector) => selector.includes('.composer-suggestions'))
        .forEach((selector) => expect(selector).toContain('.composer-suggestions:not(:empty)'));
    });
  });
});
