/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The GraphQL-shaped client every part of the web UI uses for the LMA API:
 *
 *   import { generateClient } from '../api/client-shim';
 *   const client = generateClient();
 *   await client.graphql({ query, variables });
 *
 * Queries and mutations go to the LMA REST API and subscriptions to the
 * realtime WebSocket API (see rest-client.js and realtime-client.js). Amplify
 * is used for sign-in only; its API category (`aws-amplify/api`) is not
 * imported anywhere, which the lint configuration enforces.
 */
import { generateClient as createClient } from './rest-client';

export const generateClient = () => createClient();

export default generateClient;
