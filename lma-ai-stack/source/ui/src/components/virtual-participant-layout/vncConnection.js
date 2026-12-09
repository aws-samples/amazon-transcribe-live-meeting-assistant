// Copyright Amazon.com, Inc. or its affiliates. All Rights Reserved.
// SPDX-License-Identifier: MIT-0

/**
 * Builds the noVNC connection parameters for a Virtual Participant.
 *
 * There are two transports, because the VP can run on two different compute
 * platforms (see VPLaunchType in the VP stack):
 *
 *   ECS (EC2/FARGATE) — the VP registers itself with an ALB behind CloudFront,
 *     and the browser connects to `wss://<web UI host>/vnc/<vpId>` with a
 *     short-lived, VP-scoped access token as a `token` query parameter. The
 *     token is minted by the `createVncEdgeToken` resolver, which checks the
 *     caller's access to that VP first, and is verified by a Lambda@Edge
 *     viewer-request function before CloudFront forwards to the ALB.
 *
 *   Lambda MicroVMs — each MicroVM has its own endpoint
 *     (`wss://<id>.lambda-microvm.<region>.on.aws`) and there is no path-based
 *     routing. Auth is a short-lived, port-scoped JWE that Lambda requires in
 *     the `X-aws-proxy-auth` header — but browsers cannot set headers on a
 *     WebSocket, so it is passed as a WebSocket subprotocol instead.
 *
 * Kept as a pure function so the transport choice is unit-testable without a
 * browser, a live VP, or AWS.
 */

/** Hostname marker for a Lambda MicroVMs endpoint. */
const MICROVM_HOST_MARKER = '.lambda-microvm.';

/** noVNC serves the VP's websockify on this port inside the container. */
export const MICROVM_VNC_PORT = 5901;

/**
 * True when the endpoint is a Lambda MicroVM endpoint rather than the
 * CloudFront/ALB path used by the ECS launch types.
 */
export const isMicrovmEndpoint = (endpoint) => typeof endpoint === 'string' && endpoint.includes(MICROVM_HOST_MARKER);

/** One DNS label, as a MicroVM endpoint's first label is. */
const MICROVM_ID_LABEL = /^[a-z0-9]([a-z0-9-]*[a-z0-9])?$/;

const parseUrl = (text) => {
  try {
    return new URL(text);
  } catch {
    return null;
  }
};

/**
 * The host (and port, if any) of the deployment's web UI: the host of
 * `webAppUrl` (the build's VITE_CLOUDFRONT_DOMAIN, the custom domain when one is
 * set), or `fallbackHost` (the page's own host) when it is not set.
 */
export const deploymentWebHost = (webAppUrl, fallbackHost) => {
  const parsed = webAppUrl ? parseUrl(webAppUrl) : null;
  return parsed && parsed.protocol === 'https:' ? parsed.host : fallbackHost;
};

/**
 * The address the viewer connects to for a Virtual Participant, built from the
 * deployment rather than taken as published: null when the published endpoint
 * is not one this deployment serves, in which case the viewer mints no token
 * and does not connect.
 *
 *   ECS — the published endpoint must be `wss://<host>/vnc/<vpId>` for this VP;
 *     the viewer connects to the same path on the web UI's own host. The
 *     `/vnc/*` behavior is on the web UI's distribution, which answers on both
 *     its own domain and the custom domain.
 *   MicroVM — the published endpoint must be `wss://<id>.lambda-microvm.<region>.on.aws`
 *     in the deployment's Region, with no path, port or query.
 *
 * @param {string} endpoint  Value published on the VP's record (vncEndpoint).
 * @param {string} vpId
 * @param {object} deployment
 * @param {string} deployment.webHost  Host of the web UI (see deploymentWebHost).
 * @param {string} deployment.region   AWS Region of the stack.
 * @returns {?string}
 */
export const deploymentVncEndpoint = (endpoint, vpId, { webHost, region } = {}) => {
  const url = typeof endpoint === 'string' ? parseUrl(endpoint.trim()) : null;
  if (!url || url.protocol !== 'wss:' || url.username || url.password || url.search || url.hash) return null;
  if (isMicrovmEndpoint(endpoint)) {
    if (!region || url.port || (url.pathname !== '/' && url.pathname !== '')) return null;
    const suffix = `.lambda-microvm.${region}.on.aws`;
    const host = url.hostname.toLowerCase();
    if (!host.endsWith(suffix)) return null;
    return MICROVM_ID_LABEL.test(host.slice(0, -suffix.length)) ? `wss://${host}` : null;
  }
  if (!webHost || !vpId) return null;
  const path = `/vnc/${encodeURIComponent(vpId)}`;
  if (url.pathname !== path) return null;
  return `wss://${webHost}${path}`;
};

/**
 * Build the `{ url, wsProtocols }` to hand to noVNC's RFB constructor.
 *
 * noVNC 1.7 passes `options.wsProtocols` straight through to
 * `new WebSocket(url, protocols)`, which is what makes the MicroVM subprotocol
 * scheme usable from the browser.
 *
 * @param {object} args
 * @param {string} args.endpoint   Value published by the backend (vncEndpoint).
 * @param {string} [args.edgeToken] Signed, VP-scoped edge token (ECS transport).
 * @param {string} [args.authToken] MicroVM JWE auth token (MicroVM transport).
 * @returns {{url: string, wsProtocols: string[]}}
 */
export const buildVncConnection = ({ endpoint, edgeToken, authToken }) => {
  if (!endpoint) {
    throw new Error('No VNC endpoint available');
  }

  if (isMicrovmEndpoint(endpoint)) {
    if (!authToken) {
      // Fail loudly: connecting without the token yields an opaque 403 from the
      // MicroVM endpoint, which is much harder to diagnose than this message.
      throw new Error('No MicroVM auth token available');
    }
    return {
      // No query parameter: the MicroVM endpoint rejects unknown ones, and the
      // token must not end up in a URL (they are logged by proxies far more
      // readily than subprotocols).
      url: endpoint,
      wsProtocols: [
        // Required base protocol, then the token, then the target port. Order
        // is not significant to Lambda, but all three are required.
        'lambda-microvms',
        `lambda-microvms.authentication.${authToken}`,
        `lambda-microvms.port.${MICROVM_VNC_PORT}`,
      ],
    };
  }

  if (!edgeToken) {
    // Fail loudly rather than letting CloudFront answer with a bare 401, which
    // surfaces in the viewer as an unexplained connection failure.
    throw new Error('No VNC access token available');
  }
  const url = new URL(endpoint);
  url.searchParams.append('token', edgeToken);
  return { url: url.toString(), wsProtocols: [] };
};

/**
 * GraphQL mutation that mints a MicroVM auth token for a VP's noVNC port.
 *
 * Minted on demand per viewer session rather than once at VP launch: the token
 * TTL is capped at 60 minutes by the service, while meetings can run up to 8
 * hours. The viewer's existing auto-reconnect re-mints on reconnect.
 */
export const createMicrovmVncTokenMutation = `
  mutation CreateMicrovmVncToken($vpId: ID!) {
    createMicrovmVncToken(vpId: $vpId) {
      authToken
      expiresAt
    }
  }
`;

/**
 * Fetch a fresh MicroVM auth token for this VP.
 *
 * Minting requires IAM credentials (CreateMicrovmAuthToken), so it happens in a
 * resolver rather than the browser.
 *
 * @param {object} client  Amplify GraphQL client.
 * @param {string} vpId
 * @returns {Promise<string>} the JWE auth token
 */
export const fetchMicrovmAuthToken = async (client, vpId) => {
  const response = await client.graphql({
    query: createMicrovmVncTokenMutation,
    variables: { vpId },
  });
  const token = response?.data?.createMicrovmVncToken?.authToken;
  if (!token) {
    throw new Error('Could not mint a MicroVM auth token for the VNC viewer');
  }
  return token;
};

/**
 * GraphQL mutation that mints a signed, VP-scoped token for `/vnc/<vpId>`.
 *
 * `vncPassword` is the credential the VP's own VNC server expects. It comes back
 * with the token so an authorized viewer needs a single round trip; it is null
 * for tasks that started before the VP began publishing it.
 */
export const createVncEdgeTokenMutation = `
  mutation CreateVncEdgeToken($vpId: ID!) {
    createVncEdgeToken(vpId: $vpId) {
      token
      expiresAt
      vncPassword
    }
  }
`;

/**
 * Fetch a fresh edge token (and the VNC server credential) for this VP.
 *
 * Signing happens in a resolver, which also confirms the caller's access to the
 * VP, so the browser never holds the signing key.
 *
 * @param {object} client  Amplify GraphQL client.
 * @param {string} vpId
 * @returns {Promise<{token: string, vncPassword: ?string}>}
 */
export const fetchVncEdgeToken = async (client, vpId) => {
  const response = await client.graphql({
    query: createVncEdgeTokenMutation,
    variables: { vpId },
  });
  const minted = response?.data?.createVncEdgeToken;
  if (!minted?.token) {
    throw new Error('Could not mint a VNC access token for the viewer');
  }
  return { token: minted.token, vncPassword: minted.vncPassword || null };
};

export default buildVncConnection;
