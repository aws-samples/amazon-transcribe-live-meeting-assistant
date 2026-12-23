/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import runtimeEnv from '../runtime-env';

/**
 * Exposes MCP Server connection info (sourced from CloudFormation outputs
 * and written to the runtime configuration under VITE_* names at deploy time).
 *
 * These values let the UI surface everything a user needs to connect an
 * external MCP client (Claude Desktop, Amazon Quick Suite, custom agents)
 * to LMA's hosted MCP server — without having to dig through CloudFormation
 * stack outputs.
 *
 * The MCP app client's secret is not surfaced here: it is a static secret that
 * would ship to every browser, and it is not a stack output either.
 * Administrators read it from Amazon Cognito (cognito-idp:DescribeUserPoolClient;
 * the Hosted MCP access tab shows the command, as does the
 * MCPServerClientSecretCommand stack output).
 */
/** The AWS CLI command that prints the MCP app client's secret, read from Amazon Cognito. */
export const clientSecretCommand = (region, userPoolId, clientId) =>
  `aws cognito-idp describe-user-pool-client --region ${region || '<region>'} ` +
  `--user-pool-id ${userPoolId || '<user-pool-id>'} --client-id ${clientId || '<client-id>'} ` +
  '--query UserPoolClient.ClientSecret --output text';

const useMcpConfig = () => {
  const env = runtimeEnv;

  const enabled = String(env.VITE_ENABLE_MCP_SERVER || '').toLowerCase() === 'true';

  return {
    enabled,
    // REST API Gateway endpoint for API-key-authenticated MCP access.
    apiKeyEndpoint: env.VITE_MCP_SERVER_API_KEY_ENDPOINT || '',
    // Main MCP gateway endpoint (used by OAuth clients).
    mcpServerEndpoint: env.VITE_MCP_SERVER_ENDPOINT || '',
    // OAuth 2.0 (Cognito hosted UI) authorize/token endpoints.
    authorizationUrl: env.VITE_MCP_SERVER_AUTH_URL || '',
    tokenUrl: env.VITE_MCP_SERVER_TOKEN_URL || '',
    // Cognito app client ID for external applications (public).
    clientId: env.VITE_MCP_SERVER_CLIENT_ID || '',
    // Cognito User Pool ID (public, used to build JWKS URL etc).
    userPoolId: env.VITE_MCP_SERVER_USER_POOL_ID || '',
    // Redirect URI users should register in their OAuth provider / client.
    oauthCallbackUrl: env.VITE_OAUTH_CALLBACK_URL || '',
  };
};

export default useMcpConfig;
