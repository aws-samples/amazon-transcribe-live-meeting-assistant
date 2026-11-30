/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, it, expect, afterEach } from 'vitest';

import { isAssistantShortcut } from './assistant-shortcut';

const press = (key, target = document.body, extra = {}) => ({ key, target, defaultPrevented: false, ...extra });

describe('the "/" shortcut to the assistant', () => {
  afterEach(() => {
    document.body.innerHTML = '';
  });

  it('is "/" pressed on the page, with or without Shift', () => {
    expect(isAssistantShortcut(press('/'))).toBe(true);
    expect(isAssistantShortcut(press('/', document.body, { shiftKey: true }))).toBe(true);
    expect(isAssistantShortcut(press('a'))).toBe(false);
    expect(isAssistantShortcut(press('?'))).toBe(false);
  });

  it('is left alone with Ctrl, Alt or Cmd, or when something else took the key', () => {
    ['ctrlKey', 'altKey', 'metaKey'].forEach((modifier) =>
      expect(isAssistantShortcut(press('/', document.body, { [modifier]: true }))).toBe(false),
    );
    expect(isAssistantShortcut(press('/', document.body, { defaultPrevented: true }))).toBe(false);
  });

  it('types "/" in a field or an editable element instead', () => {
    ['input', 'textarea', 'select'].forEach((tag) => {
      const element = document.createElement(tag);
      expect(isAssistantShortcut(press('/', element))).toBe(false);
    });
    const editable = document.createElement('div');
    editable.contentEditable = 'true';
    Object.defineProperty(editable, 'isContentEditable', { value: true });
    expect(isAssistantShortcut(press('/', editable))).toBe(false);
    const combobox = document.createElement('div');
    combobox.setAttribute('role', 'combobox');
    expect(isAssistantShortcut(press('/', combobox))).toBe(false);
  });

  it('is left alone while a dialog is open over the page', () => {
    document.body.innerHTML = '<div role="dialog" aria-modal="true"></div>';
    expect(isAssistantShortcut(press('/'))).toBe(false);
  });
});
