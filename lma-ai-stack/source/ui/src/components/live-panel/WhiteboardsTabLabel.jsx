/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Whiteboards tab's label: the number of whiteboards, and a green dot
 * while the assistant keeps any of them up to date in a meeting in progress,
 * which pulses for a moment after it changed one. A dot rather than a word, so
 * the row of tabs still fits beside the Live panel on a laptop's screen; its
 * meaning is in its title and in words for a screen reader.
 */
import React from 'react';
import PropTypes from 'prop-types';
import { whiteboardsTabLabel } from '../call-panel/meeting-tabs';

const WhiteboardsTabLabel = ({ count, updating = false, justUpdated = false }) => (
  <span className="whiteboards-tab-label" data-testid="whiteboards-tab-label">
    {whiteboardsTabLabel(count)}
    {updating && (
      <span
        className={`whiteboards-tab-live${justUpdated ? ' whiteboards-tab-live-just' : ''}`}
        data-testid="whiteboards-tab-live"
        title="The assistant is keeping these whiteboards up to date"
      >
        <span className="whiteboards-tab-live-dot" aria-hidden="true" />
        <span className="meeting-assistant-visually-hidden">
          {justUpdated
            ? ', live, just updated by the assistant'
            : ', live, updated by the assistant as the meeting goes on'}
        </span>
      </span>
    )}
  </span>
);

WhiteboardsTabLabel.propTypes = {
  count: PropTypes.number.isRequired,
  updating: PropTypes.bool,
  justUpdated: PropTypes.bool,
};

export default WhiteboardsTabLabel;
