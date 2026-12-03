/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/// <reference types="vitest/config" />
import { defineConfig } from 'vite';
import react from '@vitejs/plugin-react';

// The build is an unpacked browser extension, not a web site:
//
// - Only the side panel (index.html + src/) is bundled. The service worker,
//   the content scripts, the recorder page and manifest.json live in public/
//   and are copied to the output unchanged, at the paths manifest.json names.
//   Nothing in public/ may import from src/.
// - `base: './'` makes the panel's script and style URLs relative to
//   index.html, so they resolve inside the extension whatever its origin.
// - The output stays in build/: the CodeBuild project in template.yaml writes
//   lma_config.json into build/ and zips its contents, and the Playwright smoke
//   test (e2e/) loads build/ as the unpacked extension.
// - The extension pages' content security policy allows only the extension's
//   own scripts. Vite emits the panel as an external module script and inlines
//   no script into index.html, and `modulePreload.polyfill` is off so it does
//   not add one.
export default defineConfig({
  base: './',
  plugins: [react()],
  build: {
    outDir: 'build',
    emptyOutDir: true,
    modulePreload: { polyfill: false },
    // Cloudscape alone is over Vite's default 500 kB warning threshold, and an
    // extension page loads from disk, so one large chunk costs nothing.
    chunkSizeWarningLimit: 2000,
  },
  test: {
    globals: true,
    environment: 'jsdom',
    setupFiles: './src/setupTests.ts',
    include: ['src/**/*.test.{ts,tsx}'],
    // Cloudscape ships ES modules that import CSS; inline them so the CSS
    // imports go through Vite rather than Node.
    server: { deps: { inline: [/@cloudscape-design/] } },
  },
});
