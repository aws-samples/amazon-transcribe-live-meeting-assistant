---
title: "Local Mode"
---

# Local Mode: the LMA API on your machine

To run all of LMA on your computer for one user, with no stack, see
[Local Deployment](local-deployment.md) instead.

Local mode runs the LMA API — the REST routes and the realtime WebSocket described in
[LMA API: REST and Realtime WebSocket](api-and-realtime.md) — as one process on your
machine, against local tables. It is for developing and testing the API, its resolvers and
the web UI without deploying a stack.

The process serves the same code a deployed stack runs. It imports the API's authorizer,
the REST API's dispatcher and the realtime WebSocket handler from
`lma-ai-stack/source/lambda_functions/` and replaces only how they reach the outside world:

- DynamoDB, Amazon S3 and AWS Secrets Manager calls go to the
  [AWS Emulator](https://aws.amazon.com/products/developer-tools/emulator/), a local
  implementation of the AWS APIs, through the standard `AWS_ENDPOINT_URL` setting.
- The resolver functions the REST API routes to run in the same process, with the
  environment their templates give them (`scripts/local/local_invoker.py`).
- Realtime messages go straight to the server's own WebSocket connections instead of
  through API Gateway's management API.

Authorization, argument validation, the resolvers, response projection, publishing to
subscribers and the change journal are the deployed code, unchanged.

## What it serves

The server listens on `127.0.0.1:8787` (port configurable). It binds to `127.0.0.1` only:
any other `--host` value is refused at startup. To reach it from another machine, use an
SSH local port forward rather than a wider bind.

| Route | Auth | Same as on a stack |
|---|---|---|
| `POST /op/{field}` | ID token in `Authorization` | `POST <ApiBaseUrl>/op/{field}` |
| `POST /iam/op/{field}` | SigV4 (`execute-api`) with the server's own AWS credentials | `POST <ApiBaseUrl>/iam/op/{field}` |
| `GET /ws` | ID token as the `lma-realtime.id-token.<token>` subprotocol | `RealtimeUrl` |

The `/prod/op/{field}` and `/prod/iam/op/{field}` forms are accepted too, so a URL ending in
the stage name works unchanged.

Requests must name the server in their `Host` header (`127.0.0.1:<port>` or
`localhost:<port>`). Requests from a browser must come from an allowed origin. By default
that is the vite dev server (`http://localhost:5173` and `http://127.0.0.1:5173`); add
others with `--allow-origin`.

### Sign-in: Cognito (default) or dev tokens

By default the server accepts ID tokens issued by a deployed stack's Cognito user pool to its
web UI app client. It verifies them against the pool's published signing keys, exactly as the
stack's authorizer does. Give it the pool and client:

```bash
export LMA_LOCAL_USER_POOL_ID=<region>_<id>      # the stack's user pool (VITE_USER_POOL_ID in the LocalUITestingEnv output)
export LMA_LOCAL_CLIENT_ID=<web UI app client id>  # VITE_USER_POOL_CLIENT_ID in the same output
```

Only sign-in uses the stack. The meetings, tables and files the local server reads and
writes are all local.

To try the API with no user pool at all, set `LMA_LOCAL_AUTH=dev`. The server then
accepts tokens signed with a key generated on your machine, kept in
`~/.lma-local/dev-signing-key.pem` (readable by your user only), and prints a banner at
startup saying so. Mint a token with:

```bash
python3 scripts/local/api_server.py token --username alice@example.com --role Admin
```

`--role` is `Admin`, `User` or `Participant`. Dev tokens last an hour (`--seconds` changes
that). They carry the same claims as a Cognito ID token, so roles and meeting access behave
as on a stack. The web UI signs in through Cognito, so it cannot use dev tokens; use dev
mode with scripts, tests and `curl`.

### The IAM route

On a stack, backends call `/iam/op/{field}` signed with their IAM role. Locally, the
server checks a SigV4 signature (service `execute-api`, any Region) against its own AWS
credentials, which are the emulator's keys for this run. Anything signed with those keys
is admitted as a backend caller. That covers the resolver functions the server runs, which
call back into the API this way, and your own scripts run in a shell set up for the
emulator. Requests that are unsigned, signed with other keys or signed more than five
minutes ago get a 403.

### Startup checks

The server and the bootstrap script both refuse to run unless `AWS_ENDPOINT_URL` is a
loopback endpoint, and every service-specific override (`AWS_ENDPOINT_URL_DYNAMODB` and
the like) is one too. Every AWS call the server and the resolvers it runs make therefore
goes to the local endpoint, and local mode never reads or writes a deployed stack's data.
Only the Cognito sign-in check reads the user pool's published signing keys.

## Set up

You need Python 3.12 and the AWS Emulator. On Linux, install the emulator from its package
(see the emulator's getting-started guide for macOS, Windows and Docker):

```bash
sudo dnf install -y https://downloads.aws.com/aws-emulator/packages/aws-emulator/LTS/latest/aws-emulator-x86_64.rpm
aws-emulator -v
```

Install local mode's Python packages (aiohttp, PyJWT, boto3, PyYAML) into the repository's
virtual environment:

```bash
make setup-python
.venv/bin/pip install -r scripts/local/requirements.txt
```

## Run it

1. Start the emulator in its own terminal. It serves HTTPS on `127.0.0.1:9297`, generates
   new keys and a new certificate on each start, and keeps everything in memory, so each
   start begins empty:

   ```bash
   aws-emulator
   ```

2. In the terminal where you run the server, point the AWS SDK at the emulator and remove
   any real credentials from the environment:

   ```bash
   export AWS_ENDPOINT_URL=https://127.0.0.1:9297
   export AWS_SHARED_CREDENTIALS_FILE=~/.aws/emulator/9297/emulator_credentials
   export AWS_CONFIG_FILE=~/.aws/emulator/9297/config
   export AWS_CA_BUNDLE=~/.aws/emulator/9297/ca.pem
   export AWS_EC2_METADATA_DISABLED=true
   export AWS_DISABLE_HOST_PREFIX_INJECTION=true
   export AWS_REGION=us-east-1
   unset AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN AWS_PROFILE AWS_DEFAULT_REGION
   ```

3. Create the tables and serve the API:

   ```bash
   make local-api                         # Cognito sign-in (set LMA_LOCAL_USER_POOL_ID and LMA_LOCAL_CLIENT_ID)
   LMA_LOCAL_AUTH=dev make local-api      # dev tokens
   ```

   `make local-api` runs `make local-bootstrap` first. That runs
   `scripts/local/bootstrap_tables.py`, which creates every table the stacks' templates
   declare as `lma-local-<LogicalId>` (keys, secondary indexes and time-to-live as in the
   template), the AI stack's buckets plus a recordings bucket, and the secret that signs
   pagination tokens. Running it again leaves existing tables alone. `LOCAL_PORT` and
   `LOCAL_PREFIX` change the port and the name prefix.

4. Call it. With `LMA_LOCAL_AUTH=dev`, mint a token as below; in Cognito mode, use an ID
   token from the stack's user pool for a user signed in to that stack instead:

   ```bash
   TOKEN=$(python3 scripts/local/api_server.py token --username alice@example.com --role Admin)
   curl -s http://127.0.0.1:8787/op/listCallsDateRange -H "Authorization: $TOKEN" \
     -H 'Content-Type: application/json' \
     -d '{"arguments":{"startDateTime":"2026-01-01T00:00:00Z","endDateTime":"2026-12-31T00:00:00Z"}}'
   ```

   `scripts/local/smoke.py` runs a full round trip against a running server: it creates a
   meeting on the IAM route, reads it with `getCall`, subscribes to `onUpdateCall` over the
   WebSocket and checks that a status change arrives:

   ```bash
   python3 scripts/local/smoke.py --port 8787 --token "$TOKEN"
   ```

## The web UI against local mode

Run the UI with vite and point its API settings at the local server. In
`lma-ai-stack/source/ui/.env.local`, start from the stack's `LocalUITestingEnv` output
(see the UI's README) and change these two lines:

```
VITE_LMA_API_URL=http://127.0.0.1:8787
VITE_LMA_REALTIME_URL=ws://127.0.0.1:8787/ws
```

Then run the server in Cognito mode with that stack's user pool and client, and start the
UI:

```bash
cd lma-ai-stack/source/ui && npm install && npm start      # http://localhost:5173
```

You sign in with your account on that stack. Every API call and realtime subscription then
goes to the local server and its local data, so the meeting list starts empty. The UI's
other calls still go to AWS with the identity pool's credentials, for example the settings
parameter it reads at startup and translation.

## What local mode does not do

- **Meeting audio is not transcribed locally.** Local mode has no transcriber, Kinesis
  stream or call event processor. To get meetings and transcript segments into local tables,
  write them through the IAM route (`createCall`, `addTranscriptSegment`,
  `updateCallStatus`, ...), as the call event processor does. `scripts/local/smoke.py` shows
  how.
- **Some resolvers need services the emulator does not provide.** For example, those that
  call Amazon Bedrock, Amazon Cognito or AWS Step Functions, or that start an ECS task.
  They run locally and fail where that call fails. A resolver that cannot even be imported
  (it needs a package local mode does not install) is answered with HTTP 501,
  `NotAvailableLocally`, and the server log says why.
- **Resolvers run one at a time.** Lambda gives each function its own process and local
  mode does not, so each function's environment is set only while it runs.
- **API Gateway itself is not emulated.** Local mode has no throttling, no WAF, no private
  endpoints and no access logs. The 29-second integration timeout and the 32 KB WebSocket
  frame limit are not enforced either. The limits the API's own code enforces (16 KB client
  frames, 50 subscriptions per connection, the 120 KB stub threshold) apply as on a stack.

## Tests

```bash
make test-local-mode
```

This runs the unit tests in `scripts/local/`, which need no AWS. When `aws-emulator` is
installed, it also runs the smoke test (`test_local_smoke.py`). The smoke test starts an
emulator on a free port, bootstraps it, starts the server with dev tokens, and checks that
the server listens on `127.0.0.1` only. It then runs the `smoke.py` round trip and the
refusals: no token (401), an unsigned IAM request (403) and a WebSocket without a token
(401). CI runs the unit tests, and the smoke test skips there because CI does not install
the emulator.
