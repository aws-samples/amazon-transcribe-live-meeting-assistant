// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

import { describe, it, expect, vi } from 'vitest';
import {
  buildVncConnection,
  deploymentVncEndpoint,
  deploymentWebHost,
  isMicrovmEndpoint,
  fetchMicrovmAuthToken,
  fetchVncEdgeToken,
  MICROVM_VNC_PORT,
} from './vncConnection';

const CF_ENDPOINT = 'wss://d123abc.cloudfront.net/vnc/vp-123';
const MVM_ENDPOINT = 'wss://a1b2c3d4.lambda-microvm.us-west-2.on.aws';

describe('isMicrovmEndpoint', () => {
  it('recognises Lambda MicroVM endpoints', () => {
    expect(isMicrovmEndpoint(MVM_ENDPOINT)).toBe(true);
    expect(isMicrovmEndpoint('wss://x.lambda-microvm.eu-west-1.on.aws')).toBe(true);
  });

  it('treats CloudFront/ALB endpoints as the ECS transport', () => {
    expect(isMicrovmEndpoint(CF_ENDPOINT)).toBe(false);
    expect(isMicrovmEndpoint('wss://example.com/vnc/vp-1')).toBe(false);
  });

  it('is safe with missing or non-string input', () => {
    expect(isMicrovmEndpoint(undefined)).toBe(false);
    expect(isMicrovmEndpoint(null)).toBe(false);
    expect(isMicrovmEndpoint('')).toBe(false);
    expect(isMicrovmEndpoint(42)).toBe(false);
  });
});

describe('buildVncConnection — ECS (CloudFront/ALB) transport', () => {
  it('appends the minted edge token as a query parameter', () => {
    const { url, wsProtocols } = buildVncConnection({
      endpoint: CF_ENDPOINT,
      edgeToken: 'payload.signature',
    });
    expect(url).toContain('token=payload.signature');
    expect(url.startsWith('wss://d123abc.cloudfront.net/vnc/vp-123')).toBe(true);
    // No subprotocols on this transport: websockify would reject unknown ones.
    expect(wsProtocols).toEqual([]);
  });

  it('throws when no edge token was minted', () => {
    expect(() => buildVncConnection({ endpoint: CF_ENDPOINT })).toThrow(/VNC access token/);
  });

  it('does not accept a Cognito ID token in place of an edge token', () => {
    // The edge authorizer only recognises tokens signed by the deployment's own
    // key, so a session token would be rejected at CloudFront.
    expect(() => buildVncConnection({ endpoint: CF_ENDPOINT, idToken: 'cognito-id-token' })).toThrow(
      /VNC access token/,
    );
  });

  it('preserves the vpId path used for multi-user routing', () => {
    const { url } = buildVncConnection({ endpoint: CF_ENDPOINT, edgeToken: 't' });
    expect(url).toContain('/vnc/vp-123');
  });
});

describe('buildVncConnection — Lambda MicroVMs transport', () => {
  it('passes the auth token and target port as WebSocket subprotocols', () => {
    // Browsers cannot set the X-aws-proxy-auth header on a WebSocket, so Lambda
    // accepts the token as a subprotocol instead. noVNC 1.7 forwards
    // options.wsProtocols to `new WebSocket(url, protocols)`.
    const { url, wsProtocols } = buildVncConnection({
      endpoint: MVM_ENDPOINT,
      authToken: 'jwe-token',
    });
    expect(url).toBe(MVM_ENDPOINT);
    expect(wsProtocols).toEqual([
      'lambda-microvms',
      'lambda-microvms.authentication.jwe-token',
      `lambda-microvms.port.${MICROVM_VNC_PORT}`,
    ]);
  });

  it('targets port 5901, where websockify serves noVNC', () => {
    expect(MICROVM_VNC_PORT).toBe(5901);
    const { wsProtocols } = buildVncConnection({ endpoint: MVM_ENDPOINT, authToken: 't' });
    expect(wsProtocols).toContain('lambda-microvms.port.5901');
  });

  it('never puts the auth token in the URL', () => {
    // Tokens in URLs get captured by proxy/access logs far more readily than
    // subprotocol values.
    const { url } = buildVncConnection({ endpoint: MVM_ENDPOINT, authToken: 'secret-jwe' });
    expect(url).not.toContain('secret-jwe');
    expect(url).not.toContain('token=');
  });

  it('throws a specific error when the MicroVM token is missing', () => {
    // Without this the MicroVM endpoint returns an opaque 403.
    expect(() => buildVncConnection({ endpoint: MVM_ENDPOINT })).toThrow(/MicroVM auth token/);
  });

  it('does not require an edge token on this transport', () => {
    expect(() => buildVncConnection({ endpoint: MVM_ENDPOINT, authToken: 'jwe' })).not.toThrow();
  });
});

describe('buildVncConnection — input validation', () => {
  it('throws when no endpoint is supplied', () => {
    expect(() => buildVncConnection({})).toThrow(/No VNC endpoint/);
    expect(() => buildVncConnection({ endpoint: '' })).toThrow(/No VNC endpoint/);
  });
});

describe('fetchMicrovmAuthToken', () => {
  it('returns the token from the mutation response', async () => {
    const client = {
      graphql: vi.fn().mockResolvedValue({
        data: { createMicrovmVncToken: { authToken: 'jwe-abc', expiresAt: '2026-08-07T20:00:00Z' } },
      }),
    };
    await expect(fetchMicrovmAuthToken(client, 'vp-1')).resolves.toBe('jwe-abc');
    expect(client.graphql).toHaveBeenCalledWith(expect.objectContaining({ variables: { vpId: 'vp-1' } }));
  });

  it('throws when the resolver returns no token', async () => {
    // Better than handing `undefined` to the WebSocket and getting an opaque 403.
    const client = { graphql: vi.fn().mockResolvedValue({ data: { createMicrovmVncToken: null } }) };
    await expect(fetchMicrovmAuthToken(client, 'vp-1')).rejects.toThrow(/could not mint/i);
  });

  it('propagates transport errors', async () => {
    const client = { graphql: vi.fn().mockRejectedValue(new Error('network down')) };
    await expect(fetchMicrovmAuthToken(client, 'vp-1')).rejects.toThrow(/network down/);
  });
});

describe('fetchVncEdgeToken', () => {
  it('returns the token and the VNC server credential', async () => {
    const client = {
      graphql: vi.fn().mockResolvedValue({
        data: {
          createVncEdgeToken: {
            token: 'cGF5bG9hZA.c2ln',
            expiresAt: '2026-08-07T20:00:00Z',
            vncPassword: 'sEcReT12',
          },
        },
      }),
    };
    await expect(fetchVncEdgeToken(client, 'vp-1')).resolves.toEqual({
      token: 'cGF5bG9hZA.c2ln',
      vncPassword: 'sEcReT12',
    });
    expect(client.graphql).toHaveBeenCalledWith(expect.objectContaining({ variables: { vpId: 'vp-1' } }));
  });

  it('reports a null credential for tasks that never published one', async () => {
    const client = {
      graphql: vi.fn().mockResolvedValue({
        data: { createVncEdgeToken: { token: 'a.b', expiresAt: '2026-08-07T20:00:00Z', vncPassword: null } },
      }),
    };
    await expect(fetchVncEdgeToken(client, 'vp-1')).resolves.toEqual({ token: 'a.b', vncPassword: null });
  });

  it('throws when the resolver returns no token', async () => {
    const client = { graphql: vi.fn().mockResolvedValue({ data: { createVncEdgeToken: null } }) };
    await expect(fetchVncEdgeToken(client, 'vp-1')).rejects.toThrow(/could not mint/i);
  });

  it('propagates resolver errors', async () => {
    // e.g. the caller does not have access to this Virtual Participant.
    const client = { graphql: vi.fn().mockRejectedValue(new Error('Not authorized')) };
    await expect(fetchVncEdgeToken(client, 'vp-1')).rejects.toThrow(/Not authorized/);
  });
});

describe('deploymentVncEndpoint', () => {
  const deployment = { webHost: 'meetings.example.com', region: 'us-west-2' };

  it('connects an ECS viewer to the web UI host, on the path for this VP', () => {
    expect(deploymentVncEndpoint(CF_ENDPOINT, 'vp-123', deployment)).toBe('wss://meetings.example.com/vnc/vp-123');
  });

  it('keeps a MicroVM endpoint in the deployment Region as it is', () => {
    expect(deploymentVncEndpoint(MVM_ENDPOINT, 'vp-123', deployment)).toBe(MVM_ENDPOINT);
    expect(deploymentVncEndpoint(`${MVM_ENDPOINT}/`, 'vp-123', deployment)).toBe(MVM_ENDPOINT);
  });

  it.each([
    ['another path', 'wss://d123abc.cloudfront.net/vnc/vp-999'],
    ['a path below the VP', 'wss://d123abc.cloudfront.net/vnc/vp-123/x'],
    ['a query', `${CF_ENDPOINT}?next=1`],
    ['credentials in the URL', 'wss://user:pw@d123abc.cloudfront.net/vnc/vp-123'],
    ['plain ws', 'ws://d123abc.cloudfront.net/vnc/vp-123'],
    ['https', 'https://d123abc.cloudfront.net/vnc/vp-123'],
    ['a MicroVM in another Region', 'wss://a1b2c3d4.lambda-microvm.eu-west-1.on.aws'],
    ['a host that only contains the MicroVM marker', 'wss://x.lambda-microvm.us-west-2.on.aws.example.com'],
    ['a MicroVM name of two labels', 'wss://a.b.lambda-microvm.us-west-2.on.aws'],
    ['a MicroVM endpoint with a port', 'wss://a1b2c3d4.lambda-microvm.us-west-2.on.aws:8443'],
    ['a MicroVM endpoint with a path', `${MVM_ENDPOINT}/vnc`],
    ['not a URL', 'not a url'],
    ['nothing', undefined],
  ])('vnc_viewer_refuses_endpoint_outside_deployment: %s', (_label, endpoint) => {
    expect(deploymentVncEndpoint(endpoint, 'vp-123', deployment)).toBeNull();
  });

  it('refuses when the deployment is not known', () => {
    expect(deploymentVncEndpoint(CF_ENDPOINT, 'vp-123', { region: 'us-west-2' })).toBeNull();
    expect(deploymentVncEndpoint(MVM_ENDPOINT, 'vp-123', { webHost: 'meetings.example.com' })).toBeNull();
  });
});

describe('deploymentWebHost', () => {
  it('is the host of the configured web UI URL', () => {
    expect(deploymentWebHost('https://meetings.example.com/', 'localhost:5173')).toBe('meetings.example.com');
  });

  it('is the page host when no https web UI URL is configured', () => {
    expect(deploymentWebHost(undefined, 'localhost:5173')).toBe('localhost:5173');
    expect(deploymentWebHost('http://meetings.example.com/', 'localhost:5173')).toBe('localhost:5173');
  });
});
