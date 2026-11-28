/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Live panel's status line: what is running for the meeting, in one line,
 * each part a link to its control on the page. The active playbook, how many
 * whiteboards the assistant is keeping up to date, whether live guidance is on,
 * and the meeting's estimated cost so far. A part with nothing to say is left
 * out.
 */
import React from 'react';
import PropTypes from 'prop-types';

/**
 * The parts of the line, from the meeting: `{ id, text, label }`, in order.
 * `updatingBoards` counts the whiteboards the assistant keeps up to date while
 * the meeting is in progress; `boards` all of them.
 */
export const statusParts = ({ playbookName, boards, updatingBoards, guidanceEnabled, isLive, costText }) => {
  const parts = [];
  if (playbookName) parts.push({ id: 'playbook', text: playbookName, label: `Playbook: ${playbookName}` });
  if (updatingBoards > 0) {
    const text = `${updatingBoards} whiteboard${updatingBoards === 1 ? '' : 's'} updating`;
    parts.push({ id: 'whiteboards', text, label: text, live: true });
  } else if (boards > 0) {
    const text = `${boards} whiteboard${boards === 1 ? '' : 's'}`;
    parts.push({ id: 'whiteboards', text, label: text });
  }
  // Live guidance runs only while the meeting is in progress.
  if (isLive) {
    const text = guidanceEnabled ? 'Guidance on' : 'Guidance off';
    parts.push({ id: 'guidance', text, label: `Live guidance is ${guidanceEnabled ? 'on' : 'off'}` });
  }
  if (costText) {
    parts.push(
      isLive
        ? { id: 'cost', text: `${costText} so far`, label: `Estimated cost so far: ${costText}` }
        : { id: 'cost', text: `Est. ${costText}`, label: `Estimated cost: ${costText}` },
    );
  }
  return parts;
};

const LiveStatusLine = ({ parts, onSelect }) => {
  if (!parts.length) return null;
  return (
    <div className="live-status" data-testid="live-status">
      {parts.map((part, index) => (
        <React.Fragment key={part.id}>
          {index > 0 && (
            <span className="live-status-sep" aria-hidden="true">
              ·
            </span>
          )}
          <button
            type="button"
            className={`live-status-part${part.live ? ' live-status-part-live' : ''}`}
            data-part={part.id}
            title={part.label}
            onClick={() => onSelect(part.id)}
          >
            {part.id === 'playbook' && <span className="live-status-key">Playbook </span>}
            {part.text}
          </button>
        </React.Fragment>
      ))}
    </div>
  );
};

LiveStatusLine.propTypes = {
  parts: PropTypes.arrayOf(
    PropTypes.shape({ id: PropTypes.string.isRequired, text: PropTypes.string.isRequired, label: PropTypes.string }),
  ).isRequired,
  onSelect: PropTypes.func.isRequired,
};

export default LiveStatusLine;
