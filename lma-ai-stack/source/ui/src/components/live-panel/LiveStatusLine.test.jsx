/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Live panel's status line: the line under its parts that says what a
 * change made from a popover did, the focus put back on a part, and Escape
 * closing a popover when the focus has fallen to the page's body.
 */
import React, { useState } from 'react';
import PropTypes from 'prop-types';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import LiveStatusLine from './LiveStatusLine';

const PARTS = [
  { id: 'playbook', key: 'Playbook', text: 'Sprint planning', label: 'Playbook: Sprint planning', control: true },
  { id: 'guidance', text: 'Guidance on', label: 'Live guidance is on', control: true },
];

const Line = ({ notice = null, focusRequest = null }) => {
  const [openId, setOpenId] = useState(null);
  return (
    <LiveStatusLine
      parts={PARTS}
      onSelect={vi.fn()}
      openId={openId}
      onOpenChange={setOpenId}
      renderControl={(id) => (
        <button type="button" disabled={id === 'guidance'}>
          {`Control for ${id}`}
        </button>
      )}
      notice={notice}
      focusRequest={focusRequest}
    />
  );
};

Line.propTypes = {
  notice: PropTypes.shape({ type: PropTypes.string, text: PropTypes.string }),
  focusRequest: PropTypes.shape({ id: PropTypes.string, at: PropTypes.number }),
};

describe('the status line', () => {
  it('says what a change made from a popover did in a line under the parts, not in a popover', () => {
    render(<Line notice={{ type: 'success', text: 'Playbook applied. Its whiteboards are on the Live tab.' }} />);
    const notice = screen.getByTestId('live-status-notice');
    expect(notice.getAttribute('role')).toBe('status');
    expect(notice.textContent).toBe('Playbook applied. Its whiteboards are on the Live tab.');
    expect(notice.className).toContain('live-status-notice-success');
    expect(screen.queryByRole('dialog')).toBeNull();
  });

  it('shows no line without a notice', () => {
    render(<Line />);
    expect(screen.queryByTestId('live-status-notice')).toBeNull();
  });

  it('puts the focus on the part the page names', () => {
    const { rerender } = render(<Line />);
    rerender(<Line focusRequest={{ id: 'playbook', at: 1 }} />);
    expect(document.activeElement).toBe(screen.getByRole('button', { name: /Sprint planning/ }));
  });

  it('closes a popover on Escape and returns the focus to its part when the focus is on the page body', () => {
    render(<Line />);
    const part = screen.getByRole('button', { name: 'Guidance on' });
    fireEvent.click(part);
    expect(screen.getByRole('dialog', { name: 'Live guidance is on' })).toBeTruthy();
    // The switch that had the focus was disabled while it saved.
    document.activeElement.blur();
    expect(document.activeElement).toBe(document.body);
    fireEvent.keyDown(document.body, { key: 'Escape' });
    expect(screen.queryByRole('dialog')).toBeNull();
    expect(document.activeElement).toBe(part);
  });

  it('leaves Escape alone when the focus has moved somewhere else on the page', () => {
    render(
      <>
        <Line />
        <input aria-label="Elsewhere" />
      </>,
    );
    fireEvent.click(screen.getByRole('button', { name: /Sprint planning/ }));
    const elsewhere = screen.getByRole('textbox', { name: 'Elsewhere' });
    elsewhere.focus();
    fireEvent.keyDown(elsewhere, { key: 'Escape' });
    expect(document.activeElement).toBe(elsewhere);
  });
});
