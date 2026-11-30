/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React from 'react';
import { describe, it, expect, afterEach } from 'vitest';
import { cleanup, fireEvent, render, screen } from '@testing-library/react';

import SkipLink, { mainContent } from './SkipLink';

afterEach(cleanup);

describe('Skip to main content', () => {
  it("moves the focus to the layout's main region", () => {
    render(
      <>
        <SkipLink />
        <div id="top-navigation">
          <button type="button">Menu</button>
        </div>
        <main>
          <h2>Weekly sync</h2>
        </main>
      </>,
    );
    fireEvent.click(screen.getByRole('button', { name: 'Skip to main content' }));
    expect(document.activeElement).toBe(document.querySelector('main'));
    expect(document.querySelector('main').getAttribute('tabindex')).toBe('-1');
  });

  it("falls back to the page's first heading outside the top navigation", () => {
    render(
      <>
        <div id="top-navigation">
          <h2>Live Meeting Assistant</h2>
        </div>
        <h2>Meetings</h2>
      </>,
    );
    expect(mainContent().textContent).toBe('Meetings');
  });
});
