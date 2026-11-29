/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/**
 * Live guidance for one meeting, on the Live tab: the switch that turns it on
 * or off, muting it for yourself, the checks it runs (the meeting's
 * playbook's, or the default checks of a meeting without one), the Digest so
 * far button, and, for an Admin, the deployment's settings. The
 * guidance itself arrives in the meeting page's Live panel, for the meeting's
 * owner and the users it is shared with; it is never posted to the meeting
 * chat or spoken. See docs/live-guidance.md.
 */
import React, { useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Checkbox,
  Container,
  Header,
  Link,
  SpaceBetween,
  Toggle,
} from '@cloudscape-design/components';
import { GUIDANCE_CATEGORY } from '../meeting-notifications/notification-views';
import { DEFAULT_GUIDANCE_CHECKS, checkLabel } from '../meeting-playbooks/playbook-model';
import { CONFIGURATION_PATH } from '../../routes/constants';

/* eslint-disable react/prop-types */

export const DIGEST_FAILED_MESSAGE =
  'The digest took too long or failed. It may still appear in the Live panel; try again in a minute.';
const DESCRIPTION =
  'Offers guidance in the Live panel while the meeting is in progress. ' +
  'Each run is a model call billed to this meeting.';
export const DIGEST_PUBLISHED_MESSAGE = 'The digest was published to the Live panel.';
/** The Configuration page's section that holds the deployment's live guidance settings. */
export const GUIDANCE_SETTINGS_HREF = `#${CONFIGURATION_PATH}?section=meeting_assist`;
export const MUTE_HINT = 'Muting changes only what you see; live guidance and its cost go on.';

/** Why the switch cannot be used, or '' when it can. */
export const toggleReason = ({ readOnly, isLive }) => {
  if (readOnly) return 'You may not change this meeting.';
  if (!isLive) return 'Live guidance runs only while the meeting is in progress.';
  return '';
};

/** "Checks from the Sprint planning playbook: …", or '' when the playbook names none. */
export const playbookChecksText = (playbook) => {
  const checks = playbook?.Guidance?.Checks || [];
  if (!playbook?.SkillId || !checks.length) return '';
  const name = playbook.DisplayName || playbook.Name;
  return `Checks from the ${name} playbook: ${checks.map(checkLabel).join(', ')}.`;
};

/**
 * The checks the meeting's live guidance runs: its playbook's, or, without one,
 * the default checks. `status` is the meeting's live guidance status
 * (meetingGuidanceStatus), which names them as the analyzer runs them (fact
 * checks and lookups included when they are on); until it is read, the
 * playbook's or the default list.
 */
export const guidanceChecksText = (playbook, status = null) => {
  const fromPlaybook = playbookChecksText(playbook);
  if (status?.ChecksFrom === 'playbook' || (!status && fromPlaybook)) return fromPlaybook;
  const checks = (status?.Checks?.length ? status.Checks : DEFAULT_GUIDANCE_CHECKS).map(checkLabel).join(', ');
  if (playbook?.SkillId) {
    const name = playbook.DisplayName || playbook.Name;
    return `The ${name} playbook names no live guidance checks, so the default checks run: ${checks}.`;
  }
  return `No playbook, so the default checks run: ${checks}.`;
};

/**
 * Muting guidance for the signed-in user, on this meeting and on every
 * meeting: `notifications` is the Live panel's view of the meeting's
 * notifications (livePanelView).
 */
export const GuidanceMute = ({ notifications, everywhere = true }) => {
  if (!notifications?.muteHere) return null;
  const here = (notifications.mutedHere || []).includes(GUIDANCE_CATEGORY);
  const all = (notifications.mutedEverywhere || []).includes(GUIDANCE_CATEGORY);
  return (
    <SpaceBetween size="xxs">
      <Checkbox
        checked={here}
        onChange={({ detail }) =>
          (detail.checked ? notifications.muteHere : notifications.unmuteHere)(GUIDANCE_CATEGORY)
        }
      >
        Mute it for me on this meeting
      </Checkbox>
      {everywhere && (
        <Checkbox
          checked={all}
          onChange={({ detail }) =>
            (detail.checked ? notifications.muteEverywhere : notifications.unmuteEverywhere)(GUIDANCE_CATEGORY)
          }
        >
          Mute it for me on every meeting
        </Checkbox>
      )}
      <Box variant="small" color="text-body-secondary">
        {MUTE_HINT}
      </Box>
    </SpaceBetween>
  );
};

/**
 * The switch, with its save and its error. Used by the panel and by the Live
 * panel's status line, so both behave alike.
 */
export const useGuidanceToggle = (onToggle) => {
  const [saving, setSaving] = useState(false);
  const [error, setError] = useState(null);
  const toggle = async (checked) => {
    setSaving(true);
    setError(null);
    try {
      const result = await onToggle(checked);
      if (!result?.ok) setError(result?.message || 'Live guidance could not be changed.');
    } finally {
      setSaving(false);
    }
  };
  return { saving, error, setError, toggle };
};

const LiveGuidancePanel = ({
  item,
  readOnly = false,
  isLive = false,
  onToggle,
  onRequestDigest,
  notifications = null,
  playbook = null,
  status = null,
  isAdmin = false,
}) => {
  const { saving, error, setError, toggle } = useGuidanceToggle(onToggle);
  const [digesting, setDigesting] = useState(false);
  const [notice, setNotice] = useState(null);

  // Left out for a viewer who can change nothing here, unless guidance is on.
  if ((readOnly || (!onToggle && !onRequestDigest)) && item.guidanceEnabled !== true) return null;

  const enabled = item.guidanceEnabled === true;
  const toggleDisabled = readOnly || !onToggle || !isLive || saving;
  const reason = toggleReason({ readOnly, isLive });
  const checks = guidanceChecksText(playbook, status);

  const digest = async () => {
    setDigesting(true);
    setNotice(null);
    try {
      const result = await onRequestDigest();
      if (result?.Success) setNotice({ type: 'success', text: DIGEST_PUBLISHED_MESSAGE });
      else if (result?.Failed || !result?.Message) setNotice({ type: 'warning', text: DIGEST_FAILED_MESSAGE });
      else setNotice({ type: 'error', text: result.Message });
    } finally {
      setDigesting(false);
    }
  };

  return (
    <Container
      data-testid="live-guidance-panel"
      header={
        <Header
          variant="h2"
          actions={
            onRequestDigest ? (
              <Button onClick={digest} loading={digesting} disabled={readOnly}>
                Digest so far
              </Button>
            ) : undefined
          }
          description={DESCRIPTION}
        >
          Live guidance
        </Header>
      }
    >
      <SpaceBetween size="s">
        <Toggle checked={enabled} disabled={toggleDisabled} onChange={({ detail }) => toggle(detail.checked)}>
          {enabled ? 'On for this meeting' : 'Off for this meeting'}
        </Toggle>
        {reason && (
          <Box variant="small" color="text-body-secondary">
            {reason}
          </Box>
        )}
        {checks && (
          <Box variant="small" color="text-body-secondary" data-testid="live-guidance-checks">
            {checks}
          </Box>
        )}
        <GuidanceMute notifications={notifications} />
        {isAdmin && (
          <Box variant="small">
            <Link href={GUIDANCE_SETTINGS_HREF} data-testid="live-guidance-settings-link">
              Live guidance settings for the deployment
            </Link>{' '}
            (Configuration, Meeting Assistant)
          </Box>
        )}
        {error && (
          <Alert type="error" dismissible onDismiss={() => setError(null)}>
            {error}
          </Alert>
        )}
        {notice && (
          <Alert type={notice.type} dismissible onDismiss={() => setNotice(null)}>
            {notice.text}
          </Alert>
        )}
      </SpaceBetween>
    </Container>
  );
};

export default LiveGuidancePanel;
