/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import { useEffect, useState } from 'react';
import logo from './logo.svg';
import './LoginCognito.css';
import { Box, Button, Container, ContentLayout, Form, FormField, Grid, Header, Input, Link, SpaceBetween } from '@cloudscape-design/components';
import { useNavigation } from '../../context/NavigationContext';
import { useUserContext } from '../../context/UserContext';
import { takeAuthorizationCode } from '../../lib/oauth';

function LoginCognito() {

  const { navigate } = useNavigation();
  const { login,loggedIn, exchangeCodeForToken, checkTokenExpired } = useUserContext();

  const [ version, setVersion ] = useState("");
  useEffect(() => {
    if (chrome && chrome.runtime) {
      const manifestData = chrome.runtime.getManifest();
      setVersion(manifestData.version_name || manifestData.version)
    } else {
      setVersion("dev/web");
    }
  }, [version, setVersion]);

  // With the panel run as a web page, the hosted UI redirects back with
  // ?code=... . The code is taken out of the address as it is read, so it is
  // redeemed once: later renders, and React's second run of this effect in
  // development, find no code. A code that arrives while already signed in is
  // taken out of the address and dropped.
  useEffect(() => {
    const code = takeAuthorizationCode(window.location, window.history);
    if (code && !loggedIn) {
      exchangeCodeForToken(code, 'authorization_code');
    }
  }, [exchangeCodeForToken, loggedIn]);

  return (
    <ContentLayout header={
      <div></div>
    }>
      <Container
        fitHeight={true}
        footer={''}
      >
        <SpaceBetween size={'l'}>
          <div></div>
          <Grid gridDefinition={[{ colspan: 4, offset: 4 }]}>
            <img className='logo' src='q_svg.svg'></img>
          </Grid>
          <Grid gridDefinition={[{ colspan: 10, offset: 1 }]}>
            <SpaceBetween size={'xs'}>
              <h2 className='header'>Amazon Live<br />Meeting Assistant</h2>
              <p className='headerDesc'>Powered by Amazon Transcribe and Amazon Bedrock</p>
            </SpaceBetween>
          </Grid>
          <Grid gridDefinition={[{ colspan: 6, offset: 3 }]}>
            <Button variant='primary' fullWidth={true} onClick={() => login()}>Login</Button>
          </Grid>
          <Grid gridDefinition={[{ colspan: 10, offset: 1 }]}>
            <div className='version'>{version}</div>
          </Grid>
        </SpaceBetween>
      </Container>
    </ContentLayout>
  );
}

export default LoginCognito;
