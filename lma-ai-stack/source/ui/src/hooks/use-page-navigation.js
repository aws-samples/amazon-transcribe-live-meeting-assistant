/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Whether the side navigation is open, for an AppLayout's `navigationOpen` and
 * `onNavigationChange`.
 *
 * A meeting's page (`#/calls/<id>`, and a Participant's `#/shared-meetings/<id>`)
 * opens with the side navigation closed, so a laptop's width goes to the
 * transcript and the Live panel. Whether it is open there is the user's own
 * choice from then on, remembered for them in this browser
 * (MEETING_NAV_OPEN_KEY), and is kept apart from every other page, which keeps
 * the application's one open-or-closed state (AppContext) as before.
 */
import useAppContext from '../contexts/app';
import { meetingCallIdOf } from '../components/meeting-notifications/meeting-route';
import { SHARED_MEETINGS_PATH } from '../routes/constants';
import useRememberedChoice from './use-remembered-choice';

export const MEETING_NAV_OPEN_KEY = 'lma-meeting-nav-open';

/** Whether a path is a meeting's own page, where the side navigation starts closed. */
export const isMeetingPage = (pathname) =>
  Boolean(meetingCallIdOf(pathname)) ||
  (typeof pathname === 'string' &&
    pathname.startsWith(`${SHARED_MEETINGS_PATH}/`) &&
    pathname.length > SHARED_MEETINGS_PATH.length + 1);

const usePageNavigation = (pathname) => {
  const { navigationOpen, setNavigationOpen, user } = useAppContext();
  const [meetingOpen, setMeetingOpen] = useRememberedChoice(MEETING_NAV_OPEN_KEY, user?.username, false);
  const onMeeting = isMeetingPage(pathname);
  return {
    navigationOpen: onMeeting ? meetingOpen === true : navigationOpen,
    onNavigationChange: ({ detail }) => (onMeeting ? setMeetingOpen(detail.open) : setNavigationOpen(detail.open)),
  };
};

export default usePageNavigation;
