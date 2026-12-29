import { test } from 'node:test';
import assert from 'node:assert/strict';
import { chooseDialogWindow } from './x11-window.js';

test('uses the focused window when it is a visible browser window', () => {
    assert.equal(chooseDialogWindow('4194311\n', '4194305\n4194311\n4194320\n'), '4194311');
});

test('falls back to the last visible browser window when the focus is elsewhere', () => {
    assert.equal(chooseDialogWindow('483\n', '4194305\n4194320\n'), '4194320');
});

test('treats a focus of None or PointerRoot as no window', () => {
    assert.equal(chooseDialogWindow('1\n', '4194305\n'), '4194305');
    assert.equal(chooseDialogWindow('0', ''), '');
});

test('returns no window when xdotool printed nothing or an error', () => {
    assert.equal(chooseDialogWindow('', ''), '');
    assert.equal(chooseDialogWindow('XGetInputFocus failed', 'Defaulting to search window name'), '');
});
