/*
 * Copyright (c) 2025 Amazon.com
 * This file is licensed under the MIT-0 License.
 * See the LICENSE file in the project root for full license information.
 */

/**
 * The one client this task uses to call the LMA API, signed with its IAM role.
 *
 * Two identical copies, one in the WebSocket transcriber
 * (lma-websocket-transcriber-stack/source/app/src/lma-api.ts) and one in the
 * Virtual Participant (lma-virtual-participant-stack/backend/src/lma-api.ts);
 * lma-ai-stack/test/test_api_client_copies_agree.py keeps them equal, so edit
 * both. It imports only packages both have.
 *
 * `createLmaApiCaller()` returns a `LmaApiCaller`: `(query, variables)` to the
 * response in the GraphQL shape, `{ data, errors }`, plus the HTTP status. The
 * root field and its arguments are read from the document and sent on the
 * transport `LMA_API_TRANSPORT` names; the answer (the field's value) is
 * reduced to the document's selection set.
 *
 * - `lambda` (what the stacks set: these tasks run inside the VPC): the
 *   task's own API function, `LMA_API_FUNCTION`, is invoked with
 *   `{"field": ..., "arguments": {...}}` (`lambda:InvokeFunction`, with the
 *   task's role). No HTTPS request goes to API Gateway, so how the VPC
 *   resolves execute-api names does not matter. The function answers as the
 *   IAM route answers, and the answer is read the same way.
 * - `rest` (the default when unset): `POST <LMA_API_URL>/iam/op/<field>` with
 *   `{"arguments": {...}}`, signed for `execute-api`.
 *
 * Any other value is refused.
 */
import { createHash, createHmac } from 'node:crypto';
import { readFileSync } from 'node:fs';

import { InvokeCommand, LambdaClient } from '@aws-sdk/client-lambda';
import { defaultProvider } from '@aws-sdk/credential-provider-node';
import { SignatureV4 } from '@smithy/signature-v4';

export interface LmaApiError {
    readonly message?: string;
    readonly errorType?: string;
    readonly path?: readonly string[];
}

export interface LmaApiResponse {
    readonly data?: Record<string, unknown> | null;
    readonly errors?: readonly LmaApiError[];
    /**
     * The HTTP status as callers read it: 200 for an answer that carries the
     * API's errors (a field's error), the real status otherwise.
     */
    readonly httpStatus?: number;
}

/** Sends one GraphQL operation. Injected in tests. */
export type LmaApiCaller = (query: string, variables: Record<string, unknown>) => Promise<LmaApiResponse>;

export type LmaApiTransport = 'rest' | 'lambda';

export const TRANSPORT_ENV = 'LMA_API_TRANSPORT';
export const API_URL_ENV = 'LMA_API_URL';
export const API_FUNCTION_ENV = 'LMA_API_FUNCTION';
/**
 * A JSON file with `accessKeyId` and `secretAccessKey` to sign the API requests
 * with, in place of the task's credentials. The local deployment sets it
 * (docs/local-deployment.md): its server gives each backend a key of its own
 * for the API, while the task's other AWS calls keep the credentials they have.
 * Read when a request is signed (on the lambda transport the Lambda client keeps
 * what it read), so the file must be written before the first request.
 */
export const CREDENTIALS_FILE_ENV = 'LMA_API_CREDENTIALS_FILE';
export const DEFAULT_TIMEOUT_MS = 30_000;

type Credentials = { accessKeyId: string; secretAccessKey: string; sessionToken?: string };
type CredentialProvider = () => Promise<Credentials>;

/** What the `lambda` transport needs of a Lambda client. Injected in tests. */
export interface LmaApiLambdaClient {
    send(
        command: InvokeCommand,
        options?: { abortSignal?: AbortSignal }
    ): Promise<{ StatusCode?: number; FunctionError?: string; Payload?: Uint8Array }>;
}

export interface LmaApiCallerOptions {
    /** The region to sign for when the URL does not name one. */
    readonly region: string;
    /** `lambda` or `rest`; `LMA_API_TRANSPORT` when absent, else `rest`. */
    readonly transport?: string;
    /** The REST API's base URL; `LMA_API_URL` when absent. */
    readonly apiUrl?: string;
    /** The API function's ARN (`lambda`); `LMA_API_FUNCTION` when absent. */
    readonly functionName?: string;
    /** Abandons a request not answered by then. */
    readonly timeoutMs?: number;
    /** For tests: credentials, and the fetch to send with. */
    readonly credentials?: CredentialProvider;
    readonly fetchImpl?: typeof fetch;
    readonly lambdaClient?: LmaApiLambdaClient;
}

/** The transport named by `value`, else `LMA_API_TRANSPORT`, else `rest`. */
export const transportName = (value?: string): LmaApiTransport => {
    const name = (value ?? process.env[TRANSPORT_ENV] ?? '').trim().toLowerCase() || 'rest';
    if (name !== 'rest' && name !== 'lambda') {
        const reason = name === 'appsync' ? ' (the LMA API is served by its REST API only)' : '';
        throw new Error(`${TRANSPORT_ENV}=${JSON.stringify(name)} is not lambda or rest${reason}`);
    }
    return name;
};

/**
 * Where the API requests go on the configured transport: the API function's
 * ARN (`lambda`) or the REST API's base URL (`rest`); '' when it is not
 * configured, which callers read as "no LMA API".
 */
export const lmaApiTarget = (options: { transport?: string; apiUrl?: string; functionName?: string } = {}): string => {
    if (transportName(options.transport) === 'lambda') {
        return options.functionName ?? process.env[API_FUNCTION_ENV] ?? '';
    }
    return options.apiUrl ?? process.env[API_URL_ENV] ?? '';
};

/** The credentials in `path` (see CREDENTIALS_FILE_ENV). */
export const fileCredentials = (path: string): CredentialProvider => async () => {
    const parsed = JSON.parse(readFileSync(path, 'utf8')) as Partial<Credentials>;
    if (typeof parsed.accessKeyId !== 'string' || typeof parsed.secretAccessKey !== 'string') {
        throw new Error(`${CREDENTIALS_FILE_ENV} names a file without accessKeyId and secretAccessKey`);
    }
    return { accessKeyId: parsed.accessKeyId, secretAccessKey: parsed.secretAccessKey };
};

/** The file's credentials when CREDENTIALS_FILE_ENV is set, else the task's. */
const taskCredentials = (): CredentialProvider => {
    const path = (process.env[CREDENTIALS_FILE_ENV] ?? '').trim();
    return path ? fileCredentials(path) : defaultProvider();
};

/** `arn:<partition>:lambda:<region>:<account>:function:<name>`. */
const FUNCTION_ARN = /^arn:aws[a-z-]*:lambda:([a-z0-9-]+):\d{12}:function:[A-Za-z0-9_-]{1,64}$/;

// ── the document ────────────────────────────────────────────────────────────

export class DocumentError extends Error {
    constructor(message: string) {
        super(message);
        this.name = 'DocumentError';
    }
}

export interface SelectedField {
    readonly name: string;
    readonly alias?: string;
    readonly selections: readonly SelectedField[];
}

export interface RootField {
    readonly operation: string;
    readonly name: string;
    readonly arguments: Record<string, unknown>;
    readonly selections: readonly SelectedField[];
}

type Token = { kind: string; value: string };

const TOKEN =
    /([\s,\ufeff]+|#[^\n\r]*)|(\.\.\.)|("""(?:\\"""|[^"]|"(?!""))*""")|("(?:\\.|[^"\\\n\r])*")|(-?(?:0|[1-9][0-9]*)(?:\.[0-9]+)?(?:[eE][+-]?[0-9]+)?)|([_A-Za-z][_0-9A-Za-z]*)|([!$&():=@[\]{|}])/y;
const KINDS = ['ignored', 'spread', 'block', 'string', 'number', 'name', 'punct'];
const ESCAPES: Record<string, string> = { '"': '"', '\\': '\\', '/': '/', b: '\b', f: '\f', n: '\n', r: '\r', t: '\t' };

const tokenize = (text: string): Token[] => {
    const tokens: Token[] = [];
    TOKEN.lastIndex = 0;
    while (TOKEN.lastIndex < text.length) {
        const at = TOKEN.lastIndex;
        const match = TOKEN.exec(text);
        if (!match) {
            throw new DocumentError(`Unexpected character ${JSON.stringify(text[at])} at offset ${at}`);
        }
        const group = match.slice(1).findIndex((value) => value !== undefined);
        if (KINDS[group] !== 'ignored') {
            tokens.push({ kind: KINDS[group], value: match[0] });
        }
    }
    tokens.push({ kind: 'eof', value: '' });
    return tokens;
};

const stringValue = (raw: string): string => {
    let out = '';
    for (let i = 1; i < raw.length - 1; i += 1) {
        const ch = raw[i];
        if (ch !== '\\') {
            out += ch;
            continue;
        }
        const next = raw[i + 1];
        if (next === 'u') {
            out += String.fromCharCode(parseInt(raw.slice(i + 2, i + 6), 16));
            i += 5;
        } else if (next in ESCAPES) {
            out += ESCAPES[next];
            i += 1;
        } else {
            throw new DocumentError(`Invalid escape \\${next} in a string`);
        }
    }
    return out;
};

const blockStringValue = (raw: string): string => {
    let lines = raw.slice(3, -3).replace(/\\"""/g, '"""').split(/\r\n|\n|\r/);
    let indent: number | undefined;
    for (const line of lines.slice(1)) {
        const stripped = line.replace(/^[ \t]+/, '');
        if (stripped) {
            const width = line.length - stripped.length;
            indent = indent === undefined ? width : Math.min(indent, width);
        }
    }
    if (indent) {
        const cut = indent;
        lines = [lines[0], ...lines.slice(1).map((line) => line.slice(cut))];
    }
    while (lines.length && !lines[0].trim()) {
        lines.shift();
    }
    while (lines.length && !lines[lines.length - 1].trim()) {
        lines.pop();
    }
    return lines.join('\n');
};

const UNSET = Symbol('unset');
type Raw =
    | { readonly variable: string }
    | { readonly list: readonly Raw[] }
    | { readonly object: ReadonlyArray<readonly [string, Raw]> }
    | { readonly literal: unknown };

class Parser {
    private readonly tokens: Token[];

    private pos = 0;

    constructor(text: string) {
        this.tokens = tokenize(text);
    }

    private peek(): Token {
        return this.tokens[Math.min(this.pos, this.tokens.length - 1)];
    }

    private take(): Token {
        const token = this.peek();
        this.pos += 1;
        return token;
    }

    private at(kind: string, value?: string): boolean {
        const token = this.peek();
        return token.kind === kind && (value === undefined || token.value === value);
    }

    private expect(kind: string, value?: string): string {
        const token = this.take();
        if (token.kind !== kind || (value !== undefined && token.value !== value)) {
            throw new DocumentError(`Expected ${JSON.stringify(value ?? kind)}, found ${JSON.stringify(token.value || token.kind)}`);
        }
        return token.value;
    }

    private skip(kind: string, value?: string): boolean {
        if (this.at(kind, value)) {
            this.pos += 1;
            return true;
        }
        return false;
    }

    document(): { operation: string; variables: Array<[string, Raw | typeof UNSET]>; roots: Array<[SelectedField, Array<[string, Raw]>]> } {
        let operation = 'query';
        let variables: Array<[string, Raw | typeof UNSET]> = [];
        if (!this.at('punct', '{')) {
            operation = this.expect('name');
            if (!['query', 'mutation', 'subscription'].includes(operation)) {
                throw new DocumentError(`Expected an operation, found ${JSON.stringify(operation)}`);
            }
            if (this.at('name')) {
                this.take();
            }
            if (this.at('punct', '(')) {
                variables = this.variableDefinitions();
            }
            this.directives();
        }
        const roots = this.rootSelections();
        if (!this.at('eof')) {
            throw new DocumentError('The document holds more than one definition; send one operation per request');
        }
        return { operation, variables, roots };
    }

    private variableDefinitions(): Array<[string, Raw | typeof UNSET]> {
        this.expect('punct', '(');
        const found: Array<[string, Raw | typeof UNSET]> = [];
        while (!this.skip('punct', ')')) {
            this.expect('punct', '$');
            const name = this.expect('name');
            this.expect('punct', ':');
            this.typeReference();
            const defaultValue = this.skip('punct', '=') ? this.value(true) : UNSET;
            this.directives();
            found.push([name, defaultValue]);
        }
        return found;
    }

    private typeReference(): void {
        if (this.skip('punct', '[')) {
            this.typeReference();
            this.expect('punct', ']');
        } else {
            this.expect('name');
        }
        this.skip('punct', '!');
    }

    private directives(): void {
        while (this.skip('punct', '@')) {
            this.expect('name');
            if (this.at('punct', '(')) {
                this.arguments();
            }
        }
    }

    private rootSelections(): Array<[SelectedField, Array<[string, Raw]>]> {
        this.expect('punct', '{');
        const found: Array<[SelectedField, Array<[string, Raw]>]> = [];
        while (!this.skip('punct', '}')) {
            if (this.at('spread')) {
                throw new DocumentError('A fragment is spread at the root');
            }
            found.push(this.field());
        }
        return found;
    }

    private field(): [SelectedField, Array<[string, Raw]>] {
        const first = this.expect('name');
        let alias: string | undefined;
        let name = first;
        if (this.skip('punct', ':')) {
            alias = first;
            name = this.expect('name');
        }
        const args = this.at('punct', '(') ? this.arguments() : [];
        this.directives();
        const selections = this.at('punct', '{') ? this.selectionSet() : [];
        return [{ name, alias, selections }, args];
    }

    private selectionSet(): SelectedField[] {
        this.expect('punct', '{');
        const found: SelectedField[] = [];
        while (!this.skip('punct', '}')) {
            if (this.skip('spread')) {
                if (this.at('name') && this.peek().value !== 'on') {
                    throw new DocumentError('Fragment spreads are not supported');
                }
                if (this.skip('name', 'on')) {
                    this.expect('name');
                }
                this.directives();
                found.push(...this.selectionSet());
                continue;
            }
            found.push(this.field()[0]);
        }
        return merge(found);
    }

    private arguments(): Array<[string, Raw]> {
        this.expect('punct', '(');
        const found: Array<[string, Raw]> = [];
        while (!this.skip('punct', ')')) {
            const name = this.expect('name');
            this.expect('punct', ':');
            found.push([name, this.value(false)]);
        }
        return found;
    }

    private value(constant: boolean): Raw {
        const { kind, value } = this.take();
        if (kind === 'punct' && value === '$') {
            if (constant) {
                throw new DocumentError('A variable cannot appear in a default value');
            }
            return { variable: this.expect('name') };
        }
        if (kind === 'number') {
            return { literal: Number(value) };
        }
        if (kind === 'string') {
            return { literal: stringValue(value) };
        }
        if (kind === 'block') {
            return { literal: blockStringValue(value) };
        }
        if (kind === 'name') {
            const words: Record<string, unknown> = { true: true, false: false, null: null };
            return { literal: value in words ? words[value] : value };
        }
        if (kind === 'punct' && value === '[') {
            const items: Raw[] = [];
            while (!this.skip('punct', ']')) {
                items.push(this.value(constant));
            }
            return { list: items };
        }
        if (kind === 'punct' && value === '{') {
            const fields: Array<readonly [string, Raw]> = [];
            while (!this.skip('punct', '}')) {
                const name = this.expect('name');
                this.expect('punct', ':');
                fields.push([name, this.value(constant)]);
            }
            return { object: fields };
        }
        throw new DocumentError(`Unexpected ${JSON.stringify(value || kind)} where a value was expected`);
    }
}

const keyOf = (field: SelectedField): string => field.alias ?? field.name;

/** Fields selected twice under one key (as inline fragments can) become one. */
const merge = (fields: SelectedField[]): SelectedField[] => {
    const merged = new Map<string, SelectedField>();
    for (const field of fields) {
        const earlier = merged.get(keyOf(field));
        merged.set(
            keyOf(field),
            earlier ? { ...earlier, selections: merge([...earlier.selections, ...field.selections]) } : field
        );
    }
    return [...merged.values()];
};

const resolve = (raw: Raw, variables: Record<string, unknown>): unknown => {
    if ('variable' in raw) {
        return Object.prototype.hasOwnProperty.call(variables, raw.variable) ? variables[raw.variable] : UNSET;
    }
    if ('list' in raw) {
        return raw.list.map((item) => {
            const value = resolve(item, variables);
            return value === UNSET ? null : value;
        });
    }
    if ('object' in raw) {
        const out: Record<string, unknown> = {};
        for (const [name, item] of raw.object) {
            const value = resolve(item, variables);
            if (value !== UNSET) {
                out[name] = value;
            }
        }
        return out;
    }
    return raw.literal;
};

/**
 * The operation's one root field with its arguments resolved against
 * `variables`, as GraphQL resolves them: a variable not given and without a
 * default leaves its argument out, an explicit null passes null, an enum
 * literal is its name. Throws `DocumentError` for a document that is not one
 * operation selecting one unaliased root field.
 */
export const parseRootField = (query: string, variables: Record<string, unknown> = {}): RootField => {
    if (typeof query !== 'string' || !query.trim()) {
        throw new DocumentError('The query is empty');
    }
    const { operation, variables: definitions, roots } = new Parser(query).document();
    if (roots.length !== 1) {
        throw new DocumentError(`The document selects ${roots.length} root fields; the API serves one per request`);
    }
    const [root, rawArguments] = roots[0];
    if (root.alias && root.alias !== root.name) {
        throw new DocumentError('The root field is aliased; the API answers it under its own name');
    }
    const values: Record<string, unknown> = {};
    for (const [name, defaultValue] of definitions) {
        if (Object.prototype.hasOwnProperty.call(variables, name)) {
            values[name] = variables[name];
        } else if (defaultValue !== UNSET) {
            values[name] = resolve(defaultValue, {});
        }
    }
    const args: Record<string, unknown> = {};
    for (const [name, raw] of rawArguments) {
        const value = resolve(raw, values);
        if (value !== UNSET) {
            args[name] = value;
        }
    }
    return { operation, name: root.name, arguments: args, selections: root.selections };
};

/**
 * `value` reduced to the fields `selections` names, under their aliases; a
 * selected field the value lacks is null.
 */
export const selectFields = (value: unknown, selections: readonly SelectedField[]): unknown => {
    if (value === null || value === undefined || selections.length === 0) {
        return value;
    }
    if (Array.isArray(value)) {
        return value.map((item) => selectFields(item, selections));
    }
    if (typeof value !== 'object') {
        return value;
    }
    const record = value as Record<string, unknown>;
    const out: Record<string, unknown> = {};
    for (const field of selections) {
        if (field.name === '__typename') {
            if ('__typename' in record) {
                out[keyOf(field)] = record['__typename'];
            }
            continue;
        }
        out[keyOf(field)] = selectFields(record[field.name] ?? null, field.selections);
    }
    return out;
};

// ── signing and sending ─────────────────────────────────────────────────────

type SourceData = string | ArrayBuffer | ArrayBufferView;

const bytesOf = (data: SourceData): string | Buffer => {
    if (typeof data === 'string') {
        return data;
    }
    if (ArrayBuffer.isView(data)) {
        return Buffer.from(data.buffer, data.byteOffset, data.byteLength);
    }
    return Buffer.from(data);
};

/** SHA-256 for the signer, from node:crypto (keyed for HMAC when given a secret). */
class NodeSha256 {
    private hash: ReturnType<typeof createHash> | ReturnType<typeof createHmac>;

    private readonly secret: string | Buffer | undefined;

    constructor(secret?: SourceData) {
        this.secret = secret === undefined ? undefined : bytesOf(secret);
        this.hash = this.secret !== undefined ? createHmac('sha256', this.secret) : createHash('sha256');
    }

    update(data: SourceData): void {
        this.hash.update(bytesOf(data));
    }

    async digest(): Promise<Uint8Array> {
        return new Uint8Array(this.hash.digest());
    }

    reset(): void {
        this.hash = this.secret !== undefined ? createHmac('sha256', this.secret) : createHash('sha256');
    }
}

/** `<id>.execute-api.<region>.<suffix>` names its region. */
const regionOf = (url: URL, fallback: string): string => {
    const parts = url.hostname.split('.');
    return parts.length > 3 && parts[1] === 'execute-api' ? parts[2] : fallback;
};

const errorsOf = (status: number, text: string, what: string): LmaApiError[] => {
    let body: unknown;
    try {
        body = text ? JSON.parse(text) : undefined;
    } catch {
        body = undefined;
    }
    const record = body !== null && typeof body === 'object' ? (body as Record<string, unknown>) : undefined;
    const errors = record?.['errors'];
    if (Array.isArray(errors) && errors.length > 0) {
        return errors.map((error) =>
            error !== null && typeof error === 'object' ? (error as LmaApiError) : { message: String(error) }
        );
    }
    if (typeof record?.['message'] === 'string') {
        // API Gateway's own refusals carry {"message": ...} without errors.
        return [{ message: record['message'], errorType: status === 401 || status === 403 ? 'Unauthorized' : 'HttpError' }];
    }
    return [{ message: `HTTP ${status} from ${what}`, errorType: 'HttpError' }];
};

/** Whether `text` is the API's own error body, `{"errors": [...]}`. */
/**
 * Whether `text` is the API's own error body for a field. API Gateway's
 * refusals of a request (no or a refused credential) carry an errors body too,
 * whose every error is `UnauthorizedException`; those
 * are not a field's error and keep their status.
 */
const GATEWAY_REFUSALS: ReadonlySet<string> = new Set(['UnauthorizedException', 'MissingAuthenticationTokenException']);

const apiErrorBody = (text: string, status?: number): boolean => {
    try {
        const body = JSON.parse(text) as Record<string, unknown>;
        if (body === null || typeof body !== 'object' || !Array.isArray(body['errors']) || body['errors'].length === 0) {
            return false;
        }
        const refusedRequest =
            (status === 401 || status === 403) &&
            (body['errors'] as Array<Record<string, unknown>>).every((error) => GATEWAY_REFUSALS.has(String(error?.['errorType'])));
        return !refusedRequest;
    } catch {
        return false;
    }
};

/**
 * A `LmaApiCaller` signing each request with this task's credentials. Throws
 * when the REST API's URL is not https.
 */
export const createLmaApiCaller = (options: LmaApiCallerOptions): LmaApiCaller => {
    if (transportName(options.transport) === 'lambda') {
        return createLambdaCaller(options);
    }
    const target = lmaApiTarget({ transport: options.transport, apiUrl: options.apiUrl });
    if (!target.startsWith('https://')) {
        throw new Error(`${API_URL_ENV} is not set to the LMA API`);
    }
    const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    const send = options.fetchImpl ?? fetch;
    const credentials = options.credentials ?? taskCredentials();
    const signers = new Map<string, SignatureV4>();
    const signer = (service: string, region: string): SignatureV4 => {
        const key = `${service}/${region}`;
        let found = signers.get(key);
        if (!found) {
            found = new SignatureV4({ service, region, credentials, sha256: NodeSha256 });
            signers.set(key, found);
        }
        return found;
    };

    const post = async (endpoint: string, service: string, body: string): Promise<{ status: number; text: string }> => {
        const url = new URL(endpoint);
        const signed = await signer(service, regionOf(url, options.region)).sign({
            method: 'POST',
            protocol: url.protocol,
            hostname: url.hostname,
            path: url.pathname,
            query: {},
            headers: { host: url.hostname, 'content-type': 'application/json' },
            body,
        });
        const headers: Record<string, string> = {};
        for (const [name, value] of Object.entries(signed.headers)) {
            // fetch sets Host itself, to the same value that was signed.
            if (name.toLowerCase() !== 'host') {
                headers[name] = String(value);
            }
        }
        const response = await send(endpoint, { method: 'POST', headers, body, signal: AbortSignal.timeout(timeoutMs) });
        return { status: response.status, text: await response.text() };
    };

    const base = target.replace(/\/+$/, '');
    return async (query, variables = {}) => {
        const root = rootOf(query, variables);
        const { status, text } = await post(`${base}/iam/op/${root.name}`, 'execute-api', JSON.stringify({ arguments: root.arguments }));
        return answerOf(root, status, text);
    };
};

const rootOf = (query: string, variables: Record<string, unknown>): RootField => {
    const root = parseRootField(query, variables);
    if (root.operation === 'subscription') {
        throw new DocumentError('Subscriptions are not sent through the LMA API client');
    }
    return root;
};

/** The response in the GraphQL shape for the API's answer: its status and body. */
const answerOf = (root: RootField, status: number, text: string): LmaApiResponse => {
    if (status >= 200 && status < 300) {
        let value: unknown;
        try {
            value = text ? JSON.parse(text) : null;
        } catch {
            return { data: { [root.name]: null }, errors: [{ message: 'The LMA API answered with a body that is not JSON', errorType: 'HttpError', path: [root.name] }], httpStatus: status };
        }
        return { data: { [root.name]: selectFields(value, root.selections) }, httpStatus: status };
    }
    const errors = errorsOf(status, text, 'the LMA API').map((error) => ({ ...error, path: error.path ?? [root.name] }));
    // The API's own error body is a field's error, reported as 200 so a
    // caller reads `errors` for it; an answer without one (API Gateway
    // refusing the request) keeps its status.
    const answered = apiErrorBody(text, status);
    return {
        data: status === 401 || status === 403 ? null : { [root.name]: null },
        errors,
        httpStatus: answered ? 200 : status,
    };
};

/**
 * The `lambda` transport: invokes the task's API function, which answers with
 * the IAM route's response (`statusCode`, `body`). The invocation's own
 * failures are reported as API Gateway reports them on the REST transport: a
 * function that failed or answered something else is a 502, and Lambda's
 * refusal of the invocation keeps its status (403 for a role not allowed to
 * invoke the function), so callers read every outcome the same way on both
 * transports. A timeout or a network failure throws, as `fetch` does.
 */
const createLambdaCaller = (options: LmaApiCallerOptions): LmaApiCaller => {
    const functionName = lmaApiTarget({ transport: 'lambda', functionName: options.functionName });
    const arn = FUNCTION_ARN.exec(functionName);
    if (!arn) {
        throw new Error(`${API_FUNCTION_ENV} is not set to the LMA API function's ARN`);
    }
    const timeoutMs = options.timeoutMs ?? DEFAULT_TIMEOUT_MS;
    const client: LmaApiLambdaClient =
        options.lambdaClient ??
        new LambdaClient({
            region: arn[1],
            credentials: options.credentials ?? taskCredentials(),
            // One attempt, as on the REST transport: a retried mutation could run twice.
            maxAttempts: 1,
        });
    const failed = { status: 502, text: JSON.stringify({ message: 'Internal server error' }) };

    const invoke = async (payload: string): Promise<{ status: number; text: string }> => {
        let output: Awaited<ReturnType<LmaApiLambdaClient['send']>>;
        try {
            output = await client.send(
                new InvokeCommand({
                    FunctionName: functionName,
                    InvocationType: 'RequestResponse',
                    Payload: new TextEncoder().encode(payload),
                }),
                { abortSignal: AbortSignal.timeout(timeoutMs) }
            );
        } catch (error) {
            const status = (error as { $metadata?: { httpStatusCode?: number } } | undefined)?.$metadata?.httpStatusCode;
            if (typeof status === 'number' && status >= 400) {
                const message = error instanceof Error && error.message ? error.message : `HTTP ${status}`;
                return { status, text: JSON.stringify({ message }) };
            }
            throw error;
        }
        if (output.FunctionError) {
            return failed;
        }
        let answer: unknown;
        try {
            answer = JSON.parse(output.Payload ? new TextDecoder().decode(output.Payload) : 'null');
        } catch {
            return failed;
        }
        const record = answer !== null && typeof answer === 'object' ? (answer as Record<string, unknown>) : undefined;
        if (typeof record?.['statusCode'] !== 'number' || typeof record['body'] !== 'string') {
            return failed;
        }
        return { status: record['statusCode'], text: record['body'] };
    };

    return async (query, variables = {}) => {
        const root = rootOf(query, variables);
        const { status, text } = await invoke(JSON.stringify({ field: root.name, arguments: root.arguments }));
        return answerOf(root, status, text);
    };
};
