/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useMemo, useState } from 'react';
import { Routes, Route, useLocation } from 'react-router-dom';
import { AppLayout, Flashbar } from '@cloudscape-design/components';

import { CallsContext } from '../../contexts/calls';

import useNotifications, { useStickyNotifications } from '../../hooks/use-notifications';
import useSplitPanel from '../../hooks/use-split-panel';
import useCallsGraphQlApi from '../../hooks/use-calls-graphql-api';
import useMeetingNotifications from '../../hooks/use-meeting-notifications';
import useNotificationsDrawer from '../../hooks/use-notifications-drawer';
import MeetingNotificationsPanel from '../meeting-notifications/MeetingNotificationsPanel';
import { isMeetingPagePath, meetingCallIdOf } from '../meeting-notifications/meeting-route';
import { drawerView } from '../meeting-notifications/notification-views';
import { MeetingNotificationsContext } from '../../contexts/meeting-notifications';

import CallList from '../call-list';
import CallDetails from '../call-details';
import MeetingsQueryLayout from '../meetings-query-layout';
import { appLayoutLabels } from '../common/labels';

import Navigation from './navigation';
import Breadcrumbs from './breadcrumbs';
import ToolsPanel from './tools-panel';
import layoutDrawerProps from './layout-drawers';
import SplitPanel from './calls-split-panel';

import { loadCachedDateRange } from '../call-list/calls-table-config';

import usePageNavigation from '../../hooks/use-page-navigation';

const CallAnalyticsLayout = () => {
  const location = useLocation();
  // Closed by default on a meeting's page (use-page-navigation.js).
  const navigation = usePageNavigation(location.pathname);

  // No welcome message on a meeting's page: the room is the transcript's.
  const notifications = useNotifications({ welcome: !isMeetingPagePath(location.pathname) });
  const stickyNotifications = useStickyNotifications();
  const [toolsOpen, setToolsOpen] = useState(false);
  const [selectedItems, setSelectedItems] = useState([]);

  // Seed the meeting-list window from any persisted value so a reload
  // honours the user's previous "Last N hours" / custom selection.
  const initialDateRange = loadCachedDateRange();

  const {
    calls,
    callTranscriptPerCallId,
    getCallDetailsFromCallIds,
    isCallsListLoading,
    dateRange,
    setLiveTranscriptCallId,
    setIsCallsListLoading,
    setDateRange,
    sendGetTranscriptSegmentsRequest,
    sendUpdateSpeakerIdentities,
    sendResolveSpeakerNames,
    sendUpdateCallSummary,
    sendRegenerateCallSummary,
    sendUpdateCallAgenda,
    sendDeriveCallAgenda,
    sendUpdateMeetingPreparation,
    sendRequestMeetingDigest,
    totalCallCount,
    totalCallCountTruncated,
  } = useCallsGraphQlApi({ initialDateRange });

  const { splitPanelOpen, onSplitPanelToggle, splitPanelSize, onSplitPanelResize } = useSplitPanel(selectedItems);

  // A meeting's notifications, read once for its page. Guidance is shown in
  // the page's Live panel, which reads it from MeetingNotificationsContext;
  // every other category is in a drawer of its own once the meeting has any
  // (notification-views.js, docs/meeting-notifications.md), beside Help, which
  // is a drawer on every page (see layout-drawers.js).
  const meetingCallId = meetingCallIdOf(location.pathname);
  const meetingNotifications = useMeetingNotifications(meetingCallId);
  const drawerNotifications = drawerView(meetingNotifications);
  const drawer = useNotificationsDrawer({
    callId: meetingCallId,
    liveArrivals: drawerNotifications.liveArrivals,
  });
  const notificationsContextValue = useMemo(
    () => (meetingCallId ? { callId: meetingCallId, notifications: meetingNotifications } : null),
    [meetingCallId, meetingNotifications],
  );
  const drawerProps = layoutDrawerProps({
    drawer,
    showNotifications: Boolean(meetingCallId) && drawerNotifications.items.length > 0,
    visibleCount: drawerNotifications.visible.length,
    notificationsContent: <MeetingNotificationsPanel notifications={drawerNotifications} />,
    toolsContent: <ToolsPanel />,
    toolsOpen,
    setToolsOpen,
  });

  // eslint-disable-next-line react/jsx-no-constructed-context-values
  const callsContextValue = {
    calls,
    callTranscriptPerCallId,
    getCallDetailsFromCallIds,
    isCallsListLoading,
    selectedItems,
    sendGetTranscriptSegmentsRequest,
    sendUpdateSpeakerIdentities,
    sendResolveSpeakerNames,
    sendUpdateCallSummary,
    sendRegenerateCallSummary,
    sendUpdateCallAgenda,
    sendDeriveCallAgenda,
    sendUpdateMeetingPreparation,
    sendRequestMeetingDigest,
    setIsCallsListLoading,
    setLiveTranscriptCallId,
    setDateRange,
    setToolsOpen,
    setSelectedItems,
    dateRange,
    toolsOpen,
    totalCallCount,
    totalCallCountTruncated,
  };

  return (
    <CallsContext.Provider value={callsContextValue}>
      <MeetingNotificationsContext.Provider value={notificationsContextValue}>
        <AppLayout
          headerSelector="#top-navigation"
          navigation={<Navigation />}
          navigationOpen={navigation.navigationOpen}
          onNavigationChange={navigation.onNavigationChange}
          breadcrumbs={<Breadcrumbs />}
          notifications={<Flashbar items={notifications} />}
          stickyNotifications={stickyNotifications}
          // eslint-disable-next-line react/jsx-props-no-spreading
          {...drawerProps}
          splitPanelOpen={splitPanelOpen}
          onSplitPanelToggle={onSplitPanelToggle}
          splitPanelSize={splitPanelSize}
          onSplitPanelResize={onSplitPanelResize}
          splitPanel={<SplitPanel />}
          content={
            <Routes>
              <Route index element={<CallList />} />
              <Route path="query" element={<MeetingsQueryLayout />} />
              <Route path=":callId" element={<CallDetails />} />
            </Routes>
          }
          ariaLabels={appLayoutLabels}
        />
      </MeetingNotificationsContext.Provider>
    </CallsContext.Provider>
  );
};

export default CallAnalyticsLayout;
