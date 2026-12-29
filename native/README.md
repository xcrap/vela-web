# Persistent Vela Web worker

Use this mode with trusted local applications on Apple Silicon or [Linux ARM64](https://github.com/xcrap/vela/blob/main/docs/linux.md). Each process handles one request at a time on `127.0.0.1`. Python builds and starts the worker. HTTP parsing, request dispatch and response writing run in the compiled process.

On Linux ARM64, install the SQLite and llhttp development packages for the system compiler. The [Linux manifest](linux.link) supplies the adapter sources.

On macOS, install Homebrew’s `llhttp` package if needed. The [builder](../worker.py) expects its include and library directories under `/opt/homebrew/opt/llhttp`. This adapter was tested with llhttp 9.5.0. JSON parsing uses the Vela runtime. There is no separate JSON library dependency.

From the workspace root, test the example against a disposable SQLite database.

```sh
./vela web test packages/vela-web/example --native
python3 packages/vela-web/native/test_http.py
python3 packages/vela-web/native/test_pool.py
./vela web test packages/vela-web/example --native --workers 4
```

To run your own local project, choose an unused directory.

```sh
./vela web --portable new .build/notes
./vela web migrate .build/notes
./vela web serve .build/notes --native --port 0
```

Open the printed address. Port zero asks the OS for a free port. Stop with Ctrl-C and restart after changing code.

## Concurrent requests

```sh
./vela web serve .build/notes --native --workers 4 --port 0
```

During `serve --native`, the [supervisor](../pool.py) opens one IPv4 loopback listener for 1 to 16 workers. The default is one worker. Each process inherits that socket and a private [control channel](listener.c). The CLI prints the address after every worker signals readiness. The OS distributes connections through the shared accept queue. Each process owns its request state and runs at most one handler at a time. An idle thread watches for supervisor death. Application memory is private to each process. Use SQLite transactions for shared state and expect contention on writes.

Ctrl-C, SIGTERM and SIGHUP shut down the CLI and its children. The supervisor allows two seconds for shutdown before killing any remaining child. An abrupt loss of the supervisor closes the control channels so workers can exit even during blocked requests. During `serve`, a fatal error or handler timeout closes the affected connection. A worker runs with a five-second handler deadline by default. Change it with `--handler-timeout-ms 10000` or another value from 1 through 300000. The process uses `ITIMER_REAL` during dispatch, so reserve SIGALRM for the server. Socket reads and writes have separate limits. A standalone executable without the supervisor has no handler timer.

The supervisor replaces failed workers, delaying repeated replacements by up to one second after three failures within ten seconds. Other processes continue serving. The supervisor never repeats an interrupted request, since the handler may have committed a write. Tests and measurements stop on any unexpected worker exit. To receive a generic 500 or 504 on application failure, use the [concurrent starter](../PORTABLE.md#concurrent-starter).

## Dispatch and lifetime

[server.vel](server.vel) imports the application as `main` and calls `main.dispatch(request)`. Provide `fn dispatch(request: web.Request) -> web.Response` in the app’s `main.vel`. Keep `fn main()` for ordinary CLI mode and route listing. The worker bypasses that entry point.

Before starting the listener, each worker offers SQLite [72 KiB of process-local page storage](https://github.com/xcrap/vela-sqlite/blob/main/src/worker.c). SQLite can reuse the allocation across connections. Each query still opens the database, reads the current data and closes the statement and connection. The 16 slots hold typical 4 KiB pages plus metadata. SQLite allocates larger or excess pages on its heap and keeps its default allocator if the configuration is unavailable.

[server.c](server.c) holds one accepted connection and two owned Vela strings for its decoded path and body. The handler receives its own references. The worker drops the originals and closes the socket after replying. A disconnected peer cannot terminate the worker through SIGPIPE.

The [reader](request.c) and [writer](response.c) attempt nonblocking I/O first and poll only when the socket would block. The writer submits headers and body in one `sendmsg` and resumes any partial write within the original deadline. HEAD responses submit only the headers.

## HTTP limits

- [request.c](request.c) parses HTTP/1.0 and HTTP/1.1 using strict llhttp settings. Each connection carries one request and closes after the response. No upgrades, transfer encoding, pipelining or keep-alive. Each read phase and write phase gets its own five-second deadline. A stalled connection closes.
- A single Host must match `localhost` or `127.0.0.1`, optionally with the listener’s port. If supplied, Origin must match that HTTP origin. The request target allows 2,048 bytes. The entire header block allows 16 KiB, up to 100 fields with names under 128 bytes and values under 8,192 bytes.
- [body.c](body.c) decodes the path once and ignores the query string. It rejects encoded slashes, backslashes, controls, dot segments, malformed escapes and invalid UTF-8.
- POST, PUT and PATCH require Content-Length. GET and HEAD reject a nonempty body. A nonempty body requires a single UTF-8 JSON or URL-encoded form content type. The body limit is 16 KiB, with up to 100 form fields. Empty bodies become `{}`. [json.c](json.c) checks the complete JSON object and rejects duplicate decoded keys at every depth. Vela text excludes NUL. The parser allows 128 levels of nesting.
- [response.c](response.c) checks status codes, JSON syntax, allowed methods and local redirect targets. HEAD invokes GET and omits the body while preserving its length. Responses disable caching and content sniffing and set a restrictive Content Security Policy.

This development mode has no TLS or authentication. Other local processes can reach the listener. A reused process can retain native state between handlers. A blocking handler occupies its worker until it returns, hits its deadline or the pool shuts down. When all workers are busy, additional connections must wait. Keep sensitive data out of development fixtures.
