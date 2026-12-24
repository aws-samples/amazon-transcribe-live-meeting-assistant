/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable */
// The values come from /runtime-config.json, which the stack writes to the
// web bucket at deploy time (or from .env.local when running locally with Vite).
import runtimeEnv from './runtime-env';

const {
  VITE_USER_POOL_ID,
  VITE_USER_POOL_CLIENT_ID,
  VITE_IDENTITY_POOL_ID,
  VITE_AWS_REGION,
  VITE_LMA_API_URL,
  VITE_LMA_REALTIME_URL,
  VITE_LMA_REALTIME_MODE,
} = runtimeEnv;

const awsmobile = {
  aws_project_region: VITE_AWS_REGION,
  aws_cognito_identity_pool_id: VITE_IDENTITY_POOL_ID,
  aws_cognito_region: VITE_AWS_REGION,
  aws_user_pools_id: VITE_USER_POOL_ID,
  aws_user_pools_web_client_id: VITE_USER_POOL_CLIENT_ID,
  oauth: {},
  aws_cognito_login_mechanisms: ['PREFERRED_USERNAME'],
  aws_cognito_signup_attributes: ['EMAIL'],
  aws_cognito_mfa_configuration: 'OFF',
  aws_cognito_mfa_types: ['SMS'],
  aws_cognito_password_protection_settings: {
    passwordPolicyMinLength: 8,
    passwordPolicyCharacters: [],
  },
  aws_cognito_verification_mechanisms: ['EMAIL'],
};

// The LMA API: the REST API that serves queries and mutations
// (POST <apiBaseUrl>/op/<field>, src/api/rest-client.js) and the realtime
// WebSocket API that delivers subscriptions (src/api/realtime-client.js).
// realtimeMode is "websocket", or "poll" where WebSockets cannot be used (a
// private API endpoint), in which case subscriptions are served by polling.
// Read at call time, since the runtime configuration loads after this module.
export const getApiBaseUrl = () => (runtimeEnv.VITE_LMA_API_URL || '').replace(/\/+$/, '');
export const getRealtimeUrl = () => runtimeEnv.VITE_LMA_REALTIME_URL || '';
export const getRealtimeMode = () => (runtimeEnv.VITE_LMA_REALTIME_MODE === 'poll' ? 'poll' : 'websocket');

export const apiBaseUrl = (VITE_LMA_API_URL || '').replace(/\/+$/, '');
export const realtimeUrl = VITE_LMA_REALTIME_URL || '';
export const realtimeMode = VITE_LMA_REALTIME_MODE === 'poll' ? 'poll' : 'websocket';

export default awsmobile;
