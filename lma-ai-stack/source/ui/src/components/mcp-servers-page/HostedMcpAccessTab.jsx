/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React from 'react';
import PropTypes from 'prop-types';
import {
  Alert,
  Box,
  Container,
  CopyToClipboard,
  ExpandableSection,
  Header,
  Link,
  SpaceBetween,
} from '@cloudscape-design/components';
import MCPApiKeySection from './MCPApiKeySection';
import useMcpConfig, { clientSecretCommand } from '../../hooks/use-mcp-config';
import awsExports from '../../aws-exports';

/**
 * Renders a small labeled read-only value with an inline copy-to-clipboard.
 * Used to surface CloudFormation-output values that a user needs to paste
 * into an external MCP client config.
 */
const ReadOnlyField = ({ label, value = '', description = '' }) => {
  if (!value) return null;
  return (
    <Box>
      <Box variant="awsui-key-label">{label}</Box>
      {description ? (
        <Box color="text-body-secondary" fontSize="body-s" margin={{ bottom: 'xxs' }}>
          {description}
        </Box>
      ) : null}
      <CopyToClipboard
        copyButtonAriaLabel={`Copy ${label}`}
        copySuccessText={`${label} copied`}
        textToCopy={value}
        variant="inline"
      />
    </Box>
  );
};

ReadOnlyField.propTypes = {
  label: PropTypes.string.isRequired,
  value: PropTypes.string,
  description: PropTypes.string,
};

export const OAUTH_TOOLS_HEADER = 'Serves the seven original MCP tools for the signed-in user';

/**
 * "Hosted MCP Access" tab — shows everything an external MCP client
 * (Claude Desktop, Amazon Quick Suite, custom agent) needs to connect
 * to LMA's hosted MCP server. Replaces the need to read the CloudFormation
 * stack outputs directly.
 */
const HostedMcpAccessTab = () => {
  const mcp = useMcpConfig();

  if (!mcp.enabled) {
    return (
      <Alert type="info" header="Hosted MCP Server is disabled">
        The hosted MCP Server integration was not enabled for this deployment. Re-deploy the stack with
        <Box variant="code" display="inline" margin={{ horizontal: 'xxs' }}>
          EnableMCP=true
        </Box>
        to expose MCP connection endpoints here.
      </Alert>
    );
  }

  return (
    <SpaceBetween size="l">
      <Alert type="info">
        Use these endpoints to connect external MCP clients (Amazon Quick Suite, Claude Desktop, custom agents) to
        LMA&apos;s hosted MCP server. See{' '}
        <Link
          external
          href="https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/docs/mcp-api-key-auth.md"
        >
          MCP API Key setup
        </Link>{' '}
        and{' '}
        <Link
          external
          href="https://github.com/aws-samples/amazon-transcribe-live-meeting-assistant/blob/main/docs/amazon-quick-mcp-setup.md"
        >
          Amazon Quick (Suite &amp; Desktop) setup
        </Link>{' '}
        for walkthroughs.
      </Alert>

      {/* Section 1 — API Key authentication (simplest path for most users) */}
      <Container
        header={
          <Header
            variant="h2"
            description={
              'Generate a personal API key and pass it via the x-api-key header. ' +
              'Simplest option for Claude Desktop, Quick Suite, and scripts.'
            }
          >
            API Key Authentication
          </Header>
        }
      >
        <SpaceBetween size="l">
          <ReadOnlyField
            label="MCP Server URL (API key auth)"
            description="Set this as the MCP server URL in your client; pass your API key in the x-api-key header."
            value={mcp.apiKeyEndpoint}
          />
          <MCPApiKeySection />
        </SpaceBetween>
      </Container>

      {/* Section 2 — OAuth (external app) flow. Serves the seven original tools for the signed-in user.
          Shown only where the deployment has an OAuth endpoint (a local deployment has none). */}
      {mcp.mcpServerEndpoint ? (
        <Container
          header={
            <Header
              variant="h2"
              description={
                'OAuth 2.0 Authorization Code flow for registered external applications. ' +
                'Use when your MCP client supports OAuth and you want per-user authentication.'
              }
            >
              OAuth (External Application)
            </Header>
          }
        >
          <SpaceBetween size="l">
            <Alert type="info" header={OAUTH_TOOLS_HEADER}>
              Each tool call is answered for the user who signed in, with that user&apos;s current role: their own
              meetings and those shared with them, or every meeting for an Admin. The API key endpoint above serves
              every tool.
            </Alert>
            <ReadOnlyField
              label="MCP Server URL (OAuth)"
              description="Base MCP gateway URL for OAuth-authenticated clients."
              value={mcp.mcpServerEndpoint}
            />
            <ReadOnlyField
              label="Authorization URL"
              description="OAuth authorize endpoint. Browser-based clients redirect users here to log in."
              value={mcp.authorizationUrl}
            />
            <ReadOnlyField
              label="Token URL"
              description="OAuth token endpoint. Exchange authorization codes for access tokens here."
              value={mcp.tokenUrl}
            />
            <ReadOnlyField
              label="Redirect URI (OAuth callback)"
              description="Register this URL as an allowed redirect URI in your OAuth client configuration."
              value={mcp.oauthCallbackUrl}
            />
            <ReadOnlyField
              label="Client ID"
              description={
                'Cognito app client ID for external applications. ' +
                'Pair with the Client Secret (below) to obtain OAuth tokens.'
              }
              value={mcp.clientId}
            />

            <Alert type="warning" header="Client Secret">
              The <b>Client Secret</b> is not displayed in the browser and is not a stack output. Read it from Amazon
              Cognito with AWS credentials allowed to describe the user pool&apos;s app clients
              (cognito-idp:DescribeUserPoolClient), or in the Amazon Cognito console under the user pool&apos;s{' '}
              <b>App clients</b>:
              <Box variant="code" margin={{ top: 'xs' }}>
                {clientSecretCommand(awsExports.aws_project_region, mcp.userPoolId, mcp.clientId)}
              </Box>
            </Alert>

            <ExpandableSection headerText="Advanced">
              <SpaceBetween size="m">
                <ReadOnlyField
                  label="Cognito User Pool ID"
                  description="Rarely needed directly — useful if a client asks for the issuer / JWKS endpoint."
                  value={mcp.userPoolId}
                />
              </SpaceBetween>
            </ExpandableSection>
          </SpaceBetween>
        </Container>
      ) : null}
    </SpaceBetween>
  );
};

export default HostedMcpAccessTab;
