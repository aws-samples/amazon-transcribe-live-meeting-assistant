/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The agenda and the checklist at the top of the Transcript tab while the
 * meeting is live, folded into one line so that the latest transcript lines
 * stay in view on a laptop. Each part says how far the meeting has got and
 * what comes next ("1 of 3 covered · Next: Every story has an owner"); a
 * click opens it in full (AgendaPanel, ChecklistPanel) in place of its part,
 * and folding the full panel puts the part back. Which parts are open is
 * remembered for the user (LIVE_PREPARATION_OPEN_KEY, in CallPanel).
 */
import React from 'react';
import PropTypes from 'prop-types';

import { COVERED } from '../common/agenda';

export const LIVE_PREPARATION_OPEN_KEY = 'lma-live-preparation-open';

const plural = (count, word) => `${count} ${word}${count === 1 ? '' : 's'}`;

/**
 * The agenda's part: its progress, from the summary's coverage when that pairs
 * one line with each item (`statuses`, agendaCoverageStatuses), and otherwise
 * the number of items and the first of them.
 */
export const agendaStripPart = ({ items = [], statuses = null, canChange = false }) => {
  if (!items.length) {
    return {
      id: 'agenda',
      name: 'Agenda',
      progress: 'None',
      next: canChange ? 'Add an agenda' : '',
      label: canChange ? 'Agenda: none. Show it to add one' : 'Agenda: none',
    };
  }
  if (Array.isArray(statuses) && statuses.length === items.length) {
    const covered = statuses.filter((status) => status === COVERED).length;
    const nextIndex = statuses.findIndex((status) => status !== COVERED);
    const next = nextIndex >= 0 ? `Next: ${items[nextIndex]}` : 'All covered';
    const progress = `${covered} of ${items.length} covered`;
    return { id: 'agenda', name: 'Agenda', progress, next, label: `Agenda: ${progress}. ${next}. Show the agenda` };
  }
  const progress = plural(items.length, 'item');
  const next = `1. ${items[0]}`;
  return { id: 'agenda', name: 'Agenda', progress, next, label: `Agenda: ${progress}, ${next}. Show the agenda` };
};

const DONE = new Set(['covered', 'deferred', 'not_applicable']);

/**
 * The checklist's part: how many items are covered, and the next one to
 * cover: the first open or partly covered "must" item, else the first open or
 * partly covered item of any priority.
 */
export const checklistStripPart = ({ items = [], canChange = false }) => {
  if (!items.length) {
    return {
      id: 'checklist',
      name: 'Checklist',
      progress: 'None',
      next: canChange ? 'Add a checklist' : '',
      label: canChange ? 'Checklist: none. Show it to add one' : 'Checklist: none',
    };
  }
  const covered = items.filter((item) => item.Status === 'covered').length;
  const remaining = items.filter((item) => !DONE.has(item.Status));
  const nextItem = remaining.find((item) => item.Priority === 'must') || remaining[0];
  const next = nextItem ? `Next: ${nextItem.Text}` : 'All done';
  const progress = `${covered} of ${items.length} covered`;
  return {
    id: 'checklist',
    name: 'Checklist',
    progress,
    next,
    label: `Checklist: ${progress}. ${next}. Show the checklist`,
  };
};

const LivePreparationStrip = ({ parts, onOpen }) => {
  if (!parts.length) return null;
  return (
    <div className="live-prep-strip" data-testid="live-preparation-strip">
      {parts.map((part) => (
        <button
          key={part.id}
          type="button"
          className="live-prep-part"
          data-part={part.id}
          aria-expanded="false"
          aria-label={part.label}
          title={part.next ? `${part.progress} · ${part.next}` : part.progress}
          onClick={() => onOpen(part.id)}
        >
          <span className="live-prep-caret" aria-hidden="true">
            ▶
          </span>
          <span className="live-prep-name">{part.name}</span>
          <span className="live-prep-progress">{part.progress}</span>
          {part.next && <span className="live-prep-next">{`· ${part.next}`}</span>}
        </button>
      ))}
    </div>
  );
};

LivePreparationStrip.propTypes = {
  parts: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      name: PropTypes.string.isRequired,
      progress: PropTypes.string.isRequired,
      next: PropTypes.string,
      label: PropTypes.string.isRequired,
    }),
  ).isRequired,
  onOpen: PropTypes.func.isRequired,
};

export default LivePreparationStrip;
