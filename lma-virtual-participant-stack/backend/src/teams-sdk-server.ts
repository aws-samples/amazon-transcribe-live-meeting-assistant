import * as http from 'http';
import * as fs from 'fs';
import * as path from 'path';
import { fileURLToPath } from 'url';
import { AddressInfo } from 'net';
import { createLogger } from './logger.js';
import { packageFile } from './deploy-time-components.js';

const log = createLogger('teams-sdk-server');

const distDir = path.dirname(fileURLToPath(import.meta.url));

const CONTENT_TYPES: Record<string, string> = {
    '.html': 'text/html; charset=utf-8',
    '.js': 'text/javascript; charset=utf-8',
    '.mjs': 'text/javascript; charset=utf-8',
    '.css': 'text/css; charset=utf-8',
    '.json': 'application/json; charset=utf-8',
    '.wasm': 'application/wasm',
    '.map': 'application/json; charset=utf-8',
    '.svg': 'image/svg+xml',
    '.woff': 'font/woff',
    '.woff2': 'font/woff2',
};

function contentTypeFor(filePath: string): string {
    return CONTENT_TYPES[path.extname(filePath).toLowerCase()] || 'application/octet-stream';
}

const PAGE_HTML = `<!DOCTYPE html>
<html lang="en">
<head>
  <meta charset="utf-8" />
  <meta name="viewport" content="width=device-width, initial-scale=1" />
  <title>LMA Teams</title>
  <style>html,body{width:100%;height:100%;margin:0;background:#0b0b0b;}#lma-root{width:100vw;height:100vh;}</style>
</head>
<body>
  <div id="lma-root"></div>
  <script src="/teams-sdk-page.bundle.js"></script>
</body>
</html>`;

/**
 * The Azure Communication Services build the page loads before its bundle
 * (teams-sdk-entry.ts): URL path -> [package, file in the package]. It is left out
 * of the bundle and, on EC2 and FARGATE, added to the image at deployment.
 */
export const ACS_SCRIPTS: Readonly<Record<string, readonly [string, string]>> = {
    '/acs/communication-calling.js': ['@azure/communication-calling', 'dist/sdk.bundle.js'],
};

/** The files ACS_SCRIPTS names; throws ComponentMissingError when one is absent. */
export function resolveAcsScripts(resolve?: (id: string) => string): Map<string, string> {
    const files = new Map<string, string>();
    for (const [urlPath, [name, file]] of Object.entries(ACS_SCRIPTS)) {
        files.set(urlPath, packageFile(name, file, resolve));
    }
    return files;
}

export interface TeamsSdkServerHandle {
    origin: string;
    close: () => Promise<void>;
}

export async function startTeamsSdkServer(): Promise<TeamsSdkServerHandle> {
    const acsScripts = resolveAcsScripts();
    const server = http.createServer((req, res) => {
        const rawPath = (req.url || '/').split('?')[0];
        const urlPath = decodeURIComponent(rawPath);

        if (urlPath === '/' || urlPath === '/index.html') {
            res.writeHead(200, { 'Content-Type': 'text/html; charset=utf-8' });
            res.end(PAGE_HTML);
            return;
        }

        const acsScript = acsScripts.get(urlPath);
        if (acsScript) {
            fs.readFile(acsScript, (err, data) => {
                if (err) {
                    res.writeHead(404);
                    res.end('not found');
                    return;
                }
                res.writeHead(200, { 'Content-Type': 'text/javascript; charset=utf-8' });
                res.end(data);
            });
            return;
        }

        const candidate = path.normalize(path.join(distDir, urlPath));
        if (candidate !== distDir && !candidate.startsWith(distDir + path.sep)) {
            res.writeHead(403);
            res.end('forbidden');
            return;
        }
        fs.readFile(candidate, (err, data) => {
            if (err) {
                res.writeHead(404);
                res.end('not found');
                return;
            }
            res.writeHead(200, { 'Content-Type': contentTypeFor(candidate) });
            res.end(data);
        });
    });

    await new Promise<void>((resolve, reject) => {
        server.once('error', reject);
        server.listen(0, '127.0.0.1', () => resolve());
    });

    const port = (server.address() as AddressInfo).port;
    // The ACS calling SDK's secure-context check accepts the literal hostname
    // "localhost" but rejects "127.0.0.1"; the listener stays bound to loopback.
    const origin = `http://localhost:${port}`;
    log.info(`[teams-sdk] embed server listening on ${origin}`);

    return {
        origin,
        close: () =>
            new Promise<void>((resolve) => {
                server.close(() => resolve());
            }),
    };
}
