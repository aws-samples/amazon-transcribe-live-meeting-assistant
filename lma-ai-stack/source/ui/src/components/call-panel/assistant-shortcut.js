/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The meeting page's keyboard shortcut to the assistant: "/" puts the focus in
 * the box where a question to the meeting assistant is typed, opening the Live
 * panel first if it is closed. Not while the focus is in a field or another
 * editable element (where "/" is typed), with Ctrl, Alt or Cmd held, or while a
 * dialog is open over the page. Shift is allowed, as some keyboard layouts
 * need it for "/".
 */

export const ASSISTANT_SHORTCUT_KEY = '/';

const TYPING_TAGS = ['INPUT', 'TEXTAREA', 'SELECT'];
const TYPING_ROLES = ['textbox', 'combobox', 'searchbox'];

/** Whether a key press is the shortcut, for a page whose open dialogs `root` holds. */
export const isAssistantShortcut = (event, root = typeof document === 'undefined' ? null : document) => {
  if (!event || event.defaultPrevented || event.key !== ASSISTANT_SHORTCUT_KEY) return false;
  if (event.altKey || event.ctrlKey || event.metaKey) return false;
  const target = event.target || {};
  const tag = String(target.tagName || '').toUpperCase();
  const role = typeof target.getAttribute === 'function' ? target.getAttribute('role') : null;
  if (TYPING_TAGS.includes(tag) || target.isContentEditable || TYPING_ROLES.includes(role)) return false;
  if (root?.querySelector('[role="dialog"][aria-modal="true"]')) return false;
  return true;
};
