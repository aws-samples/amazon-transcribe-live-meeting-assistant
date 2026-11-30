/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import { useEffect, useMemo, useRef, useState } from 'react';
import useAppContext from '../contexts/app';
import useVpAlerts from '../contexts/vp-alerts';

const logger = new ConsoleLogger('useNotifications');

const dismissedInitialNotificationsStorageKey = 'dismissedInitialNotifications';
const initialNotifications = [
  {
    type: 'info',
    content: 'Welcome to Live Meeting Assistant',
    dismissible: true,
    dismissLabel: 'Dismiss message',
    id: 'welcome-1',
  },
];

/**
 * The items for a page's AppLayout `notifications` Flashbar: the signed-in
 * user's Virtual Participant alerts (VpAlertsContext), then the welcome
 * message and any error the page reported. Every global banner goes through
 * here, so each is shown in the layout's notifications slot, below the top
 * navigation, rather than over it.
 *
 * `welcome: false` leaves the welcome message out (a meeting's page, where the
 * room it takes is the transcript's on a laptop); it is neither shown nor
 * recorded as seen there, so the next page that allows it shows it.
 */
const initialNotificationIds = initialNotifications.map((n) => n.id);

const useNotifications = ({ welcome = true } = {}) => {
  const { errorMessage, setErrorMessage } = useAppContext();
  const vpAlerts = useVpAlerts();

  const [notifications, setNotifications] = useState([]);
  // Dismissed during this visit, for a browser whose storage cannot record it.
  const dismissedThisVisit = useRef([]);

  useEffect(() => {
    // sets initial notifications and persists state of dismissed notifications in local storage
    if (!welcome) return;

    const getDissmissedNotificationIdsFromStorage = () => {
      let dismissedInitialNotificationIds = [];
      try {
        const dismissedStored = JSON.parse(localStorage.getItem(dismissedInitialNotificationsStorageKey) || '[]');
        if (!Array.isArray(dismissedStored)) {
          logger.warn('invalid format of dismisssed notifications from local storage');
        } else {
          dismissedInitialNotificationIds = dismissedStored;
        }
      } catch {
        logger.warn('failed to parse dismisssed notifications from local storage');
        return [];
      }

      return dismissedInitialNotificationIds;
    };

    const dismissedInitialNotificationIds = getDissmissedNotificationIdsFromStorage();
    const initialNotificationsNotDismissed = initialNotifications.filter(
      (n) => !dismissedInitialNotificationIds.includes(n.id) && !dismissedThisVisit.current.includes(n.id),
    );

    const notificationIds = notifications.map((n) => n.id);
    // prettier-ignore
    if (
      // all have been dismissed
      !initialNotificationsNotDismissed.length
      // all area already in the notifications state
      || initialNotificationsNotDismissed.every((n) => notificationIds.includes(n.id))
    ) {
      return;
    }

    // Shown on the first visit only. Recorded as seen as soon as it is shown,
    // not only when it is dismissed: a welcome that comes back on every page
    // and every visit until somebody finds its close button is noise, and it
    // sits above the page content it pushes down. It stays for the rest of this
    // visit until dismissed.
    const seenIds = getDissmissedNotificationIdsFromStorage();
    const unseenIds = initialNotificationsNotDismissed.map((n) => n.id).filter((nId) => !seenIds.includes(nId));
    if (unseenIds.length) {
      try {
        localStorage.setItem(dismissedInitialNotificationsStorageKey, JSON.stringify([...seenIds, ...unseenIds]));
      } catch {
        logger.warn('failed to record the initial notifications as seen');
      }
    }

    // add dismiss handler to notifications
    const initialNotificationsToShow = initialNotificationsNotDismissed.map((n) => ({
      ...n,
      onDismiss: () => {
        dismissedThisVisit.current = [...dismissedThisVisit.current, n.id];
        setNotifications((current) => current.filter((i) => i.id !== n.id));
        const storedIds = getDissmissedNotificationIdsFromStorage().filter((i) => i !== n.id);
        try {
          localStorage.setItem(dismissedInitialNotificationsStorageKey, JSON.stringify([...storedIds, n.id]));
        } catch {
          logger.warn('failed to record the dismissed notification');
        }
      },
    }));

    setNotifications((current) => [...initialNotificationsToShow, ...current]);
  }, [notifications, welcome]);

  useEffect(() => {
    // adds error messages to notifications
    const id = performance.now();
    const maxSameError = 3;
    const maxSameErrorInMs = 2000;

    if (!errorMessage) {
      return;
    }

    // limit the number of same error
    const sameErrorMessage = notifications.filter((i) => i.content === errorMessage);
    if (sameErrorMessage.lenth > maxSameError) {
      return;
    }
    // limit the number of errors within a time range
    const sameErrorInMs = sameErrorMessage.filter((i) => id - i.id > maxSameErrorInMs);
    if (sameErrorInMs.length) {
      return;
    }

    logger.debug('setting error notification', errorMessage);

    const errorNotification = {
      type: 'error',
      content: errorMessage,
      dismissible: true,
      dismissLabel: 'Dismiss message',
      id,
      onDismiss: () => {
        setNotifications((current) => current.filter((i) => i.id !== id));
      },
    };
    setNotifications((current) => [...current, errorNotification]);
    setErrorMessage('');
  }, [errorMessage, notifications]);

  // A welcome already shown on another page is hidden, not dropped, on a page that leaves it out.
  return useMemo(
    () => [
      ...vpAlerts,
      ...(welcome ? notifications : notifications.filter((n) => !initialNotificationIds.includes(n.id))),
    ],
    [vpAlerts, notifications, welcome],
  );
};

/**
 * Whether the layout's notifications should stay in view while the page
 * scrolls: true while a Virtual Participant alert is up, since one may be
 * waiting on the user (a CAPTCHA, a sign-in). AppLayout keeps sticky
 * notifications below the header named by `headerSelector`.
 */
export const useStickyNotifications = () => useVpAlerts().length > 0;

export default useNotifications;
