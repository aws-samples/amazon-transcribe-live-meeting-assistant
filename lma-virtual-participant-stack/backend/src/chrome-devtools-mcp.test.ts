import { test } from 'node:test';
import assert from 'node:assert/strict';
import { mkdtempSync, mkdirSync, writeFileSync } from 'fs';
import { tmpdir } from 'os';
import { join } from 'path';
import { chromeDevtoolsMcpCommand, defaultNodeModules } from './chrome-devtools-mcp.js';

const fakeModules = (manifest: object): string => {
    const dir = mkdtempSync(join(tmpdir(), 'mcp-'));
    mkdirSync(join(dir, 'chrome-devtools-mcp'));
    writeFileSync(join(dir, 'chrome-devtools-mcp', 'package.json'), JSON.stringify(manifest));
    return dir;
};

test('runs the pinned package with this Node.js, not npx', () => {
    const modules = fakeModules({ version: '1.17.0', bin: { 'chrome-devtools-mcp': './out/bin/mcp.js' } });

    const { command, args } = chromeDevtoolsMcpCommand('http://127.0.0.1:9222', modules);

    assert.equal(command, process.execPath);
    assert.equal(args[0], join(modules, 'chrome-devtools-mcp', 'out/bin/mcp.js'));
    assert.deepEqual(args.slice(1), ['--browserUrl=http://127.0.0.1:9222', '--headless=false']);
});

test('refuses a package that declares no server executable', () => {
    const modules = fakeModules({ version: '9.0.0', bin: { other: './x.js' } });

    assert.throws(() => chromeDevtoolsMcpCommand('http://127.0.0.1:9222', modules), /declares no chrome-devtools-mcp/);
});

test('the installed package declares the server executable', () => {
    const { args } = chromeDevtoolsMcpCommand('http://127.0.0.1:9222', defaultNodeModules());

    assert.match(args[0], /node_modules\/chrome-devtools-mcp\/.+\.js$/);
});
