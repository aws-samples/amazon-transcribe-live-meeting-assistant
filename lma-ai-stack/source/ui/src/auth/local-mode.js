/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Whether this page is the web UI of a local deployment of LMA
 * (docs/local-deployment.md): one user on this machine, signed in by the local
 * server instead of Amazon Cognito. The local server's runtime-config.json sets
 * VITE_LMA_LOCAL_MODE; a stack's never does.
 */
import { getEnv } from '../runtime-env';

export const isLocalMode = () => getEnv('VITE_LMA_LOCAL_MODE') === 'true';

/** The settings a stack keeps in its SSM parameter, from runtime-config.json. */
export const localSettings = () => {
  try {
    const parsed = JSON.parse(getEnv('VITE_LMA_LOCAL_SETTINGS') || '{}');
    return parsed && typeof parsed === 'object' ? parsed : {};
  } catch {
    return {};
  }
};
