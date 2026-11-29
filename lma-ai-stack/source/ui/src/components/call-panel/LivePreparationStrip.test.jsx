/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The one-line strip that holds the agenda and the checklist while a meeting
 * is live: what each part says, and that a click asks for it to be opened.
 */
import React from 'react';
import { describe, it, expect, vi } from 'vitest';
import { fireEvent, render, screen } from '@testing-library/react';

import LivePreparationStrip, { agendaStripPart, checklistStripPart } from './LivePreparationStrip';
import { COVERED, NOT_COVERED, PARTLY_COVERED } from '../common/agenda';

const ITEMS = ['Sprint goal', 'Stories', 'Risks'];
const CHECKLIST = [
  { ItemId: 'c1', Text: 'Agree the goal', Priority: 'must', Status: 'covered' },
  { ItemId: 'c2', Text: 'Name the dependencies', Priority: 'should', Status: 'open' },
  { ItemId: 'c3', Text: 'Every story has an owner', Priority: 'must', Status: 'partial' },
];

describe('the agenda part', () => {
  it('names the number of items and the first, when no coverage is known', () => {
    expect(agendaStripPart({ items: ITEMS })).toMatchObject({ progress: '3 items', next: '1. Sprint goal' });
    expect(agendaStripPart({ items: ['One'] }).progress).toBe('1 item');
  });

  it('counts the covered items and names the first not covered, from the coverage', () => {
    const part = agendaStripPart({ items: ITEMS, statuses: [COVERED, PARTLY_COVERED, NOT_COVERED] });
    expect(part).toMatchObject({ progress: '1 of 3 covered', next: 'Next: Stories' });
    expect(agendaStripPart({ items: ITEMS, statuses: [COVERED, COVERED, COVERED] }).next).toBe('All covered');
  });

  it('ignores coverage that does not pair a status with each item', () => {
    expect(agendaStripPart({ items: ITEMS, statuses: [COVERED] }).progress).toBe('3 items');
  });

  it('offers to add an agenda only to a viewer who can change it', () => {
    expect(agendaStripPart({ items: [], canChange: true })).toMatchObject({ progress: 'None', next: 'Add an agenda' });
    expect(agendaStripPart({ items: [], canChange: false }).next).toBe('');
  });
});

describe('the checklist part', () => {
  it('counts the covered items and names the next "must" item still open or partly covered', () => {
    expect(checklistStripPart({ items: CHECKLIST })).toMatchObject({
      progress: '1 of 3 covered',
      next: 'Next: Every story has an owner',
    });
  });

  it('falls back to the first open item of any priority, and says when all are done', () => {
    expect(checklistStripPart({ items: CHECKLIST.slice(0, 2) }).next).toBe('Next: Name the dependencies');
    const done = CHECKLIST.map((item) => ({ ...item, Status: item.ItemId === 'c2' ? 'deferred' : 'covered' }));
    expect(checklistStripPart({ items: done })).toMatchObject({ progress: '2 of 3 covered', next: 'All done' });
  });
});

describe('the strip', () => {
  it('shows each part as one button that asks for it to be opened', () => {
    const onOpen = vi.fn();
    render(
      <LivePreparationStrip
        parts={[agendaStripPart({ items: ITEMS }), checklistStripPart({ items: CHECKLIST })]}
        onOpen={onOpen}
      />,
    );
    const checklist = screen.getByRole('button', { name: /^Checklist: 1 of 3 covered/ });
    expect(checklist.getAttribute('aria-expanded')).toBe('false');
    fireEvent.click(checklist);
    expect(onOpen).toHaveBeenCalledWith('checklist');
    fireEvent.click(screen.getByRole('button', { name: /^Agenda: 3 items/ }));
    expect(onOpen).toHaveBeenLastCalledWith('agenda');
  });

  it('renders nothing without parts', () => {
    const { container } = render(<LivePreparationStrip parts={[]} onOpen={() => undefined} />);
    expect(container.firstChild).toBeNull();
  });
});
