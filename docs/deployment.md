# Running a release

The full starter’s reference deployment uses **one ARM64 host, one application account and one trusted HTTPS proxy**. For the portable or concurrent Linux ARM64 server see [Linux deployment plans](../PORTABLE.md#gnulinux-arm64-deployment-plan). The proxy and app share a private Unix socket. Run the proxy under the same application account so it can reach the 0600 socket inside the 0700 directory. The public listener belongs to the proxy. The HTTP supervisor and application workers are native ARM64 executables. The release includes the Python management commands for migrations, scheduling and queues. Build and deploy on the same platform. Use macOS on Apple Silicon or [GNU/Linux ARM64](../LINUX.md) with `/usr/bin/python3` (3.9 or newer) available. Install the same optional database client libraries on build and target machines.

## Prepare a directory

Start in the repository root with a trusted source app. Keep the release, private state and key outside the web root. The following example creates a disposable layout inside the build directory. Use durable storage for a real deployment.

```sh
app=.build/field-book
base="$PWD/.build/field-deployment"
mkdir -m 700 "$base"
./vela web test "$app"
./vela web release "$app" -o "$base/v1"
cd "$base/v1"
./web key:generate "$base/key"
./web migrate --storage "$base/state"
./web routes
./web call notes:list --storage "$base/state"
```

Run the optional [frontend build](frontend.md) first if the app uses it. The release copies views, compiled public assets, catalogs, migrations, database definitions, seeds, the process allowlist, OpenAPI metadata and optional SSR bundle. Inspect those directories for sensitive data before packaging. The manifest hashes bundle contents to catch accidental edits. Verify a trusted artifact separately before executing it. A checksum stored next to the executable cannot authenticate its origin.

Generate the key **once per application**. Protect and back up the same 32-byte key across releases. Key loss affects signed links, encrypted values and authenticator enrollment. The CLI writes a new 0600 file and refuses to replace one. Supply it with `--key-file` or set `VELA_APP_KEY` in the process environment. Never pass a secret as a command argument.

To rotate keys, generate a fresh private file. Pass it as `--key-file` and repeat `--previous-key-file OLD_PATH` for old keys in `start` or `service:plan`. Migrate stored encrypted data before retiring the old keys. See [account key rotation](auth.md) for what is rewrapped automatically. Production app cookies and encrypted strings require libsodium.

By default the local SQLite database, sessions, outbox, queues and uploads share `--storage`. Configure [PostgreSQL authentication](auth.md#shared-authentication) to share accounts, sessions and rate limits across independent processes on different hosts. Use the same keys on every host and test failover. The [Teams ledger](teams.md#implementation-and-limits), local mail and private uploads still require local state. Do not mount SQLite over a network filesystem. Use an absolute, private 0700 directory and an owner-only 0600 database. Migrate each deployment before starting it. Older installations may need a permissions change by their owner. Keep public assets and mutable state separate. To use PostgreSQL, MySQL or MariaDB for application data, configure `VELA_DATABASE_URL` and follow the [database guide](database.md). The bundle supports `db:status`, `db:migrate`, `db:rollback`, `db:seed` and the starter's `db:setup`. Generate and check typed models in the source app.

## Serve behind HTTPS

Choose an HTTPS origin without a trailing slash. Use a short socket pathname, less than 104 UTF-8 bytes including directories. The listener creates a private parent directory if necessary and refuses unsafe existing permissions.

```sh
origin=https://notes.example.org
socket="$base/run/app.sock"
./web start --origin "$origin" --socket "$socket" \
  --key-file "$base/key" --storage "$base/state"
```

The server accepts HTTP on that socket only. Use `./web service:plan` to generate a [Caddy reverse proxy](https://caddyserver.com/docs/caddyfile/directives/reverse_proxy) configuration and three service definitions for the web supervisor, queue worker and scheduler. The default is systemd user units on Linux and launchd property lists on macOS. Select one explicitly with `--manager systemd` or `--manager launchd`.

```sh
./web service:plan --origin "$origin" --socket "$socket" \
  --storage "$base/state" --key-file "$base/key" \
  --label org.example.notes -o "$base/plan"
case "$(uname -s)" in
  Linux) systemd-analyze --user verify "$base/plan/"*.service ;;
  Darwin) plutil -lint "$base/plan/"*.plist ;;
esac
caddy validate --config "$base/plan/Caddyfile" --adapter caddyfile
```

The command writes files only. Review them before installing through your service manager. For Linux use the application account’s user manager and check its login and lingering policy. The generated user units have no `User=` directive. Do not load them as system services running as root. Use an unprivileged account, protect log files, configure rotation and supply required environment settings independently for each service. Choose either a managed or a manual instance per socket. Use a unique label and a new output directory for each plan. A public deployment needs its own DNS, certificate management and network controls. For a proxy on another host, design and verify a separate trust boundary first.

To serve several explicit hosts from one application, configure [domain routes](http.md#domain-routes) and set `VELA_WEB_ORIGINS` in the listener environment. Provision the additional hosts at your reverse proxy. The service plan generates a site for the primary origin only.

Keep the endpoint's Host and overwrite X-Forwarded-For with the transport peer. The generated plan expects a direct TLS connection to Caddy. Adding another proxy changes these assumptions. The listener checks the exact host and HTTPS protocol and rejects a different browser Origin by default. See [cross-origin API requests](cors.md) for explicitly authorized exceptions. The starter uses Secure session cookies, HSTS and generic server errors. Notes stay publicly readable. Writes require an authenticated account and signup defaults to closed. Set `VELA_REGISTRATION=1` only when public registration is intended. Review [accounts and recovery](auth.md) before enabling real users.

## Switch between running releases

A stable socket link lets Caddy use a new listener without changing its own configuration. Choose a separate socket and service label for each release. The active link and its `.previous` link must live in a private directory owned by the app account. Use the same HTTPS origin on both servers.

Generate a plan with `--active` for the proxy and `--socket` for the actual listener. Start the first listener before selecting it. From the first release directory, with the `app.sock` listener above already running, use

```sh
active="$base/run/active.sock"
./web service:plan --origin "$origin" --socket "$socket" --active "$active" \
  --storage "$base/state" --key-file "$base/key" \
  --label org.example.notes.v1 -o "$base/blue"
./web deploy:switch --origin "$origin" --active "$active" --target "$socket"
```

Review the new Caddyfile and use the stable link in the proxy configuration. Prepare the second bundle in `$base/v2`. Keep the existing listener running. Apply only migrations that both releases can read and write. Start the candidate from that bundle in another terminal or service, with the same storage, key and origin, using `--socket "$base/run/next.sock"`. Avoid duplicate schedulers.

```sh
./web deploy:switch --origin "$origin" --active "$active" --target "$base/run/next.sock"
```

The command probes `/up` and `/ready` before and after replacing the link atomically. A failed second check restores the old selection. The checks use the private socket. Also verify the actual HTTPS origin and an authenticated workflow. New upstream connections follow the new link. Existing requests and WebSockets stay with their original listener. Leave that process running until connections drain and the rollback window ends. To return to the preceding healthy listener use

```sh
./web deploy:rollback --origin "$origin" --active "$active"
```

These commands manage the proxy destination only. They leave schema, service lifetimes, files and jobs unchanged. A rollback requires the previous process to remain healthy and compatible with the current data. For incompatible migrations use a planned maintenance window and a tested [restore](snapshots.md).

## Worker lifecycle

| Setting | Default | Range |
| --- | --- | --- |
| `VELA_WORKERS` | 4 processes | 1–32 |
| `VELA_REQUEST_TIMEOUT_MS` | 10,000 ms | 100–120,000 ms |
| `VELA_WORKER_REQUESTS` | 1,000 per process | 1–1,000,000 |

The supervisor handles HTTP parsing, WebSockets and response framing. Each worker handles one request at a time over a private socket. Request data never enters process arguments. An ordinary framed response can be at most 16 MiB including metadata. Streaming uses pieces of up to 64 KiB. Applications should keep individual responses small.

* A handler that calls `fail`, exits with an unhandled `?`, trips a bounds check, receives a fatal signal or fails to complete its response produces a generic 500. The supervisor discards incomplete headers and replaces the worker for the next request. If [streaming](http.md#streaming-responses) has started, the status is already committed. A failure closes the connection without the terminating chunk. Clients must treat that response as incomplete.
* A handler that exceeds its deadline gets a 504. The supervisor kills and reaps it. A request waiting more than one second for a worker gets a 503.
* The supervisor never repeats a failed HTTP request. A committed write or published event may already have taken effect. Use transactions and application idempotency keys for retryable mutations.
* Healthy workers recycle after the configured request count. Request state and unfinished transactions are cleared between calls. Worker isolation protects the listener from handler failure. Trusted application code still runs with the application's OS permissions.
* SIGINT and SIGTERM stop admission and close WebSockets. The supervisor allows 15 seconds for requests to drain. A crash of the supervisor, machine or proxy still interrupts service. Use external supervision. A subsequent start recognizes its own abandoned socket through a private ownership record.

## Operations

`GET /up` probes the supervisor. `GET /ready` runs the starter's real model query through a worker. Check both through the HTTPS proxy. Add any required external dependencies to the application's readiness handler. Neither route tests third-party delivery. Production request logs on stderr include an independent request ID, method, status and elapsed time. The same ID is returned in `X-Request-ID`. Use `VELA_ACCESS_LOG=1` on loopback. Keep query strings, credentials and message bodies out of event labels.

Run `./web queue:work --watch --storage "$base/state"` and `./web schedule:work --storage "$base/state"` as separate supervised processes when needed. Delivery workers are opt-in. Configure and run `mail:work --watch` for each authorized channel. See [delivery and retry behavior](services.md). Monitor retries, uncertain deliveries, disk usage and error rates. Keep the number of scheduler instances deliberate.

For an upgrade, stop writes, allow jobs to settle and back up the SQLite database consistently with its uploads, external database and key. Use [db:snapshot, db:verify and db:restore](snapshots.md) to rehearse restoring SQLite into an isolated location. Back up files, secrets and external services separately. Build a new directory, apply migrations once, update service paths, restart workers and verify both health probes and a representative authenticated request. Keep the old bundle. Switch back only when the schema is compatible, otherwise restore a tested backup. Numbered local SQL migrations are forward-only.

## Distributed tracing

The supervisor validates version 00 [W3C trace context](https://www.w3.org/TR/trace-context/), chooses a new span ID and passes a normalized `traceparent` to handlers. Invalid or absent IDs start a new sampled trace. `web.traceId()` exposes the trace ID. The native HTTP client propagates the normalized header by default. Keep the independently generated request ID for local correlation. Never use an inbound trace ID to establish identity.

Set `VELA_TRACES_ENDPOINT` to an explicit HTTPS collector URL ending in the trace ingestion path, or `http://127.0.0.1:4318/v1/traces` for a local collector. A serial exporter sends [OTLP/HTTP JSON](https://opentelemetry.io/docs/specs/otlp/) after the request, including the method, status, request ID, elapsed events and any fatal outcome. It omits paths, queries, bodies and authentication headers. Only valid HTTP requests get a span. An unsampled parent suppresses export. No custom collector credentials, redirects, retry spool or full tracing SDK are included. A queue of 64 bounds memory. A full queue or a shutdown can drop spans. Connect a local collector for durable forwarding. [Application logging](logging.md) is configured separately.

## Verification boundary

The package tests use private synthetic data, loopback HTTPS and optional disposable servers. No system service, DNS record, public listener or trust store is installed by the tests. Validate the target's TLS chain, resource limits, backup recovery, failure alerts, traffic capacity and external providers before accepting production traffic. The [coverage table](coverage.md) records remaining differences from Laravel Rust.
