/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */
import React from 'react';
import { createRoot } from 'react-dom/client';
import './index.css';

import { loadRuntimeConfig } from './runtime-env';

// Several modules read the deployment configuration when they are first
// evaluated, so the App is imported only after /runtime-config.json is loaded.
const start = async () => {
  await loadRuntimeConfig();
  const { default: App } = await import('./App');
  const root = createRoot(document.getElementById('root'));
  root.render(
    <React.StrictMode>
      <App />
    </React.StrictMode>,
  );
};

start();
