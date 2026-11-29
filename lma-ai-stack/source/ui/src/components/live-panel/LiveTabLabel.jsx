/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * The Live tab's label: "Live", and a green dot while the assistant keeps the
 * meeting's whiteboards up to date in a meeting in progress, which pulses for a
 * moment after it changed one. A dot rather than a word, so the row of tabs
 * still fits beside the Live panel on a laptop's screen; its meaning is in its
 * title and in words for a screen reader.
 */
import React from 'react';
import PropTypes from 'prop-types';
import { LIVE_TAB_LABEL } from '../call-panel/meeting-tabs';

const LiveTabLabel = ({ updating = false, justUpdated = false }) => (
  <span className="live-tab-label" data-testid="live-tab-label">
    {LIVE_TAB_LABEL}
    {updating && (
      <span
        className={`live-tab-live${justUpdated ? ' live-tab-live-just' : ''}`}
        data-testid="live-tab-live"
        title="The assistant is keeping the whiteboards up to date"
      >
        <span className="live-tab-live-dot" aria-hidden="true" />
        <span className="meeting-assistant-visually-hidden">
          {justUpdated
            ? ', whiteboards just updated by the assistant'
            : ', whiteboards updated by the assistant as the meeting goes on'}
        </span>
      </span>
    )}
  </span>
);

LiveTabLabel.propTypes = {
  updating: PropTypes.bool,
  justUpdated: PropTypes.bool,
};

export default LiveTabLabel;
