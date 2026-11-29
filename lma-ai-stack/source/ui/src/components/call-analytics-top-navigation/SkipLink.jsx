/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * "Skip to main content": the first thing the keyboard reaches on every page,
 * shown only while it has the focus, which moves the focus past the top and
 * side navigation to the page's content. The application's addresses are in
 * the URL's fragment (HashRouter), so it is a button that moves the focus, not
 * a link to an anchor, which would change the page shown.
 */
import React from 'react';

import './SkipLink.css';

/** Where the page's content starts: the layout's main region, else the page's first heading. */
export const mainContent = (root = document) =>
  root.querySelector('main') ||
  [...root.querySelectorAll('h1, h2')].find((heading) => !heading.closest('#top-navigation')) ||
  null;

export const skipToMainContent = (root = document) => {
  const target = mainContent(root);
  if (!target) return false;
  if (!target.hasAttribute('tabindex')) target.setAttribute('tabindex', '-1');
  target.focus();
  return true;
};

const SkipLink = () => (
  <button type="button" className="lma-skip-link" onClick={() => skipToMainContent()}>
    Skip to main content
  </button>
);

export default SkipLink;
