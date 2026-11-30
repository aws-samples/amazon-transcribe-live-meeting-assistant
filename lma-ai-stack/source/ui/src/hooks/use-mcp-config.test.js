/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

import { describe, expect, it } from 'vitest';
import { clientSecretCommand } from './use-mcp-config';

describe('clientSecretCommand', () => {
  it("reads the MCP app client's secret from Amazon Cognito", () => {
    expect(clientSecretCommand('us-east-1', 'us-east-1_Example', 'exampleclientid')).toBe(
      'aws cognito-idp describe-user-pool-client --region us-east-1 --user-pool-id us-east-1_Example ' +
        '--client-id exampleclientid --query UserPoolClient.ClientSecret --output text',
    );
  });

  it('names a placeholder for each value the build does not have', () => {
    expect(clientSecretCommand('', '', '')).toBe(
      'aws cognito-idp describe-user-pool-client --region <region> --user-pool-id <user-pool-id> ' +
        '--client-id <client-id> --query UserPoolClient.ClientSecret --output text',
    );
  });
});
