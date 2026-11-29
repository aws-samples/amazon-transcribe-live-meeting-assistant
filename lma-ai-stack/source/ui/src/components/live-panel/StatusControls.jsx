/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * What each part of the Live panel's status line opens in place (see
 * LiveStatusLine): the meeting's playbook, live guidance and the whiteboards'
 * assistant, each with the same control, rules and checks as on the Live tab,
 * and a link to the Live tab for the rest. `close` closes the popover; given
 * `{ returnFocus: true }` it puts the focus back on its part.
 */
import React, { useState } from 'react';
import { Alert, Box, Button, SpaceBetween, Toggle } from '@cloudscape-design/components';
import { PlaybookActions, PlaybookState } from '../meeting-playbooks/MeetingPlaybookPanel';
import { GuidanceMute, toggleReason, useGuidanceToggle } from '../call-panel/LiveGuidancePanel';

/* eslint-disable react/prop-types */

/** Where the status line opens a dialog from, for useMeetingPlaybook's `onApplied`. */
export const FROM_STATUS = 'status';
export const BOARDS_COST_NOTE = 'Each update is a model call billed to the meeting.';

const LiveTabLink = ({ text, onShow, close }) => (
  <Button
    variant="inline-link"
    onClick={() => {
      close();
      onShow();
    }}
  >
    {text}
  </Button>
);

/** The meeting's playbook: what runs, and for its owner and Admins, choose, change or remove. */
export const PlaybookStatusControl = ({ control, onShowOnTab, close }) => (
  <SpaceBetween size="s">
    <PlaybookState control={control} from={FROM_STATUS} onBeforeOpen={() => close({ returnFocus: true })} />
    <SpaceBetween direction="horizontal" size="xs" alignItems="center">
      <PlaybookActions control={control} from={FROM_STATUS} onBeforeOpen={() => close({ returnFocus: true })} />
      <LiveTabLink text="Show on the Live tab" onShow={onShowOnTab} close={close} />
    </SpaceBetween>
  </SpaceBetween>
);

/** Live guidance: on or off for the meeting, muted or not for you. */
export const GuidanceStatusControl = ({
  enabled,
  isLive,
  readOnly = false,
  onToggle,
  notifications,
  onShowOnTab,
  close,
}) => {
  const { saving, error, toggle } = useGuidanceToggle(onToggle);
  const reason = onToggle ? toggleReason({ readOnly, isLive }) : 'You may not change this meeting.';
  return (
    <SpaceBetween size="s">
      <Toggle
        checked={enabled}
        disabled={Boolean(reason) || saving}
        onChange={({ detail }) => toggle(detail.checked)}
        description={reason || 'Each run is a model call billed to this meeting.'}
      >
        {enabled ? 'On for this meeting' : 'Off for this meeting'}
      </Toggle>
      <GuidanceMute notifications={notifications} everywhere={false} />
      {error && <Alert type="error">{error}</Alert>}
      <LiveTabLink text="Digest, checks and settings on the Live tab" onShow={onShowOnTab} close={close} />
    </SpaceBetween>
  );
};

/** The whiteboards: how many, and the switch that lets the assistant keep them up to date. */
export const WhiteboardsStatusControl = ({
  count,
  assistantOn,
  canChange,
  available,
  isLive,
  onToggle,
  error = null,
  onShowOnTab,
  close,
}) => {
  // Held while a change is saved, so a second click does not send another.
  const [saving, setSaving] = useState(false);
  const toggle = async (checked) => {
    setSaving(true);
    try {
      await onToggle(checked);
    } finally {
      setSaving(false);
    }
  };
  let state = 'No whiteboards yet.';
  if (count > 0) state = `${count} whiteboard${count === 1 ? '' : 's'}.`;
  return (
    <SpaceBetween size="s">
      <Box variant="p">{state}</Box>
      {canChange && available ? (
        <Toggle
          checked={assistantOn}
          disabled={saving}
          onChange={({ detail }) => toggle(detail.checked)}
          description={
            isLive ? BOARDS_COST_NOTE : `The meeting has ended: Update now, on the Live tab, updates them once.`
          }
        >
          Assistant keeps whiteboards updated
        </Toggle>
      ) : (
        <Box variant="small" color="text-body-secondary">
          {assistantOn ? 'The assistant keeps them up to date.' : 'The assistant does not update them.'}
        </Box>
      )}
      {error && <Alert type="error">{error}</Alert>}
      <LiveTabLink text="Open the whiteboards on the Live tab" onShow={onShowOnTab} close={close} />
    </SpaceBetween>
  );
};
