/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Live panel's status line: what is running for the meeting, in one line.
 * The active playbook, the whiteboards and whether the assistant keeps them up
 * to date, whether live guidance is on, and the meeting's estimated cost so
 * far. A part with nothing to say is left out.
 *
 * Each part but the cost opens its control in place, in a small popover under
 * the line (`renderControl`), so a meeting can be run without leaving the
 * panel: Escape, a click elsewhere or moving the focus away closes it, and
 * Escape and the popover's own actions put the focus back on its part. The
 * cost leads to its estimate on the Details tab (`onSelect`). Which part is
 * open is the page's (`openId`, `onOpenChange`). What a change made from a
 * popover did (a playbook applied) is said in a line under the parts
 * (`notice`), which fades, rather than in a popover over the guidance; the
 * page clears it and puts the focus back on the part (`focusRequest`).
 */
import React, { useEffect, useRef } from 'react';
import PropTypes from 'prop-types';

const FOCUSABLE = 'button:not([disabled]), [href], input:not([disabled]), [tabindex]:not([tabindex="-1"])';

/**
 * The parts of the line, from the meeting: `{ id, text, label, key, live, control }`,
 * in order. `updatingBoards` counts the whiteboards the assistant keeps up to
 * date while the meeting is in progress; `boards` all of them. A part with
 * `control` opens a popover. `canChoosePlaybook` and `canChangeBoards` add the
 * part that offers a choice where there is nothing yet to name.
 */
export const statusParts = ({
  playbookName,
  canChoosePlaybook = false,
  boards,
  updatingBoards,
  boardsAssistantOn = false,
  canChangeBoards = false,
  guidanceEnabled,
  isLive,
  costText,
}) => {
  const parts = [];
  if (playbookName) {
    parts.push({
      id: 'playbook',
      key: 'Playbook',
      text: playbookName,
      label: `Playbook: ${playbookName}`,
      control: true,
    });
  } else if (isLive && canChoosePlaybook) {
    parts.push({ id: 'playbook', text: 'No playbook', label: 'No playbook: choose one', control: true });
  }
  if (updatingBoards > 0) {
    const text = `${updatingBoards} whiteboard${updatingBoards === 1 ? '' : 's'}, assistant on`;
    parts.push({ id: 'whiteboards', text, label: text, live: true, control: true });
  } else if (boards > 0) {
    const text = `${boards} whiteboard${boards === 1 ? '' : 's'}`;
    parts.push({ id: 'whiteboards', text, label: text, control: true });
  } else if (isLive && canChangeBoards) {
    const text = boardsAssistantOn ? 'Whiteboards on' : 'Whiteboards off';
    const label = `The assistant's whiteboard updates are ${boardsAssistantOn ? 'on' : 'off'}`;
    parts.push({ id: 'whiteboards', text, label, control: true });
  }
  // Live guidance runs only while the meeting is in progress.
  if (isLive) {
    const text = guidanceEnabled ? 'Guidance on' : 'Guidance off';
    parts.push({ id: 'guidance', text, label: `Live guidance is ${guidanceEnabled ? 'on' : 'off'}`, control: true });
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

const popoverId = (id) => `live-status-popover-${id}`;

/** The popover of one part: its control, labelled by the part. */
const StatusPopover = ({ part, onClose, children = null }) => {
  const ref = useRef(null);
  // Opened: the focus moves to its first control, so the keyboard is where the choice is.
  useEffect(() => {
    const first = ref.current?.querySelector(`.live-status-popover-body :is(${FOCUSABLE})`);
    (first || ref.current)?.focus();
  }, []);
  return (
    <div
      ref={ref}
      id={popoverId(part.id)}
      className="live-status-popover"
      role="dialog"
      aria-label={part.label}
      tabIndex={-1}
      data-testid={`live-status-popover-${part.id}`}
    >
      <div className="live-status-popover-head">
        <span className="live-status-popover-title">{part.label}</span>
        <button
          type="button"
          className="live-status-popover-close"
          aria-label="Close"
          onClick={() => onClose({ returnFocus: true })}
        >
          ×
        </button>
      </div>
      <div className="live-status-popover-body">{children}</div>
    </div>
  );
};

StatusPopover.propTypes = {
  part: PropTypes.shape({ id: PropTypes.string, label: PropTypes.string }).isRequired,
  onClose: PropTypes.func.isRequired,
  children: PropTypes.node,
};

const LiveStatusLine = ({
  parts,
  onSelect,
  openId = null,
  onOpenChange = () => undefined,
  renderControl = null,
  notice = null,
  focusRequest = null,
}) => {
  const lineRef = useRef(null);
  const triggers = useRef({});
  const open = parts.find((part) => part.id === openId && part.control && renderControl) || null;

  // The page puts the focus back on a part, after a dialog opened from its popover closes.
  useEffect(() => {
    if (focusRequest?.id) triggers.current[focusRequest.id]?.focus();
  }, [focusRequest]);

  // Escape closes the popover wherever the focus is in it, and also when the
  // control that had it was disabled while it saved (a switch being turned),
  // which leaves the focus on the page's body rather than in the line.
  useEffect(() => {
    if (!open) return undefined;
    const onDocumentKeyDown = (event) => {
      if (event.key !== 'Escape' || event.defaultPrevented) return;
      const focused = document.activeElement;
      if (focused && focused !== document.body && !lineRef.current?.contains(focused)) return;
      event.preventDefault();
      event.stopPropagation();
      const trigger = triggers.current[open.id];
      onOpenChange(null);
      trigger?.focus();
    };
    document.addEventListener('keydown', onDocumentKeyDown, true);
    return () => document.removeEventListener('keydown', onDocumentKeyDown, true);
  }, [open, onOpenChange]);

  const close = ({ returnFocus = false } = {}) => {
    const trigger = open ? triggers.current[open.id] : null;
    onOpenChange(null);
    if (returnFocus) trigger?.focus();
  };

  // A click or a tap outside the line and its popover closes it, leaving the focus where it went.
  useEffect(() => {
    if (!open) return undefined;
    const onPointerDown = (event) => {
      if (!lineRef.current?.contains(event.target)) onOpenChange(null);
    };
    document.addEventListener('mousedown', onPointerDown);
    document.addEventListener('touchstart', onPointerDown);
    return () => {
      document.removeEventListener('mousedown', onPointerDown);
      document.removeEventListener('touchstart', onPointerDown);
    };
  }, [open, onOpenChange]);

  if (!parts.length) return null;

  const onKeyDown = (event) => {
    if (event.key !== 'Escape' || !open) return;
    // The popover takes Escape for itself: the Live panel stays open.
    event.preventDefault();
    event.stopPropagation();
    close({ returnFocus: true });
  };
  const onBlur = (event) => {
    // The focus moved out of the line and its popover (Tab past its last control).
    if (open && event.relatedTarget && !lineRef.current?.contains(event.relatedTarget)) onOpenChange(null);
  };

  return (
    // The handlers only listen for Escape and the focus leaving, from the line's own buttons and popover.
    // eslint-disable-next-line jsx-a11y/no-static-element-interactions
    <div className="live-status" data-testid="live-status" ref={lineRef} onKeyDown={onKeyDown} onBlur={onBlur}>
      {parts.map((part, index) => {
        const opens = part.control && renderControl;
        const expanded = Boolean(opens) && open?.id === part.id;
        return (
          <React.Fragment key={part.id}>
            {index > 0 && (
              <span className="live-status-sep" aria-hidden="true">
                ·
              </span>
            )}
            <button
              type="button"
              ref={(element) => {
                triggers.current[part.id] = element;
              }}
              className={`live-status-part${part.live ? ' live-status-part-live' : ''}${
                expanded ? ' live-status-part-open' : ''
              }`}
              data-part={part.id}
              title={part.label}
              aria-haspopup={opens ? 'dialog' : undefined}
              aria-expanded={opens ? expanded : undefined}
              aria-controls={expanded ? popoverId(part.id) : undefined}
              onClick={() => {
                if (!opens) onSelect(part.id);
                else onOpenChange(expanded ? null : part.id);
              }}
            >
              {part.key && <span className="live-status-key">{part.key} </span>}
              {part.text}
            </button>
          </React.Fragment>
        );
      })}
      {open && (
        <StatusPopover part={open} onClose={close}>
          {renderControl(open.id, { close })}
        </StatusPopover>
      )}
      {notice?.text && (
        <div
          // A new notice is a new line, so its fading starts again.
          key={notice.at || notice.text}
          className={`live-status-notice live-status-notice-${notice.type || 'success'}`}
          role="status"
          data-testid="live-status-notice"
        >
          {notice.text}
        </div>
      )}
    </div>
  );
};

LiveStatusLine.propTypes = {
  parts: PropTypes.arrayOf(
    PropTypes.shape({
      id: PropTypes.string.isRequired,
      text: PropTypes.string.isRequired,
      label: PropTypes.string,
      key: PropTypes.string,
      live: PropTypes.bool,
      control: PropTypes.bool,
    }),
  ).isRequired,
  onSelect: PropTypes.func.isRequired,
  openId: PropTypes.string,
  onOpenChange: PropTypes.func,
  renderControl: PropTypes.func,
  /** A line under the parts saying what a change made from a popover did: `{ type, text }`. */
  notice: PropTypes.shape({ type: PropTypes.string, text: PropTypes.string, at: PropTypes.number }),
  /** `{ id, at }`: puts the focus on that part, each time it changes. */
  focusRequest: PropTypes.shape({ id: PropTypes.string, at: PropTypes.number }),
};

export default LiveStatusLine;
