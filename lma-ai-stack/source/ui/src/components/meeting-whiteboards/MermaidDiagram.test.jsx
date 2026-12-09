/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A diagram is drawn by Mermaid in strict mode and inserted only after
 * DOMPurify; one outside the subset, or one Mermaid cannot draw, is shown as
 * its source.
 */
import { readFileSync } from 'fs';
import { join } from 'path';
import React from 'react';
import { afterEach, describe, expect, it, vi } from 'vitest';
import { act, render, screen } from '@testing-library/react';

const mermaid = vi.hoisted(() => ({ initialize: vi.fn(), render: vi.fn() }));
// The sanitizer stands in for DOMPurify: what the page inserts is its answer,
// never what Mermaid returned.
const SANITIZED = '<svg><g>drawn</g></svg>';
const purify = vi.hoisted(() => ({ sanitize: vi.fn() }));

vi.mock('mermaid', () => ({ default: mermaid }));
vi.mock('dompurify', () => ({ default: purify }));

// eslint-disable-next-line import/first
import MermaidDiagram, { SCROLL_NOTE } from './MermaidDiagram';

afterEach(() => {
  mermaid.render.mockReset();
});

describe('MermaidDiagram', () => {
  it('draws a diagram in strict mode with SVG text labels, and sanitizes what Mermaid returns', async () => {
    const raw = '<svg><g>drawn</g><foreignObject>raw</foreignObject></svg>';
    mermaid.render.mockResolvedValue({ svg: raw });
    purify.sanitize.mockReturnValue(SANITIZED);
    render(<MermaidDiagram text={'flowchart TD\n  a-->b'} />);
    const drawn = await screen.findByTestId('whiteboard-diagram');
    expect(purify.sanitize.mock.calls[0][0]).toBe(raw);
    expect(drawn.innerHTML).toBe(SANITIZED);
    // Labels as SVG text: HTML labels sit in <foreignObject>, which the SVG
    // sanitizer removes, leaving a flowchart or mind map with no labels.
    expect(mermaid.initialize).toHaveBeenCalledWith({
      startOnLoad: false,
      securityLevel: 'strict',
      htmlLabels: false,
      flowchart: { htmlLabels: false },
      // A diagram that cannot be drawn throws rather than drawing an error picture.
      suppressErrorRendering: true,
      // Edge labels on an opaque background the colour of a light panel, so the
      // arrow stops at the label rather than running through its text.
      themeVariables: { edgeLabelBackground: '#ffffff' },
      themeCSS: '.edgeLabel rect { opacity: 1 !important; }',
    });
    expect(purify.sanitize).toHaveBeenCalled();
    expect(purify.sanitize.mock.calls[0][1]).toEqual({
      USE_PROFILES: { svg: true, svgFilters: true },
      FORBID_TAGS: ['image', 'feImage', 'a'],
    });
  });

  it('never draws a diagram that holds a metadata block', () => {
    render(<MermaidDiagram text={'flowchart TD\n  A@{ img: "https://example.com/a.png" }'} />);
    expect(screen.getByText(/metadata/)).toBeTruthy();
    expect(mermaid.render).not.toHaveBeenCalled();
  });

  it('shows the source of a diagram Mermaid cannot draw', async () => {
    mermaid.render.mockRejectedValue(new Error('Parse error'));
    render(<MermaidDiagram text={'flowchart TD\n  a-->'} />);
    expect(await screen.findByText(/could not be drawn/)).toBeTruthy();
    expect(screen.getByText(/a-->/)).toBeTruthy();
  });

  it('draws a flowchart that fails as written with its node and edge labels quoted', async () => {
    // Stands in for Mermaid 12: an unquoted label with punctuation does not parse.
    mermaid.render.mockImplementation(async (id, source) => {
      if (source.includes('[Registry (draft)]')) throw new Error('Parse error');
      return { svg: '<svg/>' };
    });
    purify.sanitize.mockReturnValue(SANITIZED);
    render(<MermaidDiagram text={'flowchart LR\n  A[Registry (draft)] -->|reads| B'} />);
    await screen.findByTestId('whiteboard-diagram');
    expect(mermaid.render).toHaveBeenCalledTimes(2);
    expect(mermaid.render.mock.calls[1][1]).toBe('flowchart LR\n  A["Registry (draft)"] -->|"reads"| B');
    // The second drawing goes through the same sanitizing.
    expect(purify.sanitize.mock.calls.at(-1)).toEqual([
      '<svg/>',
      expect.objectContaining({ FORBID_TAGS: ['image', 'feImage', 'a'] }),
    ]);
  });

  it('shows the source as written when the quoted flowchart cannot be drawn either', async () => {
    mermaid.render.mockRejectedValue(new Error('Parse error'));
    render(<MermaidDiagram text={'flowchart LR\n  A[Registry (draft)] --> B'} />);
    expect(await screen.findByText(/could not be drawn/)).toBeTruthy();
    expect(mermaid.render).toHaveBeenCalledTimes(2);
    expect(screen.getByText(/A\[Registry \(draft\)\] --> B/)).toBeTruthy();
  });

  it('tries a diagram that is not a flowchart only once', async () => {
    mermaid.render.mockRejectedValue(new Error('Parse error'));
    render(<MermaidDiagram text={'sequenceDiagram\n  A->>B: hi (x'} />);
    expect(await screen.findByText(/could not be drawn/)).toBeTruthy();
    expect(mermaid.render).toHaveBeenCalledTimes(1);
  });

  it('leaves nothing of a diagram that failed at the foot of the page', async () => {
    // Mermaid draws in an element of its own on the page, d<id>, and a failed
    // diagram's picture stays there unless it is removed.
    mermaid.render.mockImplementation(async (id) => {
      const leftover = document.createElement('div');
      leftover.id = `d${id}`;
      leftover.textContent = 'Syntax error in text';
      document.body.appendChild(leftover);
      throw new Error('Parse error');
    });
    render(<MermaidDiagram text={'flowchart TD\n  a-->'} />);
    expect(await screen.findByText(/could not be drawn/)).toBeTruthy();
    expect(document.body.textContent).not.toContain('Syntax error in text');
    expect(document.querySelector('[id^="dwb-diagram-"]')).toBeNull();
  });

  it('never draws a diagram outside the subset, and says why', () => {
    render(<MermaidDiagram text={'flowchart TD\n  click a call x()'} />);
    expect(screen.getByText(/click handlers/)).toBeTruthy();
    expect(mermaid.render).not.toHaveBeenCalled();
  });

  it('draws a Gantt chart once its panel is laid out, at its width, and again when it changes', async () => {
    const observers = [];
    vi.stubGlobal(
      'ResizeObserver',
      class {
        constructor(callback) {
          this.callback = callback;
          observers.push(this);
        }

        observe() {
          this.observing = true;
        }

        disconnect() {
          this.observing = false;
        }
      },
    );
    mermaid.render.mockResolvedValue({ svg: '<svg/>' });
    purify.sanitize.mockReturnValue(SANITIZED);
    render(<MermaidDiagram text={'gantt\n  Task :t1, 2026-12-01, 3d'} />);
    // A tab that is not shown has no width yet: nothing is drawn.
    await new Promise((done) => {
      setTimeout(done, 10);
    });
    expect(mermaid.render).not.toHaveBeenCalled();
    act(() => observers[0].callback([{ contentRect: { width: 815 } }]));
    await screen.findByTestId('whiteboard-diagram');
    expect(mermaid.render.mock.calls[0][1]).toMatch(/"useWidth":800/);
    act(() => observers[0].callback([{ contentRect: { width: 1210 } }]));
    await vi.waitFor(() => expect(mermaid.render.mock.calls.at(-1)[1]).toMatch(/"useWidth":1200/));
    vi.unstubAllGlobals();
  });

  describe('a diagram wider than its panel', () => {
    const widths = (scrollWidth, clientWidth) => {
      vi.spyOn(HTMLElement.prototype, 'scrollWidth', 'get').mockReturnValue(scrollWidth);
      vi.spyOn(HTMLElement.prototype, 'clientWidth', 'get').mockReturnValue(clientWidth);
    };

    afterEach(() => vi.restoreAllMocks());

    it('scrolls sideways with its scrollbar shown, says so, and can be scrolled from the keyboard', async () => {
      // jsdom lays nothing out: the widths stand in for a drawing wider than its panel.
      widths(1761, 858);
      mermaid.render.mockResolvedValue({ svg: '<svg viewBox="0 0 2070 400"/>' });
      purify.sanitize.mockReturnValue('<svg viewBox="0 0 2070 400"/>');
      render(<MermaidDiagram text={'flowchart LR\n  a-->b'} />);
      const drawn = await screen.findByTestId('whiteboard-diagram');
      await screen.findByText(SCROLL_NOTE);
      expect(drawn.classList.contains('whiteboard-diagram-scrolls')).toBe(true);
      expect(drawn.getAttribute('tabindex')).toBe('0');
      expect(drawn.getAttribute('role')).toBe('region');
      expect(drawn.getAttribute('aria-label')).toMatch(/scrolls sideways/);
      // Drawn at no less than 85% of its own width, not shrunk to the panel.
      expect(drawn.style.getPropertyValue('--whiteboard-diagram-least-width')).toBe('1760px');
    });

    it('says nothing of scrolling for a diagram that fits', async () => {
      widths(600, 858);
      mermaid.render.mockResolvedValue({ svg: '<svg viewBox="0 0 600 400"/>' });
      purify.sanitize.mockReturnValue('<svg viewBox="0 0 600 400"/>');
      render(<MermaidDiagram text={'flowchart LR\n  a-->b'} />);
      const drawn = await screen.findByTestId('whiteboard-diagram');
      expect(screen.queryByText(SCROLL_NOTE)).toBeNull();
      expect(drawn.classList.contains('whiteboard-diagram-scrolls')).toBe(false);
      expect(drawn.getAttribute('tabindex')).toBeNull();
    });
  });

  it('keeps the scrollbar of a wide diagram always shown, in the light and dark themes', () => {
    // jsdom applies no scrollbar styles; the rules are read from the style sheet.
    const css = readFileSync(join(__dirname, 'WhiteboardsTab.css'), 'utf8');
    expect(css).toMatch(/\.whiteboard-diagram-scrolls::-webkit-scrollbar\s*\{\s*height: 10px;/);
    expect(css).toMatch(/\.whiteboard-diagram-scrolls::-webkit-scrollbar-thumb\s*\{\s*background: #8c8c94;/);
    expect(css).toMatch(/\.awsui-dark-mode \.whiteboard-diagram-scrolls::-webkit-scrollbar-track/);
    expect(css).toMatch(/scrollbar-color: #8c8c94 #f3f3f7;/);
    expect(css).toMatch(/\.whiteboard-diagram\s*\{\s*overflow-x: auto;/);
  });

  it('says when there is no diagram yet', () => {
    render(<MermaidDiagram text="" />);
    expect(screen.getByText('No diagram yet.')).toBeTruthy();
  });
});
