/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The Hosted MCP Access tab shows both endpoints: the OAuth endpoint's section says
 * which tools it serves and for whom, and the API key endpoint's section is present.
 */
import React from 'react';
import { render, screen } from '@testing-library/react';
import { describe, expect, it, vi } from 'vitest';

import HostedMcpAccessTab, { OAUTH_TOOLS_HEADER } from './HostedMcpAccessTab';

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
  it('says the OAuth endpoint serves the original tools for the signed-in user', () => {
    render(<HostedMcpAccessTab />);
    expect(screen.getByText(OAUTH_TOOLS_HEADER)).toBeInTheDocument();
    expect(screen.getByText(/answered for the user who signed in/)).toBeInTheDocument();
    expect(screen.queryByText(/answers every tool call on it with an error/)).not.toBeInTheDocument();
    expect(screen.getByText('MCP Server URL (OAuth)')).toBeInTheDocument();
    expect(screen.getByText('MCP Server URL (API key auth)')).toBeInTheDocument();
  });
});
