/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useState, useEffect, useRef } from 'react';
import PropTypes from 'prop-types';
import {
  Alert,
  Box,
  Button,
  FormField,
  Input,
  Modal,
  Select,
  SpaceBetween,
  Textarea,
} from '@cloudscape-design/components';
import { generateClient } from '../../api/client-shim';
import { initOAuthFlow } from '../../graphql/mutations';

const client = generateClient();
/**
 * Generic Authentication Configuration Modal
 * Supports multiple auth types: Bearer Token, Custom Headers, OAuth 2.1
 */
const AuthConfigModal = ({ visible, onDismiss, onSubmit, server = null, initialSettings = null }) => {
  const [authType, setAuthType] = useState({ value: 'bearer', label: 'Bearer Token' });
  const [bearerToken, setBearerToken] = useState('');
  const [customHeaders, setCustomHeaders] = useState('{\n  "X-API-Key": "your-key-here"\n}');
  const [envVars, setEnvVars] = useState('{\n  "API_KEY": "your-key-here"\n}');
  const [loading, setLoading] = useState(false);
  const [error, setError] = useState(null);

  // OAuth state
  const [oauthProvider, setOauthProvider] = useState('salesforce');
  const [oauthClientId, setOauthClientId] = useState('');
  const [oauthClientSecret, setOauthClientSecret] = useState('');
  const [oauthScopes, setOauthScopes] = useState('');
  const [oauthAuthUrl, setOauthAuthUrl] = useState('');
  const [oauthTokenUrl, setOauthTokenUrl] = useState('');
  const [isAuthorizingOAuth, setIsAuthorizingOAuth] = useState(false);

  // Determine if this is an HTTP or PyPI server based on transport
  const isHttpServer = server?.transport?.includes('streamable-http') || server?.packageType === 'streamable-http';

  // PKCE utilities - defined before use
  const base64UrlEncode = (buffer) => {
    return btoa(String.fromCharCode(...buffer))
      .replace(/\+/g, '-')
      .replace(/\//g, '_')
      .replace(/=/g, '');
  };

  const generateCodeVerifier = () => {
    const array = new Uint8Array(32);
    crypto.getRandomValues(array);
    return base64UrlEncode(array);
  };

  const generateCodeChallenge = async (verifier) => {
    const encoder = new TextEncoder();
    const data = encoder.encode(verifier);
    const digest = await crypto.subtle.digest('SHA-256', data);
    return base64UrlEncode(new Uint8Array(digest));
  };

  // OAuth provider presets
  const OAUTH_PROVIDERS = {
    salesforce: {
      name: 'Salesforce',
      authorizationUrl: 'https://login.salesforce.com/services/oauth2/authorize',
      tokenUrl: 'https://login.salesforce.com/services/oauth2/token',
      defaultScopes: 'mcp_api refresh_token offline_access',
      instructions:
        'Create a Connected App in Salesforce Setup with OAuth enabled. ' +
        'Enable PKCE and select scopes: mcp_api, refresh_token, offline_access. ' +
        'Activate at least one MCP server under Setup > MCP Servers; the Server ' +
        'URL uses the pattern https://api.salesforce.com/platform/mcp/v1/platform/<server-api-name>.',
    },
    salesforce_sandbox: {
      name: 'Salesforce Sandbox',
      authorizationUrl: 'https://test.salesforce.com/services/oauth2/authorize',
      tokenUrl: 'https://test.salesforce.com/services/oauth2/token',
      defaultScopes: 'mcp_api refresh_token offline_access',
      instructions:
        'Create a Connected App in Salesforce Sandbox Setup with OAuth enabled. ' +
        'Enable PKCE and select scopes: mcp_api, refresh_token, offline_access. ' +
        'Activate at least one MCP server under Setup > MCP Servers; the Server ' +
        'URL uses the pattern https://api.salesforce.com/platform/mcp/v1/platform/<server-api-name>.',
    },
    google: {
      name: 'Google',
      authorizationUrl: 'https://accounts.google.com/o/oauth2/v2/auth',
      tokenUrl: 'https://oauth2.googleapis.com/token',
      defaultScopes: 'openid profile email',
      instructions: 'Create OAuth 2.0 credentials in Google Cloud Console.',
    },
    microsoft: {
      name: 'Microsoft',
      authorizationUrl: 'https://login.microsoftonline.com/common/oauth2/v2.0/authorize',
      tokenUrl: 'https://login.microsoftonline.com/common/oauth2/v2.0/token',
      defaultScopes: 'openid profile email',
      instructions: 'Register an application in Azure AD.',
    },
    custom: {
      name: 'Custom OAuth Provider',
      authorizationUrl: '',
      tokenUrl: '',
      defaultScopes: '',
      instructions: 'Enter your OAuth provider details below.',
    },
  };

  const authTypeOptions = isHttpServer
    ? [
        { value: 'bearer', label: 'Bearer Token' },
        { value: 'custom_headers', label: 'Custom Headers (JSON)' },
        { value: 'oauth2', label: 'OAuth 2.1 with PKCE (User Authorization)' },
        { value: 'oauth_client_credentials', label: 'OAuth Client Credentials (Machine-to-Machine)' },
      ]
    : [
        { value: 'bearer', label: 'Bearer Token' },
        { value: 'env_vars', label: 'Environment Variables (JSON)' },
        { value: 'oauth2', label: 'OAuth 2.1 with PKCE (HTTP servers only)', disabled: true },
        { value: 'oauth_client_credentials', label: 'OAuth Client Credentials (HTTP servers only)', disabled: true },
      ];

  // OAuth settings to put back after the provider's presets are applied: those
  // of an imported server (initialSettings), which the provider effect below
  // would otherwise overwrite with the preset's.
  const prefilledOauth = useRef(null);

  const applyOauthSettings = (oauth) => {
    if (oauth.clientId) setOauthClientId(oauth.clientId);
    if (oauth.authorizationUrl) setOauthAuthUrl(oauth.authorizationUrl);
    if (oauth.tokenUrl) setOauthTokenUrl(oauth.tokenUrl);
    if (Array.isArray(oauth.scopes)) setOauthScopes(oauth.scopes.join(' '));
  };

  // Update OAuth URLs when provider changes
  useEffect(() => {
    if (oauthProvider && OAUTH_PROVIDERS[oauthProvider]) {
      const provider = OAUTH_PROVIDERS[oauthProvider];
      setOauthAuthUrl(provider.authorizationUrl);
      setOauthTokenUrl(provider.tokenUrl);
      setOauthScopes(provider.defaultScopes);
      if (prefilledOauth.current) applyOauthSettings(prefilledOauth.current);
    }
  }, [oauthProvider]);

  // A server imported from an MCP server library: open on the type it needs,
  // with the settings the library kept (header and variable names, OAuth client
  // settings). The credentials themselves are always empty.
  useEffect(() => {
    if (!initialSettings?.authType) return;
    const option = authTypeOptions.find((o) => o.value === initialSettings.authType && !o.disabled);
    if (option) setAuthType(option);
    const names = (values) =>
      JSON.stringify(Object.fromEntries(Object.keys(values || {}).map((name) => [name, ''])), null, 2);
    if (initialSettings.headers && Object.keys(initialSettings.headers).length) {
      setCustomHeaders(names(initialSettings.headers));
    }
    if (initialSettings.env && Object.keys(initialSettings.env).length) {
      // The environment variable editor shares the headers text (see handleSubmit).
      setCustomHeaders(names(initialSettings.env));
    }
    const oauth = initialSettings.oauth || {};
    if (Object.keys(oauth).length) {
      prefilledOauth.current = oauth;
      const provider = OAUTH_PROVIDERS[oauth.provider] ? oauth.provider : 'custom';
      setOauthProvider(provider);
      applyOauthSettings(oauth);
    }
  }, [initialSettings]);

  // OAuth authorization handler
  const handleOAuthAuthorize = async () => {
    setIsAuthorizingOAuth(true);
    setError(null);

    try {
      console.log('handleOAuthAuthorize called with server:', server);
      console.log('server?.id:', server?.id);
      console.log('server?.ServerId:', server?.ServerId);
      console.log('server?.name:', server?.name);
      console.log('server?.serverUrl:', server?.serverUrl);

      // Get server ID - for registry servers use name, for installed servers use ServerId
      const serverId = server?.id || server?.ServerId || server?.name || server?.serverUrl;

      console.log('Computed serverId:', serverId);

      if (!serverId) {
        throw new Error(`Server ID not found. Server object: ${JSON.stringify(server)}`);
      }

      console.log('Using serverId for OAuth:', serverId);

      // Validate inputs
      if (!oauthClientId.trim()) {
        throw new Error('Client ID is required');
      }
      if (!oauthAuthUrl.trim() || !oauthTokenUrl.trim()) {
        throw new Error('Authorization and Token URLs are required');
      }

      // Generate PKCE parameters
      const codeVerifier = generateCodeVerifier();
      const codeChallenge = await generateCodeChallenge(codeVerifier);

      // Store for callback
      sessionStorage.setItem('oauth_code_verifier', codeVerifier);
      sessionStorage.setItem('oauth_server_id', serverId);

      // Initialize OAuth flow
      const response = await client.graphql({
        query: initOAuthFlow,
        variables: {
          input: {
            serverId,
            provider: oauthProvider,
            clientId: oauthClientId.trim(),
            authorizationUrl: oauthAuthUrl.trim(),
            tokenUrl: oauthTokenUrl.trim(),
            scopes: oauthScopes.split(' ').filter((s) => s.trim()),
            codeChallenge,
            serverUrl: server?.serverUrl || server?.url,
            serverName: server?.name || serverId,
          },
        },
      });

      const result = response.data.initOAuthFlow;

      if (!result.success && result.error) {
        throw new Error(result.error);
      }

      const { authorizationUrl, state } = result;

      // Store state for verification
      sessionStorage.setItem('oauth_state', state);

      // Open OAuth authorization in popup
      const width = 600;
      const height = 700;
      const left = window.screenX + (window.outerWidth - width) / 2;
      const top = window.screenY + (window.outerHeight - height) / 2;

      const popup = window.open(
        authorizationUrl,
        'OAuth Authorization',
        `width=${width},height=${height},left=${left},top=${top},resizable=yes,scrollbars=yes`,
      );

      if (!popup) {
        throw new Error('Popup blocked. Please allow popups for this site.');
      }

      // Listen for callback message from popup
      const messageHandler = (event) => {
        if (event.origin !== window.location.origin) return;

        if (event.data.type === 'oauth_success') {
          window.removeEventListener('message', messageHandler);
          setIsAuthorizingOAuth(false);
          onDismiss();
          // Parent component will handle success notification
        } else if (event.data.type === 'oauth_error') {
          window.removeEventListener('message', messageHandler);
          setError(`Authorization failed: ${event.data.error}`);
          setIsAuthorizingOAuth(false);
        }
      };

      window.addEventListener('message', messageHandler);

      // Check if popup was closed
      const checkPopup = setInterval(() => {
        if (popup.closed) {
          clearInterval(checkPopup);
          window.removeEventListener('message', messageHandler);
          if (isAuthorizingOAuth) {
            setIsAuthorizingOAuth(false);
            setError('Authorization cancelled');
          }
        }
      }, 1000);
    } catch (err) {
      setError(`OAuth initialization failed: ${err.message}`);
      setIsAuthorizingOAuth(false);
    }
  };

  const validateCustomHeaders = () => {
    const jsonToValidate =
      authType.value === 'custom_headers' || authType.value === 'env_vars' ? customHeaders : envVars;
    try {
      const parsed = JSON.parse(jsonToValidate);
      if (typeof parsed !== 'object' || Array.isArray(parsed)) {
        return authType.value === 'custom_headers'
          ? 'Headers must be a JSON object'
          : 'Environment variables must be a JSON object';
      }
      return null;
    } catch (e) {
      return `Invalid JSON: ${e.message}`;
    }
  };

  const handleSubmit = async () => {
    setError(null);

    // Validate based on auth type
    if (authType.value === 'bearer') {
      if (!bearerToken.trim()) {
        setError('Bearer token is required');
        return;
      }
    } else if (authType.value === 'custom_headers' || authType.value === 'env_vars') {
      const validationError = validateCustomHeaders();
      if (validationError) {
        setError(validationError);
        return;
      }
    } else if (authType.value === 'oauth_client_credentials') {
      // Validate OAuth Client Credentials
      if (!oauthClientId.trim() || !oauthClientSecret.trim() || !oauthTokenUrl.trim()) {
        setError('Client ID, Client Secret, and Token URL are required');
        return;
      }
    }

    setLoading(true);

    try {
      // Build generic auth config
      const authConfig = {
        authType: authType.value,
      };

      if (authType.value === 'bearer') {
        authConfig.token = bearerToken.trim();
      } else if (authType.value === 'custom_headers') {
        // HTTP servers use headers
        authConfig.headers = JSON.parse(customHeaders);
      } else if (authType.value === 'env_vars') {
        // PyPI servers use environment variables
        authConfig.env = JSON.parse(customHeaders);
      } else if (authType.value === 'oauth_client_credentials') {
        // OAuth Client Credentials - store credentials, tokens will be fetched on first use
        authConfig.oauth = {
          grantType: 'client_credentials',
          clientId: oauthClientId.trim(),
          clientSecret: oauthClientSecret.trim(),
          tokenUrl: oauthTokenUrl.trim(),
          scopes: oauthScopes.split(' ').filter((s) => s.trim()),
        };
      }

      await onSubmit(authConfig);

      // Reset form
      setBearerToken('');
      setCustomHeaders('{\n  "X-API-Key": "your-key-here"\n}');
      setEnvVars('{\n  "API_KEY": "your-key-here"\n}'); // pragma: allowlist secret
      setOauthClientId('');
      setOauthClientSecret('');
      setOauthTokenUrl('');
      setOauthScopes('');
      onDismiss();
    } catch (err) {
      setError(err.message || 'Failed to save credentials');
    } finally {
      setLoading(false);
    }
  };

  const handleCancel = () => {
    setBearerToken('');
    setCustomHeaders('{\n  "X-API-Key": "your-key-here"\n}'); // pragma: allowlist secret
    setEnvVars('{\n  "API_KEY": "your-key-here"\n}'); // pragma: allowlist secret
    setError(null);
    onDismiss();
  };

  return (
    <Modal
      visible={visible}
      onDismiss={handleCancel}
      header={`Authentication Required: ${server?.name || 'MCP Server'}`}
      footer={
        <Box float="right">
          <SpaceBetween direction="horizontal" size="xs">
            <Button onClick={handleCancel} disabled={loading || isAuthorizingOAuth}>
              Cancel
            </Button>
            {authType.value !== 'oauth2' && (
              <Button variant="primary" onClick={handleSubmit} loading={loading} disabled={isAuthorizingOAuth}>
                Install with Credentials
              </Button>
            )}
          </SpaceBetween>
        </Box>
      }
    >
      <SpaceBetween size="m">
        <Alert type="info" header="Credentials Required">
          This MCP server requires authentication to access its tools. Your credentials will be encrypted and stored
          securely in DynamoDB.
        </Alert>

        {error && (
          <Alert type="error" dismissible onDismiss={() => setError(null)}>
            {error}
          </Alert>
        )}

        <FormField label="Authentication Type" description="Choose how to authenticate with this MCP server">
          <Select
            selectedOption={authType}
            onChange={({ detail }) => setAuthType(detail.selectedOption)}
            options={authTypeOptions}
            disabled={loading}
          />
        </FormField>

        {authType.value === 'bearer' && (
          <FormField
            label="Bearer Token"
            description="Enter your API token or access token. Will be sent as: Authorization: Bearer <token>"
          >
            <Input
              value={bearerToken}
              onChange={({ detail }) => setBearerToken(detail.value)}
              placeholder="sk-abc123... or your-api-token"
              type="password"
              disabled={loading}
            />
          </FormField>
        )}

        {authType.value === 'custom_headers' && (
          <FormField
            label="Custom Headers (JSON)"
            description="Provide a JSON object with custom HTTP headers. These will be sent with every request."
            constraintText='Example: {"X-API-Key": "abc123"}'
          >
            <Textarea
              value={customHeaders}
              onChange={({ detail }) => setCustomHeaders(detail.value)}
              placeholder='{\n  "X-API-Key": "your-key-here",\n  "X-Custom-Header": "value"\n}'
              disabled={loading}
              rows={8}
            />
          </FormField>
        )}

        {authType.value === 'env_vars' && (
          <FormField
            label="Environment Variables (JSON)"
            description="Provide a JSON object with environment variables. Passed to the MCP server process."
            constraintText='Example: {"CB_CONNECTION_STRING": "couchbases://..."}'
          >
            <Textarea
              value={customHeaders}
              onChange={({ detail }) => setCustomHeaders(detail.value)}
              placeholder='{\n  "API_KEY": "your-key-here",\n  "DATABASE_URL": "postgres://..."\n}' // pragma: allowlist secret
              disabled={loading}
              rows={8}
            />
          </FormField>
        )}

        {authType.value === 'oauth2' && (
          <>
            <Alert type="info" header="OAuth 2.1 with PKCE">
              OAuth 2.1 provides secure authentication with automatic token refresh. Tokens are encrypted and stored
              securely. You&apos;ll be redirected to authorize access in a popup window.
            </Alert>

            <FormField label="OAuth Provider" description="Select your OAuth provider or choose Custom">
              <Select
                selectedOption={{ value: oauthProvider, label: OAUTH_PROVIDERS[oauthProvider].name }}
                onChange={({ detail }) => setOauthProvider(detail.selectedOption.value)}
                options={Object.entries(OAUTH_PROVIDERS).map(([key, val]) => ({
                  value: key,
                  label: val.name,
                }))}
                disabled={loading || isAuthorizingOAuth}
              />
            </FormField>

            <Alert type="info">{OAUTH_PROVIDERS[oauthProvider].instructions}</Alert>

            <FormField label="Client ID" description="Your OAuth application's client ID (public identifier)">
              <Input
                value={oauthClientId}
                onChange={({ detail }) => setOauthClientId(detail.value)}
                placeholder="Enter client ID"
                disabled={loading || isAuthorizingOAuth}
              />
            </FormField>

            <FormField label="Scopes" description="Space-separated list of OAuth scopes (e.g., 'api refresh_token')">
              <Input
                value={oauthScopes}
                onChange={({ detail }) => setOauthScopes(detail.value)}
                placeholder="api refresh_token"
                disabled={loading || isAuthorizingOAuth}
              />
            </FormField>

            {oauthProvider === 'custom' && (
              <>
                <FormField label="Authorization URL" description="OAuth authorization endpoint">
                  <Input
                    value={oauthAuthUrl}
                    onChange={({ detail }) => setOauthAuthUrl(detail.value)}
                    placeholder="https://provider.com/oauth/authorize"
                    disabled={loading || isAuthorizingOAuth}
                  />
                </FormField>

                <FormField label="Token URL" description="OAuth token endpoint">
                  <Input
                    value={oauthTokenUrl}
                    onChange={({ detail }) => setOauthTokenUrl(detail.value)}
                    placeholder="https://provider.com/oauth/token"
                    disabled={loading || isAuthorizingOAuth}
                  />
                </FormField>
              </>
            )}

            <Box>
              <Button variant="primary" onClick={handleOAuthAuthorize} loading={isAuthorizingOAuth} disabled={loading}>
                {isAuthorizingOAuth ? 'Authorizing...' : 'Authorize with OAuth'}
              </Button>
            </Box>

            <Alert type="warning" header="Important">
              <SpaceBetween size="xs">
                <Box>• Make sure popups are enabled for this site</Box>
                <Box>• You&apos;ll be redirected to the OAuth provider to grant access</Box>
                <Box>• Tokens will be automatically refreshed before expiration</Box>
              </SpaceBetween>
            </Alert>
          </>
        )}

        {authType.value === 'oauth_client_credentials' && (
          <>
            <Alert type="info" header="OAuth Client Credentials">
              OAuth Client Credentials provides machine-to-machine authentication without user authorization. Tokens are
              automatically refreshed before expiration.
            </Alert>

            <FormField label="Client ID" description="Your OAuth application's client ID">
              <Input
                value={oauthClientId}
                onChange={({ detail }) => setOauthClientId(detail.value)}
                placeholder="Enter client ID"
                disabled={loading}
              />
            </FormField>

            <FormField label="Client Secret" description="Your OAuth application's client secret (will be encrypted)">
              <Input
                value={oauthClientSecret}
                onChange={({ detail }) => setOauthClientSecret(detail.value)}
                placeholder="Enter client secret"
                type="password"
                disabled={loading}
              />
            </FormField>

            <FormField label="Token URL" description="OAuth token endpoint">
              <Input
                value={oauthTokenUrl}
                onChange={({ detail }) => setOauthTokenUrl(detail.value)}
                placeholder="https://provider.com/oauth2/token"
                disabled={loading}
              />
            </FormField>

            <FormField label="Scopes (Optional)" description="Space-separated list of OAuth scopes">
              <Input
                value={oauthScopes}
                onChange={({ detail }) => setOauthScopes(detail.value)}
                placeholder="Leave blank if not required"
                disabled={loading}
              />
            </FormField>
          </>
        )}

        {authType.value !== 'oauth2' && authType.value !== 'oauth_client_credentials' && (
          <Alert type="warning" header="Authentication Type Guide">
            <SpaceBetween size="xs">
              <Box>
                <strong>Bearer Token:</strong> For simple API key authentication.{' '}
                {isHttpServer ? 'Sent as Authorization header.' : 'Passed as MCP_API_KEY environment variable.'}
              </Box>
              <Box>
                <strong>Custom Headers:</strong> For HTTP servers requiring multiple HTTP headers. Provide as JSON
                object.
              </Box>
              <Box>
                <strong>Environment Variables:</strong> For PyPI servers requiring multiple environment variables.
                Provide as JSON object.
              </Box>
              <Box>
                <strong>OAuth 2.1:</strong> For services requiring OAuth flow with automatic token refresh (HTTP servers
                only).
              </Box>
            </SpaceBetween>
          </Alert>
        )}

        <Box fontSize="body-s" color="text-body-secondary">
          <strong>Security Note:</strong> Credentials are encrypted using AWS KMS and stored in DynamoDB. They are only
          accessible by the Lambda function that connects to MCP servers.
        </Box>

        {server?.homepage && (
          <Box fontSize="body-s" color="text-body-secondary">
            Need help? Check the{' '}
            <a href={server.homepage} target="_blank" rel="noopener noreferrer">
              server documentation
            </a>{' '}
            for authentication instructions.
          </Box>
        )}
      </SpaceBetween>
    </Modal>
  );
};

AuthConfigModal.propTypes = {
  visible: PropTypes.bool.isRequired,
  onDismiss: PropTypes.func.isRequired,
  onSubmit: PropTypes.func.isRequired,
  server: PropTypes.shape({
    id: PropTypes.string,
    ServerId: PropTypes.string,
    name: PropTypes.string,
    serverUrl: PropTypes.string,
    url: PropTypes.string,
    homepage: PropTypes.string,
    transport: PropTypes.arrayOf(PropTypes.string),
    packageType: PropTypes.string,
  }),
  // The non-credential settings of a server imported from an MCP server
  // library (MCPServer.ImportedAuthSettings): its type, header or variable
  // names, and OAuth client settings.
  initialSettings: PropTypes.shape({
    authType: PropTypes.string,
    headers: PropTypes.objectOf(PropTypes.string),
    env: PropTypes.objectOf(PropTypes.string),
    oauth: PropTypes.shape({
      provider: PropTypes.string,
      clientId: PropTypes.string,
      authorizationUrl: PropTypes.string,
      tokenUrl: PropTypes.string,
      scopes: PropTypes.arrayOf(PropTypes.string),
    }),
  }),
};

export default AuthConfigModal;
