/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { ConsoleLogger } from 'aws-amplify/utils';
import React, { useCallback, useEffect, useMemo, useState } from 'react';
import PropTypes from 'prop-types';
import {
  Alert,
  Badge,
  Box,
  Button,
  ColumnLayout,
  Container,
  ExpandableSection,
  Header,
  SpaceBetween,
  Spinner,
  StatusIndicator,
  Tabs,
} from '@cloudscape-design/components';
import { generateClient } from '../../api/client-shim';
import PublicRegistryTab from './PublicRegistryTab';
import CustomServersTab from './CustomServersTab';
import AuthConfigModal from './AuthConfigModal';
import McpLibraryActions from './McpLibraryActions';
import { updateCredentialsMutation } from './mcp-library';
import useUserGroups from '../../hooks/use-user-groups';
import useSettingsContext from '../../contexts/settings';
import './mcp-servers.css';

const client = generateClient();
const logger = new ConsoleLogger('MCPServersContent');

/**
 * What the credentials form of an imported server opens with: the type it
 * needs and the settings the library kept (ImportedAuthSettings, AWSJSON, which
 * holds no credential), or just the type when those cannot be read.
 */
export const importedSettings = (server) => {
  if (!server) return null;
  let settings = server.ImportedAuthSettings;
  if (typeof settings === 'string') {
    try {
      settings = JSON.parse(settings);
    } catch (err) {
      settings = null;
    }
  }
  if (settings && typeof settings === 'object' && settings.authType) return settings;
  return server.RequiredAuthType ? { authType: server.RequiredAuthType } : null;
};

/**
 * MCP Servers Content - Reusable component for managing MCP servers
 * Shows Lambda MCP servers (always available) and VP MCP (active meetings only)
 *
 * Installed servers are account-wide, so installing, updating and removing them
 * is reserved for members of the Admin group. The API enforces that; this
 * component keeps the UI consistent with it by showing everyone the current
 * state and offering the management tabs and per-server actions only to admins.
 */
const MCPServersContent = ({ vpData = null }) => {
  const { isAdmin } = useUserGroups();
  const { settings } = useSettingsContext() || {};
  const [installedServers, setInstalledServers] = useState([]);
  const [loadingInstalled, setLoadingInstalled] = useState(false);
  const [installedError, setInstalledError] = useState(null);
  const [uninstalling, setUninstalling] = useState({});
  const [updating, setUpdating] = useState({});
  const [registryVersions, setRegistryVersions] = useState({});
  // The imported server whose credentials are being entered, if any.
  const [credentialsFor, setCredentialsFor] = useState(null);
  // Memoised: the form reapplies these whenever the object changes.
  const credentialsSettings = useMemo(() => importedSettings(credentialsFor), [credentialsFor]);

  const fetchRegistryVersions = useCallback(async (servers) => {
    // Fetch latest versions from registry for each installed server
    // Use the PACKAGE version from the entry marked as isLatest
    try {
      const versions = {};
      // Use Promise.all to fetch versions in parallel instead of loop
      await Promise.all(
        servers.map(async (server) => {
          try {
            const response = await fetch(
              `https://registry.modelcontextprotocol.io/v0.1/servers?search=${encodeURIComponent(
                server.ServerId,
              )}&version=latest`,
            );
            if (response.ok) {
              const data = await response.json();
              // Find the entry marked as isLatest (not just the first one)
              const registryServer = data.servers?.find(
                (s) =>
                  // eslint-disable-next-line no-underscore-dangle
                  s.server.name === server.ServerId && s._meta?.['io.modelcontextprotocol.registry/official']?.isLatest,
              );
              if (registryServer && registryServer.server.packages?.[0]) {
                // Use the package version (e.g., 0.4.4), NOT the server version (e.g., 0.6.0)
                const latestVersion = registryServer.server.packages[0].version;
                versions[server.ServerId] = latestVersion;
                logger.info(`Registry version for ${server.ServerId}: ${latestVersion}`);
              }
            }
          } catch (err) {
            logger.warn(`Could not fetch registry version for ${server.ServerId}:`, err);
          }
        }),
      );
      setRegistryVersions(versions);
    } catch (err) {
      logger.error('Error fetching registry versions:', err);
    }
  }, []);

  const fetchInstalledServers = useCallback(async () => {
    setLoadingInstalled(true);
    setInstalledError(null);

    try {
      logger.info('Fetching installed MCP servers...');

      const query = `
        query ListInstalledMCPServers {
          listInstalledMCPServers {
            AccountId
            ServerId
            Name
            NpmPackage
            PackageType
            Version
            Status
            ErrorMessage
            BuildWarning
            InstalledAt
            UpdatedAt
            RequiresAuth
            Transport
            ServerUrl
            CredentialsRequired
            RequiredAuthType
            ImportedAuthSettings
          }
        }
      `;

      const result = await client.graphql({ query });
      const servers = result.data.listInstalledMCPServers || [];

      setInstalledServers(servers);
      logger.info(`Loaded ${servers.length} installed servers`);

      // Fetch latest versions from registry for update detection
      fetchRegistryVersions(servers);
    } catch (err) {
      logger.error('Error fetching installed servers:', err);
      setInstalledError(err.message || 'Failed to load installed servers');
    } finally {
      setLoadingInstalled(false);
    }
  }, [fetchRegistryVersions]);

  // Fetch installed servers on mount
  useEffect(() => {
    fetchInstalledServers();
  }, [fetchInstalledServers]);

  const handleInstallServer = (server) => {
    logger.info('Install/uninstall/update server requested:', server.id);
    // Refresh installed servers list after operations
    setTimeout(() => fetchInstalledServers(), 3000); // Wait for build to start
  };

  const handleUninstall = async (serverId) => {
    setUninstalling((prev) => ({ ...prev, [serverId]: true }));

    try {
      logger.info('Uninstalling MCP server:', serverId);

      const mutation = `
        mutation UninstallMCPServer($serverId: ID!) {
          uninstallMCPServer(serverId: $serverId) {
            ServerId
            Success
            Message
          }
        }
      `;

      const result = await client.graphql({
        query: mutation,
        variables: {
          serverId,
        },
      });

      const response = result.data.uninstallMCPServer;

      if (response.Success) {
        logger.info('Uninstallation successful:', response);
        // Refresh the list
        fetchInstalledServers();
      } else {
        logger.error('Uninstallation failed:', response.Message);
        setInstalledError(response.Message || 'Uninstallation failed');
      }
    } catch (err) {
      logger.error('Error uninstalling server:', err);
      setInstalledError(err.message || 'Failed to uninstall server');
    } finally {
      setUninstalling((prev) => ({ ...prev, [serverId]: false }));
    }
  };

  const handleUpdate = async (serverId) => {
    setUpdating((prev) => ({ ...prev, [serverId]: true }));
    setInstalledError(null);

    try {
      logger.info('Updating MCP server:', serverId, 'to latest version');

      const mutation = `
        mutation UpdateMCPServer($input: UpdateMCPServerInput!) {
          updateMCPServer(input: $input) {
            ServerId
            Success
            Message
            BuildId
          }
        }
      `;

      const result = await client.graphql({
        query: mutation,
        variables: {
          input: {
            ServerId: serverId,
            Version: 'latest',
          },
        },
      });

      const response = result.data.updateMCPServer;

      if (response.Success) {
        logger.info('Update successful:', response);
        // Refresh the list
        setTimeout(() => fetchInstalledServers(), 2000);
      } else {
        logger.error('Update failed:', response.Message);
        setInstalledError(response.Message || 'Update failed');
      }
    } catch (err) {
      logger.error('Error updating server:', err);
      setInstalledError(err.message || 'Failed to update server');
    } finally {
      setUpdating((prev) => ({ ...prev, [serverId]: false }));
    }
  };

  // Credentials for a server imported from an MCP server library, which waits
  // for them (CredentialsRequired) before the meeting assistant uses it.
  const handleCredentials = async (authConfig) => {
    const server = credentialsFor;
    setInstalledError(null);
    try {
      const result = await client.graphql({
        query: updateCredentialsMutation,
        variables: { input: { ServerId: server.ServerId, AuthConfig: JSON.stringify(authConfig) } },
      });
      const response = result.data.updateMCPServerCredentials;
      if (!response.Success) {
        setInstalledError(response.Message || 'The credentials were not saved');
        return;
      }
      setCredentialsFor(null);
      fetchInstalledServers();
    } catch (err) {
      logger.error('Error saving MCP server credentials:', err);
      setInstalledError(err.message || 'The credentials were not saved');
    }
  };

  const tabs = [
    {
      label: 'Active Servers',
      id: 'active',
      content: (
        <SpaceBetween size="l">
          {/* VP MCP Server - Only During Active Meetings */}
          <Container
            header={
              <Header variant="h3" description="Chrome DevTools MCP for VP browser control (active meetings only)">
                Virtual Participant Browser Control
              </Header>
            }
          >
            <SpaceBetween size="m">
              <ColumnLayout columns={3} variant="text-grid">
                <Box>
                  <Box variant="awsui-key-label">Status</Box>
                  <StatusIndicator type={vpData?.status === 'JOINED' ? 'success' : 'stopped'}>
                    {vpData?.status === 'JOINED' ? 'Ready' : 'Not Available'}
                  </StatusIndicator>
                </Box>

                <Box>
                  <Box variant="awsui-key-label">Communication</Box>
                  <Box>Meeting command queue</Box>
                </Box>

                <Box>
                  <Box variant="awsui-key-label">Available Tools</Box>
                  <Box>{vpData?.status === 'JOINED' ? '24 tools' : '0 tools'}</Box>
                </Box>
              </ColumnLayout>

              {vpData?.status === 'JOINED' ? (
                <>
                  <Alert type="success" header="Ready for Agent Control">
                    The Strands agent can control the Virtual Participant&apos;s browser using natural language
                    commands. The agent will automatically open the VNC preview before controlling the browser.
                    <Box margin={{ top: 's' }}>
                      <strong>Try asking:</strong>
                      <ul style={{ marginTop: '8px', marginBottom: 0 }}>
                        <li>&quot;show me apple.com&quot;</li>
                        <li>&quot;open aws.amazon.com&quot;</li>
                        <li>&quot;take a screenshot&quot;</li>
                      </ul>
                    </Box>
                  </Alert>

                  <ExpandableSection header="Available Tools" variant="container">
                    <SpaceBetween size="m">
                      <Box>
                        <Box variant="h4">Browser Control (2 tools)</Box>
                        <ColumnLayout columns={2}>
                          <Box>
                            <Box>
                              <code style={{ fontSize: '13px', fontWeight: 'bold', color: '#0073bb' }}>open_url</code>
                            </Box>
                            <Box fontSize="body-s" color="text-body-secondary">
                              Opens a URL in a new browser tab
                            </Box>
                          </Box>

                          <Box>
                            <Box>
                              <code style={{ fontSize: '13px', fontWeight: 'bold', color: '#0073bb' }}>screenshot</code>
                            </Box>
                            <Box fontSize="body-s" color="text-body-secondary">
                              Takes a screenshot of current page
                            </Box>
                          </Box>
                        </ColumnLayout>
                      </Box>

                      <Box>
                        <Box variant="h4">Chrome DevTools (22 tools)</Box>
                        <Box fontSize="body-s" color="text-body-secondary">
                          Full Chrome DevTools Protocol access including navigation, input automation, performance
                          analysis, network debugging, and more. Available via MCP when VP is active.
                        </Box>
                      </Box>
                    </SpaceBetween>
                  </ExpandableSection>
                </>
              ) : (
                <Alert type="info" header="MCP Server Not Available">
                  The MCP server will be available when a Virtual Participant joins this meeting. The VP must be active
                  and connected for browser control tools to work.
                </Alert>
              )}
            </SpaceBetween>
          </Container>

          {/* Lambda MCP Servers - Always Available */}
          <Container
            header={
              <Header
                variant="h3"
                description="MCP servers running in the Strands agent (always available)"
                actions={
                  <Button onClick={fetchInstalledServers} iconName="refresh" disabled={loadingInstalled}>
                    Refresh
                  </Button>
                }
              >
                Agent MCP Servers
              </Header>
            }
          >
            <SpaceBetween size="m">
              <Alert type="success" header="Available for All Meetings">
                These MCP servers run in the Strands agent Lambda function and are available for both active and
                completed meetings. They don&apos;t require a Virtual Participant.
              </Alert>

              {isAdmin && (
                <SpaceBetween size="xs">
                  <Box color="text-body-secondary">
                    Export the installed servers to a file without their credentials, or import such a file from another
                    deployment. An imported server that needs credentials is not used until they are entered.
                  </Box>
                  <McpLibraryActions onImported={fetchInstalledServers} stackName={settings?.StackName || ''} />
                </SpaceBetween>
              )}

              {loadingInstalled && (
                <Box textAlign="center" padding="l">
                  <Spinner size="large" />
                  <Box margin={{ top: 's' }}>Loading installed servers...</Box>
                </Box>
              )}

              {installedError && (
                <Alert type="error" header="Error Loading Servers">
                  {installedError}
                </Alert>
              )}

              {!isAdmin && (
                <Alert type="info" header="View only">
                  Installed MCP servers apply to every meeting in this account, so installing, updating and removing
                  them is done by <strong>Admin</strong> users. Ask an administrator if you need a server added or
                  changed.
                </Alert>
              )}

              {!loadingInstalled && !installedError && installedServers.length === 0 && (
                <Box textAlign="center" padding="xxl" color="text-body-secondary">
                  {isAdmin
                    ? 'No MCP servers installed yet. Browse the Public Registry to install servers.'
                    : 'No MCP servers are installed.'}
                </Box>
              )}

              {!loadingInstalled && !installedError && installedServers.length > 0 && (
                <ColumnLayout columns={2}>
                  {installedServers.map((server) => {
                    const latestVersion = registryVersions[server.ServerId];
                    const hasUpdate = latestVersion && latestVersion !== server.Version;

                    return (
                      <Container key={server.ServerId}>
                        <SpaceBetween size="s">
                          <Box>
                            <SpaceBetween direction="horizontal" size="xs">
                              <Box variant="h4">{server.Name}</Box>
                              <Badge color={server.PackageType === 'pypi' ? 'grey' : 'blue'}>
                                {server.PackageType || 'pypi'}
                              </Badge>
                              {server.Status === 'ACTIVE' && <Badge color="green">Active</Badge>}
                              {server.Status === 'BUILDING' && <Badge color="blue">Building</Badge>}
                              {server.Status === 'UPDATING' && <Badge color="blue">Updating</Badge>}
                              {server.Status === 'FAILED' && <Badge color="red">Failed</Badge>}
                              {hasUpdate && <Badge color="blue">Update Available</Badge>}
                              {server.RequiresAuth && <Badge color="blue">Requires Auth</Badge>}
                              {server.CredentialsRequired && <Badge color="red">Needs credentials</Badge>}
                            </SpaceBetween>
                          </Box>

                          <ColumnLayout columns={2} variant="text-grid">
                            <Box>
                              <Box variant="awsui-key-label">Package</Box>
                              <Box>
                                <code style={{ fontSize: '11px' }}>{server.NpmPackage}</code>
                              </Box>
                            </Box>

                            <Box>
                              <Box variant="awsui-key-label">Version</Box>
                              <Box>
                                {server.Version}
                                {hasUpdate && (
                                  <Box fontSize="body-s" color="text-status-info">
                                    → {latestVersion} available
                                  </Box>
                                )}
                              </Box>
                            </Box>

                            <Box>
                              <Box variant="awsui-key-label">Transport</Box>
                              <Box>
                                {Array.isArray(server.Transport) ? server.Transport.join(', ') : server.Transport}
                              </Box>
                            </Box>

                            <Box>
                              <Box variant="awsui-key-label">Installed</Box>
                              <Box>{new Date(server.InstalledAt).toLocaleDateString()}</Box>
                            </Box>
                          </ColumnLayout>

                          {server.Status === 'FAILED' && server.ErrorMessage && (
                            <Alert type="error">{server.ErrorMessage}</Alert>
                          )}

                          {server.Status !== 'FAILED' && server.BuildWarning && (
                            <Alert type="warning" header="Package versions">
                              {server.BuildWarning}
                            </Alert>
                          )}

                          {server.CredentialsRequired && (
                            <Alert type="warning">
                              This server was imported and its credentials have not been entered on this deployment. The
                              meeting assistant does not use it until they are.
                            </Alert>
                          )}

                          <Box float="right">
                            <SpaceBetween direction="horizontal" size="xs">
                              {isAdmin && server.CredentialsRequired && (
                                <Button variant="primary" onClick={() => setCredentialsFor(server)}>
                                  Enter credentials
                                </Button>
                              )}
                              {isAdmin && hasUpdate && (
                                <Button
                                  variant="primary"
                                  onClick={() => handleUpdate(server.ServerId)}
                                  loading={updating[server.ServerId]}
                                  disabled={updating[server.ServerId] || uninstalling[server.ServerId]}
                                >
                                  {updating[server.ServerId] ? 'Updating...' : 'Update'}
                                </Button>
                              )}
                              {isAdmin && (
                                <Button
                                  onClick={() => handleUninstall(server.ServerId)}
                                  loading={uninstalling[server.ServerId]}
                                  disabled={uninstalling[server.ServerId] || updating[server.ServerId]}
                                >
                                  {uninstalling[server.ServerId] ? 'Uninstalling...' : 'Uninstall'}
                                </Button>
                              )}
                            </SpaceBetween>
                          </Box>
                        </SpaceBetween>
                      </Container>
                    );
                  })}
                </ColumnLayout>
              )}

              <Alert type="info">Maximum 5 MCP servers can be enabled at once to maintain performance.</Alert>
            </SpaceBetween>
          </Container>
        </SpaceBetween>
      ),
    },
  ];

  if (isAdmin) {
    tabs.push(
      {
        label: 'Public Registry',
        id: 'registry',
        content: <PublicRegistryTab onInstall={handleInstallServer} installedServers={installedServers} />,
      },
      {
        label: 'Custom Server',
        id: 'custom',
        content: <CustomServersTab onInstall={handleInstallServer} />,
      },
    );
  }

  return (
    <>
      <Tabs tabs={tabs} />
      {credentialsFor && (
        <AuthConfigModal
          visible
          onDismiss={() => setCredentialsFor(null)}
          onSubmit={handleCredentials}
          initialSettings={credentialsSettings}
          server={{
            id: credentialsFor.ServerId,
            name: credentialsFor.Name,
            serverUrl: credentialsFor.ServerUrl || undefined,
            packageType: credentialsFor.PackageType || undefined,
            transport: Array.isArray(credentialsFor.Transport) ? credentialsFor.Transport : undefined,
          }}
        />
      )}
    </>
  );
};

MCPServersContent.propTypes = {
  vpData: PropTypes.shape({
    CallId: PropTypes.string,
    mcpReady: PropTypes.bool,
    vncReady: PropTypes.bool,
    status: PropTypes.string,
  }),
};

export default MCPServersContent;
