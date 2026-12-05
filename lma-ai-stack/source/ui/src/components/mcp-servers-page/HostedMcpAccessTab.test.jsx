/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Hosted MCP Access tab sends MCP clients to the API key endpoint: the OAuth
 * endpoint's section says that it answers no tool call.
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import HostedMcpAccessTab, { OAUTH_NO_TOOL_CALLS_HEADER } from './HostedMcpAccessTab';

vi.mock('./MCPApiKeySection', () => ({ default: () => null }));
vi.mock('../../aws-exports', () => ({ default: { aws_project_region: 'us-east-1' } }));
vi.mock('../../hooks/use-mcp-config', () => ({
  default: () => ({
    enabled: true,
    apiKeyEndpoint: 'https://api.example.com/mcp',
    mcpServerEndpoint: 'https://gateway.example.com/mcp',
    clientId: 'client',
    userPoolId: 'us-east-1_pool',
  }),
  clientSecretCommand: () => 'aws cognito-idp describe-user-pool-client',
}));

describe('HostedMcpAccessTab', () => {
  it('says the OAuth endpoint answers no tool call and points at the API key endpoint', () => {
    render(<HostedMcpAccessTab />);
    expect(screen.getByText(OAUTH_NO_TOOL_CALLS_HEADER)).toBeInTheDocument();
    expect(screen.getByText(/answers every tool call on it with an error/)).toBeInTheDocument();
    expect(screen.getByText('MCP Server URL (API key auth)')).toBeInTheDocument();
  });
});
