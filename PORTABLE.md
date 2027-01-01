# Portable Vela Web

Use this application on Linux ARM64 or Apple Silicon. See the [framework guide](README.md) for the starter with account management and release bundles on both platforms.

Build a local MVC app with native Vela routes, controllers, views and SQLite queries. The [example](example/) is a working notebook. Add notes in a browser, follow a note's permalink, or use the JSON API.

## Start a project

Install the [native adapter toolchain](https://github.com/xcrap/vela/blob/main/docs/bootstrap.md#legacy-compiler) and Python 3.9 or newer. Web selects the compatible driver for both the SQLite handler and the native workers. Run these commands from the workspace root.

```sh
./vela web --portable new .build/notes
./vela web routes .build/notes
./vela web test .build/notes
./vela web migrate .build/notes
./vela web serve .build/notes --port 8000
```

Open [the notebook](http://127.0.0.1:8000/). In another terminal, try

```sh
curl -i http://127.0.0.1:8000/api/notes \
  -H 'Content-Type: application/json' -d '{"title":"Watch the sunset at Capelinhos"}'
curl http://127.0.0.1:8000/api/notes
```

`new` (also `scaffold`) requires a new directory. Choose a directory outside `.build` for a project you intend to keep. Other commands default to the current directory. Use `--port 0` to pick a free port. Stop with Ctrl-C and restart after editing Vela code. To run the included example directly, use `packages/vela-web/example` as the app directory.

## Follow a request

| Route | Action |
| --- | --- |
| `GET /` | Display a form and the 20 most recent notes |
| `POST /notes` | Save a note and redirect to the index with 303 |
| `GET /notes/{id}` | Render one note or return 404 for an unknown ID |
| `GET /api/notes` | Return the 20 most recent notes as a JSON array |
| `POST /api/notes` | Save a title and return it as JSON with 201 |
| `GET /summary/{locale}` | In a new scaffold, show the recent notes in English or Portuguese |

[main.vel](example/main.vel) declares routes in order. The first matching method and path wins. The same declarations power `web routes`. [router.vel](example/router.vel) captures one nonempty path segment per named parameter. Use distinct names inside braces. Paths are case sensitive and trailing slashes matter. The adapter decodes percent escapes once and ignores the query string. HEAD uses GET without sending the body. A method mismatch on a known path returns 405 with an Allow header.

To add a route, put this before `return router.unmatched(r)` in `dispatch`

```vela
r = router.get(r, "/hello/{name}")
if r.matched {
    name = router.param(r, "name")
    return web.html(200, "<h1>Hello " + escapeHtml(name) + "</h1>")
}
```

[controller.vel](example/controller.vel) checks the ID and uses [web.required](example/web.vel) to validate a single-line title of up to 120 UTF-8 bytes. Missing, blank or invalid values return 422. [model.vel](example/model.vel) binds values to SQL placeholders. [view.vel](example/view.vel) escapes text with `escapeHtml`. Only pass trusted markup to `web.html`. Use `json.quote` for strings in JSON responses. Check the `.ok` field of a `Result` before using its value, or propagate errors with `?` from a function returning `Result`.

## Templates and languages

New portable projects include a [summary controller](concurrent/summary.vel), [template](concurrent/summary.html) and language catalogs. Try `/summary/en` and `/summary/pt`. The minimal [example](example/) keeps the original notebook routes for matched comparisons.

- Use [validate](starter/validate.vel) to collect field errors. The summary checks the locale against allowed choices before selecting a catalog.
- [i18n](starter/i18n.vel) reads `lang/LOCALE.json`, falls back to English and supports exact counts and plural forms. The count on this screen covers the displayed notes.
- [template](starter/template.vel) reads `views/NAME.html`. Use `{{title}}` for an escaped field, `{{#rows}}…{{/rows}}` for a list and `{{>partial}}` for an include. Dotted names use [fields](starter/fields.vel). Templates are trusted markup. Keep user text in ordinary HTML text or quoted attributes, and validate URLs separately.

Run a standalone binary from the project directory so its views and catalogs resolve. The CLI and deployment starter set this directory automatically.

## Migrations and tests

Use [SQLite snapshots and recovery](docs/snapshots.md) to back up, verify and restore the local database. The portable CLI accepts `db:snapshot`, `db:verify` and `db:restore` with the same file arguments as the full framework.

Add numbered UTF-8 SQL files under [migrations/](example/migrations/). The migration command applies pending files in filename order, in one transaction, and records their names and checksums in `_migrations`. Leave transaction control to the runner. Append new files when changing the schema. Editing, removing or reordering applied files stops migration. The local database lives in `storage/app.sqlite3`. Serving requires an up-to-date database.

`web test` compiles the app, migrates a fresh temporary database and runs [tests.json](example/tests.json) in order over real loopback HTTP. Each case requires `method`, `path` and an expected `status`. Send an optional JSON object with `body`. Check the response using `json` for the whole decoded value, `contains` for a substring, or `location` for a redirect. A failing case exits nonzero. Run the portable integration tests separately with `python3 packages/vela-web/test.py`.

## Local development boundary

The Python standard library handles the CLI, migration transactions, HTTP transport and test client. The adapter binds to `127.0.0.1`, checks Host and any Origin header, and accepts UTF-8 JSON objects or URL-encoded forms up to 16 KiB. Duplicate keys, encoded path separators and chunked requests are rejected. There are no Python package dependencies.

`serve` builds once. Each request starts the compiled executable with four arguments, in order, for the method, decoded path, JSON body and absolute database path. [web.send](example/web.vel) prints the status, format and allowed methods on separate lines, then the response body. Reserve stdout for this protocol. A failed handler or five-second handler timeout gives a generic 500 response. `routes` runs the same executable with `--routes` and skips controller calls.

Use trusted apps and synthetic data. Other local processes can reach the server and may see request arguments. There is no authentication or TLS. Keep this development server on loopback.

## Concurrent starter

Run the notebook with `http.run` and checked Vela handlers on Apple Silicon or [Linux ARM64](https://github.com/xcrap/vela/blob/main/docs/linux.md). Install Python 3 for the CLI and the [SQLite and llhttp development libraries](native/README.md) for the Web adapter. The [HTTP transport](https://github.com/xcrap/vela-http/blob/main/CONCURRENT.md#build-and-test) builds from Vela source with the application. Start in a fresh project directory.

```sh
./vela web new .build/parallel-notes --concurrent
./vela web routes .build/parallel-notes
./vela web test .build/parallel-notes --workers 4
./vela web migrate .build/parallel-notes
./vela web build .build/parallel-notes -o .build/parallel-server
./vela web serve .build/parallel-notes --workers 4 --port 0
```

The scaffold keeps `.vela-portable` and `.vela-concurrent` markers. An existing portable app can opt in for a single command with `--concurrent` on `test`, `serve` or `build`. Use `--native` on `serve` or `test` for the HTTP/1 process pool. A compiled concurrent server accepts `PORT DATABASE [WORKERS [HANDLER_TIMEOUT_MS]]`. For example, run this from the repository root after the build above.

```sh
(cd .build/parallel-notes && ../parallel-server 0 "$PWD/storage/app.sqlite3" 4 5000)
```

The HTTP process owns the listener and manages HTTP/1 and HTTP/2 connections. `http.run` forks a callback for each request. The [broker](concurrent/broker.c) starts 1–32 application workers, four by default, before the server announces its address. Once the [Vela wrapper](concurrent/server.vel) validates a request, the broker assigns it to an available worker. The [callback](concurrent/handlers.c) and [worker](concurrent/channel.c) exchange the request and response over a private socket. Each worker calls `main.dispatch` once per request and returns to the pool after cleanup.

The broker queue has room for a full wave of 32 callbacks, even when the broker has not started reading their handoffs. If another writer briefly holds the submission socket, the callback can retry an undelivered handoff within the original deadline. Once the handoff succeeds, each callback uses a private reply socket. The server never replays a request.

The [bridge](concurrent/bridge.c) checks Host, Origin, method, content, form and JSON input. Request bodies are limited to 16 KiB, with a 64 KiB transport buffering ceiling. Responses are buffered up to 16 MiB.

| Event | Result |
| --- | --- |
| Handler calls `fail()`, traps or exits during dispatch | Generic 500 for that request |
| Handler exceeds its deadline | Process terminated and a 504 returned |
| Replacement unavailable | 503 for that request |
| SIGINT or SIGTERM to the HTTP process | Stop admitting requests and drain active requests |
| Callback exits during dispatch | The broker stops its application worker and frees the slot |
| Abrupt HTTP process loss | The broker stops the pool. A guard pipe also interrupts workers if the broker dies. |

Use `serve --handler-timeout-ms 8000` to change the deadline from the 5000 ms default, within 1–300000 ms. It starts at the application call and covers channel I/O and any necessary replacement. Network reads, admission and response writes have separate [transport limits](https://github.com/xcrap/vela-http/blob/main/CONCURRENT.md#limits-and-shutdown). The broker discards a failed worker and starts a replacement when the slot is needed again. Other workers and other HTTP/2 streams continue. The broker never replays requests. A write may have committed before a crash, timeout or disconnect. Use application-level idempotency before retrying.

HTTP sessions, pending transfers and direct listeners are released at the end of each invocation. A process can retain other native state. Process separation protects against application exits and traps. It provides no sandbox against malicious code and cannot recover a fatal error in the HTTP process itself. Use trusted applications, protect diagnostic logs and keep the listener on loopback.

### Concurrent upstream calls

Concurrent scaffolds include [parallel.vel](concurrent/parallel.vel). Import `parallel` and `http`. Supply trusted provider addresses with explicit timeouts shorter than your handler deadline. Both HTTP transfers are submitted before waiting. A wait advances both transfers, and failed setup cancels any outstanding request. Inspect each HTTP status separately from transport errors.

```vela
a = http.request("GET", firstURL)
b = http.request("GET", secondURL)
a.options = http.options(500, 2000, 0, 0, 0)
b.options = a.options
pair = parallel.fetch(a, b)
if !pair.ok { return web.error(502, "Provider unavailable") }
left = http.response(pair.first)
right = http.response(pair.second)
if left.status != 200 || right.status != 200 { return web.error(502, "Provider rejected request") }
return web.html(200, escapeHtml(left.body) + escapeHtml(right.body))
```

Each call occupies a worker until it returns. Use the async HTTP client inside these handlers. The fork-based [reactor job pool](https://github.com/xcrap/vela/blob/main/docs/jobs.md) requires a single-threaded parent and is unsuitable for a process with a supervisor watcher thread.

### GNU/Linux ARM64 deployment plan

Generate a directory for review. On Apple Silicon install Zig and prepare an [ARM64 sysroot with SQLite and llhttp](https://github.com/xcrap/vela/blob/main/docs/linux.md#from-macos). Native GNU/Linux ARM64 builds use the host libraries.

Web looks for `usr/` under `~/.local/share/vela-sysroots/aarch64-linux-gnu`. An absolute `XDG_DATA_HOME` replaces `~/.local/share`. Set `VELA_LINUX_SYSROOT` to use another directory or pass `--sysroot DIR` to override it for one command.

```sh
./vela web deploy:plan .build/parallel-notes -o .build/notes-linux \
  --workers 4 --port 8000 --handler-timeout-ms 5000
```

The destination must be new. This command builds the isolated server and writes `plan.json`, regular project files from `migrations/*.sql`, `views/*.html` and `lang/*.json`, migration tools, checksums, a systemd unit, a Dockerfile and a target-specific runbook. Local app storage and environment files stay outside the bundle. Review the copied files, including SQL seed data. No service is installed, started or published by generation.

The target runs as an unprivileged user on a fixed port in 1024–65535 and keeps SQLite outside the bundle. Startup automatically applies pending migrations. Back up existing state before upgrading. The [generated runbook](concurrent/linux/README.md) explains the loopback and proxy constraints. A local proxy must share the network namespace. A published bridge port cannot reach this loopback listener. Public Host and Origin values are rejected.

### Verification

```sh
python3 packages/vela-web/concurrent/test_cli.py
python3 packages/vela-web/concurrent/test_isolation.py
python3 packages/vela-web/concurrent/test_plan.py
```

The isolation suite exercises crashes after committed writes, deadlines, large replies, upstream overlap, session cleanup and shutdown. Its HTTP/2 check sends requests on two streams of one TCP socket, verifies the failure on one stream and only then lets the other complete. The deployment test uses the same SDK lookup as `web deploy:plan` and `web build --target aarch64-linux-gnu`. On native GNU/Linux ARM64 it builds directly.

## Native process pool

The optional [native worker](native/README.md) compiles the same routes into a persistent executable. It dispatches each request directly to Vela and releases the request and response strings before accepting the next connection. The existing Python server stays available by default. Both modes use the same migrations and test cases.

With llhttp installed, run these from the repository root.

```sh
./vela web test packages/vela-web/example --native
./vela web --portable new .build/notes
./vela web migrate .build/notes
./vela web serve .build/notes --native --port 0 --workers 4
```

Native mode serves one request at a time by default. Pass `--workers 2` through `--workers 16` to `serve` or `test` for concurrent handling on one loopback address. Each worker has independent memory and shares the SQLite database. The development supervisor replaces failed workers even at a count of one. Repeated failures trigger a bounded delay. A crashed or timed-out native handler drops its connection. Configure the five-second default with `serve --native --handler-timeout-ms 5000`. Tests fail on any native worker exit. See [limits and shutdown](native/README.md) and [matched comparison](bench/README.md).
