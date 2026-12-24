/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { fetchAuthSession } from 'aws-amplify/auth';
import awsExports from '../aws-exports';
import runtimeEnv from '../runtime-env';

/**
 * Verifies the tokens an embedding page passes to an embed in token mode
 * (`authMode=token`, the LMA_AUTH and LMA_AUTH_REFRESH messages).
 *
 * The embed runs as the user signed in to it. Token mode adds that the
 * embedding page must show it holds a current sign-in of that same user to this
 * deployment: the access token must be one Amazon Cognito accepts (GetUser,
 * which checks its signature, expiry and revocation), issued by this
 * deployment's user pool to the web UI's app client, for the signed-in user;
 * the ID token must name the same user, pool and app client.
 */

// The partition's domain suffix (AWS::URLSuffix), in the runtime
// configuration as VITE_AWS_URL_SUFFIX; amazonaws.com when it is not set.
export const URL_SUFFIX = runtimeEnv.VITE_AWS_URL_SUFFIX || 'amazonaws.com';

export const TOKEN_REFUSAL = 'The tokens are not a current sign-in to LMA of the user signed in to this embed';

const payloadOf = (jwt) => {
  const parts = typeof jwt === 'string' ? jwt.split('.') : [];
  if (parts.length !== 3) return null;
  try {
    const base64 = parts[1].replace(/-/g, '+').replace(/_/g, '/');
    return JSON.parse(atob(base64.padEnd(base64.length + ((4 - (base64.length % 4)) % 4), '=')));
  } catch {
    return null;
  }
};

/** Amazon Cognito's GetUser for an access token: its attributes, or an error when Cognito refuses the token. */
export const cognitoGetUser = async (region, accessToken, urlSuffix = URL_SUFFIX) => {
  const response = await fetch(`https://cognito-idp.${region}.${urlSuffix}/`, {
    method: 'POST',
    headers: {
      'Content-Type': 'application/x-amz-json-1.1',
      'X-Amz-Target': 'AWSCognitoIdentityProviderService.GetUser',
    },
    body: JSON.stringify({ AccessToken: accessToken }),
  });
  if (!response.ok) throw new Error(`GetUser answered ${response.status}`);
  return response.json();
};

/** The Cognito sub of the user signed in to the web UI, or null. */
export const signedInSub = async () => {
  const session = await fetchAuthSession();
  return session?.tokens?.accessToken?.payload?.sub || null;
};

/**
 * Resolves when the tokens verify, and rejects with TOKEN_REFUSAL otherwise.
 *
 * @param {{idToken: string, accessToken: string}} tokens
 * @param {object} [deployment] - Overrides, for tests; each defaults to the web UI's own.
 */
export const verifyEmbedTokens = async (
  { idToken, accessToken } = {},
  {
    region = awsExports.aws_cognito_region,
    urlSuffix = URL_SUFFIX,
    userPoolId = awsExports.aws_user_pools_id,
    clientId = awsExports.aws_user_pools_web_client_id,
    getUser = cognitoGetUser,
    currentSub = signedInSub,
    now = Date.now,
  } = {},
) => {
  const refuse = (reason) => {
    const error = new Error(TOKEN_REFUSAL);
    error.reason = reason;
    throw error;
  };
  if (!region || !userPoolId || !clientId) refuse('the web UI has no user pool configuration');
  const issuer = `https://cognito-idp.${region}.${urlSuffix}/${userPoolId}`;
  const access = payloadOf(accessToken);
  const id = payloadOf(idToken);
  if (!access || !id) refuse('a token is missing or is not a JWT');
  const nowSeconds = now() / 1000;
  if (access.token_use !== 'access' || access.client_id !== clientId || access.iss !== issuer) {
    refuse('the access token is not for this deployment');
  }
  if (id.token_use !== 'id' || id.aud !== clientId || id.iss !== issuer || id.sub !== access.sub) {
    refuse('the ID token does not match the access token');
  }
  if (!(access.exp > nowSeconds) || !(id.exp > nowSeconds)) refuse('a token has expired');

  let user;
  try {
    user = await getUser(region, accessToken, urlSuffix);
  } catch (err) {
    refuse(`Amazon Cognito refused the access token (${err.message})`);
  }
  const sub = (user?.UserAttributes || []).find((a) => a.Name === 'sub')?.Value;
  if (!sub || sub !== access.sub) refuse('Amazon Cognito names another user for the access token');
  if ((await currentSub()) !== sub) refuse('the tokens are not for the user signed in to the embed');
};

export default verifyEmbedTokens;
