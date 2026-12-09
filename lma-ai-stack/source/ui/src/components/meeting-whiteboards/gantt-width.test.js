/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { describe, expect, it } from 'vitest';

import { ganttLabelLengths, ganttLayout, leastDrawnWidth, sourceToDraw } from './MermaidDiagram';
import { mermaidProblem } from './whiteboard-model';

const directive = (text) => JSON.parse(text.match(/^%%\{init: (.*)\}%%\n/)[1]);

describe('the diagram as it is drawn', () => {
  it('draws a Gantt chart at the width of its panel', () => {
    const chart = 'gantt\n  dateFormat YYYY-MM-DD\n  Task :t1, 2026-12-01, 3d';
    const drawn = sourceToDraw(chart, 812.4);
    expect(drawn.endsWith(`\n${chart}`)).toBe(true);
    expect(directive(drawn).gantt).toMatchObject({ useWidth: 812, useMaxWidth: false });
    // Room for the section names, and dates short enough not to run together.
    expect(directive(drawn).gantt).toMatchObject({ leftPadding: 120, rightPadding: 221, axisFormat: '%d %b' });
    // At least 360 pixels of timeline between the paddings, scrolling in a narrow panel.
    expect(directive(sourceToDraw('%% a note\ngantt\n  Task :t1, 2026-12-01, 3d', 100)).gantt.useWidth).toBe(701);
    expect(directive(sourceToDraw(chart, undefined)).gantt.useWidth).toBe(960);
  });

  it('leaves another diagram as it is, but for the dark theme on a dark page', () => {
    expect(sourceToDraw('flowchart TD\n  a-->b', 800)).toBe('flowchart TD\n  a-->b');
    // On a dark page, edge labels sit on the dark panel's colour (EDGE_LABEL_BACKGROUND).
    expect(directive(sourceToDraw('flowchart TD\n  a-->b', 800, true))).toEqual({
      theme: 'dark',
      themeVariables: { edgeLabelBackground: '#161d26' },
    });
  });

  it('draws a wide diagram at no less than its least scale, to scroll rather than shrink', () => {
    // Mermaid's 16px labels stay at least 13.6px.
    expect(leastDrawnWidth('<svg viewBox="0 0 1800 400"><g/></svg>')).toBe(1530);
    expect(leastDrawnWidth('<svg viewBox="-8 -8 500.5 200">')).toBe(425);
    // A Gantt chart is not scaled down at all.
    expect(leastDrawnWidth('<svg viewBox="0 0 1100 300">', 1)).toBe(1100);
    expect(leastDrawnWidth('<svg width="10">')).toBe(0);
  });

  it('adds the directive only after the source was checked, which may hold none', () => {
    expect(mermaidProblem(sourceToDraw('gantt\n  Task :t1, 2026-12-01, 3d', 800))).toMatch(/directives/);
  });
});

describe('a Gantt chart’s room for its labels', () => {
  // The chart from the UX review: owners as sections, long task labels.
  const plan = [
    'gantt',
    '  title Sprint 42',
    '  dateFormat YYYY-MM-DD',
    '  section Marcus Delaney',
    '  Jobs API pagination ORB-305 (Marcus Delaney) :a1, 2026-12-01, 3d',
    '  Offline job-note sync ORB-311 (Marcus Delaney) :a2, after a1, 7d',
    '  section Sophie Brennan',
    '  Accessibility fixes ORB-322 (Sophie Brennan) :b1, 2026-12-08, 3d',
    '  section Milestones',
    '  Release candidate (Priya Raman) :milestone, m1, 2026-12-12, 0d',
  ].join('\n');

  it('reads the longest section name and task label', () => {
    expect(ganttLabelLengths(plan)).toEqual({ section: 14, task: 46 });
  });

  it('leaves the longest label room to the right of a bar that ends at the last date', () => {
    const { leftPadding, rightPadding, useWidth } = ganttLayout(plan, 700);
    expect(leftPadding).toBeGreaterThanOrEqual(120);
    expect(leftPadding).toBeGreaterThanOrEqual(Math.ceil(14 * 7.2));
    // Mermaid moves a label left of its bar unless end + label + 1.5 x leftPadding fits.
    expect(rightPadding).toBeGreaterThanOrEqual(46 * 7.2 + 1.5 * leftPadding);
    expect(useWidth).toBe(leftPadding + 360 + rightPadding);
    expect(useWidth).toBeGreaterThan(700);
  });

  it('caps the section column and keeps the panel width when it is wide enough', () => {
    const longSection = `gantt\n  section ${'x'.repeat(80)}\n  A :a, 2026-12-01, 1d`;
    expect(ganttLayout(longSection, 1600).leftPadding).toBe(260);
    expect(ganttLayout('gantt\n  A :a, 2026-12-01, 1d', 1600).useWidth).toBe(1600);
  });
});
