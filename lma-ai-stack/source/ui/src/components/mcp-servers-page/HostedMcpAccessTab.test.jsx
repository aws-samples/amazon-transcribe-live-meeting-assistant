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
const config = vi.hoisted(() => ({ current: {} }));
const STACK = {
  enabled: true,
  apiKeyEndpoint: 'https://api.example.com/mcp',
  mcpServerEndpoint: 'https://gateway.example.com/mcp',
  clientId: 'client',
  userPoolId: 'us-east-1_pool',
};
vi.mock('../../hooks/use-mcp-config', () => ({
  default: () => config.current,
  clientSecretCommand: () => 'aws cognito-idp describe-user-pool-client',
}));

describe('HostedMcpAccessTab', () => {
  it('says the OAuth endpoint serves the original tools for the signed-in user', () => {
    config.current = STACK;
    render(<HostedMcpAccessTab />);
    expect(screen.getByText(OAUTH_TOOLS_HEADER)).toBeInTheDocument();
    expect(screen.getByText(/answered for the user who signed in/)).toBeInTheDocument();
    expect(screen.queryByText(/answers every tool call on it with an error/)).not.toBeInTheDocument();
    expect(screen.getByText('MCP Server URL (OAuth)')).toBeInTheDocument();
    expect(screen.getByText('MCP Server URL (API key auth)')).toBeInTheDocument();
  });

  it('shows only the API key endpoint where the deployment has no OAuth endpoint', () => {
    config.current = { enabled: true, apiKeyEndpoint: 'http://127.0.0.1:8787/mcp', mcpServerEndpoint: '' };
    render(<HostedMcpAccessTab />);
    expect(screen.getByText('MCP Server URL (API key auth)')).toBeInTheDocument();
    expect(screen.queryByText(OAUTH_TOOLS_HEADER)).not.toBeInTheDocument();
    expect(screen.queryByText('OAuth (External Application)')).not.toBeInTheDocument();
  });
});
