/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// One chat button configuration record (DefaultChatButtonConfig, the shipped
// buttons, or CustomChatButtonConfig, the deployment's own). The record is
// answered as JSON text in ChatButtonConfigId.
export const getChatButtonConfig = /* GraphQL */ `
  query GetChatButtonConfig($id: ID!) {
    getChatButtonConfig(ChatButtonConfigId: $id) {
      ChatButtonConfigId
    }
  }
`;

export const DEFAULT_CHAT_BUTTON_CONFIG_ID = 'DefaultChatButtonConfig';
export const CUSTOM_CHAT_BUTTON_CONFIG_ID = 'CustomChatButtonConfig';

/**
 * The default and the custom records, read in parallel (the API serves one
 * field per request), as `{ data: { default, custom } }`.
 */
export const readChatButtonConfigs = async (client) => {
  const read = (id) => client.graphql({ query: getChatButtonConfig, variables: { id } });
  const [defaults, custom] = await Promise.all([
    read(DEFAULT_CHAT_BUTTON_CONFIG_ID),
    read(CUSTOM_CHAT_BUTTON_CONFIG_ID),
  ]);
  return {
    data: {
      default: defaults?.data?.getChatButtonConfig ?? null,
      custom: custom?.data?.getChatButtonConfig ?? null,
    },
  };
};
