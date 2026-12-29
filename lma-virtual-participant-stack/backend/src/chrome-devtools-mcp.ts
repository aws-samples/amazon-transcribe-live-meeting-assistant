/**
 * How the Virtual Participant starts the Chrome DevTools MCP server.
 *
 * The server is the `chrome-devtools-mcp` package that package.json pins, run
 * with this Node.js from the image's node_modules. The image has no npm or npx.
 */
import { readFileSync } from 'fs';
import { dirname, join } from 'path';
import { fileURLToPath } from 'url';

const PACKAGE = 'chrome-devtools-mcp';

/** The image's node_modules: beside dist/, where this file is compiled to. */
export const defaultNodeModules = (): string =>
    join(dirname(fileURLToPath(import.meta.url)), '..', 'node_modules');

/** The command and arguments that run the server against the browser on `browserUrl`. */
export const chromeDevtoolsMcpCommand = (
    browserUrl: string,
    nodeModules: string = defaultNodeModules(),
): { command: string; args: string[] } => {
    const root = join(nodeModules, PACKAGE);
    const manifest = JSON.parse(readFileSync(join(root, 'package.json'), 'utf8'));
    const bin = typeof manifest.bin === 'string' ? manifest.bin : manifest.bin?.[PACKAGE];
    if (!bin) {
        throw new Error(`${PACKAGE} ${manifest.version} declares no ${PACKAGE} executable`);
    }
    return {
        command: process.execPath,
        args: [join(root, bin), `--browserUrl=${browserUrl}`, '--headless=false'],
    };
};
