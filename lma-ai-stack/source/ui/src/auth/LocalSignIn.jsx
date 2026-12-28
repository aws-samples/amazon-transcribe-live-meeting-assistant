/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React, { useState } from 'react';
import {
  Alert,
  Box,
  Button,
  Container,
  Form,
  FormField,
  Header,
  Input,
  SpaceBetween,
} from '@cloudscape-design/components';

import { localSignIn } from './local-session';

const LOCAL_NOTE = 'This copy of LMA runs on this computer only, with a single local user instead of Amazon Cognito.';

/**
 * The sign-in page of a local deployment (docs/local-deployment.md): the one
 * local user's username and password, checked by the local server.
 */
const LocalSignIn = () => {
  const [username, setUsername] = useState('admin');
  const [password, setPassword] = useState('');
  const [error, setError] = useState('');
  const [busy, setBusy] = useState(false);

  const submit = async (event) => {
    event?.preventDefault?.();
    setBusy(true);
    setError('');
    try {
      await localSignIn(username.trim(), password);
    } catch (failure) {
      setError(failure?.message || 'Sign-in failed.');
    } finally {
      setBusy(false);
    }
  };

  return (
    <Box margin={{ top: 'xxxl', horizontal: 'xxxl' }}>
      <div style={{ maxWidth: '32rem', margin: '0 auto' }}>
        <form onSubmit={submit}>
          <Form
            actions={
              <Button variant="primary" formAction="submit" loading={busy} disabled={!password}>
                Sign in
              </Button>
            }
          >
            <Container
              header={
                <Header variant="h1" description="Local deployment: one user, on this machine">
                  Live Meeting Assistant
                </Header>
              }
            >
              <SpaceBetween size="l">
                <Alert type="info" header="Local deployment">
                  {LOCAL_NOTE} Run <code>./lma-local password</code> in the repository to print the password.
                </Alert>
                {error ? <Alert type="error">{error}</Alert> : null}
                <FormField label="Username">
                  <Input
                    value={username}
                    onChange={({ detail }) => setUsername(detail.value)}
                    autoComplete="username"
                  />
                </FormField>
                <FormField label="Password">
                  <Input
                    type="password"
                    value={password}
                    onChange={({ detail }) => setPassword(detail.value)}
                    autoComplete="current-password"
                    autoFocus
                  />
                </FormField>
              </SpaceBetween>
            </Container>
          </Form>
        </form>
      </div>
    </Box>
  );
};

export default LocalSignIn;
