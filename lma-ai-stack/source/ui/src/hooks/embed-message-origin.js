/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The origins an embed exchanges postMessage messages with.
 *
 * The deployment decides which origins may be trusted: the web UI's own origin,
 * and the origins in the stack parameter AllowedEmbedOrigins, which the UI
 * build receives as VITE_ALLOWED_EMBED_ORIGINS (the same list the response
 * headers policy names in frame-ancestors, where `https://*.example.com`
 * matches every subdomain of example.com). The embed's `allowedOrigins` query
 * parameter only chooses among those: an origin in it that the deployment does
 * not list is ignored. With no trusted origin left in the parameter, or no
 * parameter, the embed exchanges messages with its own origin only.
 */

/** The origins and wildcard patterns of AllowedEmbedOrigins, as the UI was built with them. */
export const configuredEmbedOrigins = () =>
  (import.meta.env.VITE_ALLOWED_EMBED_ORIGINS || '')
    .split(',')
    .map((s) => s.trim())
    .filter(Boolean);

const WILDCARD = 'https://*.';

/** The origin an https origin string (no path, query or credentials) names, or null. */
const canonicalOrigin = (text) => {
  try {
    const url = new URL(text);
    const bare = url.pathname === '/' && !url.search && !url.hash && !url.username && !url.password;
    return url.protocol === 'https:' && bare ? url.origin : null;
  } catch {
    return null;
  }
};

/**
 * Whether `origin` (as a MessageEvent reports it) is one AllowedEmbedOrigins lists.
 *
 * @param {string} origin
 * @param {string[]} configured - AllowedEmbedOrigins entries
 * @returns {boolean}
 */
export const isConfiguredEmbedOrigin = (origin, configured = configuredEmbedOrigins()) => {
  let url;
  try {
    url = new URL(origin);
  } catch {
    return false;
  }
  if (url.protocol !== 'https:' || url.origin !== origin) return false;
  return configured.some((entry) => {
    if (!entry.startsWith(WILDCARD)) return canonicalOrigin(entry) === origin;
    // https://*.<rest>[:port]: any host ending in .<rest>, on the same port.
    const pattern = canonicalOrigin(`https://wildcard.${entry.slice(WILDCARD.length)}`);
    if (!pattern) return false;
    const patternUrl = new URL(pattern);
    const rest = patternUrl.hostname.slice('wildcard.'.length);
    return url.port === patternUrl.port && url.hostname.endsWith(`.${rest}`);
  });
};

/**
 * The origins an embed accepts messages from, the first of which its events
 * are sent to: those in the `allowedOrigins` query parameter that the deployment
 * trusts, or the embed's own origin when none is.
 *
 * @param {string[]} allowedOrigins - The embed's `allowedOrigins` query parameter, split
 * @param {string[]} configured - AllowedEmbedOrigins entries
 * @returns {string[]}
 */
export const embedMessageOrigins = (allowedOrigins = [], configured = configuredEmbedOrigins()) => {
  const own = window.location.origin;
  const trusted = allowedOrigins.filter((origin) => origin === own || isConfiguredEmbedOrigin(origin, configured));
  return trusted.length > 0 ? trusted : [own];
};

/**
 * Whether a `message` event comes from an origin the embed accepts.
 *
 * @param {MessageEvent} event
 * @param {string[]} allowedOrigins - The embed's `allowedOrigins` query parameter, split
 * @param {string[]} configured - AllowedEmbedOrigins entries
 * @returns {boolean}
 */
export const isAcceptedEmbedMessage = (event, allowedOrigins = [], configured = configuredEmbedOrigins()) =>
  embedMessageOrigins(allowedOrigins, configured).includes(event.origin);
