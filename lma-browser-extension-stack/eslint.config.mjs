/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

// eslint's and typescript-eslint's recommended rules (from the former
// .eslintrc.json, which the Create React App build applied) and, of
// eslint-config-react-app's own rules, only the two React Hooks rules.
// Run with `npm run lint`.
import js from '@eslint/js';
import globals from 'globals';
import reactHooks from 'eslint-plugin-react-hooks';
import { defineConfig } from 'eslint/config';
import tseslint from 'typescript-eslint';

export default defineConfig(
  {
    // public/ is copied into the extension unbundled: the service worker, the
    // content scripts (including a vendored copy of mutation-summary) and the
    // recorder page. It was never linted by the build and is not linted here.
    ignores: ['build/', 'node_modules/', 'public/', 'e2e/'],
  },
  {
    files: ['src/**/*.{js,ts,tsx}', '*.{js,mjs,mts}'],
    extends: [js.configs.recommended, tseslint.configs.recommended],
    languageOptions: {
      ecmaVersion: 2022,
      sourceType: 'module',
      globals: { ...globals.browser, ...globals.webextensions },
    },
    plugins: { 'react-hooks': reactHooks },
    rules: {
      'react-hooks/rules-of-hooks': 'error',
      'react-hooks/exhaustive-deps': 'warn',
      // Warnings, not errors, as the Create React App build reported them: the
      // panel carries a backlog of unused imports and `any` types (about 130
      // findings), and clearing it is a change of its own.
      '@typescript-eslint/no-explicit-any': 'warn',
      '@typescript-eslint/no-unused-vars': 'warn',
      'no-useless-assignment': 'warn',
    },
  },
  {
    // A byte-for-byte copy of the Stream Audio/Video page's module (held to it
    // by panel-video.test.ts), whose eslint-disable comments name that
    // project's airbnb rules.
    files: ['src/lib/screen-video.js'],
    linterOptions: { reportUnusedDisableDirectives: 'off' },
  },
  {
    files: ['src/**/*.test.{ts,tsx}', 'src/setupTests.ts', '*.{js,mjs,mts}'],
    languageOptions: { globals: { ...globals.node, ...globals.vitest } },
  },
);
