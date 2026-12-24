/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * A meeting's live guidance status (meetingGuidanceStatus): the checks it runs
 * and where they come from, and when a run last read the meeting. Read when the
 * meeting or `refreshKey` changes and, while `active` (the meeting is in
 * progress with live guidance on), again every STATUS_REFRESH_MS, so the Live
 * panel can say how long ago guidance last read the meeting. Each read is two
 * database reads and no model call. See docs/live-guidance.md.
 */
import { useCallback, useEffect, useRef, useState } from 'react';
import { ConsoleLogger } from 'aws-amplify/utils';
import { generateClient } from '../api/client-shim';

import meetingGuidanceStatus from '../graphql/queries/meetingGuidanceStatus';

const logger = new ConsoleLogger('useGuidanceStatus');

export const STATUS_REFRESH_MS = 45000;

export const defaultLoadStatus = async (callId) => {
  const client = generateClient();
  const response = await client.graphql({ query: meetingGuidanceStatus, variables: { CallId: callId } });
  return response?.data?.meetingGuidanceStatus || null;
};

const useGuidanceStatus = (callId, { active = false, refreshKey = '', loadStatus = defaultLoadStatus } = {}) => {
  const [status, setStatus] = useState(null);
  const latest = useRef(0);

  const refresh = useCallback(async () => {
    if (!callId) return;
    latest.current += 1;
    const request = latest.current;
    try {
      const result = await loadStatus(callId);
      if (request === latest.current) setStatus(result);
    } catch (err) {
      // The status only words the feed's empty state; without it the feed says
      // what it said before, so a failed read is logged and kept quiet.
      logger.warn('could not read the live guidance status', err);
    }
  }, [callId, loadStatus]);

  useEffect(() => {
    setStatus(null);
  }, [callId]);

  useEffect(() => {
    refresh();
  }, [refresh, refreshKey]);

  useEffect(() => {
    if (!active || !callId) return undefined;
    const timer = setInterval(refresh, STATUS_REFRESH_MS);
    return () => clearInterval(timer);
  }, [active, callId, refresh]);

  return { status, refresh };
};

export default useGuidanceStatus;
