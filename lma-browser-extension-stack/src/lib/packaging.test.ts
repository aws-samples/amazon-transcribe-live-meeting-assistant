/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * Checks the source layout the extension build relies on.
 *
 * Vite bundles only the side panel (index.html and src/). Everything else that
 * manifest.json names is copied from public/ to the root of build/ unchanged,
 * so each such path must exist under public/, and nothing but the panel may be
 * expected to come out of the bundler. The panel's page must load its code as
 * an external script: extension pages refuse inline scripts.
 *
 * The manifest's version fields hold tokens that the publish step
 * (lib/lma_sdk/lma_sdk/_core/publish.py) replaces in package.json and
 * public/manifest.json before the source is zipped; a literal version here
 * would ship every build with the same one.
 */

import fs from 'fs';
import path from 'path';

const ROOT = path.join(__dirname, '..', '..');
const PUBLIC = path.join(ROOT, 'public');
const manifest = JSON.parse(fs.readFileSync(path.join(PUBLIC, 'manifest.json'), 'utf8'));

/** Every extension-relative path that manifest.json names. */
const manifestPaths = (): string[] => [
  manifest.background.service_worker,
  manifest.side_panel.default_path,
  manifest.action.default_icon,
  ...manifest.content_scripts.flatMap((entry: { js?: string[] }) => entry.js ?? []),
  ...manifest.web_accessible_resources.flatMap((entry: { resources: string[] }) => entry.resources),
];

describe('extension packaging', () => {
  it('builds the side panel page the manifest opens from index.html', () => {
    expect(manifest.side_panel.default_path).toBe('index.html');
    expect(fs.existsSync(path.join(ROOT, 'index.html'))).toBe(true);
    // In public/ as well, the copy would overwrite the built page.
    expect(fs.existsSync(path.join(PUBLIC, 'index.html'))).toBe(false);
  });

  it('has every other file the manifest names in public/, which is copied as is', () => {
    const missing = manifestPaths()
      .filter((p) => p !== 'index.html')
      .filter((p) => !fs.existsSync(path.join(PUBLIC, p)));
    expect(missing).toEqual([]);
  });

  it('loads the side panel from one external module script and runs no inline script', () => {
    const html = fs.readFileSync(path.join(ROOT, 'index.html'), 'utf8');
    const page = new DOMParser().parseFromString(html, 'text/html');
    const scripts = [...page.querySelectorAll('script')];
    expect(scripts).toHaveLength(1);
    expect(scripts[0].getAttribute('type')).toBe('module');
    expect(scripts[0].getAttribute('src')).toBe('/src/index.tsx');
    expect(scripts[0].textContent?.trim()).toBe('');
    // No inline event handlers either (onload=..., onclick=...).
    const handlers = [...page.querySelectorAll('*')]
      .flatMap((el) => [...el.attributes].map((a) => a.name))
      .filter((name) => name.startsWith('on'));
    expect(handlers).toEqual([]);
  });

  it('keeps the version tokens the publish step replaces', () => {
    expect(manifest.version).toBe('<CHROME_VERSION_TOKEN>');
    expect(manifest.version_name).toBe('<VERSION_TOKEN>');
    const pkg = JSON.parse(fs.readFileSync(path.join(ROOT, 'package.json'), 'utf8'));
    expect(pkg.version).toBe('<VERSION_TOKEN>');
  });
});
