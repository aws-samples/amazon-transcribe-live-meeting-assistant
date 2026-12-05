/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import { useState, useEffect, useCallback, useRef } from 'react';
import { embedMessageOrigins, isAcceptedEmbedMessage } from './embed-message-origin';
import { verifyEmbedTokens } from './embed-token-verify';

const logger = new ConsoleLogger('usePostMessageAuth');

/**
 * Hook that listens for authentication tokens via the postMessage Web API.
 * This enables parent applications to pass Cognito tokens to the LMA embed iframe.
 *
 * Message protocol:
 * - Parent → iframe: { type: 'LMA_AUTH', idToken, accessToken, refreshToken }
 * - Parent → iframe: { type: 'LMA_AUTH_REFRESH', idToken, accessToken, refreshToken }
 * - iframe → Parent: { type: 'LMA_AUTH_SUCCESS' }
 * - iframe → Parent: { type: 'LMA_AUTH_ERROR', error: '...' }
 *
 * Messages are taken only from the origins embedMessageOrigins allows, and the
 * tokens must verify (see embed-token-verify.js) before the embed is shown.
 *
 * @param {Object} options
 * @param {boolean} options.enabled - Whether to listen for postMessage auth
 * @param {string[]} options.allowedOrigins - The embed's allowedOrigins query parameter, split
 * @param {Function} options.verifyTokens - Resolves when the tokens verify (for tests)
 * @returns {{ isAuthenticated, isWaiting, error, tokens }}
 */
const usePostMessageAuth = ({ enabled = false, allowedOrigins = [], verifyTokens = verifyEmbedTokens } = {}) => {
  const [isAuthenticated, setIsAuthenticated] = useState(false);
  const [isWaiting, setIsWaiting] = useState(enabled);
  const [error, setError] = useState(null);
  const [tokens, setTokens] = useState(null);
  const tokensRef = useRef(null);
  // Each LMA_AUTH or LMA_AUTH_REFRESH gets the next number; only the latest
  // message's verification may change the state, whichever finishes last.
  const latestRef = useRef(0);

  const getTargetOrigin = useCallback(() => embedMessageOrigins(allowedOrigins)[0], [allowedOrigins]);

  const sendToParent = useCallback(
    (message) => {
      try {
        const targetOrigin = getTargetOrigin();
        if (window.parent && window.parent !== window) {
          window.parent.postMessage(message, targetOrigin);
        }
        if (window.opener) {
          window.opener.postMessage(message, targetOrigin);
        }
      } catch (err) {
        logger.warn('Failed to send message to parent:', err);
      }
    },
    [getTargetOrigin],
  );

  const handleTokens = useCallback(
    async (tokenData) => {
      latestRef.current += 1;
      const request = latestRef.current;
      try {
        logger.info('Received auth tokens via postMessage');

        const { idToken, accessToken, refreshToken } = tokenData;

        if (!idToken || !accessToken) {
          throw new Error('Missing required tokens (idToken and accessToken are required)');
        }
        try {
          await verifyTokens({ idToken, accessToken });
        } catch (err) {
          logger.warn('Refused auth tokens:', err.reason || err.message);
          throw err;
        }
        if (request !== latestRef.current) return;

        // Store tokens for use by components
        const tokenObj = { idToken, accessToken, refreshToken };
        tokensRef.current = tokenObj;
        setTokens(tokenObj);
        setIsAuthenticated(true);
        setIsWaiting(false);
        setError(null);

        sendToParent({ type: 'LMA_AUTH_SUCCESS' });
        logger.info('Authentication via postMessage successful');
      } catch (err) {
        if (request !== latestRef.current) return;
        logger.error('Failed to process auth tokens:', err);
        tokensRef.current = null;
        setTokens(null);
        setIsAuthenticated(false);
        setError(err.message || 'Authentication failed');
        setIsWaiting(false);
        sendToParent({ type: 'LMA_AUTH_ERROR', error: err.message });
      }
    },
    [sendToParent, verifyTokens],
  );

  useEffect(() => {
    if (!enabled) return undefined;

    const handleMessage = (event) => {
      // Accept tokens only from the origins embedMessageOrigins allows.
      if (!isAcceptedEmbedMessage(event, allowedOrigins)) {
        logger.warn(`Rejected postMessage from unauthorized origin: ${event.origin}`);
        return;
      }

      const { data } = event;
      if (!data || !data.type) return;

      switch (data.type) {
        case 'LMA_AUTH':
          handleTokens(data);
          break;

        case 'LMA_AUTH_REFRESH':
          logger.info('Received token refresh via postMessage');
          handleTokens(data);
          break;

        default:
          // Ignore unrelated messages
          break;
      }
    };

    window.addEventListener('message', handleMessage);
    logger.info('PostMessage auth listener active, waiting for tokens...');

    // Notify parent that we're ready to receive tokens
    sendToParent({ type: 'LMA_AUTH_READY' });

    return () => {
      window.removeEventListener('message', handleMessage);
    };
  }, [enabled, allowedOrigins, handleTokens, sendToParent]);

  return {
    isAuthenticated,
    isWaiting,
    error,
    tokens,
    sendToParent,
  };
};

export default usePostMessageAuth;
