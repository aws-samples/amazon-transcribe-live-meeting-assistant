/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useEffect, useState } from 'react';

/** Whether the page is in Cloudscape's dark mode (the awsui-dark-mode class on its body). */
export const isDarkPage = () =>
  typeof document !== 'undefined' && Boolean(document.body?.classList.contains('awsui-dark-mode'));

/** Whether the page is dark, re-rendering when the mode changes. */
const useDarkPage = () => {
  const [dark, setDark] = useState(isDarkPage);
  useEffect(() => {
    if (typeof MutationObserver === 'undefined' || !document.body) return undefined;
    const observer = new MutationObserver(() => setDark(isDarkPage()));
    observer.observe(document.body, { attributes: true, attributeFilter: ['class'] });
    return () => observer.disconnect();
  }, []);
  return dark;
};

export default useDarkPage;
