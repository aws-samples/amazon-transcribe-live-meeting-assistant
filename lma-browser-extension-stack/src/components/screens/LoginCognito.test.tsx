/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
// The sign-in screen with the panel run as a web page: the authorization code
// the hosted UI redirects back with is redeemed once, after render, and is no
// longer in the address afterwards. The user context is a fake.
import { StrictMode } from 'react';
import { render, waitFor } from '@testing-library/react';
import LoginCognito from './LoginCognito';

const exchangeCodeForToken = vi.fn(async () => true);

vi.mock('../../context/UserContext', () => ({
  useUserContext: () => ({
    login: vi.fn(),
    loggedIn: false,
    exchangeCodeForToken,
    checkTokenExpired: vi.fn(),
  }),
}));
vi.mock('../../context/NavigationContext', () => ({
  useNavigation: () => ({ navigate: vi.fn() }),
}));

beforeEach(() => {
  exchangeCodeForToken.mockClear();
  (global as any).chrome = {};
});

afterEach(() => {
  delete (global as any).chrome;
  window.history.replaceState(null, '', '/');
});

it('redeems the code in the address once and removes it, also when effects run twice', async () => {
  window.history.replaceState(null, '', '/?code=the-code');
  const { rerender } = render(
    <StrictMode>
      <LoginCognito />
    </StrictMode>,
  );
  rerender(
    <StrictMode>
      <LoginCognito />
    </StrictMode>,
  );
  await waitFor(() => expect(exchangeCodeForToken).toHaveBeenCalled());
  expect(exchangeCodeForToken).toHaveBeenCalledTimes(1);
  expect(exchangeCodeForToken).toHaveBeenCalledWith('the-code', 'authorization_code');
  expect(window.location.search).toBe('');
});

it('redeems nothing when the address has no code', () => {
  render(<LoginCognito />);
  expect(exchangeCodeForToken).not.toHaveBeenCalled();
});
