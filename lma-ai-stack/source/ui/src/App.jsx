/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useState } from 'react';
import { HashRouter } from 'react-router-dom';
import { Authenticator, ThemeProvider } from '@aws-amplify/ui-react';
import { ConsoleLogger } from 'aws-amplify/utils';
// eslint-disable-next-line import/no-unresolved
import '@aws-amplify/ui-react/styles.css';

import { AppContext } from './contexts/app';

import { isLocalMode, useAuthenticator } from './auth';
import useAwsConfig from './hooks/use-aws-config';
import useCurrentSessionCreds from './hooks/use-current-session-creds';
import useThemeMode from './hooks/use-theme-mode';

import Routes from './routes/Routes';

import './App.css';

ConsoleLogger.LOG_LEVEL = import.meta.env.DEV ? 'DEBUG' : 'WARN';
const logger = new ConsoleLogger('App');

const AppContent = () => {
  const awsConfig = useAwsConfig();
  const { authStatus: authState, user } = useAuthenticator((context) => [context.authStatus, context.user]);
  const { currentSession, currentCredentials } = useCurrentSessionCreds({});
  const [errorMessage, setErrorMessage] = useState();
  const [navigationOpen, setNavigationOpen] = useState(true);
  // Light, dark or the browser's preference, the user's choice from the user menu.
  const [themeMode, setThemeMode] = useThemeMode(user?.username);

  // eslint-disable-next-line react/jsx-no-constructed-context-values
  const appContextValue = {
    authState,
    awsConfig,
    errorMessage,
    currentCredentials,
    currentSession,
    setErrorMessage,
    user,
    navigationOpen,
    setNavigationOpen,
    themeMode,
    setThemeMode,
  };
  logger.debug('appContextValue', appContextValue);

  return (
    <div className="App">
      <AppContext.Provider value={appContextValue}>
        <HashRouter>
          <Routes />
        </HashRouter>
      </AppContext.Provider>
    </div>
  );
};

// A local deployment signs its one user in without Amplify (src/auth).
// eslint-disable-next-line react/prop-types
const LocalProvider = ({ children }) => children;
const AuthProvider = isLocalMode() ? LocalProvider : Authenticator.Provider;

const App = () => (
  <ThemeProvider>
    <AuthProvider>
      <AppContent />
    </AuthProvider>
  </ThemeProvider>
);

export default App;
