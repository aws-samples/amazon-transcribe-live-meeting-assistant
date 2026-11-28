/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { createContext, useContext } from 'react';

/**
 * The open meeting's notifications, as the meetings layout reads them for its
 * Notifications drawer: `{ callId, notifications }`, where `notifications` is
 * what useMeetingNotifications returns. The meeting page's Live panel uses the
 * same copy, so the page reads and subscribes to a meeting's notifications
 * once. Absent outside the meetings layout (an embedded page), where the page
 * reads them itself.
 */
export const MeetingNotificationsContext = createContext(null);

const useMeetingNotificationsContext = () => useContext(MeetingNotificationsContext);

export default useMeetingNotificationsContext;
