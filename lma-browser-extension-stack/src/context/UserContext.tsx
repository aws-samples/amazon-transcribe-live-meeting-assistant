/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
/* eslint-disable @typescript-eslint/no-empty-function */
import { createContext, useCallback, useContext, useEffect, useState } from 'react';
import { useSettings } from './SettingsContext';
import {
  CODE_VERIFIER_STORAGE_KEY,
  LOCAL_REDIRECT_URI,
  authorizeUrl,
  codeChallengeFor,
  createCodeVerifier,
  extensionRedirectUri,
  revokeRequestBody,
  tokenRequestBody,
} from '../lib/oauth';

type User = {
  id_token?: string,
  access_token?: string,
  refresh_token?: string
};

const initialUserContext = {
  user: {} as User,
  login: () => { },
  logout: () => { },
  exchangeCodeForToken: async (codeOrToken: string, grantType: string, codeVerifier?: string) => { return true; },
  loggedIn: false,
  checkTokenExpired: async (user: User) => { return true; }
};
const UserContext = createContext(initialUserContext);

function UserProvider({ children }: any) {
  const [user, setUser] = useState<User>({});
  const settings = useSettings();
  const [loggedIn, setLoggedIn] = useState(false);

  const isTokenExpired = (jwtToken: string) => {
    const [, payload] = jwtToken.split('.');
    const { exp: expires } = JSON.parse(atob(payload));
    if (typeof expires === 'number') {
      const expiryDate = new Date(expires * 1000);
      console.log("expiry:", expiryDate);
      return (expiryDate < new Date());
    }
    return true;
  }

  const checkTokenExpired = async (user: User) => {
    if (!(user && user.access_token)) {
      console.log("checkTokenExpired: no user token set")
      return true;
    }
    const isExpired = isTokenExpired(user.access_token);
    if (!isExpired) {
      console.log("checkTokenExpired: token not expired")
      return false;
    }
    if (user.refresh_token) {
      console.log("checkTokenExpired: refreshing expired token");
      const refreshed = await exchangeCodeForToken(user.refresh_token, 'refresh_token');
      if (refreshed) {
        return false;
      }
    }
    console.log("checkTokenExpired: unable to refresh expired token");
    return true;
  };

  // Load user
  useEffect(() => {
    if (chrome.storage) {
      chrome.storage.local.get('authTokens', (result: { authTokens?: User }) => {
        if (result.authTokens && result.authTokens.access_token) {
          const isExpired = isTokenExpired(result.authTokens.access_token);
          if (isExpired) {
            chrome.storage.local.remove('authTokens');
            setUser({});
            setLoggedIn(false);
            // try to refresh anyway
            if (result.authTokens.refresh_token) {
              exchangeCodeForToken(result.authTokens.refresh_token, 'refresh_token');
            }
          } else {
            setUser(result.authTokens);
            setLoggedIn(true);
          }
        }
      });
    } else {
      // we are not in the extension
      const authTokenStr = localStorage.getItem('authTokens');
      if (authTokenStr) {
        const authTokens = JSON.parse(authTokenStr);
        const isExpired = isTokenExpired(authTokens.access_token)
        if (isExpired) {
          logout();
        } else {
          setUser(authTokens);
          setLoggedIn(true);
        }
      } else {
        logout();
      }
    }

  }, []);

  // An authorization code is redeemed with the code verifier of the sign-in
  // that asked for it: passed in by the extension's sign-in, or kept in
  // sessionStorage across the redirect when the panel runs as a web page.
  const exchangeCodeForToken = useCallback(async (codeOrToken: string, grantType: string, codeVerifier?: string) => {
    const tokenEndpoint = `${settings.cognitoDomain}/oauth2/token`
    const redirectUri = chrome.runtime ? extensionRedirectUri(chrome.runtime.id) : LOCAL_REDIRECT_URI;
    let params: URLSearchParams;
    if (grantType === 'authorization_code') {
      const verifier = codeVerifier ?? sessionStorage.getItem(CODE_VERIFIER_STORAGE_KEY);
      sessionStorage.removeItem(CODE_VERIFIER_STORAGE_KEY);
      if (!verifier) {
        console.error('error exchanging code for token: this sign-in has no code verifier');
        return false;
      }
      params = tokenRequestBody({ type: 'authorization_code', code: codeOrToken, codeVerifier: verifier }, `${settings.clientId}`, redirectUri);
    } else {
      params = tokenRequestBody({ type: 'refresh_token', refreshToken: codeOrToken }, `${settings.clientId}`, redirectUri);
    }

    try {
      const response = await fetch(tokenEndpoint, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/x-www-form-urlencoded'
        }, body: params
      });

      if (!response.ok) {
        throw new Error(`HTTP ERROR! status: ${response.status}`);
      }
      const received = await response.json();
      // A refresh_token grant returns new access and ID tokens but not the
      // refresh token, so it is kept from the request; without it the next
      // expiry could not be refreshed and Log out would have nothing to revoke.
      const data = grantType === 'refresh_token' && !received.refresh_token
        ? { ...received, refresh_token: codeOrToken }
        : received;
      if (chrome.storage) {
        chrome.storage.local.set({ authTokens: data });
      } else {
        localStorage.setItem('authTokens', JSON.stringify(data));
      }
      setUser(data);
      setLoggedIn(true);
      return true;
    } catch (error) {
      console.error('error exchanging code for token', error);
      //throw error;
      return false;
    }
    return false;
  }, [settings]);

  const login = useCallback(async () => {
    console.log("start auth flow");

    const codeVerifier = createCodeVerifier();
    const codeChallenge = await codeChallengeFor(codeVerifier);
    if (chrome.identity) {
      const cognitoUrl = authorizeUrl(settings.cognitoDomain, `${settings.clientId}`, extensionRedirectUri(chrome.runtime.id), codeChallenge);
      const redirectURL = await chrome.identity.launchWebAuthFlow({
        url: cognitoUrl,
        interactive: true
      });
      if (redirectURL) {
        const url = new URL(redirectURL);
        const authorizationCode = url.searchParams.get("code");
        if (authorizationCode) exchangeCodeForToken(authorizationCode, 'authorization_code', codeVerifier);
        else console.error("No authorization code in redirect url.");
      } else {
        console.error("Error with login.");
      }
    } else {
      sessionStorage.setItem(CODE_VERIFIER_STORAGE_KEY, codeVerifier);
      window.location.href = authorizeUrl(settings.cognitoDomain, `${settings.clientId}`, LOCAL_REDIRECT_URI, codeChallenge);
    }
  }, [settings, exchangeCodeForToken]);

  // Signing out removes the stored tokens wherever they are kept: in the
  // extension's storage (chrome.storage.local) or, with the panel run as a web
  // page, in localStorage. The refresh token is then revoked, so a copy of it
  // can no longer get new tokens; that is best effort, since the stored tokens
  // are already gone.
  const logout = useCallback(() => {
    const refreshToken = user.refresh_token;
    if (typeof chrome !== 'undefined' && chrome.storage) {
      chrome.storage.local.remove('authTokens');
    }
    localStorage.removeItem('authTokens');
    setUser({});
    setLoggedIn(false);
    if (refreshToken && settings.cognitoDomain && settings.clientId) {
      fetch(`${settings.cognitoDomain}/oauth2/revoke`, {
        method: 'POST',
        headers: { 'Content-Type': 'application/x-www-form-urlencoded' },
        body: revokeRequestBody(refreshToken, `${settings.clientId}`),
      }).catch((error) => console.error('error revoking the refresh token', error));
    }
  }, [user, settings]);

  return (
    <UserContext.Provider value={{ user, login, logout, exchangeCodeForToken, loggedIn, checkTokenExpired }}>
      {children}
    </UserContext.Provider>
  );
}
export function useUserContext() {
  return useContext(UserContext);
}
export default UserProvider;
