/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/*
 * THIRD-PARTY-LICENSES.txt in the web UI build (scripts/third-party-notices.js):
 * every package compiled into the bundle is named in it, with its version and
 * licence, in the attribution format, and the build stops when one is not.
 */

import { readFileSync, readdirSync, existsSync } from 'node:fs';
import { join, resolve } from 'node:path';
import thirdPartyNotices, {
  HEADER,
  NO_COPYRIGHT,
  NOTICES_DIR,
  SEPARATOR,
  bundledPackages,
  buildNotices,
  checkNotices,
  chunkModuleIds,
  copyrightLines,
  describe as describeEntry,
  entryHeading,
  formatNotices,
  packageRoot,
  vendoredEntries,
} from '../scripts/third-party-notices';

const UI = resolve(__dirname, '..');
const NM = join(UI, 'node_modules');
const version = (name) => JSON.parse(readFileSync(join(NM, name, 'package.json'), 'utf8')).version;

/* A nested node_modules package, to check that the innermost package is the one named. */
const nestedPackage = () => {
  const found = readdirSync(NM)
    .filter((n) => !n.startsWith('.') && !n.startsWith('@'))
    .find((n) => existsSync(join(NM, n, 'node_modules')));
  if (!found) return null;
  const inner = readdirSync(join(NM, found, 'node_modules')).find(
    (n) => !n.startsWith('.') && !n.startsWith('@') && existsSync(join(NM, found, 'node_modules', n, 'package.json')),
  );
  return inner ? { outer: found, inner, dir: join(NM, found, 'node_modules', inner) } : null;
};

const SAMPLE_IDS = [
  join(NM, 'dompurify/dist/purify.es.mjs'),
  join(NM, 'elkjs/lib/elk.bundled.js'),
  join(NM, '@novnc/novnc/lib/rfb.js'),
  join(NM, 'mermaid/dist/mermaid.core.mjs'),
  `${join(NM, 'react/index.js')}?commonjs-es-import`,
  '\0vite/preload-helper.js',
  join(UI, 'src/App.jsx'),
];

const fakeEntry = (name, extra = {}) => ({
  name,
  version: '1.0.0',
  url: `https://example.com/${name}`,
  declared: 'MIT',
  files: [{ name: 'LICENSE', text: `Copyright (c) 2020 ${name} authors\n\nPermission is hereby granted.` }],
  ...extra,
});

describe('the packages of the bundle', () => {
  it('maps module ids to the package that holds them, scoped and nested included', () => {
    expect(packageRoot(join(NM, '@novnc/novnc/lib/rfb.js'))).toBe(join(NM, '@novnc/novnc'));
    expect(packageRoot(`${join(NM, 'react/index.js')}?x=1`)).toBe(join(NM, 'react'));
    expect(packageRoot('\0commonjsHelpers.js')).toBeNull();
    expect(packageRoot(join(UI, 'src/App.jsx'))).toBeNull();
    const nested = nestedPackage();
    if (nested) {
      expect(packageRoot(join(nested.dir, 'index.js'))).toBe(nested.dir);
    }
  });

  it('reads the chunks of an output bundle and leaves out assets', () => {
    const bundle = {
      'a.js': { type: 'chunk', moduleIds: ['/x/node_modules/a/index.js'] },
      'b.css': { type: 'asset', source: '' },
      'c.js': { type: 'chunk', modules: { '/x/node_modules/c/index.js': {} } },
    };
    expect(chunkModuleIds(bundle)).toEqual(['/x/node_modules/a/index.js', '/x/node_modules/c/index.js']);
  });

  it('names every bundled package with its version and licence', () => {
    const { text, packages } = buildNotices(SAMPLE_IDS);
    expect(packages.map((p) => p.name).sort()).toEqual(['@novnc/novnc', 'dompurify', 'elkjs', 'mermaid', 'react']);
    packages.forEach((p) => {
      expect(text).toContain(entryHeading(p.name, p.version));
    });
    expect(text).toContain(`** elkjs; version ${version('elkjs')} -- https://github.com/kieler/elkjs`);
    expect(text).toContain(`** dompurify; version ${version('dompurify')} -- `);
    expect(text).toContain(`** @novnc/novnc; version ${version('@novnc/novnc')} -- `);
    expect(text).toContain(`** mermaid; version ${version('mermaid')} -- `);
    expect(text).toContain(`** react; version ${version('react')} -- `);
  });

  it('fails when a bundled package is missing from the file', () => {
    const { text, packages } = buildNotices(SAMPLE_IDS);
    const elk = text.indexOf(entryHeading('elkjs', version('elkjs')));
    const next = text.indexOf(`\n${SEPARATOR}\n`, elk);
    const dropped = text.slice(0, elk) + text.slice(next + SEPARATOR.length + 2);
    expect(() => checkNotices(dropped, packages)).toThrow(/elkjs/);
    expect(() => checkNotices(text, packages)).not.toThrow();
  });

  it('lists the third-party files under public/ at the versions there', () => {
    const entries = vendoredEntries();
    const byName = Object.fromEntries(entries.map((e) => [e.name, e]));
    const purify = readFileSync(join(UI, 'public/js/purify.min.js'), 'utf8').slice(0, 400);
    const marked = readFileSync(join(UI, 'public/js/marked.min.js'), 'utf8').slice(0, 400);
    expect(purify).toContain(`DOMPurify ${byName.DOMPurify.version}`);
    expect(marked).toContain(`marked v${byName.marked.version}`);
    expect(byName.DOMPurify.license).toBe('Apache-2.0');
    expect(byName['web-audio-samples'].note).toContain('worklets/recording-processor.js');
    const { text } = buildNotices(SAMPLE_IDS);
    entries.forEach((e) => expect(text).toContain(entryHeading(e.name, e.version)));
  });
  it('names the react-icons icon sets the bundle holds', () => {
    const ids = [join(NM, 'react-icons/fi/index.mjs'), join(NM, 'react-icons/md/index.mjs')];
    const { text } = buildNotices(ids);
    expect(text).toContain('The web UI includes these react-icons icon sets: fi, md.');
  });
});

describe('the attribution format', () => {
  it('starts with the header and separates entries with a line of dashes', () => {
    const text = formatNotices([describeEntry(fakeEntry('b-pkg')), describeEntry(fakeEntry('a-pkg'))]);
    expect(text.startsWith(`${HEADER}\n\n** a-pkg; version 1.0.0 -- https://example.com/a-pkg\n`)).toBe(true);
    expect(text).toContain(`\n\n${SEPARATOR}\n\n** b-pkg; version 1.0.0 -- `);
    expect(text.split(`\n${SEPARATOR}\n`)).toHaveLength(2);
    expect(text).toContain('Copyright (c) 2020 a-pkg authors\nLicense: MIT\n');
  });

  it('says so when a package has no copyright statement', () => {
    const entry = describeEntry(fakeEntry('plain', { files: [{ name: 'LICENSE', text: 'Permission is granted.' }] }));
    expect(formatNotices([entry])).toContain(`-- https://example.com/plain\n${NO_COPYRIGHT}\nLicense: MIT\n`);
  });

  it('reads copyright statements and not the clauses of licence texts', () => {
    const lines = copyrightLines([
      '   (c) You must retain, in the Source form of any Derivative Works',
      'the above copyright notice and this permission notice shall be included',
      'Copyright [yyyy] [name of copyright owner]',
      'noVNC is Copyright (C) 2022 The noVNC authors',
      'Copyright 2018 Google, Inc.',
      'Copyright (c) Meta Platforms, Inc. and affiliates.',
      'Copyright (c) Meta Platforms, Inc. and affiliates.',
    ]);
    expect(lines).toEqual([
      'noVNC is Copyright (C) 2022 The noVNC authors',
      'Copyright 2018 Google, Inc.',
      'Copyright (c) Meta Platforms, Inc. and affiliates.',
    ]);
  });

  it('uses the standard licence text when a package ships no licence file', () => {
    const entry = describeEntry(fakeEntry('no-file', { declared: 'Apache-2.0', files: [] }));
    expect(entry.texts[0]).toContain('Apache License');
    expect(entry.copyrights).toEqual([]);
    expect(() => describeEntry(fakeEntry('odd', { declared: 'Unknown-1.0', files: [] }))).toThrow(
      /notices\/spdx\/Unknown-1.0.txt/,
    );
    expect(existsSync(join(NOTICES_DIR, 'spdx', 'MIT.txt'))).toBe(true);
  });
});

describe('licence choices and source code', () => {
  it('states that dompurify is used under Apache-2.0 and elkjs under EPL-2.0', () => {
    const { text } = buildNotices(SAMPLE_IDS);
    const entryOf = (name) => {
      const start = text.indexOf(entryHeading(name, version(name)));
      return text.slice(start, text.indexOf(`\n${SEPARATOR}\n`, start));
    };
    expect(entryOf('dompurify')).toMatch(/\nLicense: Apache-2\.0\n.*uses it under the Apache License 2\.0/);
    expect(entryOf('elkjs')).toMatch(/\nLicense: EPL-2\.0\n.*uses it under the Eclipse Public License 2\.0/);
  });

  it('gives the version and source of each MPL and EPL package', () => {
    const { text } = buildNotices(SAMPLE_IDS);
    const elk = version('elkjs');
    const novnc = version('@novnc/novnc');
    expect(text).toContain(
      `Source code of elkjs ${elk}: https://registry.npmjs.org/elkjs/-/elkjs-${elk}.tgz , https://github.com/kieler/elkjs/tree/${elk}`,
    );
    expect(text).toContain(
      `Source code of @novnc/novnc ${novnc}: https://registry.npmjs.org/@novnc/novnc/-/novnc-${novnc}.tgz , https://github.com/novnc/noVNC/tree/v${novnc}`,
    );
  });

  it("names each listed package's file and SHA-256 in the release's sources/", () => {
    const { text } = buildNotices(SAMPLE_IDS);
    const listed = JSON.parse(readFileSync(join(NOTICES_DIR, 'third-party-sources.json'), 'utf8'));
    const names = ['elkjs', '@novnc/novnc', 'dompurify'];
    names.forEach((name) => {
      const item = listed.packages.find((p) => p.name === name && p.version === version(name));
      expect(item, `${name} ${version(name)} in notices/third-party-sources.json`).toBeTruthy();
      expect(text).toContain(
        `Also published with every Live Meeting Assistant release: sources/${item.file} , SHA-256 ${item.sha256}`,
      );
    });
    const vendored = listed.packages.find((p) => p.name === 'dompurify' && p.version !== version('dompurify'));
    expect(text).toContain(`sources/${vendored.file} , SHA-256 ${vendored.sha256}`);
  });

  it('stops the build for an MPL or EPL package with no source address', () => {
    expect(() => describeEntry(fakeEntry('mpl-pkg', { declared: 'MPL-2.0' }))).toThrow(/SOURCES/);
    expect(() => describeEntry(fakeEntry('epl-pkg', { declared: 'EPL-2.0' }))).toThrow(/SOURCES/);
  });

  it('stops the build for a choice of licences that is not settled', () => {
    expect(() => describeEntry(fakeEntry('dual-pkg', { declared: 'MIT OR Apache-2.0' }))).toThrow(/ELECTIONS/);
    expect(() => describeEntry(fakeEntry('undeclared', { declared: '' }))).toThrow(/declares no licence/);
  });

  it('reads the licence of a package that declares none or offers a choice', () => {
    const ids = SAMPLE_IDS.concat([join(NM, 'khroma/dist/index.js'), join(NM, 'rgbcolor/index.js')]);
    const packages = bundledPackages(ids).map((p) => p.name);
    expect(packages).toEqual(expect.arrayContaining(['khroma', 'rgbcolor']));
    const { text } = buildNotices(ids);
    expect(text).toMatch(/\*\* khroma; version [^\n]+\n(?:[^\n]+\n)*License: MIT\n/);
    expect(text).toMatch(/\*\* rgbcolor; version [^\n]+\n(?:[^\n]+\n)*License: MIT\n/);
  });
});

describe('the build', () => {
  it('registers the notices plugin for vite build', () => {
    const config = readFileSync(join(UI, 'vite.config.js'), 'utf8');
    expect(config).toMatch(/import thirdPartyNotices from '\.\/scripts\/third-party-notices\.js';/);
    expect(config).toMatch(/plugins: \[[\s\S]*thirdPartyNotices\(\),[\s\S]*\],/);
    const plugin = thirdPartyNotices();
    expect(plugin.apply).toBe('build');
    expect(typeof plugin.generateBundle).toBe('function');
  });

  it('emits the file at the root of the build, next to index.html', () => {
    const emitted = [];
    const plugin = thirdPartyNotices();
    plugin.generateBundle.call(
      {
        emitFile: (f) => emitted.push(f),
        error: (m) => {
          throw new Error(m);
        },
      },
      {},
      { 'assets/index.js': { type: 'chunk', moduleIds: SAMPLE_IDS } },
    );
    expect(emitted).toHaveLength(1);
    expect(emitted[0].fileName).toBe('THIRD-PARTY-LICENSES.txt');
    expect(emitted[0].source.startsWith(HEADER)).toBe(true);
  });
});
